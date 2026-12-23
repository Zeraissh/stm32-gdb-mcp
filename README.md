# STM32 GDB MCP Server

<!-- mcp-name: io.github.Zeraissh/stm32-gdb-mcp -->

[![PyPI](https://img.shields.io/pypi/v/stm32-gdb-mcp)](https://pypi.org/project/stm32-gdb-mcp/)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://pypi.org/project/stm32-gdb-mcp/)
[![Downloads](https://static.pepy.tech/badge/stm32-gdb-mcp/month)](https://pepy.tech/projects/stm32-gdb-mcp)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-io.github.Zeraissh%2Fstm32--gdb--mcp-blue)](https://registry.modelcontextprotocol.io/v0/servers?search=io.github.Zeraissh/stm32-gdb-mcp)
[![mcprush](https://img.shields.io/badge/mcprush-listed-blue)](https://mcprush.com/to/stm32-gdb-debugger-mcp?ref=badge)
[![CI](https://github.com/Zeraissh/stm32-gdb-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Zeraissh/stm32-gdb-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/Zeraissh/stm32-gdb-mcp/blob/main/LICENSE)

**English** | [简体中文](README.zh-CN.md)

An MCP server that lets an AI agent **debug STM32 firmware on real hardware** — drive
GDB + OpenOCD/ST-Link/J-Link to build, flash, breakpoint, inspect memory/registers/RTOS,
triage HardFaults, exchange serial frames, and profile — and get back **decoded, structured**
evidence instead of raw GDB text.

```bash
uvx stm32-gdb-mcp          # any MCP client: command "uvx", args ["stm32-gdb-mcp"]
```

Needs `arm-none-eabi-gdb` (or `gdb-multiarch`) and a GDB server (OpenOCD / J-Link / st-util)
on `PATH`; `stm32-gdb-mcp-check-env` prints the install command for your OS and reports
available build toolchains. See [Install](#install) for one-command setup in Claude Code,
Cursor, VS Code, Codex, and others.

## Why this server

| | Generic GDB MCP servers | probe-rs-based servers | **stm32-gdb-mcp** |
|---|---|---|---|
| Output | Raw GDB text | Structured | Decoded + `suggested_next_actions` |
| HardFault → source line | — | ✓ | ✓ plus stack analysis |
| FreeRTOS tasks, stacks, queues | — | — | ✓ |
| Peripheral registers decoded from SVD | — | — | ✓ |
| Logs & serial frames | — | RTT | RTT, SWO, UART, interactive RS-485/BLE-UART |
| Environment-aware firmware build | — | — | ✓ Keil, CMake, make, cbuild, PlatformIO, Cargo |
| Symbolized PC sampling | — | — | ✓ |
| One-call bring-up (`flash_and_run`, `debug_until`) | — | partial | ✓ (including `build=true`) |
| Replay + debug report | — | — | ✓ |
| Multi-board rack, programmable USB hub | — | — | ✓ |
| Probes | Any GDB remote | probe-rs probes | ST-Link, J-Link, CMSIS-DAP via OpenOCD / J-Link GDB Server / st-util |
| Targets | Any | Cortex-M, RISC-V, ESP32 | STM32 (Cortex-M) |

Pick a probe-rs-based server if you need RISC-V or ESP32; pick this one when you debug STM32
and want the agent to get from symptom to root cause with fewer calls.

## What you get

| Area | Tools |
|---|---|
| **Session & link** | `detect_probe`, `session(action=start\|stop\|recover\|get\|list\|close)`, `self_check` |
| **Build & flash** | `build_firmware` (auto-detects host/project toolchains + structured diagnostics), `flash_and_run(build=true)`, `flash_firmware`, `reset_target` |
| **Execution** | `execution(action=continue\|halt\|run_and_wait\|run_for_duration\|step)`, `breakpoint(action=set\|delete\|list\|watch)`, `debug_until` |
| **Inspect** (halted core) | `capture_state`, `read_memory`/`write_memory`, `read_variable` (supports `samples` trend sampling), `read_call_stack`, `read_registers`, `frame`, `read_peripheral_register` (auto-discovers SVD) |
| **Fault triage** | `reconstruct_fault_context` (faulting PC → source + RCC reset reason + NVIC/SysTick), `diagnose_fault`, `analyze_stack` |
| **RTOS** | `read_freertos(what=detect\|current_task\|tasks\|task_lists\|queue\|mutex\|heap)`, `snapshot(scope=rtos)` |
| **Observe & serial** | `logging(channel=rtt\|swo\|uart)`, `serial(action=ports\|open\|close\|exchange\|send\|read)`, `setup_swo`, `sample_pc` |
| **Batch & replay** | `batch`, `batch_read` (prompt-free, `parallel=true` across sessions), `call`, `call_read`, `run_scenario` |
| **Multi-board & hub** | Pass `session="name"` to any tool; `hub(action=describe\|power\|data\|cycle\|measure\|discover\|dashboard)` |
| **Resources & prompts** | Read-only MCP Resources (`stm32://session/state`, `stm32://project/profile`, `stm32://flight/digest`) & Prompts (`diagnose-hardfault`, `bringup-board`, `review-friction`) |

Two cross-cutting goals: **low comprehension cost** (decoded outputs, `suggested_next_actions`)
and **minimal repro steps** (composites like `flash_and_run` / `debug_until` collapse 5–15 calls
into one). Compact mode keeps the visible surface at 27 core tools — well under typical client
tool caps; every hidden tool remains reachable through `call(tool, args)` / `call_read(tool, args)`,
and `tool_help` exposes full schemas.

## Install

| Client | One command |
|---|---|
| **Claude Code** (tools + skills + always-on rules) | `/plugin marketplace add Zeraissh/stm32-gdb-mcp`, then `/plugin install stm32-debug-kit@zeraissh-stm32` |
| **Cursor / VS Code / Codex / Windsurf / Trae** | `python scripts/deploy.py --project "<firmware dir>" --ide vscode,cursor` |
| **Manual** (any MCP client) | `pip install stm32-gdb-mcp`, then point the client at `stm32-gdb-mcp` |

`deploy.py` installs the server, writes the IDE's MCP config, and drops a project-aware rules
file into your firmware project. Per-client config snippets and the rules template are in
[`docs/install-ides.md`](docs/install-ides.md). Compact mode is on by default; set
`STM32_GDB_MCP_COMPACT=0` to list the full catalog.
PyPI/console installs also expose `stm32-gdb-mcp-check-env`, `stm32-gdb-mcp-install`,
`stm32-gdb-mcp-deploy`, and `stm32-gdb-mcp-digest` (local flight-recorder & issue digest).

`stm32-gdb-mcp-check-env --json` also reports the imported module version/path, installed
distribution version, all console scripts, and detected build toolchains. Use
`stm32-gdb-mcp-deploy --upgrade` when those installation fields drift.

**Requirements**: `arm-none-eabi-gdb` on `PATH` (Debian/Ubuntu `gdb-multiarch` works too, or
point `STM32_GDB_MCP_GDB` at any ARM-capable GDB) plus at least one GDB server (`openocd` /
`JLinkGDBServerCL` / `st-util`). Run `stm32-gdb-mcp-check-env` (or `python setup_env.py`) to
check; it prints the one-line install command for your OS (Windows scoop / macOS brew / Linux
apt, pacman) for anything missing.

## What the plugin runs and connects to

The Claude Code plugin (`stm32-debug-kit`) runs everything locally on your machine:

- **MCP server**: `python scripts/run_mcp_server.py`, which runs the server from this
  repository's `src/` over stdio. The Python it runs under needs the dependencies in
  `pyproject.toml` (`pip install -e .` or `pip install stm32-gdb-mcp`).
- **SessionStart hook**: `python hooks/session_start.py` prints a short banner into the
  session context. It reads nothing and sends nothing.
- **Processes it starts**: `arm-none-eabi-gdb` (or the GDB named above), a GDB server (`openocd`,
  `JLinkGDBServerCL`, or `st-util`), and, when you ask it to build, the selected build tool
  (`cmake`, `make`, `UV4.exe`, `cbuild`, `pio`, `cargo`). They talk to the debug probe over USB
  and to each other over TCP on `localhost`.
- **Local ports**: GDB server ports on `localhost`; the optional USB hub daemon and
  dashboard serve on `127.0.0.1` only (default port 8765). Serial ports are opened only
  when a tool reads a UART log or exchanges serial frames.
- **Files**: it reads your firmware project (ELF, SVD, build files) and may auto-discover
  installed STM32 SVD files from Keil CMSIS Packs, STM32CubeIDE, or `STM32_GDB_MCP_SVD_DIRS`.
  It writes where a tool is told to (debug reports, saved debug configs), small lock/state files
  under the system temp folder (`stm32-gdb-mcp/`), and a **purely local, sanitized** JSONL
  flight recorder at `~/.stm32-gdb-mcp/flight.jsonl` (5 MiB rotation; disable anytime with
  `STM32_GDB_MCP_FLIGHT_LOG=0`) plus optional offline notes at `~/.stm32-gdb-mcp/issues.jsonl`.
- **Network**: nothing leaves your machine unless an agent calls `report_issue(mode="github")`,
  which files a GitHub issue on `Zeraissh/stm32-gdb-mcp` through your own `gh` CLI login
  (use `mode="local"` to keep notes strictly offline). There is no remote telemetry.

## 30-second quickstart

```text
detect_probe()                                           # USB evidence; auto-select only one probe
debug_profile(action=set, mcu="STM32L431", probe="stlink", elf_path="build/app.elf", svd_path="STM32L4.svd")
session(action=start, server_type="openocd")             # server_args omitted -> infer from profile mcu/probe
self_check()                                             # ALWAYS first: byte order, core, family
flash_and_run(build=true, run_to="main")                 # auto-build + flash + run to main
breakpoint(action=set, location="my_func", condition="state == BAD")
execution(action=run_and_wait)                           # structured stop event + next actions
execution(action=run_for_duration, duration_sec=30, capture={"expressions": ["rx_count"]})
reconstruct_fault_context()                              # on a crash: faulting PC → file:line
```

`detect_probe` reads physical USB devices, keeps serials for identical probes, and never
chooses between multiple connected probes.

The full tool reference (lean families with `action=`/`what=`) is
[`skills/stm32-debug/reference/tool-map.md`](skills/stm32-debug/reference/tool-map.md). The server
also ships always-on `instructions`, so any MCP client gets the debug loop without setup.

## Key rules (the target must cooperate)

- **Reads need a HALTED core.** If a read says `target_unresponsive`, call
  `execution(action=halt)` first.
- `execution(action=run_for_duration, sample=...)` is best-effort low-rate debugger polling.
  It does not halt the target itself, but running-target expression reads may fail on some
  probes/MCUs; use SWO/ring-buffer firmware telemetry for higher-rate or guaranteed capture.
- **A breakpoint TIMEOUT means the path was NOT reached** — don't just retry. Halt,
  `capture_state`, `breakpoint(action=list)` (`hit_count=0` confirms), read the gating flag,
  set an earlier breakpoint, or drive the precondition.
- **Writes are guarded** (option bytes/IWDG/WWDG blocked) — use `write_guard(action=policy)`
  to allow explicitly.
- **Never hard-kill OpenOCD** (wedges the ST-Link USB) — use `session(action=recover)`. A server
  this session adopted stays up until `session(action=stop, stop_adopted=true)`. SWD is exclusive.
- **A wedged probe needs a physical re-enumeration.** With the optional `[hub]` extra and a
  SmartUSBHub, `hub(action=power)` cuts VBUS and `hub(action=data)` drops the USB data lines,
  so that re-plug becomes a tool call. Without a hub it is still a human with a cable.

### Programmable USB hub (optional)

```bash
pip install 'stm32-gdb-mcp[hub]'
```

Then point a session at its port (1-based, matching the hub's silkscreen):

```json
{"action": "set", "hub": {"channel": 2, "guard": "confirm"}}
```

`hub(action=describe)` is read-only and also reports per-port voltage/current on models
with an ADC. `hub(action=power/data/cycle)` requires `confirm=true` while the guard is in
its default `confirm` mode, and — in every mode, `guard: allow` included — whenever **the
calling session's own** GDB server is live on that port: cutting power mid-flash is how a
board becomes a brick. Note the scope: in `local` mode the check sees only the session
making the call, so it will **not** notice that a *different* session is mid-flash on that
channel. With the shared hub daemon (the default; see below) it sees every registered
session on every server.

Three entry points confirm on their own behalf, deliberately, because naming them *is* the
confirmation — and their decisions land in the same audit trail `hub(action=describe)`
returns. `reset_target(strategy="cold")` and `session(action=recover)`'s escalation ladder stop
the GDB session before the cut instead of yanking VBUS out from under it.
`hub(action=discover)` refuses outright while a session is live — **except with
`force=true`, which bypasses the interlock entirely**, so that flag is the one place you
are genuinely on your own. Set `guard: allow` for scripted CI.

#### Selecting a channel on a multi-board rack

`hub: {channel: N}` above pins one session to one port. With several boards, map the
whole rack once instead and let each session pick its own channel:

```yaml
# bench_hub.yaml
hub:
  port: COM7          # omit to auto-scan
  guard: confirm
  map:
    3: {label: TC}
    4: {label: AGS}
```

```json
{"action": "load", "path": "bench_hub.yaml"}
```

Three things about this that are easy to get wrong:

- **A `label` is matched against the debug session name, exactly.** It is not a free-form
  nickname: the channel is selected only when the session was started as
  `session="TC"`. This is the only way to select a channel for a **serial-less probe** —
  `hub(action=discover, apply=true)` keys those by USB port, which *identifies* a channel
  but cannot *select* one.
- **The debug profile is per-session.** Loading the config into one session does not make
  the map visible to another; the hub call then fails with
  `hub_unavailable: hub channel unmapped`. Load it into **each** session:
  `debug_config(action=load, path="bench_hub.yaml", session="TC")`. A restart reloads
  the last YAML successfully loaded into that same session. Values set only with
  `debug_profile(action=set)` are not kept.
- **`set` replaces a nested block; it does not merge into it.** `debug_profile(action=set,
  hub={...})` keeps every OTHER profile field, but the `hub` block you pass replaces the
  stored one whole — so writing `hub={map: {3: {label: TC}}}` after
  `hub(action=discover, apply=true)` throws away the probe identity discovery had written
  there, and a serial-less probe has no other identity. Pass `merge=true` to deep-merge into
  the stored block instead; leave it off when you mean to drop a stale channel, because
  replacing is the only way to remove one.

When it works, the result carries `channel_source: "map_label"` — check that field rather
than assuming the right port was chosen.

#### Several MCP servers on one rack

The hub's control port opens in one process at a time, so by default the first hub call
spawns a small **hub daemon** that owns it, and every MCP server talks to that instead.
Nothing changes in how you call `hub(...)`.

- Reads are shared. Writes lock only the channels they touch: a power cycle on CH1 never
  interleaves with another switch on CH1, but a switch on CH4 runs alongside it. Exclusive
  isolation locks the whole rack, and `hub(action=discover)` holds a rack-wide lease for
  its whole run, so no other server's switch can corrupt the map. Waiting is FIFO among
  conflicting requests, so a rack-wide request is never starved.
- Each server's **guard mode stays its own** (`guard: allow` on a CI server does not relax
  anyone else), and the audit trail records which server did what.
- What a server switched off is restored when it exits — or when the daemon finds its PID
  gone.
- **Cross-server interlock.** Every server registers its sessions that have a `hub` block
  (after each tool call, plus a 2 s heartbeat). Cutting power or data on a channel where
  *any* server has a live GDB server needs `confirm=true`, whatever the guard mode, and the
  refusal names that session and server. `hub(action=discover)` refuses while any server
  on the rack is live. A session with no `hub` block cannot be mapped to a channel and so
  is not protected.
- A write waits at most 30 s behind another server's write, then is refused (not run late)
  with the name of what held the hub; one that did wait reports `queued_ms`. Every switch
  also invalidates every server's `detect_probe` cache.
- The daemon exits after 10 idle minutes unless it still owes a channel.

```bash
python -m mcp_server.hub_daemon status     # URL, version, connected servers
python -m mcp_server.hub_daemon stop       # restores what clients switched off
python -m mcp_server.hub_daemon serve --config bench_hub.yaml   # run it yourself, foreground
```

`STM32_GDB_MCP_HUB_MODE=auto` (default) uses the daemon and falls back to in-process when
the `[hub]` extra is absent or the daemon cannot start; `daemon` never falls back; `local`
is the old single-process behaviour. Everything binds to `127.0.0.1`; writes need the token
in the per-user state file.

#### Live dashboard

```text
hub(action=dashboard)                 # -> data.url, e.g. http://127.0.0.1:8765/
```

A read-only page: per-port power/data state, live V/I/P with a 1/5/15-minute history
(power-off spans shaded), and a timeline of hub actions. With the daemon it is the
daemon's page, showing every connected MCP server and what each still owes; in `local`
mode it runs inside this server (`state=off` stops it) and lists its debug sessions.

## Response shape

Every tool returns a stable JSON envelope inside the MCP `TextContent` transport:

```json
{ "ok": true, "data": {}, "error": null, "raw_response": null, "suggested_next_actions": [], "next_calls": [], "truncated": null }
```

Human-readable text lives in `data.message` / `error.message`; raw GDB output stays in
`raw_response` when it aids diagnosis. Errors carry a `code` (e.g. `target_unresponsive`).
`next_calls` holds the machine-executable `{tool, args}` form of concrete suggestions so
agents can issue them without parsing prose. Oversized responses are trimmed cleanly inside
`STM32_GDB_MCP_MAX_OUTPUT_CHARS` (default `24000`, `0` = off) with a `truncated.result_id`
handle that pages the full payload via `get_result`. Long operations (`build_firmware`,
`flash_and_run`, `run_and_wait`, `batch`) emit MCP progress notifications when the client
supplies a `progressToken`. Modern MCP clients also receive identical native
`structuredContent`, with `isError=true` on failures.

## Agent guidance — three layers

1. **Inline** — most results carry `suggested_next_actions` and executable `next_calls`.
2. **Always-on** — the server's `instructions` inject automatically.
3. **On-demand** — skills: [`stm32-debug`](skills/stm32-debug/SKILL.md) (bring-up, HardFault, hang,
   minimal repro, replayable scenarios) and [`stm32-instrument`](skills/stm32-instrument/SKILL.md)
   (write-time SWO/ITM trace). In other IDEs the same guidance travels as a rules file (`AGENTS.md`).

## Repeatable config

Load a YAML debug profile so sessions reproduce across clients:
`debug_config(action=load, path="mcp/board.yaml")`. If you skip configuration and call
`session(action=start)` with no arguments, the server auto-discovers a single debug YAML,
CubeMX `.ioc` / Keil `<Device>` MCU, ELF symbols, and a unique probe from the project root
(`debug_profile.project_root`, `STM32_GDB_MCP_PROJECT_ROOT`, or the working directory).

```yaml
mcu: STM32L431CCUx
probe: stlink
server_type: openocd
server_args: ["-f", "interface/stlink.cfg", "-f", "target/stm32l4x.cfg"]
elf_path: build/app.elf
svd_path: STM32L4.svd
build:
  kind: cmake
  build_dir: build
```

Relative `elf_path`, `svd_path`, `project_root`, `swo.file`, and `build.*` path values are
resolved from the YAML file's directory. Session start, build, logging, reset, and flash
tools then use the loaded profile when their corresponding arguments are omitted.

Load the profile, connect, and run the mandatory identity check in one MCP round trip:

```text
batch(steps=[
  {"tool": "debug_config", "args": {"action": "load", "path": "mcp/board.yaml"}},
  {"tool": "session", "args": {"action": "start"}},
  {"tool": "self_check", "args": {}}
], stop_on_error=true)
```

See `examples/configs/` for J-Link, OpenOCD, and non-flashing L151/L431/U535 HIL profiles.

## Develop

```bash
pip install -e ".[dev]"
python -m ruff check . && python -m pytest && python -m compileall src tests
python -m build && python scripts/check_dist_contents.py dist/*
```

- [`docs/install-ides.md`](docs/install-ides.md) — per-IDE install + rules template
- [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) — common failures + recovery
- [`docs/hil-validation.md`](docs/hil-validation.md) — HIL validation (`STM32_GDB_MCP_HIL=1`)
- [`evals/renode/README.md`](evals/renode/README.md) — hardware-free Renode end-to-end agent evals (`server_type="remote"`)
- `CONTRIBUTING.md`, `SECURITY.md`, [`docs/release.md`](docs/release.md)

Hardware validation runs on a self-hosted runner labeled `stm32`; normal CI is hardware-free
(lint, tests, compile, packaging).

