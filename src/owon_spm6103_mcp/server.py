"""MCP tools for the SPM6103, and the rules for when the user must be asked.

The questions are MCP elicitations: the client puts them in front of the user, and
the answer never passes through the model or appears in a tool's arguments.
"""

import argparse
import functools
import math
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context, Elicit, ElicitationResult, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .device import PROTECTION_FOR, SETTINGS, SPM6103
from .recorder import Recorder, SweepPlan
from .transport import DeviceError, SerialTransport, SimulatedTransport

INSTRUCTIONS = """\
Controls a real OWON SPM6103 bench power supply (60 V, 10 A, 300 W) and its multimeter.
The user is asked to approve every settings change, unless it is inside a range they have
allowed, and every time the output is turned on. If the user says no or does not answer,
stop and ask what they want; do not retry or work around it. When the user describes a range
they allow, call request_allowed_range with exactly that range. Turning the output off never
needs approval. Sweeps and logs run in the background; follow them with get_recording."""

RangeName = Literal["voltage", "current"]
MeterFunctionName = Literal[
    "dc_voltage",
    "ac_voltage",
    "dc_current",
    "ac_current",
    "resistance",
    "capacitance",
    "diode",
    "continuity",
]


class Answer(BaseModel):
    answer: Literal["Yes", "No"] = Field(description="Do you approve?")


Approval = ElicitationResult[Answer]


