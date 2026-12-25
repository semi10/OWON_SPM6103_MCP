"""Sweeps and logs that run in the background and write CSV files."""

from __future__ import annotations

import csv
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from .device import SETTINGS, SPM6103
from .transport import DeviceError

MAX_POINTS = 1000


@dataclass(frozen=True)
class SweepPlan:
    quantity: str
    points: tuple[float, ...]
    dwell_seconds: float

    @classmethod
    def create(cls, quantity: str, start: float, stop: float, step: float, dwell_seconds: float) -> SweepPlan:
        """`start` and `stop` must already be checked against the supply's limits."""
        setting = SETTINGS[quantity]
        if not setting.round(step) > 0:  # also refuses NaN
            raise ValueError(f"The step must be at least {setting.format(10**-setting.decimals)}.")
        if not 0.2 <= dwell_seconds <= 60:
            raise ValueError("The time at each point must be from 0.2 to 60 seconds.")
        intervals = int(abs(stop - start) / step + 1e-9)
        if intervals >= MAX_POINTS:
            raise ValueError(f"That is more than {MAX_POINTS} points. Use a larger step.")
        direction = 1 if stop >= start else -1
        points = [setting.round(start + direction * step * index) for index in range(intervals + 1)]
        if points[-1] != stop:
            points.append(stop)
        return cls(quantity, tuple(points), dwell_seconds)


@dataclass
class Recording:
    kind: str
    path: Path
    state: str = "running"
    message: str | None = None
    row_count: int = 0
    missed: int = 0
    rows: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_POINTS + 1))


class Recorder:
    """Runs one sweep or log at a time."""

    MAX_FAILED_READINGS = 5

    def __init__(self, device: SPM6103, folder: Path, output_settle_seconds: float = 1.0) -> None:
        self._device = device
        self._folder = folder
        self._output_settle_seconds = output_settle_seconds
        self._start_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.latest: Recording | None = None

    @property
    def running(self) -> Recording | None:
        return self.latest if self._thread is not None and self._thread.is_alive() else None

    @property
    def sweeping(self) -> bool:
        return (running := self.running) is not None and running.kind == "sweep"

    def start_sweep(self, plan: SweepPlan, expected: dict[str, float], with_meter: bool) -> Recording:
        """Sweep with the output on. `expected` holds the settings the user approved."""
        return self._start(
            "sweep", f"sweep-{plan.quantity}", lambda add: self._sweep(plan, expected, with_meter, add)
        )

    def start_log(self, duration_seconds: float, interval_seconds: float, with_meter: bool) -> Recording:
        return self._start(
            "log", "log", lambda add: self._log(duration_seconds, interval_seconds, with_meter, add)
        )

    def request_stop(self) -> None:
        """Ask the running job to stop, without waiting. A sweep will not turn the output on after this."""
        self._stop.set()

    def wait(self, seconds: float) -> None:
        if self._thread is not None:
            self._thread.join(seconds)

    # --- background thread -------------------------------------------------------

    def _start(self, kind: str, name: str, work: Callable[[Callable[..., None]], None]) -> Recording:
        with self._start_lock:
            if self.running:
                raise ValueError(f"A {self.running.kind} is already running. Stop it first.")
            self._folder.mkdir(parents=True, exist_ok=True)
            path = self._folder / f"{name}-{datetime.now().astimezone():%Y%m%d-%H%M%S-%f}.csv"
            file = path.open("x", newline="", encoding="utf-8")
            self._stop.clear()
            self.latest = Recording(kind, path)
            self._thread = threading.Thread(target=self._run, args=(self.latest, file, work), daemon=True)
            self._thread.start()
            return self.latest

    def _run(self, recording: Recording, file: TextIO, work: Callable[[Callable[..., None]], None]) -> None:
        writer: csv.DictWriter[str] | None = None

        def add(row: dict[str, Any]) -> None:
            nonlocal writer
            if writer is None:
                writer = csv.DictWriter(file, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
            file.flush()  # keep what was measured if the server is killed
            recording.rows.append(row)
            recording.row_count += 1

        state = "failed"
        try:
            with file:
                work(add)
            state = "stopped" if self._stop.is_set() else "finished"
        except Exception as error:  # noqa: BLE001 - nobody else can report a background failure
            recording.message = str(error) or type(error).__name__
        recording.state = state

    def _sample(self, started: float, with_meter: bool) -> dict[str, Any]:
        measured = self._device.measure()
        row = {
            "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "elapsed_s": round(time.monotonic() - started, 3),
            **measured,
            "faults": " ".join(measured["faults"]),
        }
        if with_meter:
            reading = self._device.read_meter()
            row |= {
                "multimeter": reading["raw"] if reading["value"] is None else reading["value"],
                "multimeter_unit": reading["unit"],
                "multimeter_function": reading["function"],
            }
        return row

    def _sweep(
        self, plan: SweepPlan, expected: dict[str, float], with_meter: bool, add: Callable[..., None]
    ) -> None:
        device, quantity = self._device, plan.quantity
        column = f"set_{quantity}_{SETTINGS[quantity].unit}"
        with device.lock:
            if device.output_is_on() or device.read_settings() != expected:
                raise DeviceError("The supply changed after the approval. The sweep did not start.")
        try:
            device.apply_settings({quantity: plan.points[0]})
            with device.lock:
                if self._stop.is_set():
                    return
                device.turn_on()
            started = time.monotonic()
            self._stop.wait(self._output_settle_seconds)
            for point in plan.points:
                with device.lock:
                    if self._stop.is_set():
                        return
                    device.apply_settings({quantity: point})
                if self._stop.wait(plan.dwell_seconds):
                    return
                row = self._sample(started, with_meter)
                add({column: point, **row})
                self._check_sweep(expected | {quantity: point}, row["faults"])
        finally:
            device.turn_off()
            device.apply_settings({quantity: expected[quantity]})

    def _check_sweep(self, expected: dict[str, float], faults: str) -> None:
        if self._stop.is_set():
            return
        if faults:
            raise DeviceError(f"The supply reported a fault ({faults}).")
        if not self._device.output_is_on():
            raise DeviceError("The output was switched off during the sweep.")
        if self._device.read_settings() != expected:
            raise DeviceError("The settings were changed on the supply during the sweep.")

    def _log(self, duration: float, interval: float, with_meter: bool, add: Callable[..., None]) -> None:
        recording = self.latest
        assert recording is not None
        started = time.monotonic()
        failures = 0
        due = 0.0
        while due <= duration and not self._stop.wait(max(0.0, started + due - time.monotonic())):
            try:
                add(self._sample(started, with_meter))
                failures = 0
            except DeviceError:
                failures += 1
                recording.missed += 1
                if failures >= self.MAX_FAILED_READINGS:
                    raise
            # Skip samples that are already late instead of bunching them up.
            due = max(due + interval, interval * int((time.monotonic() - started) / interval))
