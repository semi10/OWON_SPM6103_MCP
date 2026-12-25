from __future__ import annotations

import asyncio
import csv
import json
import os
import pty
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tty
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters
from mcp.types import ElicitResult

from owon_spm6103_mcp.device import METER_FUNCTIONS, SPM6103
from owon_spm6103_mcp.recorder import Recorder, SweepPlan
from owon_spm6103_mcp.server import create_server
from owon_spm6103_mcp.transport import DeviceError, SerialTransport, SimulatedTransport

YES = ElicitResult(action="accept", content={"answer": "Yes"})
NO = ElicitResult(action="accept", content={"answer": "No"})
DECLINE = ElicitResult(action="decline")
CANCEL = ElicitResult(action="cancel")


class Bench:
    """Calls tools through a real MCP client, and records what the user was asked."""

    def __init__(self, mode: str) -> None:
        self.sim = SimulatedTransport()
        self.device = SPM6103(self.sim, meter_settle_seconds=0, meter_autorange_seconds=0)
        self.device.METER_POLL_SECONDS = 0
        self.device.METER_SWITCH_TIMEOUT = 0.1
        self.folder = Path(tempfile.mkdtemp())
        self.recorder = Recorder(self.device, self.folder, output_settle_seconds=0)
        self.server = create_server(self.device, self.recorder, output_settle_seconds=0)
        self.mode = mode
        self.reply = YES
        self.questions: list[str] = []
        self.on_question = lambda: None
        self.can_ask = True

    def call(self, tool: str, **arguments):
        async def answer(context, params):
            self.questions.append(params.message)
            self.on_question()
            return self.reply

        async def run():
            callback = answer if self.can_ask else None
            async with Client(self.server, mode=self.mode, elicitation_callback=callback) as client:
                return await client.call_tool(tool, arguments)

        return asyncio.run(run())

    def ok(self, tool: str, **arguments):
        result = self.call(tool, **arguments)
        assert not result.is_error, result.content
        return result.structured_content

    def fails(self, tool: str, **arguments) -> str:
        result = self.call(tool, **arguments)
        assert result.is_error
        return result.content[0].text

    @property
    def writes(self) -> list[str]:
        return [command for command in self.sim.sent if not command.endswith("?")]


@pytest.fixture(params=["legacy", "auto"])
def bench(request):
    return Bench(request.param)


def test_status_only_reads(bench):
    status = bench.ok("get_status")
    assert status["output_on"] is False
    assert status["settings"]["voltage_V"] == 5.0
    assert bench.writes == [] and bench.questions == []


def test_change_is_asked_once_then_applied(bench):
    bench.ok("configure_supply", voltage=9.5)
    assert len(bench.questions) == 1
    assert "Voltage from 5.00 V to 9.50 V" in bench.questions[0]
    assert bench.writes == ["VOLT 9.500"]


@pytest.mark.parametrize("reply", [NO, DECLINE, CANCEL])
@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("configure_supply", {"voltage": 9}),
        ("turn_output_on", {}),
        ("request_allowed_range", {"quantity": "voltage", "minimum": 0, "maximum": 9.5}),
        ("start_sweep", {"quantity": "voltage", "start": 0, "stop": 2, "step": 1}),
    ],
)
def test_without_a_yes_nothing_happens(bench, reply, tool, arguments):
    bench.reply = reply
    assert "Nothing was changed" in bench.fails(tool, **arguments)
    assert bench.writes == []
    assert bench.ok("get_status")["allowed_ranges"] == {}


def test_client_that_cannot_ask_is_refused(bench):
    bench.can_ask = False
    assert "approval" in bench.fails("configure_supply", voltage=9)
    assert "approval" in bench.fails("turn_output_on")
    assert bench.writes == []
    bench.ok("turn_output_off")


def test_model_cannot_supply_the_approval(bench):
    bench.reply = NO
    bench.fails("configure_supply", voltage=9, approval={"answer": "Yes"}, changes={}, present={})
    assert bench.writes == []


def test_allowed_range(bench):
    bench.ok("request_allowed_range", quantity="voltage", minimum=0, maximum=9.5)
    bench.questions.clear()
    bench.ok("configure_supply", voltage=9.5)
    bench.ok("configure_supply", voltage=0)
    assert bench.questions == []

    bench.reply = NO
    bench.fails("configure_supply", voltage=9.51)
    assert "outside your allowed 0 to 9.50 V" in bench.questions[-1]
    bench.fails("configure_supply", voltage=5, current=2)  # current has no range
    bench.fails("configure_supply", voltage=5, overvoltage_protection=20)
    assert bench.sim.settings["VOLT"] == 0

    bench.ok("withdraw_allowed_ranges")
    bench.fails("configure_supply", voltage=5)