def create_server(device: SPM6103, recorder: Recorder, output_settle_seconds: float = 1.0) -> MCPServer:
    mcp = MCPServer("OWON SPM6103", instructions=INSTRUCTIONS)
    # Only in memory, so a restart always goes back to asking about everything.
    allowed: dict[str, tuple[float, float]] = {}

    # --- helpers -------------------------------------------------------------

    def reports_errors(function: Callable[..., Any]) -> Callable[..., Any]:
        """Show device and argument problems to the model instead of a generic failure."""

        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return function(*args, **kwargs)
            except (DeviceError, ValueError, OSError) as error:
                raise ToolError(str(error)) from error

        return wrapper

    def ask(ctx: Context, question: str) -> Elicit[Answer]:
        capabilities = ctx.client_capabilities
        if capabilities is None or capabilities.elicitation is None:
            raise ToolError(
                "Nothing was changed. This needs the user's approval, and this app cannot show "
                "approval questions from the server. Use an app that supports MCP elicitation."
            )
        return Elicit(question, Answer)

    def require_yes(approval: Approval) -> None:
        if approval.action == "cancel":
            raise ToolError("The user did not answer the approval question. Nothing was changed.")
        if approval.action != "accept" or approval.data.answer != "Yes":
            raise ToolError("The user said no. Nothing was changed.")

    def checked(name: str, value: float) -> float:
        setting = SETTINGS[name]
        if not math.isfinite(value) or not 0 <= value <= setting.maximum:
            raise ValueError(f"{setting.label} must be from 0 to {setting.format(setting.maximum)}.")
        return setting.round(value)

    def describe_range(name: str) -> str:
        low, high = allowed[name]
        return f"{low:g} to {SETTINGS[name].format(high)}"

    def in_allowed_range(name: str, value: float) -> bool:
        return name in allowed and allowed[name][0] <= value <= allowed[name][1]

    def trip_warnings(settings: dict[str, float]) -> list[str]:
        return [
            f"{SETTINGS[name].label} ({SETTINGS[name].format(settings[name])}) is above its protection "
            f"level ({SETTINGS[protection].format(settings[protection])}), so the supply may trip."
            for name, protection in PROTECTION_FOR.items()
            if settings[name] > settings[protection]
        ]

    def status() -> dict[str, Any]:
        with device.lock:
            settings = device.read_settings()
            return {
                "output_on": device.output_is_on(),
                "settings": {f"{name}_{SETTINGS[name].unit}": value for name, value in settings.items()},
                "measured": device.measure(),
                "allowed_ranges": {name: describe_range(name) for name in allowed},
                "warnings": trip_warnings(settings),
            }

    def require_no_sweep() -> None:
        if recorder.sweeping:
            raise ToolError("A sweep is running. Wait for it, or stop it with stop_recording.")

    def recording_status(row_limit: int = 0) -> dict[str, Any]:
        recording = recorder.latest
        if recording is None:
            return {"state": "none", "message": "Nothing has been recorded since the server started."}
        rows = list(recording.rows)
        return {
            "kind": recording.kind,
            "state": recording.state,
            "message": recording.message,
            "file": str(recording.path),
            "row_count": recording.row_count,
            "missed_readings": recording.missed,
            "latest_rows": rows[max(0, len(rows) - row_limit) :],
        }

    # --- resolvers: run by the SDK before a tool, never supplied by the model ------

    @reports_errors
    def present_settings() -> dict[str, float]:
        require_no_sweep()
        return device.read_settings()

    Present = Annotated[dict[str, float], Resolve(present_settings)]

    @reports_errors
    def requested_changes(
        present: Present,
        voltage: float | None,
        current: float | None,
        overvoltage_protection: float | None,
        overcurrent_protection: float | None,
    ) -> dict[str, float]:
        requested = {
            "voltage": voltage,
            "current": current,
            "overvoltage_protection": overvoltage_protection,
            "overcurrent_protection": overcurrent_protection,
        }
        values = {name: checked(name, value) for name, value in requested.items() if value is not None}
        if not values:
            raise ValueError("Give at least one setting to change.")
        return {name: value for name, value in values.items() if value != present[name]}

    Changes = Annotated[dict[str, float], Resolve(requested_changes)]

    @reports_errors
    def approve_changes(ctx: Context, present: Present, changes: Changes) -> Answer | Elicit[Answer]:
        if all(in_allowed_range(name, value) for name, value in changes.items()):
            return Answer(answer="Yes")
        lines = []
        for name, value in changes.items():
            setting = SETTINGS[name]
            line = f"{setting.label} from {setting.format(present[name])} to {setting.format(value)}"
            if name in allowed and not in_allowed_range(name, value):
                line += f" (outside your allowed {describe_range(name)})"
            lines.append(line)
        state = "ON" if device.output_is_on() else "off"
        warnings = "".join(f" Warning: {text}" for text in trip_warnings({**present, **changes}))
        return ask(ctx, f"Change {'; '.join(lines)}? The output is {state}.{warnings}")

    @reports_errors
    def approve_turn_on(ctx: Context, present: Present) -> Answer | Elicit[Answer]:
        if device.output_is_on():
            return Answer(answer="Yes")
        values = "; ".join(f"{SETTINGS[name].label} {SETTINGS[name].format(present[name])}" for name in SETTINGS)
        warnings = "".join(f" Warning: {text}" for text in trip_warnings(present))
        return ask(ctx, f"Turn the output ON? {values}.{warnings}")

    @reports_errors
    def sweep_plan(
        quantity: RangeName, start: float, stop: float, step: float, seconds_per_point: float
    ) -> SweepPlan:
        if recorder.running:
            raise ToolError(f"A {recorder.running.kind} is already running. Stop it first.")
        if device.output_is_on():
            raise ToolError("Turn the output off first. A sweep switches it on and off itself.")
        return SweepPlan.create(
            quantity, checked(quantity, start), checked(quantity, stop), step, seconds_per_point
        )

    Plan = Annotated[SweepPlan, Resolve(sweep_plan)]

    def approve_sweep(ctx: Context, present: Present, plan: Plan) -> Elicit[Answer]:
        setting = SETTINGS[plan.quantity]
        low, high = min(plan.points), max(plan.points)
        others = "; ".join(
            f"{SETTINGS[name].label} {SETTINGS[name].format(present[name])}"
            for name in SETTINGS
            if name != plan.quantity
        )
        notes = [f"Warning: {text}" for text in trip_warnings({**present, plan.quantity: high})]
        if plan.quantity in allowed and not all(in_allowed_range(plan.quantity, v) for v in (low, high)):
            notes.insert(0, f"This goes outside your allowed {describe_range(plan.quantity)}.")
        return ask(
            ctx,
            f"Turn the output ON and sweep the {setting.label.lower()} from {setting.format(plan.points[0])} "
            f"to {setting.format(plan.points[-1])} in {len(plan.points)} points, "
            f"{plan.dwell_seconds:g} s each? {others}. The output is turned off at the end. {' '.join(notes)}".strip(),
        )

    @reports_errors
    def checked_range(quantity: RangeName, minimum: float, maximum: float) -> tuple[float, float]:
        low, high = checked(quantity, minimum), checked(quantity, maximum)
        if low > high:
            raise ValueError("The minimum is above the maximum.")
        return low, high

    CheckedRange = Annotated[tuple[float, float], Resolve(checked_range)]

    def approve_range(ctx: Context, quantity: RangeName, limits: CheckedRange) -> Elicit[Answer]:
        setting = SETTINGS[quantity]
        return ask(
            ctx,
            f"Let Claude change the {setting.label.lower()} from {setting.format(limits[0])} to "
            f"{setting.format(limits[1])} without asking each time, even while the output is on? "
            "This lasts until the server restarts or you withdraw it.",
        )

    # --- tools -----------------------------------------------------------------

    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)
    changes_supply = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
    makes_safer = ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )

    @mcp.tool(annotations=read_only)
    @reports_errors
    def get_status() -> dict[str, Any]:
        """Read the supply's identity, settings, output state, measurements, faults and allowed ranges."""
        return {"identity": device.identity(), **status()}

    @mcp.tool(annotations=changes_supply)
    @reports_errors
    def configure_supply(
        present: Present,
        changes: Changes,
        approval: Annotated[Approval, Resolve(approve_changes)],
        voltage: Annotated[float | None, Field(description="Volts, 0 to 60")] = None,
        current: Annotated[float | None, Field(description="Current limit in amps, 0 to 10")] = None,
        overvoltage_protection: Annotated[float | None, Field(description="Volts, 0 to 61")] = None,
        overcurrent_protection: Annotated[float | None, Field(description="Amps, 0 to 10.1")] = None,
    ) -> dict[str, Any]:
        """Change one or more supply settings and check that they took effect.

        Asks the user first, unless every change is inside a range they allowed. Protection
        changes always ask. Never turns the output on, but takes effect at once if it is on.
        """
        require_yes(approval)
        require_no_sweep()
        with device.lock:
            if device.read_settings() != present:
                raise ToolError("The settings changed while waiting for approval. Nothing was changed.")
            device.apply_settings(changes)
            output_on = device.output_is_on()
        if output_on:
            time.sleep(output_settle_seconds)  # or the measurement would still show the old level
        return status()

    @mcp.tool(annotations=changes_supply)
    @reports_errors
    def turn_output_on(
        present: Present, approval: Annotated[Approval, Resolve(approve_turn_on)]
    ) -> dict[str, Any]:
        """Turn the supply output on at its present settings. Always asks the user first."""
        require_yes(approval)
        require_no_sweep()
        with device.lock:
            if device.output_is_on():
                return status()
            if device.read_settings() != present:
                raise ToolError("The settings changed while waiting for approval. The output is still off.")
            device.turn_on()
        try:
            time.sleep(output_settle_seconds)
            result = status()
            faults = result["measured"]["faults"]
        except DeviceError as error:
            device.turn_off()
            raise ToolError(
                f"The output was turned off again, because it could not be checked: {error}"
            ) from error
        if faults:
            device.turn_off()
            raise ToolError(f"The supply reported a fault ({', '.join(faults)}). The output is off.")
        return result

    @mcp.tool(annotations=makes_safer)
    @reports_errors
    def turn_output_off() -> dict[str, Any]:
        """Turn the supply output off right away, ending any sweep. Never asks."""
        if recorder.sweeping:
            recorder.request_stop()
        device.turn_off()
        return status()

    @mcp.tool(annotations=changes_supply)
    @reports_errors
    def request_allowed_range(
        quantity: RangeName,
        minimum: float,
        maximum: float,
        limits: CheckedRange,
        approval: Annotated[Approval, Resolve(approve_range)],
    ) -> dict[str, str]:
        """Ask the user to allow voltage (V) or current limit (A) changes inside a range without asking.

        Use only for a range the user described. It replaces any earlier range for that quantity.
        """
        require_yes(approval)
        allowed[quantity] = limits
        return {name: describe_range(name) for name in allowed}

    @mcp.tool(annotations=makes_safer)
    def withdraw_allowed_ranges() -> str:
        """Forget all allowed ranges, so that every change asks the user again."""
        allowed.clear()
        return "Every change now needs the user's approval."

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
    @reports_errors
    def read_multimeter(
        function: Annotated[
            MeterFunctionName | None, Field(description="Leave out to keep the present function")
        ] = None,
        range: Annotated[
            str | None, Field(description="Such as 'auto', '20V', '200mA' or '2kohm'. Leave out to keep it")
        ] = None,
    ) -> dict[str, Any]:
        """Read the multimeter, switching its function or range first if asked.

        Before switching function, make sure the leads suit it: current uses other sockets than
        voltage, and resistance, diode, continuity and capacitance need an unpowered circuit.
        A null value means over range or nothing connected; see 'raw'. The function and range
        cannot be changed while a recording is running.
        """
        if recorder.running and (function or range):
            raise ToolError("Stop the recording before changing the multimeter's function or range.")
        return device.read_meter(function, range)

    @mcp.tool(annotations=changes_supply)
    @reports_errors
    def start_sweep(
        quantity: RangeName,
        start: float,
        stop: float,
        step: float,
        present: Present,
        plan: Plan,
        approval: Annotated[Approval, Resolve(approve_sweep)],
        seconds_per_point: Annotated[float, Field(description="0.2 to 60")] = 1.0,
        record_multimeter: Annotated[
            bool, Field(description="Also record the multimeter; set its function first with read_multimeter")
        ] = False,
    ) -> dict[str, Any]:
        """Step the voltage or current limit with the output on, recording each point to a CSV file.

        The output must be off to start. Always asks the user once for the whole sweep. It ends
        early on a fault or a change at the front panel. At the end the output is turned off and
        the setting goes back to what it was. Returns at once; follow it with get_recording.
        """
        require_yes(approval)
        recorder.start_sweep(plan, present, record_multimeter)
        return recording_status()

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
    @reports_errors
    def start_log(
        duration_seconds: Annotated[float, Field(ge=1, le=7 * 86400)],
        interval_seconds: Annotated[float, Field(ge=0.2, le=3600)] = 1.0,
        record_multimeter: Annotated[
            bool, Field(description="Also record the multimeter; set its function first with read_multimeter")
        ] = False,
    ) -> dict[str, Any]:
        """Record the supply's measurements to a CSV file without changing anything. Never asks.

        Works with the output on or off, and supply settings can be changed meanwhile. Returns at
        once; follow it with get_recording.
        """
        recorder.start_log(duration_seconds, interval_seconds, record_multimeter)
        return recording_status()

    @mcp.tool(annotations=read_only)
    def get_recording(
        wait_seconds: Annotated[float, Field(ge=0, le=30, description="Wait this long for the end")] = 0,
        rows: Annotated[int, Field(ge=0, le=1000, description="How many of the latest rows to return")] = 20,
    ) -> dict[str, Any]:
        """Show the running or latest sweep or log: its state, CSV file and latest rows."""
        recorder.wait(wait_seconds)
        return recording_status(rows)

    @mcp.tool(annotations=makes_safer)
    def stop_recording() -> dict[str, Any]:
        """Stop the running sweep or log and keep its file. A sweep turns the output off. Never asks."""
        recorder.request_stop()
        recorder.wait(10)
        return recording_status(20)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="MCP server for the OWON SPM6103")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--port", help="serial port, such as /dev/ttyUSB0 (default: find it)")
    source.add_argument("--simulate", action="store_true", help="use a simulated supply")
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path.home() / "owon-spm6103-logs",
        help="folder for CSV files (default: %(default)s)",
    )
    options = parser.parse_args()
    transport = SimulatedTransport() if options.simulate else SerialTransport(options.port)
    device = SPM6103(transport)
    recorder = Recorder(device, options.log_dir)

    def end_recording() -> None:
        recorder.request_stop()
        recorder.wait(10)

    def terminate(signum: int, frame: object) -> None:
        end_recording()
        os._exit(0)

    # A sweep must not leave the output on when the client closes or stops the server.
    signal.signal(signal.SIGTERM, terminate)
    try:
        create_server(device, recorder).run("stdio")
    finally:
        end_recording()
