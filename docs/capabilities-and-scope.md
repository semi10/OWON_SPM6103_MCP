# SPM6103 capabilities and MCP scope

What the SPM6103 can do, how much of it is reachable over SCPI, and a proposed scope for the MCP server.

Sources: OWON's SPM Series programming manual and user manual (not included here for copyright reasons; available from [OWON](https://www.owon.com.hk/download)), and where marked, a [reseller-hosted SPM datasheet](https://static.chipdip.ru/lib/783/DOC035783267.pdf) and the source of the open-source [owon-psu 0.0.6](https://pypi.org/project/owon-psu/) library. The connection, supply settings, output switching (up to 1.5 V, no load) and multimeter functions were tried on a real unit with firmware V2.1.0 (see [what the device answered](#to-check-on-the-real-device)); the rest is untested.

## The device

One DC output and a 4½-digit multimeter in one box, sharing one control port. Neither manual states the ratings; these come from the datasheet.

| Power supply | |
|---|---|
| Output | 0-60 V, 0-10 A, 300 W maximum |
| Resolution (set and readback) | 10 mV, 1 mA |
| Accuracy | ≤0.1% ± 30 mV, ≤0.1% ± 10 mA |
| OVP / OCP setting | 0-61 V / 0-10.1 A |

60 V × 10 A is 600 W, so the full voltage and full current are not available together. At 60 V the limit is 5 A.

| Multimeter | Ranges in the programming manual |
|---|---|
| DC voltage | 200 mV, 2, 20, 200, 1000 V |
| AC voltage | 200 mV, 2, 20, 200, 750 V |
| DC / AC current | 200 mA, 10 A |
| Resistance | 200 Ω to 100 MΩ, 7 ranges |
| Capacitance | 2 nF to 10 mF, auto range only (datasheet: 20 nF to 2 mF) |
| Diode, continuity | Single range; continuity beeps below 50 Ω |

The inputs are marked 600 V CAT II, so the 1000 V and 750 V ranges should not be taken as safe working limits.

## What SCPI can reach

| Feature | Over SCPI? |
|---|---|
| Set and read voltage, current, OVP, OCP | Yes |
| Output on/off | Yes |
| Measure V, I, P, CV/CC mode, OVP/OCP/OTP faults | Yes, all in `MEAS:ALL:INFO?` |
| Multimeter function and reading | Yes |
| Multimeter manual range | Voltage, current, resistance; not capacitance |
| Multimeter auto range | Voltage, resistance; no current command documented |
| Relative mode, reading hold | Yes |
| Identity, reset, local/remote | Yes |
| M1-M4 memories | Simulated key presses only |
| 10-point List waveform | Simulated key presses only |
| Auto output after power-on | Simulated key presses only |
| Data logging, voltage ramps | Not in the device; the server can do them by polling and stepping |

Simulated keys are a poor base for tools. No command reports which screen or cursor position is active, and recalling a memory or confirming a List needs a long knob press that the manual gives no command for. The server can provide presets and sequences itself with ordinary setpoint commands.

## Proposed scope

Chat control comes first, then sweeps and logging.

### Version 1: chat control

| Tool | What it does | SCPI |
|---|---|---|
| `get_status` | Identity, setpoints, limits, output state, readings, mode, faults | `*IDN?`, `VOLT?`, `CURR?`, `VOLT:LIM?`, `CURR:LIM?`, `OUTP?`, `MEAS:ALL:INFO?` |
| `configure_output` | Set voltage, current, OVP and OCP, then read back to verify | `VOLT`, `CURR`, `VOLT:LIM`, `CURR:LIM` |
| `set_output` | Turn the output on or off, then report the resulting state | `OUTP` |
| `measure_output` | Voltage, current, power, CV/CC | `MEAS:ALL:INFO?` |
| `measure_multimeter` | Select a function and optional range, wait to settle, return value and unit | `FUNC:…`, `…:RANG`, `CONF?` |
| `configure_multimeter` | Relative mode and hold | `…:NULL`, `MULT:HOLD` |

### Version 2: sweeps and logging

- `log_measurements`: sample the supply and multimeter over a period and save a CSV.
- `run_sequence`: timed voltage/current steps and ramps, replacing the List function and not limited to 10 points.
- `sweep`: step the supply and record the multimeter at each point, for example a diode or LED I-V curve. This is where having both instruments in one box pays off.
- Named presets stored by the server, replacing M1-M4.

### Left out

Simulated keys, `*RST` as a general tool, and a raw SCPI tool, unless enabled by a setting for debugging. A raw command would bypass the limits below.

## Safety behaviour

An AI model will be switching a 300 W supply, so the server should enforce these itself instead of relying on the prompt:

1. **User approval, per change or per range.** Each change is confirmed by the user, or the user approves a range once, for example "I allow you to change the voltage from 0 V to 9.5 V". The server holds the approved range and refuses anything outside it. The approval must come from the user through the MCP client, never from a tool argument the model fills in by itself. Current and output on/off need the same treatment as voltage.
2. **Set, verify, then enable.** Setpoints and limits are read back before the output can be turned on. Changing setpoints never turns the output on.
3. **Fault stops the job.** On an OVP, OCP or OTP flag, report it and leave the output off. No automatic retry.
4. **Sequences end off.** If a sequence fails or is cancelled, turn the output off. The device has no documented watchdog, so this cannot cover a pulled cable or a crashed computer.

## Connection

The target setup is **USB to a Linux PC**. (Other models have a LAN or RS232 port instead.)

The manuals omit the serial settings and line terminator. The owon-psu library, which lists the SPM series as supported, uses **115200 baud with commands ending in a newline**. It also shows that:

- Set commands normally return nothing, and `ERR` signals a failure.
- `FUNC?` returns the active multimeter function, although the manual does not list it.
- An overloaded or open multimeter input returns `OL` or `Open` in place of a number.

## To check on the real device

1. **Confirmed:** it appears as a CH340 adapter (`1a86:7523`) at `/dev/ttyUSB0`, and answers at 115200 baud with `\n` line endings.
2. **Confirmed:** fields are separated by commas and flags are `ON`/`OFF`, also for `OUTP?`. `MEAS:ALL?` returns only voltage and current, not power.
3. The device's reply to a bad command or out-of-range value.
4. `FUNC?` works (**confirmed**: `VOLT:DC`). Still open: how to return current measurement to auto range.
5. **Measured:** a new multimeter function shows up after 0.3 to 0.4 s, range commands sent sooner can be ignored, and readings can be a false zero for about 1 s. Resistance auto range needs several seconds with open inputs.
6. Whether opening the port, `SYST:REM` or `*RST` changes the output state.
7. Whether `VOLT` accepts a value above the current OVP setting.

Items 3 and 4 can be checked with the output off and nothing connected.

## Suggested build

Python, with the official MCP SDK and `pyserial`, plus a simulated device so that the tools can be tested without hardware. The protocol layer is small enough to write directly: owon-psu has no combined status query, range control or fault reporting.
