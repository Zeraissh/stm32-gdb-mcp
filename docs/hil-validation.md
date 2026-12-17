# Hardware-in-the-loop Validation

**English** | [简体中文](hil-validation.zh-CN.md)

Hardware-in-the-loop checks are manual by design. The normal CI workflow must stay
hardware-free, while the HIL workflow runs on a trusted self-hosted runner that has a
probe, board, GDB, and a supported GDB server installed.

## Runner Requirements

- A self-hosted GitHub Actions runner with labels `self-hosted` and `stm32`
- Python 3.10 or newer
- `arm-none-eabi-gdb` on `PATH`
- One supported GDB server on `PATH`: OpenOCD, J-Link, or ST-Link
- A connected STM32 target board
- A debug config YAML file for the target
- Optional: a SmartUSBHub plus `pip install 'stm32-gdb-mcp[hub]'` to run several boards in one dispatch (see Rack Mode below)
- Optional RTT or UART host tools when validating log capture

## Manual Workflow

Run the GitHub Actions workflow named `Hardware-in-the-loop`.

Inputs:

- `boards`: JSON array of board profiles to run, e.g. `["l431"]` or `["l151","l431","u535"]`. Each becomes one matrix leg. Without a hub, list exactly the board that is physically connected.
- `config_path`: optional YAML override, single-board runs only; empty uses `examples/configs/stm32<board>_openocd.yaml`
- `use_hub`: isolate each board on its hub channel before running it
- `rack_config`: hub rack wiring, default `examples/configs/rack_hub.yaml`
- `smoke_command`: optional command executed after setup and config validation

Legs always run one at a time (`max-parallel: 1`): there is one hub, one USB-CDC
control port, and SWD is exclusive, so overlapping legs would fight over all three.

## Rack Mode

With a programmable USB hub (`pip install 'stm32-gdb-mcp[hub]'`) the `boards` input
stops meaning "which board did a human plug in" and starts meaning "which boards should
this run cover". Each leg calls:

```bash
python scripts/hil_rack.py isolate --config examples/configs/rack_hub.yaml --board l431
```

That disconnects every other channel's USB data lines, so `detect_probe` sees exactly one
probe and `session(action=start)`'s single-probe auto-select stays on its safe path — the
server never has to choose between two probes, which is the failure the multi-probe
detection work was added to prevent. An `if: always()` step then restores the rack:

```bash
python scripts/hil_rack.py restore --config examples/configs/rack_hub.yaml
```

### Wiring the rack

1. Plug every board's probe into a hub channel and copy `examples/configs/rack_hub.yaml`.
2. Set a `label` per channel matching the board profile names (`l151`, `l431`, `u535`).
   The label is matched against the **debug session name, exactly**, so those profile
   names are also the names each session must be started with (`session="l431"`).
3. Fill the serials automatically — with all boards attached, run `hub(action=discover, apply=true)`
   once. It drops each channel's data lines in turn and records which probe disappeared.
   This is slow on Windows (`detect_probe` walks the whole USB device tree, ~8.5 s per
   channel), which is why it is opt-in and run once rather than at every session start.
   Discovery never overwrites a `label` you set by hand. **Serial-less probes** (clone
   ST-Links reporting no serial and an identical `location`) are keyed by USB port
   instead, which identifies a channel but cannot select one — those channels *must*
   be selected by `label` or an explicit `hub: {channel: N}`.
4. Add `hub: {channel: N}` to each board's own config so `session(action=recover)`,
   `reset_target(strategy="cold")`, and `hub(action=measure)` know which port that board is on.
5. **Load the rack config into every session that needs it** — the debug profile is
   per-session, so a map loaded into one session is invisible to the next, and the hub
   call fails with `hub_unavailable: hub channel unmapped`. The profile is in-memory
   only, so this is also re-run after each server restart. A successful selection
   reports `channel_source: "map_label"`; check that field rather than assuming.

### What the hub makes testable

- **Cold vs warm boot.** `reset_target(strategy="cold")` removes power, so `.noinit`
  persistence, RCC_CSR POR flags, and RAM decay become testable instead of assumed.
  It fails rather than silently doing a warm reset when no channel is mapped.
- **Watchdog and brownout behaviour**, which no SWD reset can reproduce.
- **Low-power current draw.** `hub(action=measure)` reads the rail while the core runs, so
  a Stop/Standby claim becomes a number. An MCU that entered Stop and one that only thinks
  it did are identical over SWD and differ by orders of magnitude here.
- **Unattended recovery.** A wedged probe is cleared by `session(action=recover)`'s escalation
  ladder instead of needing someone to walk over and replug it.

`tests/hil/test_real_hub_smoke.py` covers these on hardware and is gated behind
`STM32_GDB_MCP_HIL_HUB=1` in addition to `STM32_GDB_MCP_HIL=1`, so a rig with a board but
no hub keeps running the existing smoke unchanged.

Example smoke command:

```bash
python -m pytest -q tests -m hil
```

Local smoke run (replace the profile for L151 or U535):

```powershell
$env:STM32_GDB_MCP_HIL = "1"
$env:STM32_GDB_MCP_HIL_CONFIG = "examples/configs/stm32l431_openocd.yaml"
$env:STM32_GDB_MCP_HIL_REPORT = "artifacts/hil-l431.json"
python -m pytest -q tests/hil -m hil --junitxml=artifacts/hil-l431-junit.xml
```

The default HIL smoke is non-flashing. It uses the same public MCP path as an AI client:
`session(action=start)` → `self_check` → `execution(action=continue)` → `session(action=stop)`.
The test requires a decoded ARM CPUID, a recognized Cortex-M core, the profile's exact
expected core, and a successful expected-family/device check; a raw memory read alone is
not success.

The repository ships this generic, config-driven identity smoke test. Firmware behavior
tests that depend on target wiring, reset behavior, or proprietary images should remain
private until they can be sanitized and generalized.

## Suggested Smoke Coverage

- validate the debug config
- start a debug session
- run `self_check` and assert decoded CPUID/core/family
- resume and close the session

Additional board-specific checks may include:

- flash a known firmware image only with explicit approval
- reset and halt
- read core registers
- set and hit a breakpoint near `main`
- capture a debug snapshot
- decode one SVD peripheral register
- read current FreeRTOS task when the firmware uses FreeRTOS
- collect RTT or UART logs when enabled

## Evidence to Keep

For every HIL run, keep:

- workflow run URL
- config path and sanitized config contents
- probe and board identity
- firmware commit or build ID
- MCP responses for the smoke sequence
- target logs around failures
- uploaded JSON result and JUnit report (`artifacts/`)

This evidence is what lets an AI client or maintainer distinguish host setup problems from
firmware, probe, and MCP bugs.
