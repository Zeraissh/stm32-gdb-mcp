# Renode 端到端 Agent 评测套件

[English](README.md)

无需真实硬件的端到端评测：通过真实 MCP stdio 驱动 `stm32-gdb-mcp`，对接 [Renode](https://renode.io/) 仿真的 STM32L151（Cortex-M3）、真实编译的固件（`examples/firmware/stm32l151_faultdemo`）以及真实的 `arm-none-eabi-gdb` / `gdb-multiarch`。

每个场景独立启动全新的 Renode 实例与 `stm32-gdb-mcp` 进程，通过 `session(action=start, server_type="remote", server_args=["localhost:<port>"])` 连接，并验证：
- 核心调试闭环（建连、HardFault / DIVBYZERO 归因、断点 + 修改内存 + 验证修复）；
- Agent 体验契约（默认 compact 工具面、可自我修正的参数报错、`next_calls`、输出预算截断与 `get_result` 分页）；
- 单步耗时与返回字符数（上下文窗口占用）。

## 前置依赖

- Python >= 3.10（已安装本仓库：`pip install -e ".[dev]"`）
- `arm-none-eabi-gcc`、`cmake`、`ninja`（或 `make`）用于编译评测固件
- `gdb-multiarch` 或 `arm-none-eabi-gdb`
- [Renode](https://github.com/renode/renode/releases)（便携版或系统安装均可；自动从 `$RENODE`、`PATH` 或 `~/renode*` 查找）

## 快速开始

```bash
# 查看场景列表
python evals/renode/run_evals.py --list

# 运行全部场景（自动编译固件并输出报告到 evals/renode/out/）
python evals/renode/run_evals.py

# 按关键字运行单个场景
python evals/renode/run_evals.py -k fault -v

# 仅运行无仿真器的 Agent UX 守卫场景（不需要 Renode 或 arm-gcc）
python evals/renode/run_evals.py -k guardrails -v
```

也可以通过 pytest 运行（默认仅跑单测，设置环境变量后追加真实评测）：

```bash
STM32_GDB_MCP_RUN_RENODE_EVALS=1 pytest tests/test_renode_evals.py
```

## 场景清单

| 文件 | 仿真器 | 验证内容 |
|---|---|---|
| `scenarios/01_bringup.yaml` | Renode | `server_type=remote` 建连、`self_check`、`session_diagnostics(what=health)`、`capture_state`、`continue`/`halt` |
| `scenarios/02_fault_triage.yaml` | Renode | `HardFault_Handler` 断点、`run_and_wait`、`reconstruct_fault_context` 与 `diagnose_fault` 识别 `process_config` 中的 `DIVBYZERO` |
| `scenarios/03_breakpoint_and_patch.yaml` | Renode | `app_init` 断点、读取 `g_divisor == 0`、符号寻址、`typed_memory` 写 `4`、继续运行并验证 `g_result == 25` 且未触发 HardFault |
| `scenarios/04_agent_ux_guardrails.yaml` | 无 | 默认 compact（27 工具）、非法 action/拼写/缺参报错、`tool_help` 旧名映射、输出截断与 `next_calls` -> `get_result` 分页 |
| `scenarios/05_uart_serial.yaml` | Renode (PTY) | 将 STM32L151 `USART1` 桥接到宿主机 PTY，通过 `serial(action=exchange)` 收发 `PING`/`PONG` 与 `STATUS`，并经 GDB 校验 SRAM 中的 `g_rx_count` |
| `scenarios/06_freertos_and_undef_fault.yaml` | Renode | 真实 SRAM/DWARF 下的 `read_freertos(detect/current_task/task_lists/heap)` 与 `snapshot(scope=rtos)`，随后触发 `UNDEFINSTR` UsageFault 并验证 `reconstruct_fault_context` + `analyze_stack` |
| `scenarios/07_multi_node_parallel.yaml` | Renode × 2 | 两个独立 STM32L151 节点通过 `session="node_a"` / `"node_b"` 与 `batch(parallel=true)` / `batch_read(parallel=true)` 并发调试 |
| `scenarios/08_session_to_scenario.yaml` | Renode | 真实调试会话 → `session(action=get, view=scenario)` 结晶导出 YAML（含 `call_read` 写盘拦截）→ 经 `call(tool=run_scenario)` 确定性闭环回放 |

## 已知仿真器限制

- Renode 自带的 `stm32l151.repl` 未建模 `DBGMCU_IDCODE`（读值为 `0`），因此 `self_check` 的 `cortex_m_core`（`CPUID = 0x410fc231`）会通过，同时正常提示 `dev_id` 缺失。
- `server_type="remote"` 仅附着到已运行的 GDB Server，不会拉起也不会关闭它（`session(action=stop)` 保持 Renode 运行，由评测框架统一清理）。
