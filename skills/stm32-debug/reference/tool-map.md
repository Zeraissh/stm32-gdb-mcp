# Tool map by purpose / 按用途分类的工具索引

Most results include `suggested_next_actions`. Related operations use an `action=` or
`what=` discriminator. Hidden tools remain callable through `call`; query their complete
schema with `tool_help`.

大多数结果包含 `suggested_next_actions`。相关操作通过 `action=` 或 `what=` 合并成工具族。
隐藏工具仍可由 `call` 调用，并可用 `tool_help` 查询完整 schema。

## Session and link / 会话与连接

- `session(action=start|stop|recover|get|list|close|clear_journal)`: session lifecycle & multi-board management; pass `session="name"` for multiple boards / 会话启停、恢复与查询；多板卡时向任意工具传 `session="name"`
- `self_check`: run immediately after connecting / 连接后立即运行
- `session_diagnostics(what=health|events|server_logs)`
- `timeouts(action=get|set)`

## Build, bring-up, and flash / 构建、启动与烧录

- `build_firmware`: auto-detects host/project build systems (`kind=auto`, `remember=true`, `configure=true`) with structured compiler diagnostics, or runs Keil UV4, CMake (build_dir/preset), make, CMSIS-Toolbox (`cbuild`), PlatformIO, Cargo, or custom commands / 支持按环境自动探测（多候选时提示选择并可记住配置）、返回结构化编译报错，支持 Keil、CMake、make、cbuild、PlatformIO、Cargo 和自定义命令
- `flash_and_run(build=true)` / `flash(action=program|erase|verify|load_symbols)`, `reset_target`: one-call build + flash + run-to-main / 支持 `build=true` 一键编译并烧录运行
- `inspect_project`, `debug_profile(action=get|set|load|save|validate)`
- `detect_probe`: physical USB probe inventory with serials; never guesses among multiple probes / 读取带序列号的物理 USB 探针；多探针时不猜测
- `suggest_server_args`: validated backend arguments / 生成已验证的 GDB Server 参数

## Execution control / 执行控制

- `execution(action=continue|halt|run_and_wait|run_for_duration|step|run_to_line|wait_for_stop)`: unified run/halt/step/timed-capture control (`step` takes `kind=over|into|out|instruction`) / 统一执行控制（继续、暂停、等待停止、定时运行采样、单步）
- `breakpoint(action=set|delete|list|watch)`: supports `breakpoints=[...]` for batch traps and
  `delete(all=true|breakpoint_ids=[...])` for bulk cleanup / 支持批量下发断点与一键清空断点

## State inspection (halted core) / 状态检查（内核需暂停）

- `capture_state`, `read_variable`
- `read_registers(what=core|fault|cycle)`
- `frame(action=backtrace|select|source|variables)`
- `read_memory`, guarded `write_memory` (pass `width_bits=8|16|32|64` for typed access)
- `read_peripheral_register`, `svd(action=load|decode)`: pass `registers=[...]`
  (including `'RCC.CR'`) or `peripheral` alone to dump safe-to-read registers in one call /
  支持传 `registers=[...]`（含 `'RCC.CR'`）或仅传 `peripheral` 整组读取（自动跳过有读副作用寄存器）
- `disassemble`, `inspect_symbol(what=size|type|address|resolve|functions|variables)`

## Fault and crash triage / 故障与崩溃诊断

- `reconstruct_fault_context`: recover the true faulting PC and source /
  恢复真实故障 PC 与源码位置
- `diagnose_fault`
- `analyze_stack`: used/free/overflow verdict / 栈使用量、余量与越界结论
- `read_registers(what=fault)`, `snapshot(scope=full|rtos)`
- `coredump(action=capture|load)`

## RTOS (FreeRTOS) / 实时系统（FreeRTOS）

- `read_freertos(what=detect|current_task|tasks|task_lists|queue|mutex|heap)`
- `snapshot(scope=rtos)`

## Logging and tracing / 日志与追踪

- `logging(action=start|stop|get|clear, channel=rtt|swo|uart)`
- `serial(action=ports|open|close|exchange|send|read)`: interactive UART / RS-485 / BLE-UART
  (e.g. CH9141 + CP210x) frame exchange and multi-port binary+text monitoring (`tx_text`/`tx_hex`,
  `append=crlf|modbus_rtu|sum8|xor8`, `rx_mode=idle_gap|length|until`); `ports` and
  non-clearing `read` are reachable through `call_read` / `batch_read` /
  交互式串口、RS-485 与蓝牙透传帧收发/多口监测；`ports` 与不清空缓存的 `read` 可经 `call_read`/`batch_read` 免审批调用
