# Renode End-to-End Agent Evals

[中文说明](README.zh-CN.md)

Hardware-free end-to-end evals that drive `stm32-gdb-mcp` over real MCP stdio against a [Renode](https://renode.io/)-simulated STM32L151 (Cortex-M3) running real ARM firmware (`examples/firmware/stm32l151_faultdemo`) and real `arm-none-eabi-gdb` / `gdb-multiarch`.

Every scenario starts a fresh Renode instance and a fresh `stm32-gdb-mcp` process, connects via `session(action=start, server_type="remote", server_args=["localhost:<port>"])`, and checks:
- functional correctness (bring-up, HardFault/DIVBYZERO triage, breakpoint + RAM patch + verify),
- agent-UX contracts (compact default surface, actionable errors, `next_calls`, output-budget truncation & `get_result` paging),
- per-step latency and response size in characters (context-window budget).

## Prerequisites

- Python >= 3.10 with this repo installed (`pip install -e ".[dev]"`)
- `arm-none-eabi-gcc` + `cmake` + `ninja` (or `make`) to build the firmware ELF
- `gdb-multiarch` or `arm-none-eabi-gdb`
- [Renode](https://github.com/renode/renode/releases) (portable Linux tarball or system install; auto-discovered from `$RENODE`, `PATH`, or `~/renode*`)

## Quick start

```bash
# List available scenarios
python evals/renode/run_evals.py --list

# Run all scenarios (builds firmware once, writes report to evals/renode/out/)
python evals/renode/run_evals.py

# Run one scenario by keyword
python evals/renode/run_evals.py -k fault -v

# Zero-simulator agent-UX guardrails only (does not require Renode or arm-gcc)
python evals/renode/run_evals.py -k guardrails -v
```

To run the pytest smoke integration alongside unit tests:

```bash
STM32_GDB_MCP_RUN_RENODE_EVALS=1 pytest tests/test_renode_evals.py
```

## Scenarios

| File | Simulator | What it verifies |
|---|---|---|
| `scenarios/01_bringup.yaml` | Renode | `server_type=remote` attach, `self_check`, `session_diagnostics(what=health)`, `capture_state`, `continue`/`halt` |
| `scenarios/02_fault_triage.yaml` | Renode | Break on `HardFault_Handler`, `run_and_wait`, `reconstruct_fault_context` & `diagnose_fault` classifying `DIVBYZERO` in `process_config` |
| `scenarios/03_breakpoint_and_patch.yaml` | Renode | Break on `app_init`, read `g_divisor == 0`, locate symbol, patch RAM to `4` via `typed_memory`, run and verify `g_result == 25` without HardFault |
| `scenarios/04_agent_ux_guardrails.yaml` | None | Compact default (27 tools), invalid-action/typo/missing-arg errors, legacy `tool_help` mapping, output-budget truncation + `get_result` paging via `next_calls` |
| `scenarios/05_uart_serial.yaml` | Renode (PTY) | Bridge STM32L151 `USART1` to a host PTY, exchange `PING`/`PONG` and `STATUS` via `serial(action=exchange)`, and verify `g_rx_count` in SRAM via GDB |
| `scenarios/06_freertos_and_undef_fault.yaml` | Renode | `read_freertos(detect/current_task/task_lists/heap)` + `snapshot(scope=rtos)` on real SRAM/DWARF, then trigger `UNDEFINSTR` UsageFault and verify `reconstruct_fault_context` + `analyze_stack` |
| `scenarios/07_multi_node_parallel.yaml` | Renode × 2 | Two independent STM32L151 nodes debugged concurrently via `session="node_a"` / `"node_b"` and `batch(parallel=true)` / `batch_read(parallel=true)` |
| `scenarios/08_session_to_scenario.yaml` | Renode | Live debug session → `session(action=get, view=scenario)` YAML crystallization (+ `call_read` write guard) → deterministic replay via `call(tool=run_scenario)` |
| `scenarios/09_f4_fpu_and_stimulus.yaml` | Renode (MCP-managed) | Native `session(action=start, server_type=renode)` on STM32F407 (Cortex-M4F), FPU result check, PA0 GPIO stimulus via `session(action=simulate)`, and FPU extended-frame (`fpu_extended=true`) HardFault triage |

## Agent-loop mode

The harness also accepts `--mode agent --agent module:factory` so an LLM driver implementing `AgentDriver` can solve scenarios autonomously using the same Renode + MCP setup and report format.

## Known simulator limitations

- Renode's stock `stm32l151.repl` does not model `DBGMCU_IDCODE` (reads `0`), so `self_check` passes the `cortex_m_core` check (`CPUID = 0x410fc231`) while reporting the missing `dev_id`.
- `server_type="remote"` attaches to an already-running GDB server and never spawns or shuts it down (`session(action=stop)` leaves Renode running for the harness to tear down cleanly).
