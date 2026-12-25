"""Hardware test for the SPM6103: 1 V / 0.1 A, nothing connected. Restores settings at the end.

--meter-only skips every supply step; --simulate uses no hardware.
"""

import sys, time
from owon_spm6103_mcp.device import METER_FUNCTIONS, SPM6103
from owon_spm6103_mcp.transport import SerialTransport, SimulatedTransport

SIM = "--simulate" in sys.argv
METER_ONLY = "--meter-only" in sys.argv


class Logged:
    def __init__(self, inner):
        self.inner = inner

    def _run(self, kind, command):
        start = time.monotonic()
        try:
            reply = getattr(self.inner, kind)(command)
        except Exception as error:
            print(f"  {command:22} !! {error}", flush=True)
            raise
        print(f"  {command:22} -> {reply!r} ({(time.monotonic() - start) * 1000:.0f} ms)", flush=True)
        return reply

    def write(self, command):
        self._run("write", command)

    def query(self, command):
        return self._run("query", command)


class Stop(Exception):
    pass


def step(title):
    print(f"\n== {title}", flush=True)


def attempt(title, action):
    try:
        print("  result:", action(), flush=True)
    except Exception as error:
        print(f"  FAILED {title}: {type(error).__name__}: {error}", flush=True)


sim = SimulatedTransport(load_ohms=1e9) if SIM else None
device = SPM6103(Logged(sim or SerialTransport()))

step("Starting state")
original = device.read_settings()
print("  original settings:", original)
if device.output_is_on():
    sys.exit("STOP: the output is already on. Nothing was changed.")
before = device.measure()
if abs(before["voltage_V"]) > 0.1 or abs(before["current_A"]) > 0.01 or before["faults"]:
    sys.exit(f"STOP: something seems connected to the output, or there is a fault: {before}. Nothing was changed.")
meter_start = device.read_meter()
print("  original meter:", meter_start)

try:
    if not METER_ONLY:
        step("Low settings, output off")
        device.apply_settings({"voltage": 1.0, "current": 0.1})
        device.apply_settings({"overvoltage_protection": 3.0, "overcurrent_protection": 0.2})
        if device.output_is_on():
            raise Stop("changing settings turned the output on")
        print("  settings now:", device.read_settings())

        step("Output on")
        device.turn_on()
        for _ in range(6):
            reading = device.measure()
            if reading["faults"] or reading["current_A"] > 0.01 or reading["voltage_V"] > 1.2:
                raise Stop(f"unexpected reading, is something connected? {reading}")
            time.sleep(0.25)
        print("  output state on:", device.output_is_on(), reading)

        step("Change voltage while on: 1.5 V, then 1 V")
        for volts in (1.5, 1.0):
            device.apply_settings({"voltage": volts})
            time.sleep(0.5)
            print("  measured:", device.measure())

        step("Output off")
        device.turn_off()
        for _ in range(3):
            print("  measured:", device.measure())
            time.sleep(0.5)

    # AC is not checked: open inputs pick up enough stray AC to read over a volt.
    step("Meter must read about 0 V DC before other functions are tried")
    reading = device.read_meter("dc_voltage", "auto")
    print("  result:", reading)
    if reading["value"] is None or abs(reading["value"]) > 0.5:
        raise Stop("the multimeter inputs seem connected; skipped the other functions")

    step("Meter functions: settling")
    for name, function in METER_FUNCTIONS.items():
        print(f" {name}")
        attempt(name, lambda: device._write(f"FUNC:{function.command}"))
        for _ in range(8):
            attempt(name, lambda: (device._query("FUNC?"), device._query("CONF?"), device._query("CONF:ALL?")))
            time.sleep(0.25)

    step("Meter ranges")
    for name, function in METER_FUNCTIONS.items():
        choices = list(function.ranges) + (["auto"] if function.has_auto else [])
        for choice in choices:
            print(f" {name} {choice}")
            attempt(f"{name} {choice}", lambda: device.read_meter(name, choice))
except Stop as error:
    print("STOPPED:", error, flush=True)
except Exception as error:
    print(f"FAILED: {type(error).__name__}: {error}", flush=True)
finally:
    step("Clean up")
    if not METER_ONLY:
        attempt("turn off", device.turn_off)
        attempt("restore settings", lambda: device.apply_settings(original))
    attempt(
        "restore meter",
        lambda: device.read_meter(
            meter_start["function"],
            "auto"
            if meter_start["range_mode"] == "auto" and METER_FUNCTIONS[meter_start["function"]].has_auto
            else None,
        ),
    )
    final = device.read_settings()
    print("  final settings:", final, "| restored:", final == original, "| output on:", device.output_is_on())
