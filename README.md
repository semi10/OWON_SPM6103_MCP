# OWON SPM6103 MCP server

Lets Claude control an OWON SPM6103 bench power supply and read its multimeter over USB.

> **Status:** works on a real unit with firmware V2.1.0 in Claude Code, including the approval questions, allowed ranges and the multimeter. It was tested up to 1.5 V output with no load. A load, a real fault and the multimeter's accuracy have not been tested. Sweeps and logs have only been tested against a simulated supply.

## When it asks you

| Action | Asks? |
|---|---|
| Change voltage or current limit | Yes, unless the value is inside a range you allowed |
| Change overvoltage or overcurrent protection | Always |
| Turn the output on | Always |
| Run a sweep | Always, once for the whole sweep, because it turns the output on |
| Turn the output off | Never |
| Read or log anything, or switch the multimeter's function or range | Never |

To allow a range, tell Claude something like "you may set the voltage from 0 V to 9.5 V". The server then shows you that exact range to approve. Allowed ranges also apply while the output is on, and are forgotten when the server restarts.

The questions come from the server through MCP elicitation, so Claude cannot answer them for you. An app that cannot show them can still read values and turn the output off, but cannot change settings or turn it on. [Where Claude shows these questions](https://claude.com/docs/connectors/building/elicitation) lists the supported apps, including interactive Claude Code sessions.

These checks only cover this server. A program with its own access to the serial port, including Claude running shell commands, can still send commands directly.

## Set up with Claude Code on Linux

You need [uv](https://docs.astral.sh/uv/) and permission to use the serial port (on Ubuntu and Debian, membership of the `dialout` group).

```sh
claude mcp add owon-spm6103 -- uvx --from git+https://github.com/semi10/OWON_SPM6103_MCP owon-spm6103-mcp
```

The server looks for the supply's CH340 USB adapter and checks that an SPM6103 answers. If you have several such adapters, add `--port /dev/ttyUSB0` with the right name. To try it without hardware, add `--simulate`.

## Tools

| Tool | What it does |
|---|---|
| `get_status` | Settings, output state, measurements, faults and allowed ranges |
| `configure_supply` | Set voltage, current limit and protection levels, and check they took effect |
| `turn_output_on` | Turn the output on; turn it off again if the supply reports a fault |
| `turn_output_off` | Turn the output off and check that it is off |
| `request_allowed_range` | Ask you to allow a voltage or current range |
| `withdraw_allowed_ranges` | Go back to asking about every change |
| `read_multimeter` | Read the multimeter, optionally switching function or range |
| `start_sweep` | Step the voltage or current limit with the output on, recording each point |
| `start_log` | Record measurements at an interval, without changing anything |
| `get_recording` | Show the progress, file and latest rows of a sweep or log |
| `stop_recording` | Stop a sweep or log and keep its file |

## Sweeps and logs

Ask for something like "sweep from 0 to 5 V in 0.5 V steps and record the current" or "log the output every 10 seconds for an hour". Both can include the multimeter. One runs at a time, in the background, and writes a CSV file to `~/owon-spm6103-logs` (change it with `--log-dir`).

A sweep starts with the output off, and ends with the output off and the setting back where it was. It also ends if the supply reports a fault, someone changes the settings or output on the front panel, or the server is closed.

If the server is killed by force, the computer crashes or the USB cable is pulled during a sweep, the server cannot turn the output off. The supply then stays at the last setting, so set protection levels that your circuit can stand.

With little or no load, the output voltage falls slowly. Give downward sweeps more time per point.

## Development

```sh
uv run pytest
```

With nothing connected to the output or the multimeter inputs, `uv run python scripts/check_hardware.py` checks a real supply. It switches the output on briefly at 1 to 1.5 V and restores the settings afterwards.

See [capabilities and scope](docs/capabilities-and-scope.md) for what the device can do.
