"""How SCPI text reaches the instrument: a real serial port or a simulation."""

from __future__ import annotations

from typing import Protocol

import serial
from serial.tools import list_ports

BAUD_RATE = 115200
CH340_USB_ID = (0x1A86, 0x7523)


class DeviceError(Exception):
    """The instrument is missing, silent, or answered with something unexpected."""


class Transport(Protocol):
    def write(self, command: str) -> None: ...

    def query(self, command: str) -> str: ...


def find_port() -> str:
    """Return the only CH340 adapter, which is how the SPM6103 appears over USB."""
    ports = [p.device for p in list_ports.comports() if (p.vid, p.pid) == CH340_USB_ID]
    if not ports:
        raise DeviceError("No SPM6103 found. Check that it is switched on and connected by USB.")
    if len(ports) > 1:
        raise DeviceError(
            f"Several USB serial adapters could be the SPM6103: {', '.join(sorted(ports))}. "
            "Start the server with --port to choose one."
        )
    return ports[0]


class SerialTransport:
    """Opens the port on first use, and again after an error such as a pulled cable."""

    REPLY_TIMEOUT = 1.0
    # Set commands are silent on success, so this only bounds the wait for "ERR".
    ERROR_WINDOW = 0.05

    def __init__(self, port: str | None = None) -> None:
        self._requested_port = port
        self._serial: serial.Serial | None = None

    def write(self, command: str) -> None:
        reply = self._exchange(command, self.ERROR_WINDOW)
        if reply:
            raise DeviceError(f"The supply answered {reply!r} to {command!r}.")

    def query(self, command: str) -> str:
        reply = self._exchange(command, self.REPLY_TIMEOUT)
        if not reply:
            self._close()
            raise DeviceError(f"The supply did not answer {command!r}.")
        return reply

    def _exchange(self, command: str, timeout: float) -> str:
        try:
            port = self._serial or self._open()
            return self._send(port, command, timeout)
        except (serial.SerialException, OSError) as error:
            self._close()
            raise DeviceError(f"Lost the connection to the supply: {error}") from error

    def _open(self) -> serial.Serial:
        name = self._requested_port or find_port()
        port = serial.Serial(name, BAUD_RATE, write_timeout=1.0, exclusive=True)
        try:
            identity = self._send(port, "*IDN?", self.REPLY_TIMEOUT)
        except BaseException:
            port.close()
            raise
        if "SPM6103" not in identity:
            port.close()
            raise DeviceError(f"{name} is not an SPM6103; it identified itself as {identity!r}.")
        self._serial = port
        return port

    @staticmethod
    def _send(port: serial.Serial, command: str, timeout: float) -> str:
        port.reset_input_buffer()
        port.timeout = timeout
        port.write(command.encode("ascii") + b"\n")
        line = port.readline()
        if line and not line.endswith(b"\n"):
            raise DeviceError(f"The supply sent an incomplete answer to {command!r}: {line!r}.")
        return line.decode("ascii", errors="replace").strip()

    def _close(self) -> None:
        if self._serial is not None:
            self._serial.close()
            self._serial = None


class SimulatedTransport:
    """A stand-in SPM6103 with a resistor across its output.

    Reply formats and the multimeter's slow switching copy a real unit with firmware
    V2.1.0. Fault flags, the fault mode and "ERR" are assumed from the manual.
    """

    def __init__(self, load_ohms: float = 10.0) -> None:
        self.load_ohms = load_ohms
        self.settings = {"VOLT": 5.0, "CURR": 1.0, "VOLT:LIM": 61.0, "CURR:LIM": 10.1}
        self.maximum = {"VOLT": 60.0, "CURR": 10.0, "VOLT:LIM": 61.0, "CURR:LIM": 10.1}
        self.output = False
        self.tripped = {"voltage": False, "current": False}
        self.function = "VOLT:DC"
        self.range_mode = "AUTO"
        self.range = "2V"
        self.next_function: str | None = None
        self.polls_until_switched = 0
        self.sent: list[str] = []

    def write(self, command: str) -> None:
        self.sent.append(command)
        name, _, value = command.partition(" ")
        if name in self.settings:
            if not 0 <= float(value) <= self.maximum[name]:
                raise DeviceError(f"The supply answered 'ERR' to {command!r}.")
            self.settings[name] = float(value)
        elif name == "OUTP":
            self.output = value == "ON"
            self.tripped = {"voltage": False, "current": False}
        elif name.startswith("FUNC:"):
            self.next_function = name.removeprefix("FUNC:")
            self.polls_until_switched = 3
        elif name.endswith((":RANG", ":RANG:AUTO")):
            if self.next_function is None:  # a real unit ignores this while switching
                self.range_mode = "AUTO" if name.endswith("AUTO") else "Manual"
                if self.range_mode == "Manual":
                    self.range = self._range_label(name.removesuffix(":RANG"), float(value))
        else:
            raise DeviceError(f"The supply answered 'ERR' to {command!r}.")

    def query(self, command: str) -> str:
        self.sent.append(command)
        if command == "*IDN?":
            return "OWON,SPM6103,SIMULATED,FV:V2.1.0"
        if command.removesuffix("?") in self.settings:
            return f"{self.settings[command.removesuffix('?')]:.3f}"
        volts, amps, mode = self._measure()
        if command == "OUTP?":
            return "ON" if self.output else "OFF"
        if command == "MEAS:ALL:INFO?":
            flags = ["ON" if tripped else "OFF" for tripped in self.tripped.values()]
            return f"{volts:.3f},{amps:.3f},{volts * amps:.3f},{','.join(flags)},OFF,{mode}"
        self._advance_switch()
        if command == "FUNC?":
            return self.function
        reading = volts if self.function == "VOLT:DC" else 0.0
        if command == "CONF?":
            return f"{self.function} {reading:+.4E}"
        if command == "CONF:ALL?":
            return f"{self.function},{reading:+.4f},{self.range_mode},{self.range}"
        raise DeviceError(f"The supply answered 'ERR' to {command!r}.")

    def _advance_switch(self) -> None:
        if self.next_function is None:
            return
        self.polls_until_switched -= 1
        if self.polls_until_switched <= 0:
            self.function, self.next_function = self.next_function, None
            self.range_mode, self.range = {
                "VOLT:DC": ("AUTO", "2V"),
                "VOLT:AC": ("AUTO", "2V"),
                "CURR:DC": ("Manual", "10A"),
                "CURR:AC": ("Manual", "10A"),
                "RES": ("AUTO", "200 Ohm"),
                "CAP": ("AUTO", "20nF"),
            }.get(self.function, ("Manual", ""))

    @staticmethod
    def _range_label(function: str, value: float) -> str:
        if function == "RES":
            scale, prefix = (1e6, "M") if value >= 1e6 else (1e3, "k") if value >= 1e3 else (1, "")
            return f"{value / scale:g}{prefix} Ohm"
        unit = function[0].replace("C", "A")
        return f"{value * 1000:g}m{unit}" if value < 1 else f"{value:g}{unit}"

    def _measure(self) -> tuple[float, float, int]:
        if self.output:
            volts, amps, mode = self.settings["VOLT"], self.settings["VOLT"] / self.load_ohms, 1
            if amps > self.settings["CURR"]:
                volts, amps, mode = self.settings["CURR"] * self.load_ohms, self.settings["CURR"], 2
            self.tripped["voltage"] = volts > self.settings["VOLT:LIM"]
            self.tripped["current"] = amps > self.settings["CURR:LIM"]
            if not any(self.tripped.values()):
                return volts, amps, mode
            self.output = False
        return 0.0, 0.0, 3 if any(self.tripped.values()) else 0