- `target_config(action=setup_swo, hclk_hz=..., swo_hz=...)` configures TPIU+ITM from the debugger; then
  `logging(action=start, channel="swo", file=<output>)` tails OpenOCD's ITM decode.
  The SWO pin must be wired. /
  `target_config(action=setup_swo)` 由调试器配置 TPIU+ITM，随后用 `logging` 读取 OpenOCD 解码输出；板卡必须连接 SWO 引脚。

## Timing and profiling / 时序与性能分析

- `read_registers(what=cycle)`: DWT cycle counter / DWT 周期计数器
- `sample_pc`: non-intrusive symbolized PC histogram over SWD / 基于 SWD 的非侵入式符号化 PC 直方图
- `target_config(action=freeze|set_speed)`: pass `peripherals=["low_power", "iwdg"]` to freeze watchdogs and keep SWD alive through WFI/Sleep/Stop/Standby / 传 `peripherals=["low_power", "iwdg"]` 可同时冻结看门狗并开启低功耗 SWD 保活

## Hypothesis and verification / 假设与验证

- `debug_until`: condition trap, run, and decoded context / 条件陷阱、运行和解码上下文
- `execution(action=run_for_duration)`
- `expressions(action=capture|assert|compare)`
- `track_variable(action=start|stop|get)`
- `breakpoint(action=watch)`

`execution(action=run_for_duration, sample={"interval_ms": 500, "expressions": [...]})` uses best-effort
debugger polling. It is not high-speed trace; use SWO or a firmware ring buffer when timing
must be preserved or capture rate guaranteed.

`execution(action=run_for_duration, ..., sample=...)` 是尽力而为的调试器轮询，并非高速追踪。需要保持严格时序或
保证采样率时，请使用 SWO 或固件环形缓冲。

## Programmable USB hub (optional `[hub]` extra) / 可编程 USB Hub（可选 `[hub]` extra）

- `hub(action=describe|measure)`: read-only; also reachable through `call_read` /
  只读，也可经 `call_read` 调用
- `hub(action=power|data|cycle)`: cut or restore one (`channel`) or several (`channels=[...]`)
  ports' power or USB2 data lines; needs `confirm=true` in the default guard mode, and always
  while a live GDB server is on that channel / 断开或恢复单口（`channel`）或多口（`channels=[...]`）电源与数据线；默认模式或该通道有活跃 GDB 时需 `confirm=true`
- `hub(action=discover, apply=true)`: map probes to channels / 映射探针与通道
- `hub(action=dashboard)`: URL of a read-only live dashboard / 只读实时看板地址
- `session(action=recover, escalate=true, deep=false)`: soft retry → data toggle → power cycle /
  软重试 → 切数据线 → 断电重启
- `reset_target(strategy="cold")`: power-cycle cold boot; check `browned_out` /
  断电冷启动，检查 `browned_out`
- `flash_and_run(file_path=..., hub_channel=N)`: flash one board on a rack without isolating
  the others / 在机架上烧录单块板，无需隔离其他板
- `debug_profile(action=set, hub={...})`, `debug_profile(action=load, session=...)`: per-session
  `hub.channel` / `hub.map` / 按会话配置通道或映射
- Shell: `python -m mcp_server.hub_daemon status|stop` for the shared hub daemon /
  命令行查看或停止共享守护进程

## Safety / 安全

- `write_guard(action=policy|audit)`
- Flashing, reset-strategy changes, Debug Authentication, and target security changes
  remain explicit operations. /
  烧录、复位策略、Debug Authentication 和目标安全状态修改必须显式执行。

## Determinism and observability / 可复现性与可观测性

- `session(action=get, view=scenario[, output_path, name])`: crystallize the current session journal into a denoised YAML/JSON regression scenario with conservative `expect` assertions / 将当前调试会话一键去噪导出为带保守断言的 YAML/JSON 回归用例
- `run_scenario`, `batch(steps=..., parallel=true|false)`, `batch_read(steps=...)` (prompt-free
  read-only batching / 免审批弹窗的只读批量调用)
- Shell: `stm32-gdb-mcp-replay <scenario.yaml|dir> [--var K=V] [--junit out.xml]` for unattended CI / production-line replay / 无人值守 CI 与产线回放 CLI
- `session(action=get, view=journal|timeline|metrics)`, `session(action=clear_journal)`
- `export_debug_report`, `get_result`
- `tool_help(name=...|query=...)`, `mcp_info`, `call(tool=..., args=...)`, `call_read(tool=..., args=...)`
