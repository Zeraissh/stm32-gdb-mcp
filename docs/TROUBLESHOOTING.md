# Troubleshooting

**English** | [简体中文](TROUBLESHOOTING.zh-CN.md)

Recovery and fallback modes for the `stm32-gdb-mcp` server.

## `no_session`: "GDB is not running"

The session ended or never started. Recover in this order:

1. Call **`session(action=start)`** again. It cleans up a previous partial start and retries
   transient USB/probe contention.
2. Call **`session(action=recover)`** after `probe_unavailable` or `connection_lost`; it
   reuses the last successful session arguments.
3. Legacy standalone names (such as `start_debug_session`) remain directly callable or via
   `call(tool="start_debug_session", args={...})`.
4. If OpenOCD `server_args` are omitted, set profile `mcu`; set `probe` too, or connect
   exactly one supported probe so it can be detected safely.

Restarting the whole MCP server should not be necessary.

## Missing or unknown tools

Some MCP clients cap the tools they display. The server provides stable escape hatches:

- `call(tool="<name>", args={...})` invokes any tool by name; `call_read` / `batch_read`
  invoke read-only tools without permission prompts; `batch` invokes several steps.
- `tool_help(name="<name>")` returns the hidden tool's full description and schema;
  `tool_help(query="<text>")` searches the catalog.
- `mcp_info` reports the version, git commit, install path, and compact-mode state of the
  server actually serving you. Call it when a tool you expect does not exist at all,
  instead of inspecting the client's plugin manifest or restarting to find out.

Old standalone names remain callable directly and through `call`; errors also point to the
merged form:

| Old | New |
|---|---|
| `start_debug_session` / `stop_debug_session` / `recover_session` / `get_session` / `list_sessions` / `close_session` | `session(action=...)` |
| `continue_execution` / `halt_execution` / `run_and_wait` / `run_for_duration` / `step` | `execution(action=...)` |
| `detect_rtos` / `read_freertos_*` / `read_current_task` | `read_freertos(what=...)` |
| `start/stop/get/clear_{rtt,swo,uart}_log*` | `logging(action=..., channel=...)` |
| `step_over` / `step_into` / `step_out` / `step_instruction` | `execution(action=step, kind=...)` |
| `start/stop_variable_tracking`, `get_tracked_data` | `track_variable(action=...)` |
| `get_session_{journal,timeline,metrics}` | `session(action=get, view=...)` |

## Compact mode and discovery

Compact mode is on by default (`STM32_GDB_MCP_COMPACT` unset or `1`). It exposes the core
debug loop (session, build/flash, execution, breakpoints, inspection, fault triage, RTOS,
logging, serial, hub, batch/call). Every other debug tool stays reachable through `call` /
`call_read` and discoverable with `tool_help`. Set `STM32_GDB_MCP_COMPACT=0` (or `false` / `off`)
to expose the rest of the debug catalog. Netlist, clock, framework, and acceptance tools stay unlisted until
`STM32_GDB_MCP_DESIGN=1`; `call` can still run them. Restart the MCP client after changing
either variable. If discovery fails before any tool is listed, read
`stm32-gdb-mcp/startup.log` in the system temp directory.

```json
"stm32-gdb-mcp": {
  "type": "stdio",
  "command": "C:/path/to/stm32-gdb-mcp.exe",
  "args": [],
  "env": { "STM32_GDB_MCP_COMPACT": "1" }
}
```

## Hardware connection error codes

Call `detect_probe` first when probe identity is unclear. Detection uses host USB state, not
OpenOCD's list of compiled adapter drivers. One probe may be selected automatically; zero
probes return discovery evidence, and multiple probes return `multiple_probes` until a probe
type/serial or explicit server arguments are supplied.

- **`probe_busy`**: another debugger owns the probe, or USB reports a busy/open failure.
  Close the competing OpenOCD/GDB process and retry.
- **`probe_unavailable`**: the probe disappeared or a transient USB connection failed.
  Check the cable/power, then use `session(action=recover)`.
- **`target_unreachable`**: the probe opened, but the target could not be examined.
  Check target power, SWD wiring, reset state, selected target config, and adapter speed;
  identical retries are intentionally not performed.
- **`debug_auth_required`**: the target is locked or Debug Authentication/RDP blocks access.
  Authentication or security-state changes remain explicit operator actions.
- **`invalid_target_config`**: the OpenOCD/J-Link target or interface arguments are invalid.
  Regenerate them with `suggest_server_args`, or load a validated debug config.
- **`tool_missing`**: GDB or the selected GDB server executable is absent.
  Run `stm32-gdb-mcp-check-env --json` and install the missing host tool.

Startup errors include the attempted backend, adapter speed, server arguments, and a bounded
server-log tail. Use those fields before changing hardware state.

## Installed version or commands drift

Run `stm32-gdb-mcp-check-env --json`. Compare `installation.module_version`,
`distribution_version`, and `console_scripts`; the warning list names stale metadata or
missing entry points. Repair with `stm32-gdb-mcp-deploy --upgrade --project <path>`, then
restart the MCP client so it reloads the executable.

## `self_check` reports an unknown device

Update the MCP first. An unknown DBGMCU ID does not by itself block debugging, but a failed
`dbgmcu_dev_id` check means the configured family was not verified.

For STM32U5, DBGMCU IDCODE `0x00000000` is advisory when CPUID still reports Cortex-M33
and `expected_family` starts with `STM32U5`.

## `missing_argument`

The error names the required field. Supply it and retry. In compact mode, query the exact
schema with `tool_help(name="<tool>")`.

## ST-Link contention

- Do not hard-kill OpenOCD; use `session(action=stop)` or `session(action=recover)`. An
  adopted server (one this session attached to but did not spawn) stays up unless you pass
  `stop_adopted=true`, which sends OpenOCD `shutdown` on its telnet/tcl port and checks
  that the gdb port closed.
- Do not launch a second OpenOCD from a serial verification script while SWD is active.
  Reset through `reset_target`.
- The ST-Link virtual COM port is a separate USB endpoint and can coexist with SWD.

## Self-reporting & local flight recorder

- **Local flight recorder**: by default, sanitized tool-call metrics and friction tags are
  recorded locally to `~/.stm32-gdb-mcp/flight.jsonl` (5 MiB rotation; disable with
  `STM32_GDB_MCP_FLIGHT_LOG=0`). Inspect recent errors, retry loops, and slow calls with:
  ```bash
  stm32-gdb-mcp-digest --days 7
  ```
- **Offline issue notebook**: call `call(tool="report_issue", args={"title": ..., "description": ..., "mode": "local", "tags": ["..."]})`
  to save a sanitized note to `~/.stm32-gdb-mcp/issues.jsonl` without touching the network.
- **GitHub issue**: call `call(tool="report_issue", args={"title": ..., "description": ...})`
  for an apparent MCP defect. It files a GitHub issue with the session journal; sanitize
  proprietary paths, symbols, serials, and memory first.