def test_turning_on_always_asks_and_off_never_does(bench):
    bench.ok("request_allowed_range", quantity="voltage", minimum=0, maximum=60)
    bench.ok("request_allowed_range", quantity="current", minimum=0, maximum=10)
    bench.questions.clear()
    status = bench.ok("turn_output_on")
    assert len(bench.questions) == 1 and "Voltage 5.00 V" in bench.questions[0]
    assert status["output_on"] and status["measured"]["mode"] == "constant voltage"
    assert bench.ok("turn_output_off")["output_on"] is False
    assert len(bench.questions) == 1


def test_knob_turned_during_the_question_is_not_approved():
    bench = Bench("legacy")
    bench.on_question = lambda: bench.sim.settings.update(VOLT=30.0)
    assert "still off" in bench.fails("turn_output_on")
    assert "OUTP ON" not in bench.writes


def test_knob_turned_during_the_question_is_asked_again():
    bench = Bench("auto")
    bench.on_question = lambda: bench.sim.settings.update(VOLT=30.0)
    bench.ok("turn_output_on")
    assert "Voltage 5.00 V" in bench.questions[0] and "Voltage 30.00 V" in bench.questions[1]


def test_overcurrent_trip_is_reported_and_left_off(bench):
    bench.sim.settings.update({"VOLT": 14.0, "CURR": 1.3, "CURR:LIM": 0.5})
    assert "overcurrent" in bench.fails("turn_output_on")
    assert "Warning: Current limit (1.300 A)" in bench.questions[0]
    assert bench.sim.output is False


@pytest.mark.parametrize("value", [-1, 60.01, float("nan"), float("inf")])
def test_impossible_values_are_refused_without_asking(bench, value):
    bench.fails("configure_supply", voltage=value)
    assert bench.questions == [] and bench.writes == []


def test_protection_is_raised_before_and_lowered_after(bench):
    bench.sim.settings.update({"VOLT": 5.0, "VOLT:LIM": 6.0})
    bench.ok("configure_supply", voltage=10, overvoltage_protection=12)
    bench.ok("configure_supply", voltage=5, overvoltage_protection=6)
    assert bench.writes == ["VOLT:LIM 12.000", "VOLT 10.000", "VOLT 5.000", "VOLT:LIM 6.000"]


def test_setting_that_does_not_take_is_reported(bench):
    write = bench.sim.write
    bench.sim.write = lambda command: None if command.startswith("VOLT") else write(command)
    assert "reports 5.00 V" in bench.fails("configure_supply", voltage=9)


def test_multimeter(bench):
    reading = bench.ok("read_multimeter")
    assert (reading["function"], reading["value"], reading["unit"]) == ("dc_voltage", 0.0, "V")
    assert bench.writes == []
    assert bench.ok("read_multimeter", function="resistance", range="2kohm")["range"] == "2kohm"
    assert bench.writes == ["FUNC:RES", "RES:RANG 2E3"]
    assert "auto, 200mV" in bench.fails("read_multimeter", function="dc_voltage", range="7V")
    assert bench.questions == []


def test_every_multimeter_function_and_range():
    device = Bench("auto").device
    for name, function in METER_FUNCTIONS.items():
        assert device.read_meter(name)["function"] == name
        for meter_range in function.ranges:
            reading = device.read_meter(name, meter_range)
            assert (reading["range_mode"], reading["range"]) == ("manual", meter_range)
        if function.has_auto:
            assert device.read_meter(name, "auto")["range_mode"] == "auto"


@pytest.mark.parametrize("ignored", ["FUNC", "RES:RANG"])
def test_multimeter_switch_that_does_not_take_is_reported(bench, ignored):
    write = bench.sim.write
    bench.sim.write = lambda command: None if command.startswith(ignored) else write(command)
    assert "did not switch" in bench.fails("read_multimeter", function="resistance", range="2kohm")


def test_reading_waits_for_auto_range(bench):
    ranges = iter(["200 Ohm", "2k Ohm", "20k Ohm"])
    query = bench.sim.query

    def climbing(command):
        if command == "CONF?" and bench.sim.function == "RES":
            return "RES +1.5000E+04" if bench.sim.range == "20k Ohm" else "RES OL"
        if command == "CONF:ALL?":
            bench.sim.range = next(ranges, "20k Ohm")
        return query(command)

    bench.sim.query = climbing
    bench.device._meter_autorange_seconds = 0.05
    assert bench.ok("read_multimeter", function="resistance")["value"] == 15000


