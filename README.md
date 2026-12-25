# OWON SPM6103 MCP server

Lets Claude control an OWON SPM6103 bench power supply and read its multimeter over USB.

> **Status:** setting changes and output switching work on a real unit with firmware V2.1.0, tested up to 1.5 V with no load. The multimeter functions respond too, but its accuracy, the 200 mV DC, 200 mA DC and 200 ohm ranges, and the longer waits added after that test have not been checked on hardware. Fault handling has only been tested against a simulated supply.

## When it asks you

| Action | Asks? |
|---|---|
| Change voltage or current limit | Yes, unless the value is inside a range you allowed |
| Change overvoltage or overcurrent protection | Always |
| Turn the output on | Always |
| Turn the output off | Never |
| Read anything, or switch the multimeter's function or range | Never |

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

## Development

```sh
uv run pytest
```

With nothing connected to the output or the multimeter inputs, `uv run python scripts/check_hardware.py` checks a real supply. It switches the output on briefly at 1 to 1.5 V and restores the settings afterwards.

See [capabilities and scope](docs/capabilities-and-scope.md) for what the device can do.
