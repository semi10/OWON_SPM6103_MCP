"""Typed operations on the SPM6103, on top of a SCPI transport."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .transport import DeviceError, Transport


@dataclass(frozen=True)
class Setting:
    label: str
    command: str
    unit: str
    maximum: float
    decimals: int

    def round(self, value: float) -> float:
        return round(value, self.decimals)

    def format(self, value: float) -> str:
        return f"{value:.{self.decimals}f} {self.unit}"


# Limits and resolution come from OWON's SPM datasheet.
SETTINGS = {
    "voltage": Setting("Voltage", "VOLT", "V", 60.0, 2),
    "current": Setting("Current limit", "CURR", "A", 10.0, 3),
    "overvoltage_protection": Setting("Overvoltage protection", "VOLT:LIM", "V", 61.0, 2),
    "overcurrent_protection": Setting("Overcurrent protection", "CURR:LIM", "A", 10.1, 3),
}
PROTECTION_FOR = {"voltage": "overvoltage_protection", "current": "overcurrent_protection"}

OPERATING_MODES = {"0": "standby", "1": "constant voltage", "2": "constant current", "3": "fault"}
FAULTS = ("overvoltage", "overcurrent", "overtemperature")


@dataclass(frozen=True)
class MeterFunction:
    command: str
    unit: str
    ranges: dict[str, str]  # name shown to the model -> SCPI value
    has_auto: bool = False


METER_FUNCTIONS = {
    "dc_voltage": MeterFunction(
        "VOLT:DC", "V", {"200mV": "200E-3", "2V": "2", "20V": "20", "200V": "200", "1000V": "1000"}, True
    ),
    "ac_voltage": MeterFunction(
        "VOLT:AC", "V", {"200mV": "200E-3", "2V": "2", "20V": "20", "200V": "200", "750V": "750"}, True
    ),
    "dc_current": MeterFunction("CURR:DC", "A", {"200mA": "200E-3", "10A": "10"}),
    "ac_current": MeterFunction("CURR:AC", "A", {"200mA": "200E-3", "10A": "10"}),
    "resistance": MeterFunction(
        "RES",
        "ohm",
        {
            "200ohm": "200",
            "2kohm": "2E3",
            "20kohm": "20E3",
            "200kohm": "200E3",
            "2Mohm": "2E6",
            "20Mohm": "20E6",
            "100Mohm": "100E6",
        },
        True,
    ),
    "capacitance": MeterFunction("CAP", "F", {}),
    "diode": MeterFunction("DIOD", "V", {}),
    "continuity": MeterFunction("CONT", "ohm", {}),
}


def _number(text: str, command: str) -> float:
    try:
        return float(text)
    except ValueError:
        raise DeviceError(f"Unexpected answer to {command!r}: {text!r}.") from None


def _flag(text: str, command: str) -> bool:
    # A real unit answers ON/OFF where the programming manual documents 1/0.
    try:
        return {"ON": True, "1": True, "OFF": False, "0": False}[text.strip().upper()]
    except KeyError:
        raise DeviceError(f"Unexpected answer to {command!r}: {text!r}.") from None


class SPM6103:
    """Hold `lock` to keep a sequence of calls from interleaving with others."""

    # The meter takes 0.3 to 0.4 s to switch function, ignores range commands meanwhile, and
    # then reads zero for up to 1 s more. On continuity that would look like a short circuit.
    METER_SWITCH_TIMEOUT = 3.0
    METER_AUTORANGE_TIMEOUT = 10.0
    METER_POLL_SECONDS = 0.1

    def __init__(
        self,
        transport: Transport,
        meter_settle_seconds: float = 1.5,
        meter_autorange_seconds: float = 1.0,
    ) -> None:
        self._transport = transport
        self._meter_settle_seconds = meter_settle_seconds
        self._meter_autorange_seconds = meter_autorange_seconds
        self.lock = threading.RLock()
        # Separate, so that turning the output off never waits for the slow multimeter.
        self._meter_lock = threading.Lock()

    def _query(self, command: str) -> str:
        with self.lock:
            return self._transport.query(command)

    def _write(self, command: str) -> None:
        with self.lock:
            self._transport.write(command)

    def identity(self) -> str:
        return self._query("*IDN?")

    def output_is_on(self) -> bool:
        return _flag(self._query("OUTP?"), "OUTP?")

    def read_settings(self) -> dict[str, float]:
        with self.lock:
            return {
                name: setting.round(_number(self._query(f"{setting.command}?"), setting.command))
                for name, setting in SETTINGS.items()
            }

    def measure(self) -> dict[str, Any]:
        command = "MEAS:ALL:INFO?"
        fields = self._query(command).split(",")
        if len(fields) != 7:
            raise DeviceError(f"Unexpected answer to {command!r}: {','.join(fields)!r}.")
        mode = fields[6].strip()
        return {
            "voltage_V": _number(fields[0], command),
            "current_A": _number(fields[1], command),
            "power_W": _number(fields[2], command),
            "mode": OPERATING_MODES.get(mode, f"unknown ({mode})"),
            "faults": [name for name, text in zip(FAULTS, fields[3:6]) if _flag(text, command)],
        }

    def apply_settings(self, values: dict[str, float]) -> None:
        """Write settings one by one, checking each. Stops at the first that does not take."""
        with self.lock:
            present = self.read_settings()
            for name in self._write_order(values, present):
                setting, value = SETTINGS[name], values[name]
                self._write(f"{setting.command} {value:.3f}")
                actual = setting.round(_number(self._query(f"{setting.command}?"), setting.command))
                if actual != value:
                    raise DeviceError(
                        f"{setting.label} should be {setting.format(value)} but the supply "
                        f"reports {setting.format(actual)}. Later changes were not sent."
                    )

    @staticmethod
    def _write_order(values: dict[str, float], present: dict[str, float]) -> list[str]:
        """Raise a protection level before its setting and lower it after, to avoid a needless trip."""
        order: list[str] = []
        for name, protection in PROTECTION_FOR.items():
            pair = [name, protection]
            if protection in values and values[protection] > present[protection]:
                pair.reverse()
            order += [item for item in pair if item in values]
        return order

    def turn_on(self) -> None:
        self._write("OUTP ON")

    def turn_off(self) -> None:
        """Turn the output off and check it, trying twice before giving up."""
        with self.lock:
            problem = "the supply still reports the output as on"
            for _ in range(2):
                try:
                    self._write("OUTP OFF")
                    if not self.output_is_on():
                        return
                except DeviceError as error:
                    problem = str(error)
        raise DeviceError(f"COULD NOT CONFIRM THAT THE OUTPUT IS OFF: {problem}. Switch it off by hand.")

    def read_meter(self, function: str | None = None, meter_range: str | None = None) -> dict[str, Any]:
        with self._meter_lock:
            active = self._active_meter_function()
            name = function or active
            range_command = self._range_command(name, meter_range)
            if name != active:
                self._write(f"FUNC:{METER_FUNCTIONS[name].command}")
                self._wait_for_meter(lambda: self._meter_shows(name), f"switch to {name}")
                time.sleep(self._meter_settle_seconds)
            if range_command and not self._meter_has_range(name, meter_range):
                self._write(range_command)
                self._wait_for_meter(
                    lambda: self._meter_has_range(name, meter_range), f"switch {name} to range {meter_range}"
                )
                time.sleep(self._meter_settle_seconds)
            if name != active or range_command:
                self._wait_for_autorange()
            return self._meter_reading(name)

    def _meter_reading(self, name: str) -> dict[str, Any]:
        with self.lock:
            shown, _, reading = self._query("CONF?").partition(" ")
            mode, meter_range = self._meter_range()
        if shown != METER_FUNCTIONS[name].command:
            raise DeviceError(f"The multimeter was switched away from {name} during the reading.")
        try:
            value = float(reading)
        except ValueError:
            value = None  # "OL" or "Open": over range, or nothing connected
        return {
            "function": name,
            "value": value,
            "unit": METER_FUNCTIONS[name].unit,
            "raw": reading.strip(),
            "range_mode": mode,
            "range": meter_range or None,
        }

    def _meter_range(self) -> tuple[str, str]:
        """The range mode and range, such as ("manual", "2kohm")."""
        command = "CONF:ALL?"
        fields = self._query(command).split(",")
        if len(fields) != 4:
            raise DeviceError(f"Unexpected answer to {command!r}: {','.join(fields)!r}.")
        return fields[2].strip().lower(), fields[3].replace(" ", "").replace("Ohm", "ohm")

    def _meter_shows(self, name: str) -> bool:
        # While switching, FUNC? and CONF? can disagree with each other.
        with self.lock:
            command = METER_FUNCTIONS[name].command
            return self._query("FUNC?") == command and self._query("CONF?").partition(" ")[0] == command

    def _meter_has_range(self, name: str, wanted: str | None) -> bool:
        mode, meter_range = self._meter_range()
        if wanted == "auto":
            return mode == "auto"
        # AC current can report its 200mA range as "AUTO" although it has no auto command.
        return meter_range == wanted and (mode == "manual" or not METER_FUNCTIONS[name].has_auto)

    def _wait_for_meter(self, ready: Callable[[], bool], action: str) -> None:
        deadline = time.monotonic() + self.METER_SWITCH_TIMEOUT
        while not ready():
            if time.monotonic() > deadline:
                raise DeviceError(f"The multimeter did not {action}.")
            time.sleep(self.METER_POLL_SECONDS)

    def _wait_for_autorange(self) -> None:
        """Wait until auto range stops moving, since it reads "OL" while it steps up."""
        deadline = time.monotonic() + self.METER_AUTORANGE_TIMEOUT
        mode, last = self._meter_range()
        since = time.monotonic()
        while mode == "auto" and time.monotonic() - since < self._meter_autorange_seconds:
            if time.monotonic() > deadline:
                raise DeviceError("The multimeter's auto range did not settle. Try a fixed range.")
            time.sleep(self.METER_POLL_SECONDS)
            mode, now = self._meter_range()
            if now != last:
                last, since = now, time.monotonic()

    def _active_meter_function(self) -> str:
        reply = self._query("FUNC?")
        for name, function in METER_FUNCTIONS.items():
            if function.command == reply.strip().upper():
                return name
        raise DeviceError(f"Unexpected answer to 'FUNC?': {reply!r}.")

    @staticmethod
    def _range_command(name: str, meter_range: str | None) -> str | None:
        if meter_range is None:
            return None
        function = METER_FUNCTIONS[name]
        if meter_range == "auto" and function.has_auto:
            return f"{function.command}:RANG:AUTO ON"
        if meter_range in function.ranges:
            return f"{function.command}:RANG {function.ranges[meter_range]}"
        choices = (["auto"] if function.has_auto else []) + list(function.ranges)
        raise ValueError(f"{name} has no range {meter_range!r}. Choose from: {', '.join(choices) or 'none'}.")