def test_multimeter_overload(bench):
    query = bench.sim.query
    bench.sim.query = lambda command: "RES OL" if command == "CONF?" else query(command)
    reading = bench.ok("read_multimeter", function="resistance")
    assert reading["value"] is None and reading["raw"] == "OL"


def test_runs_over_stdio():
    async def run():
        command = StdioServerParameters(
            command=sys.executable,
            args=["-c", "from owon_spm6103_mcp.server import main; main()", "--simulate"],
        )
        async with Client(command) as client:
            tools = (await client.list_tools()).tools
            return tools, await client.call_tool("get_status", {})

    tools, status = asyncio.run(run())
    schemas = {tool.name: tool.input_schema.get("properties", {}) for tool in tools}
    assert set(schemas["configure_supply"]) == {
        "voltage", "current", "overvoltage_protection", "overcurrent_protection",
    }  # fmt: skip
    assert schemas["turn_output_on"] == {}
    assert "SIMULATED" in json.dumps(status.structured_content)


@pytest.fixture
def serial_port():
    """A pseudo-terminal that answers like the supply."""
    controller, port = pty.openpty()
    tty.setraw(port)
    replies = {"*IDN?": "OWON,SPM6103,1,FV:V2.1.0", "VOLT?": "14.000", "VOLT 99": "ERR"}

    def serve():
        pending = b""
        while True:
            try:
                pending += os.read(controller, 100)
            except OSError:
                return
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if reply := replies.get(line.decode()):
                    os.write(controller, reply.encode() + b"\n")

    threading.Thread(target=serve, daemon=True).start()
    yield os.ttyname(port), replies
    os.close(port)
    os.close(controller)


def test_serial_transport(serial_port):
    name, _ = serial_port
    transport = SerialTransport(name)
    assert transport.query("VOLT?") == "14.000"
    transport.write("VOLT 5")
    with pytest.raises(DeviceError, match="ERR"):
        transport.write("VOLT 99")
    transport.REPLY_TIMEOUT = 0.1
    with pytest.raises(DeviceError, match="did not answer"):
        transport.query("NOPE?")
    transport.REPLY_TIMEOUT = 1.0
    assert transport.query("VOLT?") == "14.000"


def test_serial_transport_refuses_another_device(serial_port):
    name, replies = serial_port
    replies["*IDN?"] = "SOMETHING ELSE"
    with pytest.raises(DeviceError, match="not an SPM6103"):
        SerialTransport(name).query("VOLT?")


SWEEP = {"quantity": "voltage", "start": 1, "stop": 3, "step": 1, "seconds_per_point": 0.2}


def test_sweep_records_and_ends_with_output_off(bench):
    bench.ok("request_allowed_range", quantity="voltage", minimum=0, maximum=60)
    bench.questions.clear()
    started = bench.ok("start_sweep", **SWEEP, record_multimeter=True)
    assert started["state"] == "running"
    assert len(bench.questions) == 1  # a sweep turns the output on, so an allowed range is not enough
    assert "from 1.00 V to 3.00 V in 3 points" in bench.questions[0]
    done = bench.ok("get_recording", wait_seconds=10)
    assert done["state"] == "finished", done
    with open(done["file"], newline="") as file:
        rows = list(csv.DictReader(file))
    assert [row["set_voltage_V"] for row in rows] == ["1.0", "2.0", "3.0"]
    assert [row["voltage_V"] for row in rows] == ["1.0", "2.0", "3.0"]
    assert rows[2]["multimeter"] == "3.0" and rows[2]["multimeter_function"] == "dc_voltage"
    assert bench.sim.output is False and bench.sim.settings["VOLT"] == 5.0
    assert bench.writes.index("VOLT 1.000") < bench.writes.index("OUTP ON")
    assert bench.writes[-2:] == ["OUTP OFF", "VOLT 5.000"]


def test_sweep_blocks_other_changes_and_can_be_stopped(bench):
    bench.ok("start_sweep", **{**SWEEP, "seconds_per_point": 30})
    bench.questions.clear()
    for tool, arguments in [
        ("configure_supply", {"current": 2}),
        ("turn_output_on", {}),
        ("start_sweep", SWEEP),
        ("start_log", {"duration_seconds": 5}),
        ("read_multimeter", {"function": "resistance"}),
    ]:
        assert "running" in bench.fails(tool, **arguments) or tool == "read_multimeter"
    assert bench.questions == []
    assert bench.ok("stop_recording")["state"] == "stopped"
    assert bench.sim.output is False and bench.sim.settings["VOLT"] == 5.0


def test_turning_off_ends_the_sweep(bench):
    bench.ok("start_sweep", **{**SWEEP, "seconds_per_point": 30})
    assert bench.ok("turn_output_off")["output_on"] is False
    assert bench.ok("get_recording", wait_seconds=5)["state"] == "stopped"
    assert bench.sim.output is False


def test_stop_before_the_output_is_on_keeps_it_off(bench):
    apply = bench.device.apply_settings

    def stop_first(values):
        bench.recorder.request_stop()
        apply(values)

    bench.device.apply_settings = stop_first
    bench.ok("start_sweep", **SWEEP)
    assert bench.ok("get_recording", wait_seconds=5)["state"] == "stopped"
    assert "OUTP ON" not in bench.writes


@pytest.mark.parametrize(
    "disturb, message",
    [
        (lambda sim: sim.settings.update({"CURR:LIM": 0.05}), "overcurrent"),
        (lambda sim: setattr(sim, "output", False), "switched off"),
        (lambda sim: sim.settings.update({"CURR": 3.0}), "settings were changed"),
    ],
)
def test_sweep_ends_when_something_is_wrong(bench, disturb, message):
    bench.ok("start_sweep", **{**SWEEP, "seconds_per_point": 0.5})
    while not bench.sim.output:
        time.sleep(0.01)
    disturb(bench.sim)
    done = bench.ok("get_recording", wait_seconds=10)
    assert done["state"] == "failed" and message in done["message"]
    assert bench.sim.output is False


def test_sweep_needs_the_output_off(bench):
    bench.ok("turn_output_on")
    assert "output off first" in bench.fails("start_sweep", **SWEEP)


def test_sweep_points():
    assert SweepPlan.create("voltage", 0, 1, 0.3, 1).points == (0, 0.3, 0.6, 0.9, 1)
    assert SweepPlan.create("voltage", 0.3, 0, 0.1, 1).points == (0.3, 0.2, 0.1, 0)
    assert SweepPlan.create("current", 1, 1, 0.1, 1).points == (1,)
    for step, dwell in [(0, 1), (-1, 1), (float("nan"), 1), (0.001, 1), (1, 0), (1, float("nan"))]:
        with pytest.raises(ValueError):
            SweepPlan.create("voltage", 0, 20, step, dwell)


def test_log_changes_nothing_and_allows_changes(bench):
    bench.ok("start_log", duration_seconds=1, interval_seconds=0.2)
    assert bench.writes == [] and bench.questions == []
    bench.ok("configure_supply", voltage=6)
    done = bench.ok("get_recording", wait_seconds=10, rows=2)
    assert done["state"] == "finished" and done["row_count"] == 6 and len(done["latest_rows"]) == 2


def test_log_survives_a_short_dropout_but_not_a_long_one(bench):
    query, failures = bench.sim.query, iter(range(2))

    def flaky(command):
        if command == "MEAS:ALL:INFO?" and next(failures, None) is not None:
            raise DeviceError("gone")
        return query(command)

    bench.sim.query = flaky
    bench.ok("start_log", duration_seconds=1, interval_seconds=0.2)
    done = bench.ok("get_recording", wait_seconds=10)
    assert (done["state"], done["missed_readings"], done["row_count"]) == ("finished", 2, 4)

    failures = iter(range(1000))
    bench.ok("start_log", duration_seconds=60, interval_seconds=0.2)
    done = bench.ok("get_recording", wait_seconds=10)
    assert done["state"] == "failed" and done["message"] == "gone"


@pytest.mark.parametrize("ending", ["close", "terminate"])
def test_server_exit_turns_the_output_off(tmp_path, ending):
    """End a real server process in the middle of a sweep."""
    trace = tmp_path / "trace"
    code = f"""
from owon_spm6103_mcp import server
class Traced(server.SimulatedTransport):
    def write(self, command):
        super().write(command)
        print(command, file=open({str(trace)!r}, "a"))
server.SimulatedTransport = Traced
original = server.create_server
def create(device, recorder):
    recorder.start_sweep(server.SweepPlan.create("voltage", 1, 3, 1, 30), device.read_settings(), False)
    return original(device, recorder)
server.create_server = create
server.main()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", code, "--simulate", "--log-dir", str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    deadline = time.monotonic() + 15
    while "OUTP ON" not in (trace.read_text() if trace.exists() else ""):
        assert time.monotonic() < deadline and process.poll() is None
        time.sleep(0.05)
    time.sleep(0.3)
    if ending == "close":
        process.stdin.close()
    else:
        process.send_signal(signal.SIGTERM)
    process.wait(15)
    assert trace.read_text().split("\n")[-3:] == ["OUTP OFF", "VOLT 5.000", ""]
