# Changelog / 更新日志

## [Unreleased]

### Agent UX: compact by default, one name per operation, fixable argument errors / Agent 体验：默认 compact、统一工具名、可自我修正的参数错误

- Compact mode is now genuinely the default: `STM32_GDB_MCP_COMPACT` is parsed as a boolean (unset/`1`/`true` → compact, `0`/`false`/`off` → full catalog). Previously any non-empty value, including `0`, enabled it, and an unset variable exposed the full 60-tool surface. `mcp_info` reports `compact_mode`. /
  compact 模式真正默认开启：`STM32_GDB_MCP_COMPACT` 按布尔解析（未设置/`1`/`true` 为 compact，`0`/`false`/`off` 为完整目录）；此前任意非空值（包括 `0`）都会开启，而未设置时反而暴露全部 60 个工具。`mcp_info` 新增 `compact_mode`。
- Server instructions are rendered for the surface the client actually sees: in compact mode every reference to a hidden tool is written as `call(...)` / `call_read(...)`, and hidden families are listed separately. Suggested actions pointing at hidden tools are wrapped the same way. /
  服务器 instructions 按当前工具面渲染：compact 模式下对隐藏工具的引用改写为 `call(...)` / `call_read(...)`，隐藏 family 单独列出；指向隐藏工具的 `suggested_next_actions` 同样包装。
- One name per operation: error messages, hints, tool descriptions, SKILL.md and the tool map use the family form (`session(action=start)`, not `start_debug_session`); legacy names in envelope messages are canonicalized automatically, and a test guards against regressions. Old names still dispatch. /
  统一工具名：错误信息、提示、工具描述、SKILL.md 与工具映射统一使用 family 写法；信封中的旧名自动规范化，并有测试防回归。旧名仍可调用。
- Argument errors now come back inside the JSON envelope and say how to fix the call: an invalid action lists the valid ones with a did-you-mean; missing arguments name the selected action; type/enum errors name the argument; a near-miss argument name (`condtion`) is refused instead of silently ignored; other unknown arguments are reported in a new `warnings` field. Calls routed through `call` / `batch` are checked the same way. `tool_help` accepts `tool=` as an alias of `name=`, maps legacy names to their family, and suggests close names. /
  参数错误改为在 JSON 信封内返回并给出修正方式：非法 action 列出可选值并提示最接近项；缺参会指明所选 action；类型/枚举错误指明参数；疑似拼写错误的参数名（如 `condtion`）直接拒绝而非静默忽略；其余未知参数通过新增的 `warnings` 字段返回。经 `call` / `batch` 转发的调用同样校验。`tool_help` 支持 `tool=` 别名、旧名映射到 family 并给出相近名称建议。

### Agent UX round 2 & Renode end-to-end evals / Agent 体验二期与 Renode 端到端评测

- **Output budget & paging (`STM32_GDB_MCP_MAX_OUTPUT_CHARS`, `get_result`)**: oversized responses (default cap 24,000 chars, `0` = unlimited) are deterministically trimmed inside `data`/`raw_response` while preserving `ok`, `error`, `suggested_next_actions`, `next_calls`, and `warnings`. Trimmed results carry a `truncated` summary with `result_id` and page back via `get_result(result_id, path, offset, limit)`. /
  **大输出预算裁剪与分页**：单次返回超过 `STM32_GDB_MCP_MAX_OUTPUT_CHARS`（默认 24000 字符，`0` 关闭）时仅裁剪 `data`/`raw_response`，完整保留 `ok`/`error`/`suggested_next_actions`/`next_calls`/`warnings`，并附带 `truncated.result_id` 供 `get_result` 分页取回。
- **MCP progress notifications**: long operations (`build_firmware`, `flash_and_run`, `run_and_wait`, `batch`, and any multi-second dispatch) emit monotonic progress notifications and heartbeats whenever the client sends `_meta.progressToken` (gracefully degrades on `mcp` 1.7 without `message`). /
  **长操作进度通知**：当客户端提供 `_meta.progressToken` 时，构建、烧录、运行等待、批处理及任意耗时调用会持续发送单调递增的进度与心跳通知（兼容不含 `message` 参数的 `mcp` 1.7）。
- **Zero-argument `session(action=start)` auto-discovery**: when `server_type` or OpenOCD target config is missing, discovers a single debug YAML, CubeMX `.ioc` / Keil `<Device>` MCU, single ELF, and unique probe from `debug_profile.project_root`, `STM32_GDB_MCP_PROJECT_ROOT`, or a firmware CWD, and reports what was assumed in `auto_discovered`. /
  **零参 `session(action=start)` 自动发现**：缺省 `server_type` 或 OpenOCD 目标配置时，自动从 `debug_profile.project_root`、`STM32_GDB_MCP_PROJECT_ROOT` 或当前固件目录探测唯一调试 YAML、CubeMX `.ioc` / Keil `<Device>` MCU、ELF 与唯一探针，并在 `auto_discovered` 中透明汇报。
- **Structured `next_calls`**: concrete, executable `suggested_next_actions` are also emitted as `next_calls: [{"tool", "args"}]` (wrapped in `call_read` / `call` for hidden tools in compact mode). /
  **结构化 `next_calls`**：可直接执行的建议同步以 `next_calls: [{"tool", "args"}]` 形式输出（compact 模式下隐藏工具自动包装为 `call_read` / `call`）。
- **Leaner advertised schemas**: trivial family `oneOf` branches fold into a single `enum` branch, duplicate `title`s and redundant `"Optional "` prefixes are stripped, cutting the compact 27-tool surface from ~44.2k to ~41.0k chars without losing validation strictness. /
  **精简 Schema 体积**：合并无额外约束的 family `oneOf` 分支、移除冗余 `title` 与 `"Optional "` 前缀，在保持校验严格度不变的前提下将 compact 工具面从 ~44.2k 字符压缩至 ~41.0k 字符。
- **Renode end-to-end eval harness & `server_type="remote"`**: added `server_type="remote"` to attach to an existing GDB server (Renode, QEMU, hand-started OpenOCD) without spawning or shutting it down, plus `evals/renode/` (7 scenarios: bring-up, HardFault/DIVBYZERO triage, breakpoint + RAM patch + verify, agent-UX guardrails, UART PTY serial exchange, FreeRTOS inspection + UNDEFINSTR fault + stack analysis, and 2-node `batch(parallel=true)` debugging) and a manual/weekly GitHub Actions workflow. /
  **Renode 端到端评测与 `server_type="remote"`**：新增 `server_type="remote"` 附着到外部 GDB Server（Renode/QEMU/手动 OpenOCD，不拉起也不关闭），并新增 `evals/renode/`（7 个端到端场景：建连、HardFault/DIVBYZERO 归因、断点改内存验证修复、Agent UX 守卫、UART PTY 串口交互、FreeRTOS 检查 + UNDEFINSTR 故障与栈分析、双节点 `batch(parallel=true)` 并发调试）及 GitHub Actions 工作流。
- **Tool surface slimming**: removed the non-debugging `report_issue` tool (`issue_reporter.py`) so no tool makes outbound network calls and the full catalog, instructions, and prompts stay focused on STM32 debugging; also fixed stale `session(action='connect')` and hidden-tool references in built-in MCP prompts. /
  **工具面瘦身**：移除与调试无关的 `report_issue` 工具与 `issue_reporter.py`（实现零外联工具面，并同步精简常驻指令与文档），同时修复内置 MCP Prompt 中过期的 `session(action='connect')` 与隐藏工具写法。
- **Hidden-tool consolidation (60 → 47 full-catalog tools, 100% backwards-compatible)**: grouped scattered hidden tools into families — `flash(action=program|erase|verify|load_symbols)`, `svd(action=load|decode)`, `debug_profile(action=get|set|load|save|validate)` (absorbing `debug_config`), `frame(action=backtrace|select|source|variables)` (absorbing `read_call_stack`), `logging(action=...|setup_swo)`, `session(action=...|clear_journal|set_speed|freeze)`, `execution(action=...|run_to_line|wait_for_stop)` — and absorbed `typed_memory` into `read_memory` / `write_memory` via optional `width_bits` / `count` while preserving `readOnlyHint`. All legacy single and retired family names (`debug_config`, `typed_memory`) remain dispatchable. /
  **隐藏工具整合（全量目录 60 → 47，100% 向后兼容）**：将散装隐藏工具归并到工具族——新增 `flash(action=program|erase|verify|load_symbols)` 与 `svd(action=load|decode)`，并将 `debug_config` 并入 `debug_profile`、`read_call_stack` 并入 `frame(action=backtrace)`、`setup_swo` 并入 `logging`、`clear_session_journal`/`set_adapter_speed`/`configure_debug_freeze` 并入 `session`、`run_to_line`/`wait_for_stop` 并入 `execution`，同时通过可选 `width_bits`/`count` 将 `typed_memory` 吸收进 `read_memory`/`write_memory`（保留只读标注）。所有旧工具名与旧家族名（`debug_config`、`typed_memory`）继续兼容派发。
- **Session-to-Scenario crystallization & unattended replay CLI (#104, 0 new MCP tools)**: `session(action=get, view=scenario[, output_path, name])` exports a denoised, canonicalized YAML/JSON regression scenario from the current `SessionJournal` with conservative `expect` assertions (guard-blocked in `call_read` when `output_path` is set); `run_scenario` now supports YAML/JSON files, `expect`/`save`/`${VAR}`/`always_run`, and `variables`; added shared matcher core (`scenario_match.py`, reused by `evals/renode/run_evals.py`), JUnit XML reporting, unattended CLI `stm32-gdb-mcp-replay <file|dir> [--var K=V] [--junit out.xml] [--json out.json]`, and Renode closed-loop eval `08_session_to_scenario.yaml`. /
  **调试会话一键结晶为可回放回归用例与无人值守 CLI（#104，0 新增 MCP 工具）**：`session(action=get, view=scenario[, output_path, name])` 可将当前 `SessionJournal` 去噪并规范化导出为带保守 `expect` 断言的 YAML/JSON 回归用例（带 `output_path` 写盘时在 `call_read` 下自动拦截）；`run_scenario` 升级支持 YAML/JSON、`expect`/`save`/`${VAR}`/`always_run` 与 `variables`；抽离共享断言引擎 `scenario_match.py`（与 `evals/renode/run_evals.py` 复用），新增 JUnit XML 报告、无人值守 CLI `stm32-gdb-mcp-replay` 与 Renode 端到端闭环评测 `08_session_to_scenario.yaml`。
- **STM32 low-power (`DBGMCU_CR`) SWD keep-alive (#108, 0 new MCP tools)**: added verified `DBGMCU_CR` (`+0x04`) low-power bits (`sleep`/`stop`/`standby`, omitting reserved bit 0 on F0/G0/U5) and `"low_power"` alias across all 15 STM32 families in `target_config(action=freeze)` / `debug_freeze.py`; `self_check` now reports advisory `low_power_debug` status on hardware; `debug_profile(low_power_debug=true)` auto-enables keep-alive on `session(action=start)` and halted `reset_target`; `error_taxonomy` guides `connect_under_reset` + `low_power` recovery on WFI/Sleep/Stop/Standby drops. /
  **STM32 全家族低功耗（`DBGMCU_CR`）SWD 防掉线保活（#108，0 新增 MCP 工具）**：为全部 15 个主流 STM32 家族补齐经参考手册核准的 `DBGMCU_CR`（偏移 `0x04`）低功耗保活位（`sleep`/`stop`/`standby`，F0/G0/U5 跳过保留位 bit 0）与 `"low_power"` 别名；`self_check` 在真机上附加信息性 `low_power_debug` 诊断；`debug_profile(low_power_debug=true)` 在建连与暂停复位后自动注入保活位；`error_taxonomy` 为休眠断联补充 `connect_under_reset` 与 `low_power` 恢复建议。
- **Peripheral register span coalescing, fault isolation, and RCC clock-gating diagnostics (#111, 0 new MCP tools)**: `read_peripheral_register` and `decode_peripheral_register` now coalesce strictly contiguous, side-effect-free registers within the same peripheral into bounded block reads (`peripheral_read.py`, never bridging reserved gaps or merging `write-only`/`read_side_effect` registers), report `read_stats`, automatically fall back to per-register reads on block bus errors to isolate unreadable registers without discarding healthy neighbors, and attach an STM32 RCC clock-gating diagnostic hint (`read_peripheral_register(peripheral="RCC")`) when a non-RCC peripheral's registers fail with bus/memory access errors. /
  **外设寄存器连续区间合并读取、总线故障隔离与 RCC 门控时钟诊断（#111，0 新增 MCP 工具）**：`read_peripheral_register` 与 `decode_peripheral_register` 在批量或整片外设读取时自动将同一外设内严格连续且无副作用的寄存器合并为单次块读取（`peripheral_read.py`，绝不跨越保留空洞或合并只写/有读副作用寄存器）并汇报 `read_stats`；块读取发生总线错误时自动降级为逐寄存器读取以隔离不可读项、保留其余正常寄存器；当非 RCC 外设发生总线访问失败时自动附带 RCC 门控时钟未使能诊断建议。

## [0.17.1] - 2026-12-18

### Compact surface refinement, tool disambiguation & Glama containerization / Compact 工具面再收敛、工具消歧描述与 Glama 容器支持 (#99, #100)

- Refined compact mode from 34 to **27 non-overlapping core tools** by moving 7 overlapping secondary tools (`read_call_stack`, `frame`, `snapshot`, `expressions`, `inspect_symbol`, `load_symbols`, `flash_firmware`) behind `call` / `call_read` while keeping 100% backwards compatibility across full mode and `call`. /
  将 compact 模式从 34 工具进一步收敛至 **27 个无重叠核心工具**（7 个重叠二级工具移入 `call` / `call_read` 隐藏层，全量模式与 `call` 保持 100% 兼容）。
- Added concise sibling-disambiguation hints (`Prefer X over Y when ...`) across all core tools to improve LLM tool selection accuracy and Glama TDQS ratings, and added `glama.json`, minimal compact-mode `Dockerfile`, and `.dockerignore`. /
  为全部核心工具补齐简洁的兄弟工具边界消歧描述，提升 Agent 选工具准确率与 Glama TDQS 评分，并新增 `glama.json`、compact 模式 `Dockerfile` 与 `.dockerignore`。

## [0.17.0] - 2026-12-17

### Environment-aware firmware builds, diagnostics & one-call build+flash / 自动构建探测、源码级编译诊断与一键编烧 (#88, #89, #94)

- Added host & project build discovery (`detect_build_tools`, `discover_build_candidates`, surfaced in `inspect_project` and `stm32-gdb-mcp-check-env`) supporting Keil UV4 (`.uvprojx`/`.uvproj` target parsing), CMake (`build_dir`, `CMakePresets.json`, `configure=true`), `make`, CMSIS-Toolbox (`cbuild`), PlatformIO (`platformio.ini`), Cargo (`Cargo.toml`), and `custom` commands. `build_firmware` defaults to `kind="auto"`, reuses saved `debug_profile.build` / YAML `build:`, prompts with `build_choice_required` when multiple runnable toolchains exist, and persists choices via `remember=true`. /
  新增主机与工程双维度构建探测，支持 Keil、CMake（含 preset 与 `configure=true`）、make、`cbuild`、PlatformIO、Cargo 及自定义命令；`build_firmware` 默认 `kind="auto"`，多候选时返回 `build_choice_required` 让用户选择并通过 `remember=true` 持久化到配置。
- Added structured compiler/linker/CMake diagnostics (`parse_build_diagnostics`) with `±3` lines of source context snippets (`highlight: true` on the error line) and `flash_and_run(build=true)` for one-call build + flash + run-to-main. /
  新增结构化编译/链接/CMake 报错解析并自动附带出错行前后 ±3 行源码片段；`flash_and_run(build=true)` 支持一键自动编译并烧录运行。

### Tool surface consolidation & guidance alignment / 工具面收敛与三层引导对齐 (#90, #92)

- Consolidated session lifecycle (`session(action=start|stop|recover|get|list|close)`), execution control (`execution(action=continue|halt|run_and_wait|run_for_duration|step)`), and FreeRTOS detection (`read_freertos(what=detect|...)`), reducing compact mode from 50 to 34 tools (well under 40-tool client caps) while keeping 100% backwards compatibility for all legacy tool names. /
  合并 `session`、`execution`、`read_freertos(what=detect)` 工具族并精简低频工具，将 compact 模式从 50 工具收敛至 34 工具，同时保持全部旧工具名 100% 向后兼容。
- Added automatic `suggested_next_actions` canonicalization in `tool_response.py`, aligned `SERVER_INSTRUCTIONS`, `hooks/session_start.py`, `skills/stm32-debug/SKILL.md`, and `deploy.py` (which now also writes detected build systems into `AGENTS.md`). /
  在响应层统一规范化 `suggested_next_actions` 为新家族调用形式，并同步对齐常驻指令、hook、skill 与 `deploy.py` 生成规则。

### Automatic SVD discovery, local flight recorder & offline issue notebook / SVD 自动探测与本地飞行记录仪 (#93, #94)

- Added `svd_discovery.py` to auto-discover matching `.svd` files from local Keil CMSIS Packs, STM32CubeIDE/CLT installs, `STM32_GDB_MCP_SVD_DIRS`, and the project directory (matching exact stems and ST wildcards like `STM32L4x1.svd`), wired into `load_svd`, `read_peripheral_register`, `decode_peripheral_register`, and `inspect_project`. /
  新增本机 SVD 自动探测（Keil CMSIS Pack、STM32CubeIDE、项目目录及 `STM32_GDB_MCP_SVD_DIRS`），支持 ST 通配命名，零配置即可解码外设寄存器。
- Added pure-local JSONL flight recorder (`flight_recorder.py`, `~/.stm32-gdb-mcp/flight.jsonl`, 5 MiB rotation, auto-sanitized paths/payloads, automatic friction tagging), offline local issue notebook (`report_issue(mode="local", tags=[...])`), and `stm32-gdb-mcp-digest` CLI for retrospective analysis. /
  新增纯本地脱敏 JSONL 飞行记录仪（自动标记错误、参数失配、重试循环、compact 逃逸与慢调用）、离线本地踩坑笔记本（`report_issue(mode="local")`）以及 `stm32-gdb-mcp-digest` 复盘命令。

### Fault diagnostics, continuous sampling & 15-family debug freeze / 故障诊断、变量连续采样与 15 系列看门狗冻结 (#96, #98)

- Added `reset_reason.py` to decode STM32 RCC reset flags (`RCC_CSR` / `RCC_RSR` across 15 families: F0/F1/F2/F3/F4/F7/G0/G4/H7/L0/L1/L4/U5/WB/WL — distinguishing IWDG, WWDG, BOR, POR, NRST, software, low-power, option-byte, and firewall resets) plus Cortex-M NVIC active/pending IRQs and SysTick status, wired into `reconstruct_fault_context`. /
  新增 `reset_reason.py` 解码全 15 个主流 STM32 系列 RCC 复位原因及 Cortex-M NVIC 活跃/挂起中断与 SysTick 状态，自动接入 `reconstruct_fault_context`。
- Extended `read_variable` with optional `samples` (1..200) and `interval_ms` (0..5000) for continuous variable sampling with trend statistics (`min`, `max`, `avg`, `delta`, `changed_count`, `constant`, `series`) while keeping compact mode at 34 tools. /
  `read_variable` 新增 `samples` 与 `interval_ms` 连续采样趋势统计，compact 工具数维持 34 个不变。
- Expanded `configure_debug_freeze` (`debug_freeze.py`) from 2 families (`stm32f4`, `stm32l4`) to all 15 mainstream STM32 families (including M0/M0+, H7, and U5 DBGMCU base addresses) and synced `SKILL.md` / `deploy.py` guidance. /
  将 `configure_debug_freeze` 停核冻结扩展至全部 15 个主流 STM32 系列，并同步 `SKILL.md` 与 `deploy.py` 规则模板。

### MCP Resources/Prompts, reliability, packaging & documentation / MCP Resources/Prompts、稳定性、打包与文档 (#86, #87, #89, #91, #97)

- Registered read-only MCP Resources (`stm32://session/state`, `stm32://project/profile`, `stm32://flight/digest`) and workflow Prompts (`diagnose-hardfault`, `bringup-board`, `review-friction`) via `resources_prompts.py`, enriched `mcp_info` with flight-recorder and protocol counts, and added direct unit tests for `profile_memory.py` and `startup_log.py` (#97). /
  新增只读 MCP Resources 与 3 个工作流 Prompts，在 `mcp_info` 中披露飞行记录仪与协议状态，并补齐 `profile_memory` 和 `startup_log` 单测。
- Eliminated cross-session and cross-process GDB port collisions (#77 / #86), fixed the intermittent `HubManager` idle timer thread race on `close()` (#89), and added unit tests for `rtos_tools.py` and `tracker.py`. /
  消除跨会话与跨进程 GDB 端口冲突（关闭 #77），根治 `HubManager.close()` 线程竞态抖动，补齐 `rtos_tools` 与 `tracker` 单测。
- Fixed broken README badges, added PyPI `classifiers` to `pyproject.toml`, updated README/Troubleshooting privacy & flight-recorder disclosures, and split `README.md` and `docs/` guides into clean single-language English and `.zh-CN.md` files with cross-language switcher links. /
  修复 README 徽章、补齐 PyPI `classifiers`、完善本地飞行记录仪隐私与关闭开关说明，并将 `README.md` 与 `docs/` 指南拆分为单语言英文与 `.zh-CN.md` 中文互链文档。

## [0.16.0] - 2026-12-04

### Serial / RS-485 / Wireless (BLE-UART) communication / 串口、RS-485 与无线模块联调 (#84)

- Added the `serial` tool family (`action=ports|open|close|exchange|send|read`, visible in
  both full and compact modes) backed by `pyserial` with zero new dependencies. Supports
  USB port discovery with VID/PID/description (to distinguish CP210x, CH340, FTDI, and
  ST-Link VCP), AT text commands (`append=crlf`, `rx_mode=until`), custom binary/RS-485
  frames (`tx_hex`, `framing=8N1|8E1|8N2`, `append=modbus_rtu|sum8|xor8`,
  `rx_mode=idle_gap|length`), explicit `dtr`/`rts` control, and multi-port concurrent
  monitoring (`name="ble"`, `name="rs485"`, `name="mcu"`). `ports` and non-clearing `read`
  are prompt-free via `call_read`/`batch_read`. /
  新增 `serial` 工具族（`action=ports|open|close|exchange|send|read`，完整与精简模式均可见），
  复用现有 `pyserial` 零新增依赖：支持带 VID/PID 的端口扫描（区分 CP210x/CH340/ST-Link VCP）、
  AT 指令（`append=crlf`、`rx_mode=until`）、自定义二进制与 RS-485 帧（`tx_hex`、`8E1/8N2`、
  `modbus_rtu/sum8/xor8`、`idle_gap/length`）、显式 `dtr`/`rts` 控制及多口并发监测。`ports` 与
  不清空缓存的 `read` 可经 `call_read`/`batch_read` 免审批调用。
- Added `serial_ports` to `debug_profile` / `debug_config` (while preserving probe `serial`
  and default `uart` fallback) and three replayable scenario templates under
  `skills/stm32-debug/scenarios/`: `uart_at_check.json`, `binary_frame_check.json`, and
  `wireless_monitor.json`. /
  在 `debug_profile`/`debug_config` 中新增 `serial_ports` 多口默认配置，并在
  `skills/stm32-debug/scenarios/` 下新增 AT 握手、RS-485/二进制帧与 GDB 联动、无线透传监测
  3 个可复用场景模板。

### Batch operations & multi-board concurrency / 批量操作与多板并发 (#83)

- Added `batch_read` (`readOnlyHint=True`, exposed in full and compact modes): preflights
  every step with the per-action read-only gate before executing step 0 so read-only
  batches skip client approval prompts. Added `parallel=true` to `batch` and `batch_read`
  to run steps targeting distinct sessions concurrently while preserving per-session order. /
  新增只读批量工具 `batch_read`（`readOnlyHint=True`，精简模式可见），执行前对全部步骤做
  前置只读校验以跳过客户端审批弹窗；`batch` 与 `batch_read` 新增 `parallel=true`，跨会话并发、
  单会话严格保序。
- Extended `read_peripheral_register` / `decode_peripheral_register` with `registers=[...]`
  (including cross-peripheral `PERIPH.REG` selectors), SVD `<peripheral derivedFrom="...">`
  resolution, and side-effect-safe whole-peripheral dumps (skipping `write-only` and
  `<readAction>`/`DR`/`RDR` registers). Extended `breakpoint` with batch `breakpoints=[...]`
  and `delete(breakpoint_ids=[...]|all=true)`, and `hub` (`power`/`data`/`cycle`) with
  atomic-preflight `channels=[...]`. /
  扩展外设寄存器批量/整组安全解码（支持派生外设并自动跳过只写与有读副作用寄存器）、断点批量布防与
  一键清空、以及 USB Hub 多通道原子预检批量操作。

### Agent-facing debug loop / 面向 agent 的调试闭环

- Compact mode now lists the tools the debug skill already teaches: `step`,
  `expressions`, `inspect_project`, `inspect_symbol`, `detect_rtos`, `read_freertos`,
  `snapshot`, `frame`, `sample_pc`, and `setup_swo`. / compact 模式现在列出调试技能已经在教的
  工具：单步、表达式、项目与符号检查、RTOS、快照、栈帧、PC 采样和 SWO。
- A successful `debug_config(action=load)` is remembered per session and reapplied when
  that session's profile is empty, including after a server restart. Edits made only with
  `debug_profile(action=set)` are not stored. Nested `set` still replaces a block unless
  `merge=true`, because that is how a stale `hub.map` entry is removed. Set
  `STM32_GDB_MCP_RESTORE_PROFILE=0` to skip the reload. /
  成功的 `debug_config(action=load)` 会按会话记住，并在该会话 profile 为空时重新加载，包括服务器重启之后。
  只通过 `set` 写入的值不会保存。嵌套 `set` 默认仍是整块替换，除非 `merge=true`，因为这是删掉过期
  `hub.map` 的方式。`STM32_GDB_MCP_RESTORE_PROFILE=0` 可关闭自动恢复。
- Netlist, clock, framework, and acceptance tools stay out of `list_tools` unless
  `STM32_GDB_MCP_DESIGN=1`. `call` can still run them. / 网表、时钟、框架生成和验收工具默认不列入
  工具列表，除非 `STM32_GDB_MCP_DESIGN=1`。`call` 仍可调用。
- The always-on instructions are the debug loop only. Hub confirm rules stay on the `hub`
  tool description. A failed plugin launch writes `<temp>/stm32-gdb-mcp/startup.log`, and
  `.cursor-plugin/plugin.json` starts the server with `${CURSOR_PLUGIN_ROOT}`. /
  常驻说明只保留调试闭环。Hub 的确认规则留在 `hub` 工具说明里。插件启动失败会写入
  `<temp>/stm32-gdb-mcp/startup.log`。`.cursor-plugin/plugin.json` 用 `${CURSOR_PLUGIN_ROOT}` 启动服务器。

### Flashing a BIN / 烧录 BIN

- `flash_firmware` and `flash_and_run` program a raw `.bin` through the running
  debug server. OpenOCD runs `program <file> <address> verify`; J-Link runs
  `loadbin` and `verifybin`. The address defaults to `0x08000000`. st-util has
  no BIN programmer and returns `invalid_argument`. Symbols then load from the
  `symbols` argument, or from the profile `elf_path` when that is a different
  file, so a Keil AXF that `flash_firmware` refuses (`elf_layout_unsupported`)
  can be converted with `fromelf --bin` and flashed here without leaving the
  session. ELF and AXF flashing is unchanged. /
  `flash_firmware` 和 `flash_and_run` 会通过当前调试 server 烧录 `.bin`。OpenOCD
  执行 `program <file> <address> verify`，J-Link 执行 `loadbin` 和 `verifybin`，
  地址默认 `0x08000000`。st-util 不能烧 BIN，会返回 `invalid_argument`。随后从
  `symbols` 参数或 profile 里另一份 `elf_path` 加载符号。被拒绝的 Keil AXF
  用 `fromelf --bin` 转成 BIN 后即可在本会话烧录。ELF/AXF 的烧录方式不变。

### Adopted GDB servers / 领养的 GDB server (#77)

- `stop_debug_session` and `close_session` take `stop_adopted` (default false).
  Set it to ask an adopted OpenOCD to exit: `shutdown` is sent on a TCL or telnet
  port that belongs to the same process as the session's gdb port, then the gdb
  port is checked. The process is not signalled. If the port stays open the call
  fails with `server_still_listening` and `close_session` leaves the session in
  place so it can be retried. Without the flag an adopted server is still left
  running. / `stop_debug_session` 和 `close_session` 新增 `stop_adopted`（默认
  false）。打开后会向该进程自己的 TCL 或 telnet 端口发送 `shutdown`，再确认 gdb
  端口已关闭；不会向进程发信号。端口仍被占用时返回 `server_still_listening`，
  `close_session` 保留会话以便重试。不传该参数时，领养的 server 仍会留下继续运行。
- `server_alive` now follows the gdb port when the spawned process handle has
  exited. `check_session_health` and `list_sessions` report
  `server_liveness_mismatch: process_gone_port_listening` instead of a bare
  false. A live process handle is not probed, so the check does not open a
  second client on a server that is still running. /
  拉起的进程句柄已经退出时，`server_alive` 会再看 gdb 端口。端口仍在监听时，
  `check_session_health` 和 `list_sessions` 报告
  `server_liveness_mismatch: process_gone_port_listening`，而不再只给一个 false。
  进程句柄仍存活时不会去连端口，避免给正在运行的 server 再挂一个客户端。
- A `start_debug_session` retry no longer forgets the port the previous attempt
  spawned. If that server is still listening, the next attempt refuses to adopt
  it and does not describe it as a server this session did not start;
  `server_still_listening` stays true. / `start_debug_session` 的重试不再忘掉
  上一次拉起的端口。该 server 仍在监听时，下一次拒绝领养，也不会把它说成
  “不是本会话启动的”；`server_still_listening` 仍为 true。
- OpenOCD args taken from the debug profile, or inferred from the MCU and probe,
  are no longer allowed to adopt a server already on the port. On a path that
  still adopts (no concrete configuration, or `recover_session`), a listener
  whose command line names a different interface or target is refused and the
  error names both sides. A listener that cannot be identified is still adopted
  there. A refused restart does not forget a server the session had already
  adopted, so `stop_adopted=true` can still reach it. /
  来自调试 profile、或由 MCU 与探针推断出的 OpenOCD 参数，不再领养端口上已有的
  server。仍会领养的路径（没有具体配置，或 `recover_session`）上，命令行写明了
  另一套 interface/target 的监听方会被拒绝，错误里写明两边的配置；无法识别时仍会
  领养。启动被拒绝时，不会忘掉会话已经领养的 server，`stop_adopted=true` 仍能关掉它。
- Two MCP processes choosing the same gdb port, and a J-Link's fixed port 2331,
  are unchanged. That cross-session collision was not reproduced here. /
  两个 MCP 进程选中同一 gdb 端口，以及 J-Link 固定的 2331，行为不变。
  这种跨会话端口冲突在这里没有复现。

### self_check / 链路自检 (#78)

- `self_check` reads DBGMCU IDCODE from the series base instead of always
  `0xE0042000`. H7 uses `0x5C001000` (STM32H750VB: `0x20036450`, DEV_ID `0x450`),
  F0/G0/L0/C0/U0 use `0x40015800`, L5/U5/U3/WBA use `0xE0044000`, H5 uses
  `0x44024000`, and F1/F2/F3/F4/F7/L1/L4/G4/WB/WL stay on the legacy address.
  The family (argument or profile MCU) wins; CPUID is the fallback. Cortex-M0/M0+
  CPUID, whose architecture nibble is `0xC`, now passes the byte-order check.
  / `self_check` 按系列选择 DBGMCU IDCODE 地址，不再固定读 `0xE0042000`。H7 为
  `0x5C001000`，F0/G0/L0/C0/U0 为 `0x40015800`，L5/U5/U3/WBA 为 `0xE0044000`，
  H5 为 `0x44024000`，F1/F2/F3/F4/F7/L1/L4/G4/WB/WL 仍用旧地址。系列名优先，
  没有系列名时用 CPUID。Cortex-M0/M0+ 的架构半字节是 `0xC`，字节序检查现在会通过。

### Setup / 安装

- `stm32-gdb-mcp-check-env` (and `setup_env.py`) now prints a one-line install command for
  each missing tool on the current OS: scoop on Windows, Homebrew on macOS, apt or pacman on
  Linux. `--json` carries the same commands under `install_commands`, plus `platform`.
  / 环境检查发现缺少工具时，会按当前系统给出一行安装命令（Windows 用 scoop、macOS 用
  Homebrew、Linux 用 apt 或 pacman），`--json` 输出中也带有 `install_commands` 和 `platform`。
- The server falls back to `gdb-multiarch` when `arm-none-eabi-gdb` is not on `PATH`
  (Debian and Ubuntu no longer package the latter), and `STM32_GDB_MCP_GDB` names any other
  GDB. A set but unresolvable override is reported as missing rather than silently replaced.
  / 找不到 `arm-none-eabi-gdb` 时自动改用 `gdb-multiarch`（Debian/Ubuntu 已不再打包前者），
  也可用 `STM32_GDB_MCP_GDB` 指定其他 GDB；指定了却找不到时如实报告缺失，不会悄悄换成别的 GDB。

## [0.15.1] - 2026-10-17

### MCP Registry / MCP 注册表 (#68)

- `server.json` describes the server for the official MCP Registry as
  `io.github.Zeraissh/stm32-gdb-mcp` (PyPI package, stdio), and the README carries the
  `mcp-name:` ownership marker the registry checks in the PyPI description. Publish steps
  are in `docs/release.md`. / 新增 `server.json`，以 `io.github.Zeraissh/stm32-gdb-mcp`
  登记到官方 MCP Registry；README 带上 Registry 校验所需的 `mcp-name:` 所有权标记；
  发布步骤见 `docs/release.md`。

### Flashing / 烧录 (#64)

- `flash_firmware` and `flash_and_run` refuse an ELF that GDB's `load` would flash
  incompletely, before any command reaches the target, with the new code
  `elf_layout_unsupported`. Keil ARMCC5 armlink puts the RW initializer bytes inside the
  flash PT_LOAD while the section header names the SRAM run address. BFD then gives that
  section LMA = VMA, so GDB wrote the 96 initializer bytes to SRAM, left that flash range
  unprogrammed, and reported success. The error names the section and its intended flash
  address, and points to `fromelf --bin` plus programming the BIN. GCC's `.data` layout
  (its own PT_LOAD with vaddr in RAM, paddr in flash) is unaffected. /
  `flash_firmware`、`flash_and_run` 在任何命令到达目标前，拒绝 GDB `load` 会烧不完整的
  ELF（新错误码 `elf_layout_unsupported`）。Keil ARMCC5 的 RW 初始化数据会被 GDB 写进
  SRAM 而非 flash，过去却报成功；现在报错并给出段名、应烧地址和 fromelf 转 BIN 的做法。
  GCC 的 `.data` 布局不受影响。

### Session start / 会话启动 (#46, #47)

- A healthy VTREF reading no longer becomes "the board IS powered". On many ST-Link V2
  clones VTREF is the probe's own 3.3 V rail, so it reads the same with the target
  unplugged — measured at 3.21 V with a loose SWD cable, where wiring was the fix. The
  `target_unreachable` hint now reports the measurement and that caveat, and SWD wiring
  stays in `suggested_next_actions`, demoted behind the low-power and stale-process
  causes instead of removed. (#46) /
  VTREF 读数正常不再被说成"板子已上电"：许多 ST-Link V2 克隆探针的 VTREF 接的是探针自身
  3.3 V，不接目标也照样有读数。提示改为如实报告测量值并附上该说明，SWD 接线建议降序保留而非删除。
- `start_debug_session` with explicit `server_args` no longer adopts a GDB server that is
  already listening on the port; it fails with `port_in_use` instead. Adopting silently
  discarded exactly the args the previous error had recommended (connect-under-reset).
  Without explicit `server_args` the adopt behaviour is unchanged. (#47) /
  显式传入 `server_args` 时不再领养端口上已有的 GDB server，而是返回 `port_in_use`：
  领养会悄悄丢弃上一条错误刚建议的参数。未显式传参时行为不变。
- A failed start now checks that the server it spawned really released its port, and
  says so (`server_still_listening`) instead of assuming the teardown worked. (#47) /
  启动失败后会确认自己拉起的 server 已释放端口，未释放时明确报告。

### Hub guidance in the stm32-debug skill / stm32-debug skill 补充 Hub 用法

- `skills/stm32-debug/SKILL.md` gains a "Programmable USB hub" section covering:
  - channel selection (`hub.channel`, per-session `hub.map` labels, `channel_source`);
  - wedged-probe recovery via `recover_session`'s escalation ladder;
  - cold boot and reading `browned_out`;
  - manual power/data cuts and the live-session interlock;
  - flashing one board on a rack with `hub_channel`;
  - power measurement for low-power claims;
  - the shared hub daemon and the dashboard.

  `reference/tool-map.md` gets a matching hub section, and the skill description now names hub work so the skill loads for it. /
  `stm32-debug` skill 新增 Hub 一节，涵盖通道选择、探针卡死恢复、冷启动、手动断电与互锁、机架单板烧录、功耗测量、共享守护进程与看板；工具索引同步补充。
- The server's always-on instructions no longer say the live-session interlock sees only the calling session; with the shared hub daemon it covers every server on the rack. /
  服务器常驻说明修正：共享守护进程模式下，互锁会检查机架上所有服务器的会话。

## [0.15.0] - 2026-10-12

### Per-channel hub write locks and discovery leases / Hub 按通道加锁与 discover 租约

- The hub daemon's single write lock is replaced by per-channel locks
  (`hub_locks.ChannelLocks`): writes on different channels run concurrently — two 8 s
  power cycles on CH1 and CH3 now take 8 s, not 16 — while writes on the same channel
  still queue. Exclusive isolation and hub-port changes lock the whole rack. Waiting is
  FIFO among conflicting requests, so a rack-wide request is not starved by later
  single-channel writes. / 守护进程的全局写锁改为按通道加锁：不同通道并行，同通道排队；
  exclusive 与换端口锁整个机架；冲突请求先来先得，不会饿死。
- `hub(action=discover)` holds a rack-wide **lease** for its whole run; only the thread
  that took it may write through it, everyone else queues and is refused after
  `max_wait_sec`. Leases expire (TTL) and are dropped when their holder's PID dies. /
  `discover` 运行期间持有全机架租约，其他写操作排队、超时拒绝；租约有 TTL，持有者进程消失即释放。
- Guard mode and audit attribution are now thread-local (`HubPowerGuard.acting_as`)
  instead of a swap of the shared guard, which concurrent writes would have leaked
  between servers. A restore that cannot get its channel in time keeps the debt
  (`deferred`) instead of dropping it. Vendor sampling during a power cycle and
  `measure` now take the manager lock like every other round-trip. The dashboard shows
  every write in flight per channel. Daemon protocol bumped to 3. /
  guard 模式与审计归属改为线程局部；恢复拿不到通道时保留待恢复记录；采样读也走管理器锁；
  看板按通道显示正在执行的操作。守护进程协议升至 3。

### Cross-server hub interlock / 跨服务器的 Hub 互锁

- Every MCP server registers its sessions that have a `hub` block with the hub daemon —
  synchronously after each tool call, plus a 2 s heartbeat — so a cut on a channel where
  **any** server has a live GDB server needs `confirm=true` regardless of guard mode, and
  the refusal names the session and server. Exclusive isolation judges each neighbour on
  its own; `hub(action=discover)` refuses while any server is live. Closes the documented
  "only sees the calling session" gap for daemon mode. /
  每个服务器向守护进程登记带 `hub` 配置的会话；任一服务器在该通道有活跃 GDB 时，断电/断数据
  都需要 `confirm=true`，并指出是谁。补上了“只看调用方会话”的已知缺口（守护进程模式）。
- A switch on one server now invalidates every server's `detect_probe` cache (a daemon-wide
  switch counter checked before serving the cache). /
  一台服务器的切换会让所有服务器的 `detect_probe` 缓存失效。
- Writes wait at most 30 s (`max_wait_sec`) behind another server's write and are then
  refused, naming the holder, rather than run late; a write that waited reports
  `queued_ms`. The dashboard shows every server's sessions, heartbeats and the write in
  progress. / 写操作最多排队 30 秒，超时拒绝并指出占用者；看板显示所有服务器的会话、心跳及
  正在执行的写操作。
- Daemon protocol bumped to 2: stop a daemon left from an older install
  (`python -m mcp_server.hub_daemon stop`). / 守护进程协议升至 2，旧版守护进程需先停止。

### Shared hub daemon for multi-server racks / 多 MCP 服务器共享的 Hub 守护进程

- With several MCP servers on one rack (one IDE window per board), the first one to touch
  the hub used to lock the others out. The first hub call now spawns a **hub daemon**
  (`python -m mcp_server.hub_daemon`) that owns the hub; every server forwards to it
  through `RemoteHubManager`, which keeps `HubManager`'s surface so every hub tool,
  `reset_target(strategy="cold")` and the recovery ladder work unchanged. Reads are
  shared; writes go through one daemon-wide lock; each write carries its caller's guard
  mode; audit entries name the server; what a server switched off is restored when it
  exits or its PID disappears; the dashboard moves into the daemon and lists the
  connected servers. `STM32_GDB_MCP_HUB_MODE=auto|daemon|local` selects (default auto,
  falling back to in-process when the extra is absent or the daemon cannot start).
  Loopback only, token-authenticated writes. On Windows the job object now allows a
  child that explicitly requests breakaway, so the daemon outlives the server that
  spawned it. /
  多个 MCP 服务器共用一个 Hub 时，第一次调用 hub 会拉起守护进程独占 Hub，各服务器通过
  `RemoteHubManager` 转发调用（接口与 `HubManager` 一致，上层工具无需改动）。读共享、写串行、
  guard 模式随调用方、审计记录调用方、服务器退出或进程消失时恢复其断开的通道，看板随守护进程
  显示所有已连接的服务器。由 `STM32_GDB_MCP_HUB_MODE` 选择模式。

### Hub dashboard / Hub 数据看板

- New `hub(action=dashboard)` serves a **read-only live web page** on `127.0.0.1`
  (default port 8765) and returns its URL: every port's power / data-line state,
  live voltage, current and power with a 1/5/15-minute history (power-off spans
  shaded), which debug session sits on which channel and whether its GDB server is
  live, and a timeline of hub actions from the guard's audit trail. One sampler
  thread inside the MCP server reads the shared `HubManager`, so the page never
  fights the agent for the hub's exclusive control port; `state=off` stops it and
  hands the port back. `python -m mcp_server.hub_dashboard --config bench_hub.yaml`
  runs it standalone when no MCP server is up. /
  新增 `hub(action=dashboard)`：在 `127.0.0.1` 上提供只读实时网页，展示各端口电源/数据线
  状态、电压电流功率及历史曲线（断电区间灰色标出）、会话与通道的对应关系及 GDB 是否运行、
  hub 操作时间线。采样在 MCP 进程内进行，与智能体共享同一 Hub 连接，不会争抢独占控制口；
  `state=off` 停止并释放端口。无 MCP 服务器时可用 `python -m mcp_server.hub_dashboard` 独立运行。

### Physical-first pin resolution / 物理事实优先的引脚解析

- The capability DB now carries a **package-pin position map** (per RefName, from
  ST's official pin data), and a new resolver layers evidence honestly: physical
  position fills `port_pin`, AF candidates corroborate or hint `function`
  (`name+db` / `db_hint` / `name_only` / `package_position` source tags), and
  `validate_board` detects debug/reset pins physically — nets named `U2TX` or
  `SW_CLK` resolve correctly without touching the name table. Verified against a
  real STM32L151 board (143 components): `no_debug_pins` false positives gone. /
  能力库新增封装管脚位置映射，解析按证据强度分层，调试/复位检测改走物理真值；
  已在真实 STM32L151 板卡上验证。

### Import netlists from Altium, OrCAD, and CSV pin-maps / 网表导入支持 Altium、OrCAD 与 CSV

- `import_netlist` gains three formats alongside KiCad: **Altium/Protel `.NET`**,
  **Cadence/OrCAD `pstxnet.dat`**, and a **generic CSV pin-map**, all autodetected
  (explicit `format=altium|orcad|csv` also accepted). The BoardDescription contract
  is unchanged, so `describe_board` / `validate_board` / framework planning work as-is. /
  三种格式全部支持自动探测，BoardDescription 契约不变，下游工具无需改动。
- Honest degradation, as everywhere else: Protel `.NET` has no pinfunction and
  `pstxnet.dat` has no part values, so `port_pin` / MCU detection degrade to
  `None` + a warning — never a guess. / 缺失数据降级为 `None` 加警告，绝不猜测。
- Real Altium exports are UTF-8 **with BOM**; detection and file loading now
  tolerate it (verified against a real 143-component / 145-net export). /
  真实 Altium 导出文件带 UTF-8 BOM，探测与文件加载均已兼容（已用真实 143 元件 / 145 网络文件验证）。

## [0.14.0] - 2026-08-15

### "Flash the new firmware on CH4" is one call / 一句话烧录变成一次调用

- **`flash_and_run` can bring up its own session, pinned to one probe.**
  `flash_and_run(file_path=..., hub_channel=4)` starts a session on that channel's probe
  (via the `usb_location` recorded in `hub.map`) and flashes through it. It was two calls,
  and before USB-position pinning it was four -- isolate the bench, start, flash, put the
  bench back -- because the session could not say which probe it wanted. /
  `flash_and_run` 现在可在无会话时自行起一个并绑定到指定通道的探针；此前需要两步，
  更早需要四步（隔离→起会话→烧录→恢复）。
- **Extended rather than added.** `flash_and_run` already existed and is already in
  `CORE_TOOLS`, so compact mode shows it and the advertised tool count is unchanged. /
  扩展既有工具而非新增，工具面数量不变。
- A **live session is reused** rather than a second one started behind the caller's back; a
  **failed start does not fall through to flashing** (on a multi-probe bench that is how the
  wrong board gets written); a **failed flash does not tear the session down**, because a
  running OpenOCD is what an agent needs in order to find out why -- killing it would destroy
  the evidence to make the call look tidy. /
  已有会话直接复用；起会话失败则不烧录；烧录失败不拆会话，那是排查依据。
- Verified end to end on the bench, 7/7, with **all three probes visible throughout** -- which
  is the point: `start_debug_session` would previously have refused with `multiple_probes` and
  required isolating the other boards. One call, 9.6 s, four data lines untouched. /
  已在真机端到端验证：三个探针全程可见、四条数据线全程连接，一次调用 9.6 秒完成。

## [0.13.0] - 2026-08-14

### Select a probe by USB position instead of isolating the bench / 用 USB 位置选探针，不必隔离台架

- **Answers "why can't two OpenOCDs each drive a different ST-Link" -- they can.** OpenOCD's
  `adapter usb location <bus>-<port>` selects by physical position and needs no serial number,
  which is exactly what clone ST-Links lack. `start_debug_session` gains `usb_location` and
  `hub_channel`, the latter looking up `hub.map[N].usb_location`. Two sessions can now debug
  two boards at once, and nobody gets disconnected. /
  OpenOCD 本就支持按物理 USB 位置选探针，无需序列号——正是克隆 ST-Link 缺的东西。
- Verified on hardware, not inferred: cutting each hub channel's data line and seeing which
  location vanished gives CH1→1-1.1, CH3→1-1.3, CH4→1-1.4 (3/3), and two pinned instances
  coexist. Isolation was only ever a workaround for this server not telling OpenOCD which
  probe to take. **No location is ever guessed** -- the prefix is the hub's own position on
  the bus and cannot be derived from a channel number. / 已在硬件上逐通道验证；绝不猜测位置。

### A one-sentence flash no longer costs minutes / 一句话烧录不再耗时数分钟

- **`detect_probe` is cached for 3 s.** It costs 7.8-8.5 s on EVERY call (it spawns PowerShell
  and walks the USB device tree), and a flash flow made three of them -- ~24 s of ~32 s of
  tool time. Any hub switch invalidates it, which is a correctness requirement rather than
  tidiness: `detect_probe` is how a caller confirms an isolation took effect. /
  `detect_probe` 每次调用都要 7.8-8.5 秒且无缓存；现在缓存 3 秒，任何 hub 切换都会作废它。
- **`multiple_probes` now says how to fix itself.** It said "select one" without saying how, so
  the agent went to read the skill docs -- a round trip per attempt. It now names the calls,
  leads with location pinning, and states isolation's real cost. /
  该报错此前不给解法，agent 只能去翻文档。

### Isolation, where it is still used, is honest about what it did / 隔离现在如实汇报

- **It went around the guard entirely.** The neighbour loop talked to the backend directly, so
  every channel it disconnected got no guard decision, no audit entry, no lock and no cache
  invalidation -- an isolation could cut the USB link under ANOTHER session's live GDB server
  with no confirm and no record. It now routes through the same path as any other switch. /
  隔离切断其他通道时完全绕过守卫与审计，可在别的会话运行时断其链路且不留记录。
- **A partial isolation reported success.** A neighbour the hub would not switch was skipped
  silently, leaving more than one probe enumerated for auto-select to choose from -- the exact
  outcome isolating exists to prevent. Now `hub_isolation_incomplete`. And `dry_run` skipped
  the whole exclusive leg while returning ok, so a caller could start a session on an
  un-isolated rack. / 部分隔离被当作成功；dry_run 下整段被跳过却返回成功。
- **A data line this process switched off is put back on shutdown**, as power already was.
  `exclusive=true` takes every other board off the bus, and nothing remembered to reconnect
  them -- observed on this bench, where two boards sat disconnected long after the run that
  isolated a third. A dark board is at least visible; one silently off the bus looks like a
  broken cable. / 被本进程断开的数据线现在会在退出时恢复，与电源一致。

## [0.12.0] - 2026-08-12

The v0.11.0 lockdown denies target writes through GDB. These close the two write
paths that lockdown does not cover, because they are the server's OWN write paths --
the ones that legitimately lift the guard. / 以下两条修复的是服务器自身的写路径，
即那些本就有权解锁的路径，锁定管不到它们。

### BEHAVIOUR CHANGE: two calls that used to succeed can now be refused / 行为变更

- **`typed_memory(action=write)` can now fail with `address_unresolved`.** It resolves
  its address before writing so the protected-region policy applies, and refuses rather
  than write somewhere the policy was never asked about. A plain hex literal is
  unaffected; a symbolic address costs one extra GDB evaluation. /
  `typed_memory(action=write)` 现在会先解析地址再写，无法解析则拒绝；十六进制字面量不受影响。
- **`read_cycle_counter` and `sample_pc` are no longer advertised as read-only.** They
  write `DEMCR.TRCENA`, and GDB cannot write it while the core runs, so they halt a
  running target. Their `readOnlyHint` is now `false` — an annotation describes the TOOL,
  and the client suppresses its prompt on that annotation for a direct call no
  per-argument gate ever sees. `call_read` still admits the form that provably only
  reads (`enable=false`), so a profiling run against an already-enabled DWT stays
  prompt-free; the refusal for the other form names that escape instead of claiming the
  tool is not read-only. / 这两个工具不再被标注为只读：标注描述的是**工具**，而客户端正是
  据此免去提示的；`call_read` 仍接受可证明只读的 `enable=false` 形式。

### Two write paths the lockdown does not cover / 锁定覆盖不到的两条写路径

- **`typed_memory(action=write)` never consulted `MemoryWriteGuard`.** A two-line
  passthrough, so it wrote the IWDG key register `write_memory` refuses — the same
  `DEFAULT_PROTECTED_REGIONS` entry — with no audit entry. The defect was not "typed
  writes are unguarded" in the abstract: the **same address got two different answers**
  depending on which tool you reached for. A literal-only check would have been a bypass
  rather than a guard, because `(char *)0x40003000` sails past `int(address, 0)`. /
  同一地址在两个写工具下得到不同答案；只查字面量等于没查。
- **An argument could smuggle a write past `call_read`.** The gate is now per-argument,
  and the all-actions-read shortcut checks those guards too — `read_registers` maps
  `core`/`fault`/`cycle`, all read-only, so it used to return the family name without
  ever looking at the arguments. / 门禁改为按参数判定，并堵住了"全只读族"的捷径。

### Three defects from the same audit / 同一次审计发现的三个缺陷

- **A non-object `args` escaped as a crash.** `call_read(tool=..., args="oops")` raised
  `AttributeError` *out of* `handle_call_tool`, so the client saw a protocol-level
  failure where every other bad input gets a structured error. `call` had it too. /
  非对象 `args` 会抛出未捕获异常而非结构化错误。
- **`DebugProfileStore` shared its dicts with callers, in both directions.** `get()`
  shallow-copied, so editing the profile you just read edited the profile; `update()`
  stored the caller's dict by reference. The state that matters is `hub.map` — it decides
  which channel gets power cut. / 存储与调用方双向共享字典，而 `hub.map` 决定给哪个通道断电。
- **`reset_target`'s cold path blamed the map for every missing binding**, including a
  pinned channel with an unreachable hub — sending the user to re-run discovery against a
  map that was already correct. / 报错把用户指向错误方向。

### Verified on hardware / 硬件验证

The v0.11.0 lockdown was exercised end to end on real STM32L151 targets: 20 checks with
no flash write (reads work, expression writes refused including the parenthesised escape,
a permitted RAM write through the window with the guard restored, the DWT enable,
symbols/breakpoint/step), and 11 more covering **a real flash under the lockdown** —
which settles the two claims only a flash can: no false failure from the entry-point `P`
packet, and no half-erased first block, with `compare-sections` clean afterwards. /
锁定已在真实 STM32L151 上完整验证：20 项非破坏性检查 + 11 项真实烧录检查。

### The hub control port is handed back after an idle period / 空闲后交还 Hub 控制口

- **One session could lock every other one out of the bench.** The vendor library holds a
  cross-process lock on the hub's USB-CDC control port; this manager connected lazily and
  then cached the connection forever; and `close()` was wired only into process shutdown,
  reachable from no tool. So a session that merely ran `hub(action=describe)` held the hub
  until its process exited. Reproduced from a second process:
  `PortBusyError: Port COM7 is already in use by another process`. The port is now released
  after 30 s of no hub traffic, and the next call reconnects transparently because
  connecting was always lazy. /
  厂商库对控制口有跨进程锁，而连接是懒建立后永久缓存的，`close()` 又只挂在进程退出路径上且无
  工具可触发——于是一个会话会独占 hub 直到其进程结束。现在 30 秒无操作即交还，下次调用自动重连。
- **It never releases while this process owes a channel its power back**, because `close()`
  restores power only while connected — dropping the link then would leave a board dark
  with nothing able to put it back. And it never touches power itself: an idle disconnect
  is not a shutdown, and re-powering would silently undo a deliberate
  `hub(action=power, state="off")`. /
  欠着供电恢复时绝不释放，且空闲断开绝不改动电源状态。

## [0.11.0] - 2026-08-12

Three routes out of a "read-only" tool, found by auditing what `call_read` forwards
without an approval prompt. They are one attack surface with three entrances; closing
any one alone would not have been enough. /
本次修复三条从"只读"工具逃逸的路径——它们是同一攻击面的三个入口，只堵其一都不够。

### BREAKING: the server refuses to start without the target-write lockdown / 破坏性变更

`start_gdb` now applies `set may-write-memory off`, `may-write-registers off` and
`may-call-functions off`, and **raises** if GDB will not honour them (needs GNU gdb 7.2+).
Unlike the mi-async and charset settings, which degrade on purpose, a failure here is the
security property going missing while the server reports itself guarded. /
`start_gdb` 现在会施加三个写权限开关，GDB 不支持则**拒绝启动**（需 GNU gdb 7.2+）。

### Host command execution through a caller string / 通过调用方字符串执行主机命令

- **Newline injection.** pygdbmi writes the command verbatim plus one newline, so an
  embedded newline split one command into two and GDB ran the remainder as a fresh CLI
  line — and GDB's CLI has `shell`. Verified against arm-none-eabi-gdb 15.2.90: a
  `location` of `main\nshell echo ... > f` spawned a host process and wrote the file.
  Now refused in `execute_command`, where every caller string this class interpolates
  converges — a per-tool wrapper would already have missed the `tpiu_name` interpolated
  into a `monitor` command. /
  换行注入：一条命令被劈成两条，后半段被当作新的 CLI 行执行，而 GDB 有 `shell`。
- **`$_shell`.** A GDB convenience *function*, so it runs inside an ordinary expression —
  no newline, and none of the `may-write-*` switches restrict it. Confirmed with all three
  off: GDB reached its shell machinery and returned the child's exit status. Refused by
  name; the `$_` namespace is deliberately NOT banned wholesale, because `$_CHIPNAME.tpiu`
  is an OpenOCD variable this server legitimately sends. /
  `$_shell` 是便利函数，运行在普通表达式内，三个开关都管不到它。按名封禁，未一刀切。

### Target writes through a "read-only" expression / 通过"只读"表达式写目标

- `read_variable(name="*(unsigned int *)0x40003000 = 0x5555")` wrote the IWDG key register
  — a region `MemoryWriteGuard` exists to protect — through a tool annotated
  `readOnlyHint=True`, with no audit entry. Lexical filtering was rejected because it
  loses: `sizeof(1) + (g = 888)` and `x/2i main + 0*(g = 1010)` both land the assignment.
  GDB's switches refuse inside its target layer *before a packet exists* — measured against
  an RSP stub, the wire log holds only read packets. /
  只读工具可写 IWDG 键寄存器且不留审计；词法过滤会被括号绕过，故改用 GDB 自身开关。
- **Verified on hardware**, because a target-less GDB answers "No registers." and proves
  nothing: on a live STM32L151, `$pc = 0` → `Writing to registers is not allowed (regno 15)`
  while `$pc`, `$sp` and flash reads all still work. /
  已在真机验证：写被拒、读照常。
- Legitimate writes lift the guard through a scoped window that asserts the lift landed
  **before** anything is erased — GDB delivers `vFlashErase` and only then consults the
  permission, so a download meeting the guard mid-flight would leave the first flash block
  erased and unprogrammed. Flashing lifts registers too: GDB sets the PC to the entry point
  with a P packet after the last `vFlashWrite`, so otherwise a *successful* flash reports a
  false failure. `may-call-functions` has no lift path at all — nothing here calls a target
  function, so the one side effect that RESUMES the core stays closed. /
  合法写入通过受控窗口解锁，并在擦除前断言生效；烧录同时需要寄存器权限；
  `may-call-functions` 永不解锁。

## [0.10.1] - 2026-08-12

### Two traps found while proving a cold boot on real hardware / 真机验证冷启动时踩到的两个坑

- **`read_memory` now returns `value_le`.** Cortex-M is little-endian, so a peripheral
  register arrives least-significant-byte first: RCC_CSR = `0x0C000000` reads back as
  `"0000000c"`. Reversing that by hand is where bit positions get misread, and on RCC_CSR
  that is the difference between "a sticky reset flag cleared" — a proven power cycle — and
  "nothing happened". Only 1/2/4/8-byte reads get the field; for any other length a single
  scalar would be an invented reading, so it is absent rather than guessed, and `bytes`
  still carries the raw order. /
  `read_memory` 新增 `value_le`：Cortex-M 是小端，外设寄存器按字节读回时最低字节在前，手工翻转
  正是位序被读错的地方。仅 1/2/4/8 字节的读取会附带该字段。
- **`strategy="software"` now warns that RCC_CSR will not record it.** It issues
  `soft_reset_halt`, which resets the core through the debug unit without asserting
  SYSRESETREQ — so the sticky reset flags never move. That silently breaks the standard
  cold-boot proof, which is "a warm reset sets SFTRST, then a real power cut clears it
  again": measured on an STM32L151, `software` left RCC_CSR at `0x0C000000` while `default`
  moved it to `0x1C000000`, so the cold reset that follows looks like it did nothing. The
  warning fires only where `soft_reset_halt` is actually used — stlink and jlink map
  `software` onto `monitor reset halt`, where the claim would be false. /
  `strategy="software"` 现在会提示 RCC_CSR 不会记录该复位：`soft_reset_halt` 经调试单元复位、
  不触发 SYSRESETREQ，粘滞标志不动，会让随后的冷启动看起来毫无效果。该提示只在真正使用
  `soft_reset_halt` 的组合下出现。

## [0.10.0] - 2026-08-12

### `mcp_info`: which build is actually serving you / `mcp_info`：到底是哪个构建在服务

- **Nothing reported the running server's identity.** `mcp_version()` existed but only
  `report_issue` called it — i.e. the version was reachable only by filing a GitHub issue.
  Diagnosing "why is the tool I expect missing?" meant reading the client's plugin manifest
  off disk and comparing commit shas, and it cost two wasted session restarts before the
  cause (a version-keyed plugin cache still serving old source) was found. /
  此前没有任何工具能报出正在运行的服务器身份，只能去磁盘上翻客户端插件清单。
- **New `mcp_info`** returns `version`, `commit`, `install_root` and `compact_mode`. It needs
  no debug session, no probe and no target — which matters, because it gets called precisely
  when nothing is connected. It is in `CORE_TOOLS`, so compact mode (itself the leading
  explanation for a missing tool) cannot hide it, and it is read-only, so `call_read` reaches
  it without a prompt. `tool_help` and `self_check` now carry the same block. /
  新增 `mcp_info`，无需会话/探针/目标即可调用；已列入 `CORE_TOOLS` 且为只读，
  `tool_help` 与 `self_check` 也一并携带该信息。
- **Two tool counts, not one.** `tools_advertised` is what the client can actually see;
  `tools_in_catalog` is the full surface, still reachable through `call`/`tool_help`. They
  differ in compact mode, and reporting the catalog size as "advertised" would answer "why
  can't I see my tool?" with a number that contradicts the client's own tool list — the exact
  kind of true-sounding wrong number this tool exists to eliminate. /
  `tools_advertised` 是客户端实际可见的数量，`tools_in_catalog` 是完整工具面；两者在 compact
  模式下不同，把后者当成前者上报，会给出与客户端所见相矛盾的数字。
- **`mcp_version()` no longer reports an unrelated repository.** It shelled out to
  `git -C <root>` without checking `<root>/.git` exists, so a wheel under `site-packages`
  let git walk upward and report some other checkout's HEAD as this server's version.
  `server_info()` also separates the release version from the commit, which the single
  ambiguous string could not. / 修复：未确认 `.git` 存在就调用 `git -C`，装成 wheel 时会把
  无关仓库的 HEAD 当成本服务器版本；并将发布版本与 commit 分开报告。

### call_read now judges the action, not the tool / call_read 现在按 action 判定，而非按工具

- **`call_read(tool="debug_profile", args={"action":"get"})` was refused** with `not_read_only`,
  and so was `hub(action=describe)` — which the server itself recommends as the next step from
  `hub(action=discover)`. The gate tested the tool NAME, and an action-dispatched family is not
  read-only as a whole: `debug_profile` mixes `get` with `set`. Agents therefore fell back to
  `call`, the approval-prompting path, for operations that can never need approval. The gate now
  resolves the discriminator first and judges the tool the action lands on. /
  该门禁只看工具名，而 action 分发的工具族整体并非只读，于是纯读操作被迫改走会弹出授权提示的
  `call`。现在先解析 action，再判定它实际落到的工具。
- Newly reachable without a prompt: `debug_profile(action=get)`, `debug_config(action=validate)`,
  `breakpoint(action=list)`, `timeouts(action=get)`, `write_guard(action=audit)`,
  `typed_memory(action=read)`, `session_diagnostics(what=events|server_logs)`,
  `hub(action=describe|measure)`. /
  新增免提示可达的调用如上。
- **`debug_config(action=validate)` never touched anything**: it validates the caller's own dict —
  no session, no file, no hardware — yet it was on the write side of the gate. /
  `validate_debug_config` 只校验调用方自己传入的字典，却被划到写入侧。
- **Fails closed.** An unknown or missing action, and every family whose actions all write, are
  still refused; a refusal now names the actions that would have been accepted. `self_check`
  stays on the write side — it really does halt the core. /
  保持“失败即拒绝”：未知/缺失的 action 一律拒绝；`self_check` 仍在写入侧，因为它确实会暂停内核。

### `debug_profile(action=set)`: a nested block was replaced, not merged / 嵌套块被静默整块替换

- **The description promised a merge the code did not do.** `set` merged at the TOP LEVEL
  only — a nested block was assigned straight over the stored one — so
  `debug_profile(action=set, hub={map: {3: {label: TC}}})` after
  `hub(action=discover, apply=true)` destroyed the per-channel `serial`/`key` identity
  discovery had just written, and for a serial-less probe that key is the ONLY identity it
  has, so the channel silently stopped resolving. The description now says exactly what
  happens, and `merge=true` deep-merges nested blocks for the caller who only wants to add
  one key. / 描述承诺“合并”，实现却只在顶层合并：嵌套块是整块赋值，因此在 discovery 之后再设
  置一个 label，会把刚写入的通道身份全部丢弃（无序列号探针只有该 key 可用，通道会静默失效）。
  现在描述与实现一致，并新增 `merge=true` 对嵌套块做深度合并。
- **Replace stays the default on purpose.** It is the only way to REMOVE a stale `hub.map`
  entry, and a stale entry is not cosmetic: channel selection takes the first entry whose
  serial matches, so a leftover one cuts power to the wrong board. `debug_config(action=load)`
  keeps replacing for the same reason — re-loading a rack config after re-cabling must not
  accumulate the previous rig's channels. / 默认仍是替换：这是删除过期 `hub.map` 条目的唯一
  方式，而过期条目会让通道选择命中并断电到错误的板子；`debug_config(action=load)` 同理保持替
  换语义，重新加载机架配置不应累积上一套接线。

### "hub channel unmapped" pointed at the wrong fix / “通道未映射”给错了修复建议

- **One message covered three different causes and offered the remedy for none of them.**
  It said "no channel given, none in the debug profile, and no hub.map entry matches this
  session" and then suggested pinning `hub.channel` — which, for the cause seen on a real
  rack (the config was loaded into the DEFAULT session, never into session `"TC"`), teaches
  the user to hard-code a channel per session and bypass `hub.map` entirely. The correct
  remedy was `debug_config(action=load, path=..., session="TC")`. /
  一条报错混合了三种不同原因，给出的修复建议对其中两种都是错的。
- **Each case now gets its own message and its own `suggested_next_actions`**: an empty
  per-session profile (a load that never happened), a profile with no `hub` block, a hub
  block with neither channel nor map, a label miss, and a serial miss. The label case names
  the labels that ARE defined and the session id that was tried, so it is a one-line
  diagnosis instead of a guessing game. The error code stays `hub_unavailable`. /
  现在按可区分的具体原因分别给出报错与后续建议；label 不匹配时会列出配置中已有的 label
  和本次实际使用的会话名。错误码仍为 `hub_unavailable`。
- `reset_target(strategy="cold")` said the same thing and now names the per-session load too. /
  `reset_target(strategy="cold")` 的同类报错也一并修正。

### The unmapped-channel message named someone else's board / 报错点名了别人的板子

- The label-miss branch ended with `Start this board's session under its label
  (session="<label>")`, filled in with `sorted(labels)[0]` — the alphabetically first label
  in the whole rack. Nothing in that code can see which channel the caller's board is on, so
  on the shipped 4-board example it advises binding to channel 1 regardless. Acting on it
  selects, and power-cycles, whichever board owns that label — the same wrong-board hazard
  the rest of this work exists to remove. It now names every candidate and says plainly that
  picking is the human's call, and why. /
  label 不匹配的报错原本会填入按字母序第一个 label 并让你照着用，而该代码根本不知道你的板子
  在哪个通道——照做会选中并断电到别人的板子。现在只列出全部候选，并说明为何必须由人来选。

### Docs: the hub power interlock was overstated / 文档：Hub 断电联锁的表述过强

- README, `rack_hub.yaml` and the runtime `SERVER_INSTRUCTIONS` all claimed that cutting power
  to a port with a live GDB server *always* requires `confirm=true`. It does not:
  `reset_target(strategy="cold")` and `recover_session`'s escalation ladder pass `confirm`
  themselves, because naming a tool whose whole purpose is removing power IS the confirmation,
  and both stop the session before the cut. The design is deliberate; the docs asserted an
  absolute it does not have, and a safety doc that overstates erodes trust in every other
  safety claim. Now stated exactly, with the exception and why it is safe. /
  文档声称有活跃 GDB 服务时**永远**需要 `confirm=true`，实际存在一处刻意设计的例外；安全文档
  说过头会连带削弱其他安全承诺的可信度，现按实际规则准确表述并说明该例外为何是安全的。

### Docs: how a rack channel actually gets selected / 文档：机架通道到底如何被选中

- **`label` is matched against the debug session name, exactly.** Nothing said so. It reads
  like a free-form nickname, and for a **serial-less probe** it is the only way to select a
  channel at all — `hub(action=discover, apply=true)` keys those by USB port, which
  identifies a channel but cannot select one. Documented in the README, `docs/hil-validation.md`,
  and `examples/configs/rack_hub.yaml`. /
  **`label` 是与调试会话名精确比对的**，此前完全没有文档说明。
- **The debug profile is per-session.** Loading a rack config into one session leaves the map
  invisible to the next, and the hub call then fails `hub_unavailable: hub channel unmapped`
  — which reads like a broken map rather than a per-session load that never happened. It is
  also in-memory only, so it must be re-loaded after every server restart. /
  **调试 profile 按会话隔离**，且是纯内存的，服务器重启后需重新加载。
- Both were found by driving a real two-board rack; the failure surfaces only when a *second*
  session is used, which no single-board walkthrough reaches. `channel_source: "map_label"` is
  now called out as the field to check instead of assuming the right port was chosen. /
  两者均在真实双板机架上发现——只有用到*第二个*会话时才会暴露。

## [0.9.0] - 2026-08-11

### sample_pc: usable by default, and no longer invents hot spots / 修复 PC 采样

- **The default could never work.** Profiling needs a RUNNING core, but the DWT enable
  writes DEMCR, and GDB refuses a memory write while the target runs — so the sequence the
  tool's own description recommends (resume, then `sample_pc`) always failed with "Cannot
  execute this command while the target is running". It now reads DEMCR first (reads are
  allowed), and only when TRCENA is genuinely unset does it halt briefly, write, and resume
  — so an already-enabled target is never perturbed, keeping the "non-intrusive" claim true.
  采样需要核心在运行，而使能位的写入在运行时会被 GDB 拒绝，因此工具自己文档推荐的顺序必然失败。
  现在先读 DEMCR，只有确实没使能时才短暂暂停、写入、再恢复；已使能的目标完全不被打扰。
- **Zeros were sold as a 100% hot spot at address `0x00000000`.** `DWT_PCSR` reads 0 when
  nothing is sampleable, and `build_pc_profile` only rejected `0xFFFFFFFF`, so 48 zero reads
  became a symbolized histogram claiming the firmware executes at the vector table. Both
  architecturally impossible values are now rejected and counted as `zero_samples`. A sample
  set that is entirely ONE real address is deliberately still accepted — that is the
  signature of a tight loop or a `b .` park, which is exactly what this profiler is for.
  `DWT_PCSR` 在无法采样时读回 0，而聚合逻辑只排除了 `0xFFFFFFFF`，于是 48 个 0 被符号化成
  "100% 热点在地址 0"。现在两个不可能值都被排除；而全部落在**同一个真实地址**仍然接受——那正是
  紧循环/`b .` 卡死的特征，也正是这个 profiler 的用途。
- Measured while fixing it, and now reported instead of guessed at: on OpenOCD + ST-Link +
  STM32L1 **every** memory read returns `0x00000000` while the core runs — DEMCR included,
  though it reads `0x01000000` the instant the core halts. PC sampling is therefore
  unavailable on that link, and with the trace unit verified enabled the tool says so and
  points at breakpoints/halt-and-inspect, rather than blaming the trace unit and sending the
  caller in circles.
  修复过程中实测：在 OpenOCD + ST-Link + STM32L1 上，核心运行时**所有**内存读都返回 0（包括
  DEMCR，而核心一停它就读回 0x01000000）。因此该链路上 PC 采样根本不可用；在已确认使能的情况下
  工具会直说这一点并建议改用断点/暂停检查，而不是让人反复去"开启 trace 单元"。

### Memory writes / 内存写入

- `write_memory` / `write_typed_memory` no longer need a symbol table for a numeric
  write. The old implementation built `set {uint32_t}<address> = <value>`, and
  `uint32_t` is a typedef GDB can only resolve from a loaded ELF — so on a bare board
  every raw poke failed with `No symbol table is loaded.  Use the "file" command.`
  while `read_memory` on the very same address worked. That made the symbol-free case
  the one case that could not work: clearing RCC_CSR RMVF, setting a DBGMCU freeze bit,
  unlocking a peripheral. Numeric values now go out as raw bytes via
  `-data-write-memory-bytes`, mirroring how reads already use
  `-data-read-memory-bytes`, with no expression evaluation involved. A symbolic value
  (`g_seed + 1`, `sizeof(cfg)`) genuinely needs symbols and still routes through GDB's
  evaluator. The DWT enable writes behind `read_cycle_counter` / `sample_pc` poke fixed
  addresses through the same helper, so they stop requiring an ELF too. Guard policy
  and the write audit log are unchanged. /
  `write_memory` / `write_typed_memory` 写入数值时不再需要符号表。旧实现拼的是
  `set {uint32_t}<address> = <value>`，而 `uint32_t` 是 GDB 只能从已加载 ELF 中解析的
  typedef——于是裸板上每次裸写都会失败并报 `No symbol table is loaded.`，而对同一地址的
  `read_memory` 却正常。这恰恰让本就无需符号的场景成了唯一不可用的场景：清 RCC_CSR RMVF、
  设置 DBGMCU freeze 位、解锁外设。现在数值写入经 `-data-write-memory-bytes` 以原始字节
  下发，与读路径已在用的 `-data-read-memory-bytes` 对称，完全不经表达式求值；符号化取值
  （`g_seed + 1`、`sizeof(cfg)`）确实需要符号，仍走 GDB 求值器。`read_cycle_counter` /
  `sample_pc` 背后的 DWT 使能写入走同一个函数，因此也不再需要 ELF。写入护栏策略与审计日志
  行为不变。
### Symbols are no longer declared meaningless on healthy boards / 不再对正常板子宣告符号无效

- `load_symbols` cried wolf on essentially every running target. The consistency check ran
  bare `compare-sections`, which includes writable sections — and a writable section holds
  the ELF's INITIAL values, so the moment firmware runs and writes to its own variables it
  differs from the file. Measured on hardware whose flash was byte-identical to the loaded
  ELF: `ER_IROM1 matched` / `RW_IRAM1 MIS-MATCHED!`, while `compare-sections -r` was clean.
  一致性检查用的是裸 `compare-sections`，它会比较可写段；而可写段存的是 ELF 里的**初始值**，
  固件一旦运行、写过自己的变量，就必然与文件不同。实测：代码段完全匹配，只有 RAM 段不匹配。
- The consequence was the mirror image of a false success: a false FAILURE that told users
  "Values read through these symbols WILL BE MEANINGLESS" and advised `flash_firmware` —
  recommending a destructive action on the basis of a non-problem, which on a production or
  wafer board is actively dangerous. The symbols were perfectly valid throughout;
  `resolve_address`, `read_call_stack` and a symbolized PC profile all returned correct
  results.
  后果是"假成功"的镜像——**假失败**：告诉用户符号无效，并建议重新烧录固件，也就是基于一个
  不存在的问题去推荐破坏性操作；在生产板/晶圆板上这相当危险。
- `compare_sections_report` now takes `read_only` (default true) and passes `-r`, which is
  the correct and complete question for "do these symbols describe the firmware on this
  target". The report carries `scope`, and `load_symbols` reports `compared_sections`, so
  it is never ambiguous which question was answered. A GDB too old for `-r` falls back to
  the full comparison rather than losing the check, and says so.
- `verify_flash` gets the same default, for the reason its own name gives: writable
  sections live in RAM and say nothing about flash. `include_writable=true` restores the
  full comparison for use right after a load, and its failure message now explains that
  those sections differ on any target that has run.
  `verify_flash` 采用同样的默认值——可写段在 RAM 里，本来就说明不了 flash 的内容。
### Programmable USB hub / 可编程 USB Hub

- New `hub(action=describe|power|data)` family, behind a new optional extra
  (`pip install 'stm32-gdb-mcp[hub]'`). This server has documented the same dead end in
  five separate places — a hard-killed GDB server wedges the ST-Link USB endpoint "until
  the probe is physically unplugged" — and every mitigation shipped so far (the job
  object, PDEATHSIG, the probe lock, retry/backoff) is software guarding against a
  hardware failure, so none of them can reach the case the repo itself calls uncoverable.
  A hub that can cut VBUS is the missing hand: `power` removes port power (cold-booting
  the board and un-enumerating its probe), `data` drops just the USB data lines
  (un-enumerating a probe without rebooting the board it is attached to), and
  `describe` is a read-only look at identity, per-port state, and — on models with an
  ADC — per-port voltage and current.
  新增 `hub(action=describe|power|data)` 工具族，通过新的可选 extra 提供。仓库里有五处
  文档承认同一个死角：硬杀 GDB 服务会把 ST-Link 的 USB 端点卡死，"只能物理插拔才能恢复"；
  而此前所有缓解手段都是用软件去防一个硬件故障，覆盖不到仓库自陈无法覆盖的那一类。
  能断 VBUS 的 Hub 就是缺的那只手。
- The extra is optional in the strict sense: the vendor package is imported through a
  single lazy seam and is never touched unless a hub tool is called. Without it,
  `hub` returns `hub_unavailable` with an install hint and everything else — including
  `recover_session` — behaves byte-for-byte as before. CI proves both halves: the main
  job installs *without* the extra, and a new `hub-extra` job installs *with* it.
  该 extra 是严格意义上的可选：厂商包只经由一个惰性导入接缝加载，不调用 Hub 工具就
  永不触及。缺席时 `hub` 返回带安装提示的 `hub_unavailable`，其余行为逐字节不变。
- Power and data-line changes go through a confirmation guard (`allow` / `confirm` /
  `dry_run`, default `confirm`) with an audit trail. Confirmation is forced regardless of
  mode when a GDB server is live on the target port — an `allow` policy set for scripted
  CI must not silently brown out a board mid-flash. Interlock mode, which powers exactly
  one port at a time, is refused outright rather than supported: on a multi-board rack it
  would silently kill every other board.
  电源与数据线变更均经过确认护栏并留审计；目标端口上有活跃 GDB 服务时无论何种模式都强制
  确认。会一次只给一个口供电的 interlock 模式被直接拒绝而非支持——在多板机架上它会静默
  杀掉其余所有板子。
- `hub(action=data, exclusive=true)` disconnects every other port's data line, so exactly
  one probe stays enumerated and `start_debug_session`'s single-probe auto-select keeps
  working on a multi-board rack. It is never implicit: un-enumerating three neighbouring
  boards inside a session start is exactly the kind of invisible side effect this server
  refuses to hide.
  `exclusive=true` 只保留一个探针被枚举，让单探针自动选择在多板机架上继续成立；但绝不隐式
  触发——把"顺手拔掉另外三块板"藏在会话启动里，正是本服务器拒绝隐藏的那种副作用。
- New `hub` block in the debug profile and YAML config (`port`, `serial`, `channel`,
  `map`, `power_cycle`, `guard`), validated like the existing `rtt`/`uart`/`swo`/`reset`/
  `hil` sections. Channels are 1-based, matching the hardware's silkscreen.
- Ports this process powered off are re-powered on shutdown, so a client that kills the
  MCP server does not leave a bench board dark.
  本进程关掉的端口会在退出时自动恢复供电，避免客户端杀掉服务后把板子留在断电状态。

### Recovery escalation / 恢复阶梯

- `recover_session` now escalates when a plain retry cannot fix the probe:
  retry → toggle the port's USB data lines → power-cycle the port → (with `deep=true`)
  a 2 s power-off that drains bulk capacitance. Each rung is followed by a bounded
  re-attach, and whatever was done to the hardware is reported in `recovery_steps` —
  a tool that physically power-cycled a board has to say so.
  `recover_session` 在普通重试救不回探针时开始升级：重试 → 断开该端口 USB 数据线 →
  端口断电重上电 →（`deep=true` 时）2 秒长断电放干大电容。每一级之后都做有界重连，
  并在 `recovery_steps` 里如实上报对硬件做过什么。
- Escalation is gated by its own table, not by the taxonomy's `retryable` flag.
  `retryable` answers "will waiting help?"; the new gate answers "will physically
  re-enumerating the device help?" — different questions, so `reliability.py` and
  `error_taxonomy.py` are untouched. `probe_locked` is deliberately excluded: the lock
  is held by a live PID and cutting power cannot delete it, so escalating would brown
  out a board for nothing.
  升级门槛用独立的表而非 `retryable`：两者回答的是不同问题，因此这两个模块一行未改。
  `probe_locked` 被刻意排除——锁由活着的进程持有，断电删不掉它。
- With no hub configured the path is byte-for-byte the pre-existing one: the same single
  `retry_call` with the same attempts and backoff, and no `recovery_steps` in the
  response. The automatic mid-run recovery inside `run_for_duration` opts out explicitly
  — power-cycling there would destroy the very run being measured.
  没有配置 Hub 时，代码路径与之前逐字节相同。`run_for_duration` 里的自动恢复显式退出升级：
  在测量中途断电会毁掉正在测的那次运行。
- New `hub(action=cycle)` performs a cold boot on demand, and `check_session_health` now
  carries the session's hub port state (power/data/voltage/current) — an unresponsive
  target next to a port reading 0 mV is the same story told twice, and seeing both at
  once is what turns "the link died" into "the board lost power".
  新增 `hub(action=cycle)`；`check_session_health` 现在带上本会话 Hub 端口的状态。

### A reset strategy that is actually cold / 真正的冷复位

- `reset_target(strategy="cold")` removes target power through the hub before issuing the
  reset. Until now every strategy was a monitor command, and `under_reset` was documented
  as a no-op alias of `default` on every backend — so nothing this server could do
  produced a real power-on reset. `cold` is the first one that does: POR flags in
  RCC_CSR, a genuinely zeroed `.noinit`, and drained RAM.
  在此之前所有策略都只是 monitor 命令，`under_reset` 更是被明确记录为各后端上的空别名，
  因此本服务器无法产生真正的上电复位。`cold` 是第一个能做到的。
- It **fails** with `cold_reset_unavailable` when no hub channel is mapped, rather than
  quietly doing a warm reset. A cold reset is not a command, it is removing power;
  silently substituting a warm one would report a power-on reset that never happened —
  precisely the false-success shape the `under_reset` note already warns about. A failed
  power cycle likewise aborts instead of falling through to the warm path.
  没有映射 Hub 通道时它直接报错而不是悄悄降级成热复位——那会汇报一次根本没发生的上电复位。
- `cold` is excluded from the alias note it would otherwise trigger: it maps to the same
  monitor command by design, because what makes it cold is the power sequence.

### Channel discovery and the rack / 通道发现与机架

- New `hub(action=discover)` works out which channel each probe is plugged into by
  dropping one channel's USB data lines at a time and seeing which probe disappears from
  `detect_probe`. Data lines rather than power, so a neighbouring board mid-experiment is
  not rebooted. USB topology cannot answer this question: `openocd_config` only records a
  probe's `location` when it has no serial, and virtually every ST-Link has one.
  新增 `hub(action=discover)`：逐通道断开数据线并观察哪个探针消失。用数据线而非电源，
  避免重启邻座还在跑实验的板子。USB 拓扑回答不了这个问题——只有无序列号的探针才会记录
  `location`，而 ST-Link 基本都有序列号。
- Identity falls back serial → instance_id → location, the same chain
  `_deduplicate_probes` already uses, so two identical unserialised probes still separate
  by physical port. A channel where more than one probe vanishes is reported as ambiguous
  rather than guessed at, and every data line is restored even if detection raises.
  两个同型号无序列号探针仍可按物理口区分；一次消失多个探针时报告歧义而不猜测；
  即使检测过程抛错也会恢复所有数据线。
- It refuses while a GDB server is alive (`hub_busy_sessions`, override with `force=true`)
  and is explicitly opt-in about cost: it runs `detect_probe` once per channel plus a
  baseline, and on Windows each of those walks the whole USB device tree at ~8.5 s.
- `.github/workflows/hil.yml` replaces its human-picked `board` dropdown with a matrix
  over a `boards` JSON array, `max-parallel: 1` (one hub, one control port, exclusive
  SWD). Each leg isolates its board with `scripts/hil_rack.py isolate` so `detect_probe`
  sees exactly one probe, and an `if: always()` step restores the rack — a failed leg must
  not leave it dark for whoever runs next. New `examples/configs/rack_hub.yaml` describes
  the wiring.
  HIL workflow 的人工下拉框换成板卡矩阵；每个分支先隔离本板，结尾无条件恢复机架。

### Fixes from first real-hardware validation / 首次实机验证修复

Validated on a SmartUSBHub HBP_USB2_4CH (COM7) with two serial-less ST-Link/V2 on
channels 3 and 4. Two things only hardware could have found.
在 4CH Hub + 两个无序列号 ST-Link/V2 的真实台架上验证，发现两个只有硬件能暴露的问题。

- **`hub(action=discover, apply=true)` wrote empty map entries.** Both ST-Links report
  VID:PID 0483:3748 with **no serial number**, and the apply step persisted only
  `serial`/`label` — so it stored `{"3": {}, "4": {}}` and silently threw the whole
  discovery result away. It now persists the port-derived `key` when there is no serial,
  keeps any human-chosen `label`, and says in a `note` that port-keyed channels need a
  label before they can be selected. `hub.map[N].key` is validated like the other fields.
  两个 ST-Link 都没有序列号，而写回时只保留 `serial`/`label`，结果存成空对象，把发现结果
  静默丢弃。现在无序列号时持久化按 USB 端口派生的 `key`，保留人工设置的 `label`，
  并明确告知这类通道需要 label 才能被选中。
- **The brown-out verdict is now gated on the port having drawn current.** An *empty*
  switched-off port does not read 0 V — it floats, and was measured at 3112 mV once and
  0 mV a few minutes later, while the same hub read 166 mV on a port with an ST-Link on
  it. Unconditioned, every power cycle of an idle port would have warned that the board
  refused to cold-boot. When the pre-cut draw is under 1 mA, `browned_out` is now `null`
  with a warning explaining that the reading cannot confirm a cold boot either way,
  instead of a confident wrong answer.
  空置端口断电后并不读 0 V 而是浮空（实测一次 3112 mV、几分钟后 0 mV），而接了 ST-Link
  的端口读 166 mV。因此断电前电流低于 1 mA 时，`browned_out` 返回 `null` 并说明该读数
  无法证实冷启动，而不是给一个自信的错误结论。

- **`reset_target(strategy="cold")` left a zombie session and called it success.** On any
  normal rig the probe sits on the port whose power is being cut, so the cold reset killed
  its own debug connection — and then issued `monitor reset halt` and returned `ok=true`
  down a dead pipe. Measured afterwards: `check_session_health` still said
  `target_responsive=true`, every read returned `0x00000000`, and only `self_check` caught
  it (`cpuid=0x00000000`). It now tears the session down *before* cutting power (never
  yank VBUS from under a live OpenOCD — that is the wedging this feature exists to cure),
  then re-establishes it and reports `reattached`.
  在任何正常台架上探针都在被断电的那个口上，所以冷复位会杀掉自己的调试连接，然后对着
  死连接下命令并返回 ok=true。实测：health 仍报 `target_responsive=true`，所有读返回
  `0x00000000`，只有 `self_check` 抓得住。现在先拆会话再断电，之后重建并上报 `reattached`。
- **A cold reset no longer issues a second reset.** The power-on reset *is* the reset;
  another one would overwrite the RCC_CSR power-on flag and re-run early init, destroying
  the cold-boot state (`.noinit`, drained RAM) that is the only reason to ask for this
  strategy. With `halt=true` the core is halted where it is, and the response says plainly
  that this is not the reset vector and that catching it there needs
  `connect_assert_srst`.
  上电复位本身就是复位；再补一次会覆盖 RCC_CSR 的上电标志并重跑早期初始化，把冷启动状态
  毁掉。`halt=true` 时就地暂停，并明确说明这不是复位向量处。

Also confirmed working on hardware: `exclusive` data isolation turns the unsafe
two-probe case (`count=2`, no `suggested_probe`) into the safe single-probe auto-select
case (`count=1`, `suggested_probe=stlink`), and discovery mapped both channels with zero
ambiguity in 60 s.
实机确认：`exclusive` 隔离把 `count=2` 无法自动选择的状态变成 `count=1` 可安全自动选择；
discovery 在 60 秒内零歧义地映射出两个通道。

Cold boot proven on an STM32L151 via RCC_CSR: a warm reset ADDS `SFTRST`
(`0x0C000000` → `0x1C000000`), while a cold reset brings the register back to
`0x0C000000` — a sticky reset flag disappearing is something no SWD reset can do, because
only VDD actually collapsing clears that field.
在 STM32L151 上用 RCC_CSR 证明冷启动：热复位会**加上** `SFTRST`，而冷复位后该位**消失**
——粘滞复位标志位消失是任何 SWD 复位都做不到的，只有 VDD 真正掉电才会清掉这个字段。

### Review pass against the real rig / 对照实机的复查

- **`check_session_health` reported `target_responsive: true` about a dead link.**
  `probe_target` only asked whether GDB answered at all, and GDB answers from its own
  state even when the link underneath is gone. Measured: with the probe's port powered
  off, health said responsive while every read returned `0x00000000`. It now reads CPUID
  and applies the same Cortex-M signature test `self_check` uses (implementer `0x41`,
  architecture constant `0xF`), reports the evidence under `identity`, and explains why
  when it fails. All-zero, all-ones, and byte-swapped reads are all caught.
  健康检查此前只问"GDB 有没有应答"，而 GDB 即使底层链路已死也会用自己的状态应答。实测：
  探针端口断电后它仍报 `target_responsive=true`，而所有读都返回 `0x00000000`。现在改为
  读 CPUID 并套用 `self_check` 的 Cortex-M 签名校验，并给出证据与失败原因。
  A **running** core also reads identity back as zeros (measured), which is expected and is
  not a dead link — that case is reported separately, carries `core_state`, and suggests
  `halt_execution` rather than `recover_session`, so "the core is busy" and "the probe is
  gone" stop looking identical. 运行中的核心同样把身份寄存器读成 0，这是正常现象而非链路
  死亡；该情况单独上报并建议 `halt_execution` 而不是 `recover_session`。
- **`channel_for` could leak one session's hub channel into another's.** `HubManager` is a
  process-wide singleton by design, and a session that had a profile but no `hub` block
  fell back to whatever the last session configured — on a rack that resolves to a
  neighbouring board and power-cycles the wrong one. The fallback now applies only when
  the caller passes no profile at all (a script driving `HubManager` directly).
  会话若有 profile 但没有 `hub` 块，会继承上一个会话配置的通道——在机架上就是对着邻座的板
  子断电。现在只有完全不传 profile 的直接调用才走该回退。
- **The recovery ladder ignored the profile's `power_cycle` timings** while
  `reset_target(strategy="cold")` honoured them. A board needing 800 ms to brown out got
  400 ms from the ladder, which makes a flaky rig look like a flaky tool. Both paths now
  read the same config.
  恢复阶梯此前不读 profile 的 `power_cycle` 时序，而冷复位读——两条路径现在一致。

The full ladder was then exercised on hardware for the first time: with the probe's port
switched off, `recover_session` reported
`[soft=false, data_toggle=false, power_cycle=true]` and came back to
`target_responsive=true, cpuid=0x412fc230`. The live-session interlock also proved itself
unprompted — the first attempt to cut power to a port with a running GDB server was
refused until `confirm=true`.
随后在实机上首次完整跑通了恢复阶梯：探针端口被断电后，`recover_session` 依次尝试
软重试→数据线开合→断电重上电并在最后一级成功恢复。活跃会话联锁也自证有效：对着有活跃
GDB 服务的端口断电的第一次尝试被拒绝，直到显式传 `confirm=true`。

### Power profiling / 功耗测量

- New `hub(action=measure)` samples per-port voltage and current over a window and returns
  the series plus min/max/mean. It is read-only and costs no target traffic, so it works
  while the core is running — which is the point: an MCU that entered Stop and one that
  only thinks it did are indistinguishable over SWD and differ by orders of magnitude
  here. Reachable through `call_read`, and it carries `core_state` so a sample can be
  read against what the core was doing.
  新增 `hub(action=measure)`：按窗口采样每端口电压/电流并给出 min/max/mean。只读、不占用
  目标端流量，因此可在核心运行时使用——真正进了 Stop 的 MCU 和自以为进了的，在 SWD 上看
  完全一样，在这里差几个数量级。

## [0.8.1] - 2026-08-06

Two fixes that only real hardware could have found, both about the same thing:
a debugger that fails quietly is worse than one that fails loudly. One turns an
unattributable "init mode failed" into the PID that holds the probe; the other
turns silently meaningless symbol reads into a warning that says so.

两个只有真实硬件才能发现的修复，指向同一件事：静默失败的调试器比大声失败的更糟。
一个把无从归因的 "init mode failed" 变成"谁占着探针的 PID"；另一个把静默无意义的
符号读数变成一句明说的告警。


### Symbol/target consistency / 符号与目标一致性

- `load_symbols` now checks the loaded ELF against target flash and says so. GDB's
  `compare-sections` was already available (via `verify_flash`) but nothing called it
  on the symbol path, so loading symbols from a build the target is not running
  succeeded silently — and every later symbol-based read returned data from the wrong
  address. The values look plausible, which is worse than an error: in one real session
  an agent read a telemetry magic word as zero and concluded the board was unprogrammed,
  when in truth the board ran a different build of the same program. The response now
  carries `symbols_match` (true / false / null when it could not be checked) plus
  `mismatched_sections`, and a mismatch adds a prominent warning that values read through
  these symbols will be meaningless, with `flash_firmware` / `verify_flash` as next
  actions. It never fails the call — loading symbols for a not-yet-flashed board is
  legitimate. The auto-load path (`autoload_symbols`, used on connect/recover) logs the
  same mismatch at WARNING level, since it has no MCP response to carry it. /
  `load_symbols` 现在会核对 ELF 与目标 flash 并如实报告。GDB 的 `compare-sections`
  本就可用(`verify_flash` 在用),但符号路径从不调用它——于是"加载了一个目标并未运行
  的构建"会静默成功,此后所有按符号的读取都落在错误地址上。读到的值看起来合理,这比
  报错更糟:某次真实会话里 agent 把遥测 magic 读成 0,据此判定"板子未编程",而实际上
  板上跑的是同一程序的另一个构建。响应新增 `symbols_match`(true/false/null=无法校验)
  与 `mismatched_sections`;不匹配时给出显著告警(按这些符号读到的数值将无意义)并建议
  `flash_firmware` / `verify_flash`。它【绝不】让调用失败——给尚未烧录的板加载符号是
  合法用法。自动加载路径(`autoload_symbols`,连接/恢复会话时)没有响应载体,故以
  WARNING 级日志记录同样的不匹配。
- `verify_flash` keeps its throw-on-mismatch behaviour and now reuses the same parser,
  and its response retains the comparison records as evidence. /
  `verify_flash` 的不匹配即抛出行为不变,改为复用同一解析逻辑,并在响应中保留比对记录作为证据。

### Probe locking / 探针锁

- Cross-process probe lock: starting a GDB server acquires an OS-level lock file keyed by
  the probe identity (`adapter serial` when present, else the `-f interface/<name>.cfg`
  driver, else the server type). A second process — or a second named session in the same
  process — contending for the same probe now fails fast with
  `probe '<key>' held by PID <x>` instead of a bare OpenOCD "init mode failed". The lock
  payload records both the locker and the spawned GDB-server child, so an orphaned
  OpenOCD whose parent died is still attributed by PID; locks whose holder processes are
  both gone are cleaned up automatically. The new `probe_locked` error classification is
  non-retryable, so session start does not burn retry attempts waiting out a holder that
  will not go away on its own. Adopting an already-listening server skips the lock (we do
  not own that server), and every failure path of `start()` releases it. /
  跨进程探针锁:拉起 GDB server 前按探针身份(优先 `adapter serial`,其次
  `-f interface/<name>.cfg` 驱动名,兜底 server 类型)获取 OS 级锁文件。另一进程——
  或同进程内另一个命名会话——争抢同一探针时,快速失败并报
  `probe '<键>' held by PID <x>`,取代此前裸的 OpenOCD "init mode failed"。锁载荷同时
  记录取锁进程与拉起的 GDB server 子进程:父进程已死的孤儿 OpenOCD 依然能按 PID 归因;
  持有者双双死亡的陈锁自动清理。新增 `probe_locked` 错误分类为不可重试——占用者不会
  自己消失,会话启动不再空烧重试。领养已在监听的 server 时跳过取锁(那不是我们的
  server),`start()` 的所有失败路径均释放锁。

## [0.8.0] - 2026-08-04

Ten issues an agent filed against v0.5.0, closed after checking each one against
HEAD rather than taking it at face value. One turned out not to be a bug at all,
two named the wrong mechanism, disproving one of them uncovered a worse defect
nobody had filed, and running the result on real hardware found two more.

一个 agent 针对 v0.5.0 提交的十个 issue,逐条对照 HEAD 核实后关闭,而非照单全收。
其中一个根本不是缺陷,两个的机制判断有误;在证伪其中一个的过程中发现了一个更严重、
无人提交的缺陷,而把结果放到真实硬件上跑又找出两个。

### Expressions and symbols / 表达式与符号

- Expressions are quoted before reaching GDB/MI. GDB splits a dash-command into argv on
  whitespace, so `-data-evaluate-expression *(unsigned long *)0x08006000` arrived as four
  arguments and GDB answered with a bare usage string. Every cast, every `sizeof`, and
  every multi-argument call was unusable — which on bare metal rules out most of what
  expression evaluation is for. The FreeRTOS inspector, `expressions(assert/capture/
  compare)`, and the variable tracker all route through the same builder. (#38) /
  表达式在送入 GDB/MI 前加引号:GDB 按空白把命令拆成 argv,任何含空格的表达式都会得到
  一句 usage 提示。所有强制转换、`sizeof` 和多参数调用因此不可用,FreeRTOS 检查器、
  表达式断言/捕获/比较和变量跟踪都走同一构造路径。
- `gdb_expr()` is deliberately not `gdb_path()`: the latter rewrites backslashes to forward
  slashes, which is right for a Windows path and wrong for an expression, where a backslash
  is a C escape. / `gdb_expr()` 刻意不复用 `gdb_path()`:后者把反斜杠转为正斜杠,
  对路径正确,对表达式则会破坏 C 转义。
- `inspect_symbol(what="resolve")` returns `{resolved, symbol, offset, section, file, line}`
  instead of `ok:true "Address resolved"` over an empty payload. It really did run
  `info line`/`info symbol` and then discard the answer, and offered symbol-implying next
  actions for an address it never resolved. The same echo-the-input shape was in every
  message-only handler — `list_source`, `disassemble`, `list_functions`, `list_variables`,
  `lookup_type`, `sizeof`, and `address_of`, the last of which returned no address at all.
  (#40) / `inspect_symbol(what="resolve")` 返回结构化解析结果,不再是空载荷配
  "Address resolved"。它其实执行了查询却丢弃了回复;同样"回显输入、丢弃答案"的形状存在于
  每一个只返回 message 的处理函数中,其中 `address_of` 根本不返回地址。
- Large listings are capped, but never silently: truncation is flagged in the payload,
  because output that reads as complete when it is not is the same class of lie as an empty
  payload that reads as success. / 大列表会截断,但绝不静默:截断状态写在载荷里——
  截断了却读起来完整,与空载荷读起来成功属于同一类谎言。
- `list_source` returned only the second of its two listings, so a request for "source
  around main" answered with the lines *after* main. Invisible while the text was being
  discarded. / `list_source` 只返回两次列举中的第二次,于是"main 附近的源码"给的是 main
  之后的行——在文本被丢弃时无从察觉。

### Honest results / 诚实的结果

- `capture_state` no longer reports an impossible core state as target state. It returned
  `ok:true` with an all-zero register set and a synthesised `0x00000000` backtrace; xPSR=0
  is architecturally impossible on a halted Cortex-M, and the agent that hit it spent two
  analysis rounds on a firmware fault that did not exist. Worth recording: `decode_registers`
  does **not** zero-fill, so those zeros are what GDB actually answered — the defect was the
  absence of any check before returning, not invention. `read_registers(what=core)` shares
  the path. (#37) / `capture_state` 不再把架构上不可能的核心状态当作目标状态上报。
  值得记录的是:那些零并非服务器捏造,`decode_registers` 不做零填充,零是 GDB 真实的回答;
  缺陷在于返回前没有任何校验。
- `pc=0` alone is not proof — `-data-list-register-values` reads the *selected* frame, and a
  failed unwind legitimately reports `pc=0` for an outer frame — so it counts only alongside
  a null stack pointer. / `pc=0` 本身不构成证据:该命令读的是**选中帧**,unwind 失败时外层帧
  本就会报 `pc=0`;因此只有在栈指针同样为零时才判定。
- `batch` reports `ok:false` when any step failed, and adds `succeeded`/`failed` counts.
  It returned `ok:true` with every step failed; the failure data was one level down in
  `results[]`, but the envelope is the level a caller reliably checks, and `count`/`total`
  both mean "steps run" so neither distinguishes success from failure. An identical per-step
  remediation is now stated once instead of repeating ~250 characters per step.
  `run_scenario` had the same envelope bug and gets the same contract. (#41) /
  `batch` 在任一步骤失败时返回 `ok:false`,并新增成功/失败计数;`count`/`total` 都表示
  "跑了几步",无法区分成败。重复的补救文案只说一次。`run_scenario` 同样修正。
- **`batch`, `call`, `call_read` and `run_scenario` now honour the `session` they are given.**
  All four advertise it — the pinned surface lists it and the server instructions tell agents
  to pass it to any tool — but they forwarded only `args`, so every step silently ran against
  the default session. On a multi-board rig that sends reads to the wrong board, and
  `batch(session="rackB", steps=[flash_firmware...])` to the wrong board's flash. No test
  passed `session` to any of the four. Found while disproving #39. /
  **四个调度工具现在真正使用传入的 `session`。** 它们都公告接受该参数,却只转发 `args`,
  于是每个步骤都跑在默认会话上——多板台架上这会把读取、乃至烧录送到错误的板子。

### Diagnosis / 诊断

- A dead GDB/target link is classified as `connection_lost` and marked retryable, not as
  `elf_load_failed` with `retryable:false`. "Could not read registers; remote failure reply
  '0E'" during `load_symbols` was bucketed by the wrapping operation rather than the GDB text
  already in hand, so `retry_call` refused to back off, `recover_session` was never suggested,
  and the agent was sent to check a file path that was never wrong. The rule sits ahead of the
  operation labels but explicitly out of the way of an attach failure, which carries the whole
  OpenOCD log and can mention registers in passing. (#36) /
  GDB 与目标之间的链路失效归类为 `connection_lost` 且可重试,不再按外层操作误判为
  ELF 加载失败;该规则位于操作标签规则之前,但显式避开 attach 失败路径。
- `target_unreachable` stops advising a power check when the probe's own log disproves it.
  Every failed attach reported `Target voltage: 3.167938` and still said "check target
  power" — pointing at the one hypothesis its own payload excluded. It cost the reporting
  agent two wrong statements to their user, who had to correct them. Above ~1.6 V the
  message now states the board is powered, names the real candidates (a low-power mode
  gating SWD, a stale process holding the probe, repurposed SWD pins), and adds that a
  failed attach says nothing about whether the CPU is executing. (#35) /
  当探针日志本身已证明供电正常时,不再建议检查供电,而是给出真正的候选原因,并说明
  attach 失败无法推断 CPU 是否在运行。
- `resolve_reset_command` says when a strategy is only an alias. `under_reset` resolves to
  the same command as `default` for every backend, so selecting it changed nothing, silently.
  Real connect-under-reset is a `server_args`/`reset_config` concern at server start, and the
  note points there. / 当某个复位策略只是别名时明确说明:`under_reset` 在所有后端都与
  `default` 相同,选它不产生任何差别;真正的 connect-under-reset 属于启动参数。
- Char and byte values read as numbers. Every u8/char came back as
  `0 '<error reading variable: Converting character sets: Invalid argument.>` typed
  `"string"`, so numeric comparison against captured values was impossible — and on
  bare-metal firmware most interesting state is u8. Two independent causes: the value parser
  now takes the leading integer out of a decorated value (`161 '\241'`, `0x20000010
  <g_state>`) and keeps the full text in `raw`; and the session pins `set charset ASCII`,
  which takes GDB's iconv out of the loop. Contrary to the report it was not per-byte
  validity — 0, 12 and 32 failed too. (#34) / u8/char 值按数字读取:解析器从带修饰的值中
  取出前导整数,`raw` 保留原文;会话启动时固定字符集,使 GDB 不再调用 iconv。
  与报告不同,并非某些字节非法——0、12、32 同样失败。
- `start_debug_session` says when the debug profile is EMPTY rather than under-filled. It is
  in-memory only and empty again after the MCP server restarts, and "the profile does not
  define it" reads as "you set the wrong field". The merge semantics of
  `debug_profile(action=set)` are now stated where a caller reads them. (#39) /
  区分"profile 为空"与"profile 缺字段";profile 仅存于内存,服务器重启即清空。
- Not a bug, and recorded as such: `debug_profile(action=set)` has always merged, and the
  response has always echoed the full resulting profile. Two of the three fixes the report
  suggested were already the shipped behaviour. / 明确记录:`set` 一直是合并语义,
  响应也一直回显完整 profile;报告建议的三条修复中有两条本就是既有行为。

### Observability / 可观测性

- Reads report `core_state` in the envelope, on success and on failure. An agent could not
  tell the core was stopped, so a halt surfaced later as wrong measurements from some other
  instrument — a serial capture reading zero bytes, a tick counter that stopped advancing —
  with nothing to connect them back. The run state was already tracked from GDB's own async
  records and simply never reported; it costs no extra target traffic. The failure paths
  carry it too, since those are the messages that guess at the run state. (#33) /
  读取类工具在信封中报告 `core_state`(成功与失败路径都报):运行状态本就从 GDB 的
  异步记录中跟踪,此前从不告知调用方,零额外目标流量。
- The reported mechanism does not exist and is worth recording: `read_memory` does not halt
  anything. The likelier explanation is that 0.5.0's `halt_execution` could not stop a running
  target at all, so the core was already halted and the halt got attributed to the wrong tool.
  No `resume_after` was added for that reason — it would be a no-op entrenching a wrong mental
  model. / 报告的机制并不存在:`read_memory` 不会暂停任何东西。因此没有加 `resume_after`,
  那只会固化一个错误的心智模型。
- `continue_execution` joins the compact surface and is idempotent. The shipped surface had a
  halt and no resume, which taught agents to call `run_for_duration` purely for its side
  effect. Like `halt_execution` it now drains first and consults the run state instead of
  eating "not halted; context restore failed" — reading the flag unread would skip the one
  resume that was needed, since it goes stale the moment the target stops on its own. /
  `continue_execution` 进入精简工具面并做成幂等:先排空再判断,否则那个标志会在目标
  自行停下的瞬间过期,反而跳过唯一真正需要的一次恢复。

### Flash recovery / Flash 恢复

- **New tool `flash_erase(address, length)`.** There was no way to erase flash through this
  server, and the one situation that most needs a debugger is exactly where that bit: a
  corrupt OTA journal left a bootloader retrying a restore until no image would boot, and the
  only fix was to drop to a shell and run raw openocd. It goes through `monitor flash
  erase_address pad`, so OpenOCD rounds to its own erase sectors — a driver property, not the
  MCU page size (4 KiB sectors over 256 B pages on an STM32L1) — and no per-family table
  lives here. (#42) / **新增 `flash_erase(address, length)`。** 此前无法通过本服务器擦除
  flash,而最需要调试器的场景恰恰是救一块起不来的板子;扇区对齐交给 OpenOCD 自己完成。
- Guard rails: an explicit address AND length with no mass-erase default, the write guard
  consulted for the range, a destructive annotation, and a read-back that distinguishes
  "still holds data" from "could not be verified" instead of falling through to ok. Pass
  `sector_size_bytes` to have the guard check the padded range that is really erased;
  without it the payload says plainly that only the requested range was checked. /
  护栏:必须显式给出地址与长度、无整片擦除默认值、范围经写保护守卫、标注为破坏性操作,
  且回读校验区分"仍有数据"与"无法验证"。
- `MemoryWriteGuard.evaluate_range` is added for it, and an allow must now CONTAIN a range to
  permit it: overlap semantics were safe while every caller was a 1–4 byte write, but an
  erase range can clip an allowed region and cover a protected one in the same span. /
  新增范围求值;放行区必须**完整包含**整个范围才生效——擦除范围可能同时蹭到放行区
  与保护区。

### Probes / 探针

- `detect_probe` sees a CMSIS-DAP probe that enumerates as a composite device. It skipped
  every `&MI_` node so one physical probe could not be counted several times, but a CMSIS-DAP
  v2 probe **is** a composite device and only its MI_00 interface carries the name that
  identifies it — the parent is called "USB Composite Device", which nothing can classify.
  Measured with a Horco CMSIS-DAP v2 and an ST-Link V2 both plugged in: before `count=1,
  suggested_probe="stlink"`; after `count=2` with both serials. The old answer is the
  dangerous one, because `start_debug_session` auto-selects when exactly one probe is
  detected — asking to debug over the DAPLink silently attached to the ST-Link. /
  `detect_probe` 现在能看到以复合设备枚举的 CMSIS-DAP 探针:此前跳过所有 `&MI_` 节点,
  而只有 MI_00 接口带有可识别的名字。实测两个探针同时插入时,修复前只报告一个 ST-Link,
  且会被自动选中——请求用 DAPLink 调试却静默连到了 ST-Link。
- An interface borrows its serial from the composite parent (OpenOCD needs it for `adapter
  serial`) but only when that parent is unambiguous, so two identical probes still stay
  apart — on hub path when they have no serial at all. / 接口从复合父节点借用序列号,
  但仅在父节点唯一时;两个同型号探针仍会区分开。

### Hardware validation / 硬件验证

Validated on an STM32L151CCUx over a CMSIS-DAP probe, through the real tool dispatch path.
在 STM32L151CCUx 上经 CMSIS-DAP 探针、走真实工具分发路径完成验证。

- **Erased flash is `0x00` on STM32L0/L1, not `0xFF`.** `flash_erase` verified its work by
  demanding every byte read back `0xFF`, so on exactly the family #42 was reported from,
  every *successful* erase was reported as `flash_erase_failed`. The erase itself was never
  in doubt — GDB returned OpenOCD's own words, `erased address 0x0803f000 (length 4096) in
  0.248094s (16.123 KiB/s)` — and the range then read back all zeros. The expected value now
  comes from the profile MCU instead of being assumed, and the payload reports
  `expected_erased_byte`/`observed_byte` so a disagreement is evidence rather than a bare
  `false`. With no MCU in the profile either convention is accepted and the payload says so. /
  **STM32L0/L1 的擦除态是 `0x00` 而非 `0xFF`。** 此前的校验要求回读全 `0xFF`,
  于是在 issue #42 所在的系列上,每一次成功的擦除都被报成失败。期望值现由 profile 的 MCU
  推导,并在载荷中同时给出期望值与实测值。
- A `monitor` command is answered by the GDB **server**, so its reply arrives on the target
  stream, not the console one. Console-only collection is why `server_output` was `null` on
  every erase. / `monitor` 命令由 GDB **服务器**应答,回复走 target 流而非 console 流。
- Test safety: the target was an already-blank sector 200 KiB past the end of the
  application, the whole 256 KiB was backed up first, and the flash was diffed against that
  backup afterwards — zero bytes differed. / 测试安全:目标是应用区之后 200 KiB 处本就
  空白的扇区;事前完整备份 256 KiB,事后逐字节比对,零差异。

### Tests / 测试

- 901 passing (from 782). Roughly 100 new tests, and against the pre-change source three test
  files cannot even import while 48 of the rest fail — these are regression tests, not
  decoration. A deliberate handful pass both before and after: they guard against
  over-correction (a step's own `session` still wins, an unknown run state is not guessed at,
  struct dumps are not parsed as integers, an allow that contains a whole range still
  permits it). / 901 项通过(此前 782)。新增约 100 项;对照修改前的源码,三个测试文件
  连导入都失败,其余中有 48 项失败——它们是真正的回归测试。另有若干前后都通过的守卫用例,
  用于防止过度修正。
- The MI command strings are asserted for the first time. Nothing anywhere had ever checked
  what `-data-evaluate-expression` was actually handed, which is why #38 survived four
  releases. / 首次对发出的 MI 命令字符串做断言:此前从无任何测试检查过实际发给 GDB 的
  内容,这正是 #38 存活四个版本的原因。

## [0.7.1] - 2026-07-29

Four fixes found by using v0.7.0 against real hardware: two ways a correct
operation was reported wrongly, one way spawned processes outlived the server, and
the type check that never covered the Windows-only code.

四项在真实硬件上使用 v0.7.0 时发现的修复:两处把正确操作报告错误,一处子进程比服务器
活得更久,以及从未覆盖 Windows 专用代码的类型检查。

### Flashing / 烧录

- `flash_firmware` raised *"did not report completion"* for flashes that had in fact
  succeeded — verified byte-exact by reading the written vector tables back. The cause was
  not a slow flash: raising the download timeout from 60 s to 300 s changed nothing.
  pygdbmi's `write()` returns the first batch of records that happens to be ready, which for
  a long transfer is the `+download` progress stream; the terminating `^done` lands in a
  later read that `ensure_ok(require_result=True)` never saw. `_execute_until_result()` now
  keeps reading until the terminal record arrives or the deadline passes, and a command that
  completes in one batch behaves exactly as before. /
  `flash_firmware` 对**实际成功**的烧录报错(已通过回读向量表逐字节验证)。原因不是烧录慢:
  把下载超时从 60 s 提到 300 s 毫无变化。pygdbmi 的 `write()` 只返回当时就绪的第一批记录,
  长传输时那是 `+download` 进度流,终结的 `^done` 落在之后的读取里。现改为持续读取到终结
  记录或超时为止。
- This is the mirror image of issue #21 — the safer direction to be wrong in, but it still
  left the agent unable to tell a real write-protect fault from a bookkeeping artefact. The
  #21 guard is unchanged and still raises for a genuinely stalled flash. /
  这是 issue #21 的镜像;#21 的守卫未改动,真正卡住的烧录仍会报错。
- Paths handed to GDB are now quoted as well as normalized. GDB splits a command on
  whitespace, so an unquoted `C:/Program Files/app/fw.elf` reached it as `C:/Program`.
  Measured on an L151: the same ELF loaded from a path without spaces and failed from one
  with spaces. Covers `load_symbols`, `flash_firmware`/`flash_and_run`, `verify_flash` and
  both coredump paths. / 传给 GDB 的路径现在同时做规范化与加引号:GDB 按空白切分命令,
  未加引号的 `C:/Program Files/...` 只会到达 `C:/Program`。

### Process lifetime / 进程生命周期

- The spawned GDB server and GDB no longer outlive the MCP server. Nothing ran on exit
  before, so whenever the client killed the server — a restart, a quit, a crash — both were
  orphaned, kept holding the probe, and the next session failed with "ST-Link in use" until
  the probe was physically unplugged. / 派生的 GDB 服务器与 GDB 不再比 MCP 服务器活得更久:
  此前退出时不做任何清理,客户端一杀服务器,两者就成为孤儿并continue占用探针,
  下次会话报 "ST-Link in use",只能拔插探针恢复。
- Two layers, because neither suffices alone: a Windows Job Object with
  `KILL_ON_JOB_CLOSE` (which survives `TerminateProcess`, something no in-process handler
  can intercept; `PR_SET_PDEATHSIG` on Linux), plus an `atexit`/`SIGTERM`/`SIGINT` teardown
  so OpenOCD releases the SWD link cleanly instead of being killed mid-transaction. /
  两层防护:Windows Job Object(`KILL_ON_JOB_CLOSE`,可抵御无法被进程内处理器拦截的
  `TerminateProcess`;Linux 用 `PR_SET_PDEATHSIG`),外加 `atexit`/信号的优雅拆除。
- `detect_probe`'s USB enumeration budget goes 10 s → 45 s. Measured on a laptop with 21
  USB devices, every presence-aware query costs ~8.5–10 s because the cost is the device
  tree walk, not the query style — the old budget sat right on top of that. The new value is
  a hang ceiling, not an expected wait. / `detect_probe` 的 USB 枚举预算 10 s → 45 s:
  实测所有"仅在线设备"查询都要约 8.5–10 s,瓶颈是设备树遍历而非查询方式。

### Tooling / 工具链

- CI type-checks `--platform win32` as well. mypy runs only on the Linux runner, where
  `sys.platform` narrowing skips every Windows-only branch — so the job object and
  `creationflags` were type-checked by nobody. /
  CI 增加 `--platform win32` 类型检查:mypy 仅在 Linux runner 运行,而平台收窄会跳过所有
  Windows 专用分支,导致这些代码此前无人做类型检查。
- `docs/release.md` now puts the version bump **before** the quality gate, and lists all six
  locations that must agree. Running the gate first proves nothing about what is about to
  ship: during v0.7.0 it did run first, the bump then missed `src/mcp_server/__init__.py`,
  and only CI caught it. / 发布文档改为"先改版本号、再跑门禁",并列出必须一致的全部六处位置。

## [0.7.0] - 2026-07-28

Token diet, honest errors, and a much leaner tool surface — validated end to end on
real STM32L151 hardware, which is how the deepest bug in this release was found.

Token 瘦身、诚实的错误报告与更精简的工具面 —— 全部在真实 STM32L151 硬件上端到端验证,
本次最深层的 bug 正是由此发现。

### Execution control / 执行控制 (#22, the root cause)

- GDB now runs with **`mi-async on`**, set immediately after launch and before any target
  is attached. In the default all-stop synchronous mode GDB accepts *no* command while the
  target runs — not even `-exec-interrupt`, which never answers (measured on hardware: 5 s,
  zero records) and wedges every command queued behind it. `halt_execution` therefore could
  never actually stop a running target. / GDB 现以 **`mi-async on`** 运行,在启动后、attach
  目标前设置。默认 all-stop 同步模式下,目标运行期间 GDB 不接受任何命令,连 `-exec-interrupt`
  也永不应答并堵死其后所有命令,因此 `halt_execution` 从来无法真正停下运行中的目标。
- That explains the spurious `SIGINT`: the only interrupt that ever reached the target was
  one leaked at connect time and queued by the stub, firing on the next resume. /
  这解释了伪 `SIGINT` 的由来:唯一真正送达目标的中断是连接时泄漏、被 stub 排队、
  在下次恢复运行时触发的那个。
- Run state is tracked **only** from GDB's own `*running`/`*stopped` records; no command is
  ever sent to discover it. Probing a running target queues a command that is answered only
  once it halts, and the late reply desynchronizes every later response. `connect` seeds the
  halted state (attaching emits no `*stopped`), and a late `*stopped` is caught by a patient
  final drain. / 运行状态**只**从 GDB 自身的 `*running`/`*stopped` 记录跟踪,绝不为此发送命令。
- `halt_execution` no longer interrupts an already-halted target, and `run_and_wait` drains
  stale async records before resuming. / `halt_execution` 不再中断已停止的目标;
  `run_and_wait` 恢复运行前清空滞留记录。
- `run_for_duration` reports `ran_full_duration` and `stopped_early` instead of sleeping
  through the window and claiming a clean free-run. / `run_for_duration` 新增
  `ran_full_duration` 与 `stopped_early` 字段。

### Honest errors / 诚实的错误 (#21)

- New `mi_guard`: the ok/error verdict is derived from the raw MI records, not from "the
  command returned". It catches `^error` results plus the failures GDB only prints as
  log/console text. / 新增 `mi_guard`:ok/error 判定基于原始 MI 记录,同时捕获 `^error`
  与 GDB 仅以 log/console 文本输出的失败。
- `flash_firmware`/`flash_and_run` fail loudly on `Error erasing flash` and require a
  terminal MI result record, so a download that returned before completion no longer reads
  as a successful flash. `load_symbols`, `write_memory`/`typed_memory` and `verify_flash`
  are guarded the same way; `verify_flash` additionally fails on `compare-sections`
  **MIS-MATCHED**. / 烧录、符号加载、内存写入与校验同样受保护。
- The **breakpoint family** is guarded too — `set_breakpoint`, `delete_breakpoint`,
  `set_watchpoint`, the four step variants and `run_to_line`. `watch 0x20000010` is refused
  by GDB with "Cannot watch constant value" yet the tool used to answer "Watchpoint set".
  This is the worst place for a false success: the agent then waits for a stop that can
  never come and reads the timeout as "the code path was not reached". /
  **断点族**同样受保护:GDB 明确拒绝的断点/监视点此前仍报成功,导致 agent 空等一个
  永不发生的停止,并把超时误读为"代码路径未被执行到"。
- Error taxonomy gains `elf_load_failed`, `flash_failed` and `flash_mismatch`. A bad ELF
  path is no longer classified as a missing host toolchain. / 错误分类新增三类。
- Windows backslash paths are normalized before every GDB command; `C:\proj\fw.elf` used to
  be eaten by MI escaping and silently load nothing while reporting success. /
  统一规范化 Windows 反斜杠路径。

### Token economy / Token 经济性

- Dropped the per-tool `outputSchema` — every tool advertised the same ~460-char envelope,
  now documented once in the server instructions. / 移除每工具的 `outputSchema`。
- Result JSON is compact (no indent) and omits empty envelope fields; a typical result went
  from 180 to 52 chars. Raw GDB/MI records no longer ride along on **successful** results
  unless `STM32_GDB_MCP_VERBOSE=1`; failures always keep them. /
  结果 JSON 紧凑输出并省略空字段(180 -> 52 字符);成功结果默认不再附带原始记录,失败始终保留。
- Merged families no longer repeat the whole property map in every `oneOf` branch. Arguments
  are hoisted to one top-level map; a branch carries only its discriminator and its own
  `required`. A property two actions genuinely mean differently stays local. `logging`
  2.9k -> 1.8k chars, `breakpoint` 2.5k -> 1.5k. / 合并族不再在每个分支重复整份属性表。
- **Compact surface: 41.9k -> 24.2k chars (~10.5k -> ~6.0k tokens), a 42% cut.** /
  **紧凑工具面下降 42%。**

### Tool surface / 工具面

- Twelve actions across eight families documented arguments that do not exist or hid
  required ones — `delete(number)` when the schema wants `breakpoint_id`,
  `watch(expression)` when it wants `location`+`access_type`, `select(number)` when it wants
  `level`, `assert(expressions)` when it wants `assertions`. Every call written from those
  descriptions was rejected by schema validation and had to be retried. All now name the
  real arguments, and a test pins the contract. / 八个族的十二个动作此前记录了不存在的参数
  或隐藏了必填参数,照描述发起的调用必被拒绝;现已全部改为真实参数名并加测试锁定。
- New **`call_read(tool, args)`**: the same escape hatch as `call` but restricted to tools
  that only read state, and annotated `readOnlyHint` accordingly. `call` must be annotated
  destructive + open-world because it can reach anything, so reaching a hidden *read-only*
  tool through it triggered an approval prompt that tool would never have triggered
  directly — compact mode hides ~78 tools and 50 of them are read-only. /
  新增 **`call_read`**:仅限只读工具的分发入口,因而可标注只读,不再触发本不该有的审批提示。

### Hardware validation / 硬件验证

Validated on a real STM32L151 (Cortex-M3, ST-Link/OpenOCD) over the actual MCP protocol
with the server launched exactly as the plugin launches it: 25/25 checks. /
在真实 STM32L151 上以插件相同的启动方式、通过真实 MCP 协议验证:25/25 通过。


## [0.6.0] - 2026-07-22

Internal architecture release: the 3,600-line server.py monolith is decomposed into a
tool registry plus 16 domain modules. **The advertised tool surface is byte-identical**
(pinned by a golden snapshot test) — no client-visible behavior changes.

内部架构版本:3,600 行的 server.py 巨石文件拆分为工具注册表 + 16 个领域模块。
**对外工具面逐字节一致**(由金快照测试锁定)——客户端可见行为无任何变化。

### Architecture / 架构

- New `mcp_server/tools/` package: `@register(Tool(...))` co-locates every tool schema
  with its handler in a domain module (session, firmware, execution, breakpoint, memory,
  inspect, fault, rtos, logging, peripheral, config, meta, board, acceptance, design,
  pipeline); `TOOL_ORDER` pins the advertised order. server.py shrinks from 3,651 to
  ~500 lines and remains the composition root: session resolution, per-session locking,
  MERGED-family translation, error envelopes, and batch/call/run_scenario. /
  新增 `mcp_server/tools/` 包:`@register` 将每个工具的 schema 与 handler 同置于领域
  模块;`TOOL_ORDER` 锁定广告顺序。server.py 从 3,651 行缩至约 500 行,仅保留组合根职责。
- Handlers receive a per-dispatch `ToolContext` built from server globals at call time,
  preserving existing test monkeypatch surfaces and the recovery/journaling semantics. /
  handler 通过每次调度构建的 `ToolContext` 访问会话对象,保留既有测试 patch 面与恢复/
  日志语义。
- A golden snapshot test pins the full advertised surface (names, order, schemas,
  annotations, compact mode); mypy now covers the entire src tree with no exemptions,
  and CI enforces a coverage floor (81%). / 金快照测试锁定完整工具面;mypy 全树无豁免,
  CI 覆盖率下限 81%。

## [0.5.1] - 2026-07-22

Reliability polish: every GDB operation deadline is now centrally configurable, and several
small resource-management gaps are closed. No tool schemas or defaults changed.

可靠性打磨:所有 GDB 操作超时现已全部集中可配置,并修补了若干资源管理小缺口。
工具 schema 与默认值均无变化。

### Timeouts / 超时

- All previously hardcoded GDB deadlines in `gdb_client` (symbols, monitor, breakpoint list,
  step/finish, stack, source, disassembly, symbol lists, evaluation, coredump capture/load,
  flash verify) now route through named `TimeoutConfig` entries, so `set_timeouts` can widen
  any of them once for a slow probe and replayed sessions stay deterministic. Default values
  are unchanged. / `gdb_client` 中所有硬编码超时(符号加载、monitor、断点列表、单步/finish、
  栈、源码、反汇编、符号列表、表达式求值、coredump 采集/加载、烧录校验)全部改走命名
  `TimeoutConfig`,`set_timeouts` 可一次性放宽,重放会话保持确定性;默认值不变。
- A regression test asserts every timeout name used by `gdb_client` exists in `DEFAULTS`,
  guarding against silent fallback to the 1s default. / 新增回归测试断言 `gdb_client` 使用的
  超时名全部存在于 `DEFAULTS`,防止静默回退到 1 秒默认值。

### Robustness / 健壮性

- PC-sample symbolization (`profile_pc`) caches `info symbol` results (LRU, 4096 entries),
  cleared whenever the symbol table changes — repeated profiling no longer re-queries hot
  addresses. / PC 采样符号化新增 LRU 缓存(4096 条,符号表变更即清空),重复分析不再重复
  查询热点地址。
- Named-session port allocation probes each candidate with a real bind, skipping ports held
  by zombie OpenOCD or foreign processes, and fails loudly after 100 slots instead of looping.
  / 命名会话端口分配改为真实 bind 探测,跳过被僵尸 OpenOCD 或外部进程占用的端口,超过
  100 个槽位时明确报错而非死循环。
- `close_session` now prunes the closed session's dispatch lock, so `_session_locks` no
  longer grows without bound. / `close_session` 现在会清理已关闭会话的调度锁,
  `_session_locks` 不再无限增长。

## [0.5.0] - 2026-07-21

This update converges installation, configuration, MCP contracts, and hardware diagnostics.
It preserves the existing TextContent JSON API while adding native MCP structured results.

本次更新集中收敛安装、配置、MCP 契约和硬件故障诊断。现有 TextContent JSON API 保持兼容，
同时新增 MCP 原生结构化结果。

### Installation and configuration / 安装与配置

- Source entry points now work from an uninstalled clone. `stm32-gdb-mcp-check-env --json`
  reports readiness as GDB plus any supported backend and returns a failing exit code when
  prerequisites are missing. / 未安装包的干净源码也可运行入口；环境检查支持 JSON，并以
  “GDB + 任一 backend”为就绪条件，缺少前置条件时返回非零退出码。
- Codex installation now uses `codex mcp add`, verifies with `codex mcp get --json`, succeeds
  idempotently for matching configuration, requires `--force` for conflicts, and keeps
  `codex --print` as a valid TOML fallback. Deployment stops on installation failure and
  lists multiple ELF candidates instead of guessing. / Codex 安装改为 CLI 新增后验证；
  相同配置幂等成功，冲突需 `--force`，并保留合法 TOML 回退。部署失败立即停止，多个 ELF
  只列候选、不擅自选择。
- Debug config paths resolve relative to the config file. Profile backend arguments, probe
  serial, logging channels, and reset strategy now flow into session start, logging, reset,
  flash, and `flash_and_run`; `suggest_server_args` exposes `speed_khz`. /
  调试配置中的相对路径按配置文件目录解析；backend 参数、探针序列号、日志通道和复位策略会
  贯通启动、日志、复位与烧录工具，`suggest_server_args` 正式支持 `speed_khz`。

### MCP client experience / MCP 客户端体验

- Merged action tools expose precise generated `oneOf` schemas, every tool accepts
  `session`, and compact mode provides `tool_help` for hidden descriptions and schemas. /
  合并工具自动生成精确 `oneOf` schema，所有工具支持 `session`，compact 模式可用
  `tool_help` 查询隐藏工具。
- Tool results now include `structuredContent`, a shared `outputSchema`, and `isError=true`
  for error envelopes while preserving the original JSON text. Read/write/external-write
  annotations let clients present appropriate risk prompts. /
  工具结果新增 `structuredContent`、统一 `outputSchema` 和错误 `isError=true`，同时保留
  原 JSON 文本；工具 annotations 帮助客户端正确提示只读、硬件写入和外部写入风险。

### Diagnostics, HIL, and release gates / 诊断、HIL 与发行门禁

- Connection failures distinguish `probe_busy`, `probe_unavailable`, `target_unreachable`,
  `debug_auth_required`, `invalid_target_config`, and `tool_missing`. Only transient probe/USB
  faults retry; partial starts clean up GDB/OpenOCD and return attempted settings plus bounded
  server logs. / 连接失败按上述错误码分类，仅瞬时探针/USB 故障重试；启动中途失败会清理
  GDB/OpenOCD，并返回尝试参数和受限长度日志。
- HIL smoke now uses the public MCP chain and requires decoded CPUID, Cortex-M core, and
  expected-family evidence without flashing. CI and release workflows gate clean-source
  entry points, distribution contents, clean-wheel installation, and console scripts. /
  HIL 烟测改走公开 MCP 调用链，必须验证已解码 CPUID、Cortex-M 内核和预期系列，且不烧录；
  CI/发行流程新增干净源码入口、发行内容、clean-wheel 安装和 console script 门禁。
- Public README, installation, troubleshooting, release, HIL, skills, firmware examples,
  and debug prompts are bilingual. The bundled plugin advances to `0.2.0` because its skills
  and SessionStart guidance changed. / 公开 README、安装、排障、发行、HIL、skills、固件示例
  和调试提示均完成中英双语；因内置 skills 与 SessionStart 引导变化，插件升级到 `0.2.0`。
- Physical probe discovery now uses host USB state rather than OpenOCD's compiled adapter
  list, preserves identical probes by serial, and auto-selects only when exactly one probe is
  connected. Keil builds verify the target reported by UV4. / 物理探针识别改用主机 USB 状态，
  不再误用 OpenOCD 编译驱动列表；同型号探针按序列号保留，且仅在唯一探针时自动选择。
  Keil 构建会核对 UV4 实际报告的 Target。
- HIL now provides non-flashing L151/L431/U535 profiles with exact Cortex-M expectations and
  retained JSON/JUnit evidence. CI covers Windows Python 3.10-3.13 plus Linux 3.13; tagged
  releases publish wheel/sdist/checksums to GitHub after PyPI succeeds. / HIL 新增不烧录的
  L151/L431/U535 配置及精确内核断言，并保留 JSON/JUnit 证据；CI 覆盖 Windows Python
  3.10-3.13 与 Linux 3.13，标签发行在 PyPI 成功后向 GitHub 发布 wheel、sdist 和校验和。

## [0.4.0] - 2026-07-14

### Tooling / 工具链

- Added `.github/workflows/release.yml`: pushing a `v*` tag now runs the quality gate (ruff / pytest / compileall), builds the sdist + wheel, checks the metadata with `twine`, and publishes to **PyPI via Trusted Publishing (OIDC)** — no API token is stored in the repo. `workflow_dispatch` runs everything except the publish step for a safe dry run. One-time PyPI trusted-publisher + `pypi` environment setup is documented in `docs/release.md`. 新增 `.github/workflows/release.yml`：推送 `v*` 标签即跑质量门禁、构建 sdist + wheel、用 `twine` 校验元数据，并通过 **PyPI 可信发布 (OIDC)** 发布（仓库不存 token）；`workflow_dispatch` 可做除发布外的安全演练；一次性配置见 `docs/release.md`。

## [0.3.0] - 2026-07-01

First tagged release. Turns the STM32 GDB MCP server into a **spec-to-silicon autonomous pipeline**: a netlist plus a product spec becomes a framework design, HAL code, and a machine-checked acceptance spec, then hands off to the bounded closed-loop debug-verify already in the server. The machine layer stays deterministic and never hallucinates — every unknown surfaces as an honest `unresolved` / `located:false` / `TODO` / `conflict` marker rather than a guess. 首个打标签发布：把 STM32 GDB MCP 服务器演进为**从规格到芯片的自主流水线**——网表加产品规格生成框架设计、HAL 代码与机检验收规格，随后交接给服务器内既有的有界闭环调试验证；机器层保持确定性、绝不臆造，一切未知都以诚实的 `unresolved` / `located:false` / `TODO` / `conflict` 标记呈现，而非猜测。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar G — end-to-end orchestration)

- The whole deterministic **design half** now runs in a single call. Until now, turning a netlist plus a product spec into a flashable skeleton meant hand-chaining seven tools in the right order, wiring each output into the next input, and manually collecting the `unresolved` gaps every stage reports independently -- the last of the five pipeline-review weak points. The new **`run_pipeline`** capstone tool re-dispatches the existing, individually verified tools in dependency order (`import_netlist? → import_spec? → design_framework → solve_clock_tree? → solve_timer? → render_framework → synthesize_acceptance`) and returns one consolidated report, bringing the tool count to 79. **Pure orchestration -- nothing new is guessed here**: the only added logic is choosing which stages to run (optional stages run only when their input is present; `solve_timer` is gated on the post-design plan's timer targets) with what arguments, and aggregating every stage's honest `unresolved` / `conflict` items -- each tagged with its originating stage and type -- into a single "human decisions / data still needed" list. Honest by construction: a required-stage hard error (no board, invalid input) stops the run and is reported as `pipeline_status = "blocked"` at that stage, keeping the sub-tool's own error code and message; expected gaps (an alternate-function number needing a pin DB, an unmodelled clock device) are **not** failures -- the pipeline runs through and surfaces them as `complete_with_unresolved`; a clean run is `complete`. The report hands back the products in hand -- the `mcu`, the rendered `files`, and the `acceptance` spec highlights -- always as a success envelope. Deterministic design half only: it stops before build / flash / verify (the hardware half, already orchestrated by the Pillar C acceptance loop) and hands off.
- 现在整个确定性的**设计前半程**都能一次调用完成。此前，把网表加产品规格变成可烧录骨架，意味着要按正确顺序手工串起七个工具、把每个输出接到下一个输入、并手动收集每个阶段各自上报的 `unresolved` 缺口——这正是流水线评审五个薄弱点中的最后一个。新增的收官工具 **`run_pipeline`** 会按依赖顺序重新派发既有的、已各自验证过的工具（`import_netlist? → import_spec? → design_framework → solve_clock_tree? → solve_timer? → render_framework → synthesize_acceptance`），并返回一份汇总报告，使工具总数增至 79。**纯编排——这里不臆造任何新东西**：唯一新增的逻辑是决定运行哪些阶段（可选阶段仅在其输入存在时运行；`solve_timer` 依据设计后计划中的定时器目标决定）、以何参数运行，以及把每个阶段各自诚实的 `unresolved` / `conflict` 项——每项都标注其来源阶段与类型——汇聚成一份“待人决策 / 仍需数据”清单。天生诚实：必需阶段的硬错误（无板卡、非法输入）会中止运行并在该阶段以 `pipeline_status = "blocked"` 如实上报，保留子工具自身的错误码与消息；而预期内的缺口（需要引脚库的复用功能号、未建模的时钟器件）**不算失败**——流水线会照常跑完并以 `complete_with_unresolved` 呈现；干净跑完则为 `complete`。报告把成品直接交到手上——`mcu`、渲染出的 `files`、以及 `acceptance` 规格要点——且始终以成功信封返回。仅限确定性设计前半程：它止步于编译 / 烧录 / 验证（硬件后半程，已由 Pillar C 验收环编排），随后交接。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar F — data-driven device packs)

- Adding STM32 family coverage is now "supply verified data", never "trust the model". The four device-specific fact tables the deterministic solvers depend on -- the clock PLL profile, the DMA request-routing table, the irregular NVIC vectors, and which timers sit on APB2 / are 32-bit -- were hardcoded for STM32F4 / L4 inside the solvers, so every new family meant hand-coding another datasheet table (a hallucination risk the machine layer must never take). Those facts now live in a pure **`device_packs`** registry keyed by family. A **device pack** is a validated JSON object (schema `stm32-device-pack/v1`) of verified facts for one family, with optional `clock` / `dma` / `nvic` / `timer` sections; **STM32F4 and STM32L4 ship as built-in packs** with their facts relocated *verbatim*, so their behavior is byte-identical. `dma_solver` / `interrupt_solver` / `timer_solver` / `clock_solver` now read every device fact through registry accessors -- their public signatures are unchanged. The new **`load_device_pack`** tool registers a pack from a `path` or inline `pack` (`allow_override` to shadow a built-in; called with no arguments it reports current coverage), bringing the tool count to 78. This generalizes the same data-driven discipline that GPIO **alternate-function** numbers already used (a CubeMX `db_path` / `af_map`): the machine owns the logic, verifiable data supplies the device fact. Honest by construction -- a malformed pack is rejected with the full list of problems and never half-loaded, shadowing a built-in needs `allow_override`, and a family with no pack stays honestly `unresolved` (a guessed DMA stream or PLL profile is never emitted). Covering G4 / F7 / H7 or a new peripheral kind is now a follow-up that supplies a verified pack, not a code change.
- 扩展 STM32 系列覆盖现在是“提供经核验的数据”，而不再是“相信模型的记忆”。确定性求解器所依赖的四张器件相关事实表——时钟 PLL 配置、DMA 请求路由表、不规则的 NVIC 向量、以及哪些定时器位于 APB2 / 为 32 位——原先在各求解器内为 STM32F4 / L4 硬编码，因此每加一个系列都意味着再手写一张数据手册表格（这是机器层绝不能承担的臆造风险）。这些事实现在集中到一个纯粹的、按系列索引的 **`device_packs`** 注册表中。一个 **device pack（器件包）** 是针对单个系列、经过校验的 JSON 对象（schema `stm32-device-pack/v1`），含可选的 `clock` / `dma` / `nvic` / `timer` 段；**STM32F4 与 STM32L4 作为内置包**，其事实*原样*迁入，因此行为逐字节一致。`dma_solver` / `interrupt_solver` / `timer_solver` / `clock_solver` 现在都通过注册表访问器读取每一项器件事实——它们的公共签名保持不变。新增 **`load_device_pack`** 工具可从 `path` 或内联 `pack` 注册器件包（`allow_override` 用于覆盖内置包；不带参数调用时报告当前覆盖情况），工具总数增至 78。这把 GPIO **复用功能**号早已采用的数据驱动纪律（CubeMX 的 `db_path` / `af_map`）推广开来：机器负责逻辑，可核验的数据提供器件事实。天生诚实——畸形的器件包会连同完整问题清单一并被拒绝、绝不半加载，覆盖内置包需要 `allow_override`，没有器件包的系列如实保持 `unresolved`（绝不发出臆造的 DMA 流或 PLL 配置）。覆盖 G4 / F7 / H7 或新的外设种类，现在成了“提供一个经核验的器件包”的后续工作，而非改代码。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar E — failure→source provenance)

- A failing acceptance check now points straight at the line of init code that was supposed to make it pass. Every check the machine derives carries a `provenance` join key taken **verbatim from the plan** (an RCC clock macro, an IRQ vector name, a port-pin like `PA9`, or the stopped-at symbol); `render_framework` returns a `source_map` scanned from the rendered init text (per file: the init functions with their line spans, plus the tagged constructs -- `clock_enable` / `nvic_enable` / `gpio_mode` -- each with its 1-based line); and `synthesize_acceptance` welds the two at synth time so every stored check gains `provenance.source = {located, file, init_fn, line, text}`. Because `evaluate_acceptance` threads that provenance onto every **non-pass** result, a failing `run_acceptance` verdict **and** every Pillar-C debug-loop verdict now carry `result.provenance.source` -- e.g. `bsp_init.c:123 in MX_USART1_UART_Init` -- so a fix is precision-guided instead of a whole-file hunt. It stays honest and deterministic like the rest of the machine layer: the join is compiler-debug-line-style (one check <- one plan element <- one rendered construct), never a fuzzy guess; a stopped-at symbol that is not an emitted init function, or a construct the plan never emitted (an unresolved/TODO, or plan drift since synth), is surfaced as `located:false` with a reason, never a fabricated file/line; passing checks stay lean (no provenance noise). No new tool -- provenance is baked into the spec at synth time and rides the existing `synthesize_acceptance` / `run_acceptance` surface, so the tool count stays 77.
- 验收检查失败时，现在能直接指向本应让它通过的那一行初始化代码。机器派生的每条检查都带有一个**从计划原样取来**的 `provenance` 关联键（RCC 时钟宏、IRQ 向量名、像 `PA9` 这样的端口引脚，或停驻符号）；`render_framework` 返回一份从渲染出的初始化文本扫描得到的 `source_map`（逐文件：各初始化函数及其行区间，以及带标签的构造——`clock_enable` / `nvic_enable` / `gpio_mode`——每个都带以 1 起始的行号）；而 `synthesize_acceptance` 在综合时把两者焊接起来，使每条存储的检查获得 `provenance.source = {located, file, init_fn, line, text}`。由于 `evaluate_acceptance` 把该来源信息附加到每条**非通过**结果上，失败的 `run_acceptance` 判据以及每次 Pillar-C 调试环判据现在都带有 `result.provenance.source`——例如 `bsp_init.c:123 in MX_USART1_UART_Init`——于是修复是精确制导的，而不是全文件翻找。它与机器层其余部分一样诚实且确定：这种关联如同编译器调试行信息（一条检查 <- 一个计划元素 <- 一处渲染构造），绝非模糊猜测；若某停驻符号不是被发出的初始化函数、或某构造是计划从未发出的（unresolved/TODO，或综合之后计划发生漂移），则如实呈现为 `located:false` 并附原因，绝不臆造文件/行；通过的检查保持精简（无 provenance 噪声）。无新增工具——provenance 在综合时烘焙进规格，沿用既有的 `synthesize_acceptance` / `run_acceptance` 接口，工具总数保持 77。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (deeper auto-derived acceptance)

- The machine-generated acceptance judge now verifies more of what the plan actually does. On top of the no_fault check and RCC clock-enable checks, `synthesize_acceptance` derives two more honest kinds. **NVIC ISER** checks -- for every interrupt the plan enables (peripheral vectors *and* DMA stream vectors), assert the Cortex-M set-enable bit is set (`ISER[n] = 0xE000E100 + 4*n`, IRQ `k` -> bit `k % 32`); the only device-specific fact, the IRQ *number* for a vector name, comes from the loaded SVD (new `svd_parser.interrupt_numbers()`) or an explicit `irq_map`. **GPIO MODER** checks -- for every configured pin, a masked-equality assert that its two mode bits are AF (`0b10`) or analog (`0b11`), with the port base from the SVD's `GPIO<port>.MODER` address or a `gpio_map`. Both placements are architecture-standard, so once the one device-specific number/base is resolved the check is exact; anything unresolvable is surfaced in `unresolved`, never guessed, and STM32F1 GPIO (CRL/CRH, not MODER) is skipped honestly. Peripheral-enable bits (USART `UE`, SPI `SPE`, ...) stay deliberately out of scope: not arch-standard and HAL's post-Init state is non-uniform, so a derived check could falsely fail. The tool gains `irq_map` / `gpio_map` / `include_nvic` / `include_gpio` and reports `resolver_sources` + `nvic_checks` / `gpio_checks`.
- 机器生成的验收判据现在能核对计划实际所做的更多事情。在 no_fault 与 RCC 时钟使能检查之上，`synthesize_acceptance` 又确定性地派生出两类诚实检查。**NVIC ISER** 检查——对计划使能的每个中断（外设向量*以及* DMA 流向量），断言 Cortex-M 置位使能位已置（`ISER[n] = 0xE000E100 + 4*n`，IRQ `k` -> 位 `k % 32`）；其中唯一与器件相关的事实——向量名对应的 IRQ *号*——来自已加载的 SVD（新增 `svd_parser.interrupt_numbers()`）或显式 `irq_map`。**GPIO MODER** 检查——对每个已配置引脚，用带掩码的相等断言其两位模式为 AF（`0b10`）或模拟（`0b11`），端口基址取自 SVD 的 `GPIO<port>.MODER` 地址或 `gpio_map`。两处地址都是架构标准，因此只要那一个器件相关的号/基址被解析出来，检查就是精确的；任何无法解析的都在 `unresolved` 中呈现、绝不臆造，而 STM32F1 的 GPIO（用 CRL/CRH 而非 MODER）被诚实地跳过。外设使能位（USART `UE`、SPI `SPE` 等）仍被有意排除：它们不是架构标准，且 HAL 在 Init 后的状态不统一，派生检查可能误报。工具新增 `irq_map` / `gpio_map` / `include_nvic` / `include_gpio`，并返回 `resolver_sources` 与 `nvic_checks` / `gpio_checks`。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (upstream product-spec guard)

- New **`import_spec`** tool + `spec_model.py` close the pipeline's last hand-written link that had **no machine guard** -- and the most upstream one, where a mistranslation would silently propagate through every deterministic stage below and generate precisely-wrong code. Instead of hand-writing HAL macros into `design_framework`, you give a **controlled-vocabulary product spec** in human/product terms -- UART `framing` '8N1', `direction` 'txrx', `flow_control` 'rtscts'; SPI `role`, `spi_mode` 0..3, `data_size`, `bit_order`; I2C `speed`, `addressing`; ADC `resolution`, `conversion`; a timer `update_hz`; plus `dma` / `interrupt` / `priority` opt-ins -- and the machine expands it to design params deterministically, then `design_framework(from_spec=true)` builds the plan (explicit design keys still win when both are given). Framing follows HAL's rule that the parity bit lives inside WordLength (8E1 -> `UART_WORDLENGTH_9B` + `UART_PARITY_EVEN`); SPI mode 0..3 -> the standard CPOL/CPHA pair. And it is honest like every other pillar: the spec is cross-checked against the imported netlist, so a peripheral the board does not wire is a `conflict` (left out of the design, no code for absent hardware), an intent key or value the machine does not model is `unresolved`, and the clock- and family-dependent I2C bus-timing register is recorded as a target but never fabricated -- surfaced, never guessed. The agent's creative job shrinks to "turn the human requirements doc into a controlled spec"; the mechanical, error-prone translation is now deterministic.
- 新增 **`import_spec`** 工具 + `spec_model.py`，补上了流水线上最后一个 **没有机器护栏**的手写环节——而且是最上游的那个：这里翻译错了会悄无声息地传到下游每一个确定性阶段，生成精确错误的代码。不再让 agent 向 `design_framework` 手写 HAL 宏，而是用人类/产品术语给出一份 **受控词汇的产品规格**——UART 的 `framing` '8N1'、`direction` 'txrx'、`flow_control` 'rtscts'；SPI 的 `role`、`spi_mode` 0..3、`data_size`、`bit_order`；I2C 的 `speed`、`addressing`；ADC 的 `resolution`、`conversion`；定时器的 `update_hz`；以及 `dma` / `interrupt` / `priority` 开关——机器确定性地将其展开为 design 参数，再由 `design_framework(from_spec=true)` 构建方案（两者同时给出时显式 design 键优先）。framing 遵循 HAL "校验位计入 WordLength" 的规则（8E1 -> `UART_WORDLENGTH_9B` + `UART_PARITY_EVEN`）；SPI mode 0..3 -> 标准的 CPOL/CPHA 组合。与其他支柱一样诚实：规格会与导入的网表交叉校验，板子没有接的外设是 `conflict`（不进设计，不为不存在的硬件生成代码），机器不建模的键或值是 `unresolved`，而依赖时钟与系列的 I2C 总线时序寄存器只记录目标但绝不臆造——呈现，而非猜测。agent 的创造性工作缩小为“把人类需求文档变成受控规格”，而易错的机械翻译现在是确定性的。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar D Tier 3 — DMA association)

- `design_framework` now **auto-attaches DMA streams** to a peripheral straight from intent and reuses the NVIC backbone for the transfer interrupt. Opt in per peripheral (`design={'USART1': {'dma': true}}`, or `'rx'` / `'tx'` / `['rx','tx']`, plus an optional `dma_priority`) and the generated init emits the full `DMA_HandleTypeDef` wiring -- `Instance`, the request selector (`Init.Request = DMA_REQUEST_n` on L4, `Init.Channel = DMA_CHANNEL_n` on F4), direction, the `__HAL_RCC_DMAn_CLK_ENABLE`, `HAL_DMA_Init`, and `__HAL_LINKDMA(&hperiph, hdmarx/hdmatx/DMA_Handle, hdma_...)` -- followed by the DMA stream/channel `HAL_NVIC_SetPriority` + `HAL_NVIC_EnableIRQ` and one ISR per DMA vector dispatching into `HAL_DMA_IRQHandler`. The request routing is a fixed hardware fact encoded in a **verified** per-family table (RM0090 F4 stream+channel / RM0394 L4 channel+CSELR request) covering USART1 / SPI1 / I2C1 / ADC1, cross-checked against ground-truth CubeMX output (an AI summary got the SPI1/ADC1 request numbers wrong -- exactly why the machine layer never guesses). The DMA stream IRQ vector itself is *derived* from the resolved stream by the regular `DMAc_Streams_IRQn` / `DMAc_Channels_IRQn` rule. Deterministic and honest, like the rest of the machine layer: a peripheral or family not in the table, an ADC transmit mismatch, or two peripherals colliding on one DMA instance is surfaced as `dma_unresolved` / `dma_conflict` and rendered as a clear `TODO`, never a guessed stream. No new tool: DMA rides the existing `design_framework` design param, so the tool count is unchanged.
- `design_framework` 现在直接从意图为外设 **自动挂接 DMA 流**，并复用 NVIC 骨干处理传输中断。逐外设按需开启（`design={'USART1': {'dma': true}}`，或 `'rx'` / `'tx'` / `['rx','tx']`，以及可选的 `dma_priority`），生成的初始化即发出完整的 `DMA_HandleTypeDef` 连线——`Instance`、请求选择子（L4 上 `Init.Request = DMA_REQUEST_n`，F4 上 `Init.Channel = DMA_CHANNEL_n`）、方向、`__HAL_RCC_DMAn_CLK_ENABLE`、`HAL_DMA_Init`、以及 `__HAL_LINKDMA(&hperiph, hdmarx/hdmatx/DMA_Handle, hdma_...)`——随后是 DMA 流/通道的 `HAL_NVIC_SetPriority` + `HAL_NVIC_EnableIRQ`，以及每个 DMA 向量一个调用 `HAL_DMA_IRQHandler` 的 ISR。请求路由是固定的硬件事实，编码于一份**已核实**的逐系列表（RM0090 F4 流+通道 / RM0394 L4 通道+CSELR 请求），覆盖 USART1 / SPI1 / I2C1 / ADC1，并与 CubeMX 实际输出交叉校验（某 AI 摘要把 SPI1/ADC1 的请求号给错了——这正是机器层绝不臆测的原因）。DMA 流中断向量本身由已解析的流按规则 `DMAc_Streams_IRQn` / `DMAc_Channels_IRQn` *推导*。与机器层其余部分一致，确定且诚实：表中没有的外设或系列、ADC 发送方向不匹配、或两个外设冲突于同一 DMA 实例，都以 `dma_unresolved` / `dma_conflict` 呈现并渲染为明确的 `TODO`，绝不臆测。无新增工具：DMA 沿用既有的 `design_framework` 设计参数，工具总数不变。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar D Tier 3 — NVIC interrupt backbone)

- `design_framework` now wires the **NVIC interrupt backbone** for a peripheral straight from intent: opt in per peripheral (`design={'USART1': {'nvic': true}}`, or `nvic_priority: 5` / `[preempt, sub]`, or an explicit `irqn=` override) and the generated init emits `HAL_NVIC_SetPriority` + `HAL_NVIC_EnableIRQ` for every resolved vector plus one dispatching interrupt service routine per vector that calls the matching HAL handler (`HAL_UART_IRQHandler`, `HAL_I2C_EV/ER_IRQHandler`, `HAL_TIM_IRQHandler`, ...). Vector names that follow the universal CMSIS rule are derived (uart/spi -> `{name}_IRQn`; i2c -> `{name}_EV_IRQn` + `{name}_ER_IRQn` on families with the EV/ER split); the irregular shared vectors (TIM2-5, TIM6_DAC, ADC) come from a built-in per-family table (F4/L4). A shared vector emits a single ISR that fans out to every attached handle, so no duplicate-symbol errors. Deterministic and honest, like the rest of the machine layer: a peripheral with no explicit priority gets a documented default (preempt 5 / sub 0, flagged for RTOS review), and an interrupt whose vector is genuinely unknown -- advanced timers TIM1/TIM8, folded TIM9-17, an i2c on a family without the EV/ER split -- is surfaced as `nvic_unresolved` and rendered as a clear `TODO: enable <periph> interrupt`, never a guessed IRQn (supply `irqn=` to resolve). No new tool: interrupts ride the existing `design_framework` design param, so the tool count is unchanged.
- `design_framework` 现在直接从意图接好外设的 **NVIC 中断骨干**：逐外设按需开启（`design={'USART1': {'nvic': true}}`，或 `nvic_priority: 5` / `[抢占, 子优先级]`，或显式 `irqn=` 覆盖），生成的初始化即为每个已解析向量发出 `HAL_NVIC_SetPriority` + `HAL_NVIC_EnableIRQ`，并为每个向量生成一个分发式中断服务程序，调用对应的 HAL 处理函数（`HAL_UART_IRQHandler`、`HAL_I2C_EV/ER_IRQHandler`、`HAL_TIM_IRQHandler` 等）。符合 CMSIS 通用规则的向量名自动推导（uart/spi -> `{name}_IRQn`；i2c 在具备 EV/ER 拆分的族系上 -> `{name}_EV_IRQn` + `{name}_ER_IRQn`）；不规则的共享向量（TIM2-5、TIM6_DAC、ADC）取自内置的逐族系表（F4/L4）。共享向量只生成一个 ISR 并扇出到每个挂接句柄，避免重复符号错误。与机器层其余部分一致，确定且诚实：未显式给优先级的外设采用有文档记录的默认值（抢占 5 / 子 0，并标注供 RTOS 复核），而向量确实未知的中断——高级定时器 TIM1/TIM8、折叠的 TIM9-17、无 EV/ER 拆分族系上的 i2c——会以 `nvic_unresolved` 呈现并渲染为明确的 `TODO: enable <外设> interrupt`，绝不臆测 IRQn（传入 `irqn=` 即可解析）。无新增工具：中断沿用既有的 `design_framework` 设计参数，工具总数不变。

### Spec-to-silicon pipeline / 芯片流水线 (Pillar D Tier 3 — timer base-frequency solver)

- New `solve_timer` tool turns a timer's **target update frequency into concrete `Prescaler` (PSC) and `Period` (ARR)** register values. Record intent with `design_framework(design={'TIM3': {'update_hz': 1000}})`, solve the clock tree, then `solve_timer` fills the two values that used to be `/* TODO */` holes. The timer input clock (TIMxCLK) is derived from the solved clock tree via the STM32 `PCLKx x1/x2` rule, and the APB bus plus 16/32-bit counter width are resolved per family (F4/L4). Deterministic and honest: an exact target yields zero-error PSC/ARR, an inexact one reports the achieved frequency and ppm error, and an unrepresentable target or an unknown timer bus is surfaced (`no_clock_solution` / `bus_unknown` / `target_too_fast` / `target_too_slow`), never guessed. Pass `timer_clock_hz=` for a pure what-if.
- 新增 `solve_timer` 工具：把定时器的**目标更新频率自动求解为具体的 `Prescaler`（PSC）与 `Period`（ARR）**寄存器值。用 `design_framework(design={'TIM3': {'update_hz': 1000}})` 记录意图，求解时钟树后，`solve_timer` 即可填上原先是 `/* TODO */` 的两个值。定时器输入时钟（TIMxCLK）依据 STM32 的 `PCLKx x1/x2` 规则从已求解的时钟树推导，APB 总线与 16/32 位计数器位宽按系列（F4/L4）解析。确定性且诚实：目标可整除时给出零误差 PSC/ARR，不可整除时报告实际频率与 ppm 误差，无法表示的目标或未知的定时器总线会被如实标注（`no_clock_solution` / `bus_unknown` / `target_too_fast` / `target_too_slow`），绝不臆测。传入 `timer_clock_hz=` 可做纯假设推演。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar D Tier 3 — complete peripheral .Init structs)

- `design_framework` now emits **complete, valid peripheral `.Init` structs** instead of only the handful of fields the engineer typed. Previously `design={'USART1': {'baud': 115200}}` rendered a struct with `BaudRate` set but `WordLength` / `StopBits` / `Parity` / `Mode` / `OverSampling` left uninitialized — a latent bug that hands the HAL stack-junk configuration. Every mandatory member is now filled with the HAL-standard default CubeMX itself emits (UART 8N1 / 16x oversample / TX+RX; SPI master / 8-bit / mode 0 / MSB; I2C 7-bit addressing / no-stretch; TIM up-counting / div1), and a few values are derived straight from the netlist: UART hardware flow control from the RTS/CTS pins (`UART_HWCONTROL_RTS_CTS` / `_RTS` / `_CTS` / `_NONE`) and SPI NSS management from a hardware NSS/CS pin (`SPI_NSS_HARD_OUTPUT` vs `_SOFT`). Every field is tagged `explicit` / `derived` / `default` and rendered with a trailing `/* default */` or `/* derived: ... */` comment, with precedence explicit > derived > default so your value always wins. True to the deterministic layer, values that genuinely need a human decision and have no safe universal default — UART baud, TIM Prescaler/Period, I2C Timing/ClockSpeed (variant- and clock-dependent) — are never invented: they surface as `param_unresolved` and render as a clear `TODO: set <handle>.Init.<field>`. / `design_framework` 现在生成**完整、有效的外设 `.Init` 结构体**，而非仅工程师手写的那几个字段。此前 `design={'USART1': {'baud': 115200}}` 渲染出的结构体只设了 `BaudRate`，而 `WordLength` / `StopBits` / `Parity` / `Mode` / `OverSampling` 未初始化——一个会把栈上垃圾值当配置交给 HAL 的隐患。现在每个强制成员都用 CubeMX 本身会生成的 HAL 标准默认值填充（UART 8N1 / 16 倍过采样 / 收发；SPI 主机 / 8 位 / 模式0 / MSB；I2C 7 位地址 / 不拉伸；TIM 向上计数 / div1），并从网表直接派生几个值：UART 硬件流控由 RTS/CTS 引脚推导（`UART_HWCONTROL_RTS_CTS` / `_RTS` / `_CTS` / `_NONE`）、SPI NSS 由硬件 NSS/CS 引脚推导（`SPI_NSS_HARD_OUTPUT` 或 `_SOFT`）。每个字段标注 `explicit` / `derived` / `default` 并带尾部 `/* default */` 或 `/* derived: ... */` 注释，优先级 explicit > derived > default，你的显式值总是胜出。恰守确定性层原则：真正需要人为决策且无安全通用默认值的参数——UART 波特率、TIM Prescaler/Period、I2C Timing/ClockSpeed（因外设版本与内核时钟而异）——绝不臆测：它们以 `param_unresolved` 呈现，并渲染为明确的 `TODO: set <handle>.Init.<field>`。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar D Tier 3 — GPIO alternate-function resolution)

- `design_framework` now derives GPIO **alternate-function numbers** from the pin-capability DB, erasing the last routine hand-written gap in the generated init code. Pin-capability entries accept an optional integer `"af"`, so the same CubeMX-derived DB that checks AF *legality* (`validate_board`) now also supplies the AF *number* during synthesis. Point `design_framework` at the DB (`db_path`, or the `STM32_GDB_MCP_PIN_DB` env, mirroring `validate_board`) and the rendered code carries concrete `GPIO_AF<n>_<PERIPH>` values instead of `TODO: Alternate` markers — with zero hand-written `af_map`. An explicit `af_map` still wins per pin (it is merged on top of the DB), so you can correct or extend the DB without restating every pin. Honest by construction: a pin the DB does not know stays an `af_unknown` / datasheet `TODO`, never a guessed number, and a bad `db_path` is an explicit `invalid_db` error. / `design_framework` 现在从引脚能力库推导 GPIO **复用功能号**，抹去生成初始化代码中最后一处常规手写缺口。引脚能力条目新增可选整数 `"af"`，于是同一份 CubeMX 导出的库——既用于校验 AF *合法性*（`validate_board`），现在也在合成时提供 AF *编号*。将 `design_framework` 指向该库（`db_path`，或 `STM32_GDB_MCP_PIN_DB` 环境变量，与 `validate_board` 一致），渲染出的代码就带有具体的 `GPIO_AF<n>_<PERIPH>` 而非 `TODO: Alternate` 标记——无需任何手写 `af_map`。显式 `af_map` 仍按引脚优先（叠加在库之上），可在不重写每个引脚的情况下修正或扩展该库。本质上诚实：库中未知的引脚仍保留 `af_unknown` / 数据手册 `TODO`，绝不臆测编号；错误的 `db_path` 则是明确的 `invalid_db` 错误。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar D Tier 3 — clock-tree solver)

- Added `solve_clock_tree`: synthesize a concrete `SystemClock_Config()` for the session's FrameworkPlan — filling the single most conspicuous hand-written gap in the generated init code. Given a clock source (HSE + crystal Hz, or HSI) and a target SYSCLK, it computes the exact PLL dividers (M/N, PLLP on F4 or PLLR on L4, plus Q for an exact 48 MHz USB/SDIO/RNG clock), the AHB/APB bus prescalers, and the flash wait-states by pure bounded datasheet math, then stores the result on the plan so the next `render_framework` emits a real HAL clock configuration instead of a TODO stub. Deterministic and honest, like the rest of the machine layer: an unmodelled device (no built-in profile and no explicit `profile`), an HSE with no crystal frequency, or an infeasible target is surfaced in `unresolved`, never guessed. Built-in profiles ship for STM32F401/F407/F411 and mainstream L4 (<=80 MHz); the golden configs match vendor output (F407 HSE 8 MHz -> 168 MHz with exact 48 MHz USB; L431 HSI16 -> 80 MHz). This closes the last deterministic gap in 网表图 + 产品规格 -> 框架设计 + 代码编写. / 新增 `solve_clock_tree`：为会话的 FrameworkPlan 合成具体的 `SystemClock_Config()`——填补生成初始化代码中最显眼的手写空白。给定时钟源（HSE + 晶振 Hz，或 HSI）与目标 SYSCLK，它用纯数学精确求解 PLL 分频（M/N、F4 的 PLLP 或 L4 的 PLLR，以及用于精确 48 MHz USB/SDIO/RNG 的 Q）、AHB/APB 总线分频、以及 Flash 等待周期，再将结果存入 plan，使下一次 `render_framework` 生成真实的 HAL 时钟配置而非 TODO 桩。与机器层其余部分一致，确定且诚实：未建模的器件（无内置档案且未传 `profile`）、缺少晶振频率的 HSE、或不可行的目标都列入 `unresolved` 而非臆测。内置档案覆盖 STM32F401/F407/F411 与主流 L4（<=80 MHz）；黄金配置与原厂输出一致（F407 HSE 8 MHz -> 168 MHz 含精确 48 MHz USB；L431 HSI16 -> 80 MHz）。至此“网表图 + 产品规格 -> 框架设计 + 代码编写”的最后一个确定性缺口已补齐。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar D Tier 3 — auto-derived acceptance)

- Added `synthesize_acceptance`: auto-derive a machine-checked **AcceptanceSpec** directly from the synthesized FrameworkPlan (Pillar D) and load it as the session's acceptance judge — so even the pass/fail judge is now machine-generated, welding design synthesis (D) to the acceptance judge (B1) and the bounded loop (C). It always emits a `no_fault` check (init must not HardFault — a target-independent ARM fact) and, for every clock the plan enables, a `memory_u32` `bits_set` check on the RCC enable bit, resolving each bit's placement from the session's loaded SVD or an explicit `register_map`. True to the deterministic layer, any clock whose RCC bit cannot be resolved is surfaced in `unresolved`, never guessed; the scope is deliberately bounded to `no_fault` + RCC clock-enable checks (peripheral-enable and GPIO-mode checks are deferred because their register layouts differ across families). / 新增 `synthesize_acceptance`：直接从已合成的 FrameworkPlan（Pillar D）自动推导机器可校验的 **AcceptanceSpec** 并载入为该会话的验收裁判——至此连“通过/失败”裁判也由机器生成，把设计合成（D）、验收裁判（B1）与有界闭环（C）焊接为一体。它始终生成一个 `no_fault` 断言（初始化不得触发 HardFault——与目标无关的 ARM 事实），并为计划使能的每个时钟生成一个针对 RCC 使能位的 `memory_u32` `bits_set` 断言，其位偏移从会话已加载的 SVD 或显式 `register_map` 解析。恪守确定性层原则：任何无法解析 RCC 位的时钟都列入 `unresolved` 而非臆测；范围刻意限定为 `no_fault` + RCC 时钟使能断言（外设使能与 GPIO 模式断言因各族系寄存器布局差异过大而暂缓）。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar D — design synthesis)

- Added `design_framework`, `describe_framework`, and `render_framework`: synthesize a deterministic **FrameworkPlan** from the imported netlist board model (Pillar A) plus an optional per-peripheral design config, then render it to a HAL C init skeleton (`bsp_init.c` / `bsp_init.h`). The solver derives which clocks to enable, how each pin must be muxed (AF push-pull / open-drain / analog, pull, speed), and which peripheral init blocks to emit — in dependency order (clocks → GPIO → peripherals). Everything derivable from the board alone is exact; a value that needs target data (a GPIO alternate-function number) or a human decision (a baud rate) is surfaced in `unresolved` and rendered as a clearly marked `TODO`, never guessed. This closes the last hand-written link in the pipeline — 网表图 + 产品规格 → 框架设计 + 代码编写 is now machine-generated scaffolding the agent completes, flashes, and verifies via the acceptance loop (Pillar C). / 新增 `design_framework` / `describe_framework` / `render_framework`：从已导入的网表板级模型（Pillar A）及可选的逐外设设计配置合成确定性的 **FrameworkPlan**，再渲染为 HAL C 初始化骨架（`bsp_init.c` / `bsp_init.h`）。求解器推导需使能哪些时钟、每个引脚如何复用（复用推挽/开漏/模拟、上下拉、速度）、以及要生成哪些外设初始化块——并按依赖顺序（时钟 → GPIO → 外设）排列。凡从板级模型可推导的均为精确值；需要目标数据（GPIO 复用功能号）或人为决策（波特率）的值则列入 `unresolved` 并渲染为明确的 `TODO`，绝不臆测。至此流水线最后一个靠手写的环节打通——“网表图 + 产品规格 → 框架设计 + 代码编写”现为机器生成的脚手架，由 agent 补全、烧录，并经验收闭环（Pillar C）验证。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar C — bounded acceptance loop)

- Added `start_acceptance_loop`, `run_acceptance_iteration`, and `acceptance_loop_status`: a **bounded, agent-driven** closed loop that ties the netlist board model (Pillar A) and the AcceptanceSpec judge (Pillar B1) together. Each iteration does one deterministic *build → flash → run-to-state → evaluate* pass and returns an objective decision (`converged` / `should_continue` / `exhausted` / `stalled`) plus the exact checks still to fix. The machine owns the mechanics and the bounds — it stops on convergence, on `max_iterations`, or when the same checks keep failing (`stall_patience`) — while the agent supplies only the creative step (the code fix) between iterations. Build or run-to failures are recorded as a `phase_error`, never a crash; a terminal loop refuses to re-run unless `force=true`. This closes the full spec-to-silicon loop: 网表图 + 产品规格 → 框架/代码 → 调试验证 → 不过则继续改代码. / 新增 `start_acceptance_loop` / `run_acceptance_iteration` / `acceptance_loop_status`：一个**有界的、由 agent 驱动**的闭环，把网表板级模型（Pillar A）与 AcceptanceSpec 裁判（Pillar B1）串起来。每次迭代执行一轮确定性的*编译 → 烧录 → 运行到指定状态 → 求值*，并返回客观决策（`converged` / `should_continue` / `exhausted` / `stalled`）及仍需修复的具体断言。机器掌控机制与边界——收敛、达到 `max_iterations`、或同一批断言反复失败（`stall_patience`）时停止——而 agent 只在迭代间负责创造性的一步（改代码）。编译或运行失败记为 `phase_error`，而非崩溃；已终止的回路除非 `force=true` 否则拒绝重跑。至此完整的“从规格到芯片”闭环打通。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar B1 — acceptance)

- Added `load_acceptance`, `run_acceptance`, and `describe_acceptance`: turn a product spec into a machine-checked **AcceptanceSpec** (deterministic checks — `memory_u32` for any memory-mapped register, `variable` for a C global, `core_register`, `no_fault`, and `stopped_at`) and evaluate it against live silicon, returning a per-check pass/fail/error verdict. This is the closed-loop *judge* that lets an agent decide “verification failed → keep fixing” objectively; an unreadable target is reported as `error`, never a silent pass. / 新增 `load_acceptance` / `run_acceptance` / `describe_acceptance`：将产品规格转为机器可校验的 **AcceptanceSpec**（确定性断言——`memory_u32` 适用于任意内存映射寄存器、`variable` 读 C 全局变量、`core_register`、`no_fault`、`stopped_at`）并对真实芯片状态求值，逐项返回 通过/失败/错误 裁决。这是闭环的“裁判”，让 agent 客观地判定“验证不过→继续修改”；无法读取的目标报为 `error`，绝不静默通过。

### Spec-to-silicon pipeline / 从规格到芯片流水线 (Pillar A)

- Added `import_netlist` and `describe_board`: parse a schematic netlist (KiCad `.net`) into a machine-readable BoardDescription — MCU part/family/line, a per-pin map (package pin → port pin → net → inferred peripheral function), and power/ground nets — the input contract for automated framework design. / 新增 `import_netlist` 与 `describe_board`：将原理图网表（KiCad `.net`）解析为机器可读的 BoardDescription——MCU 型号/族系/产品线、逐脚映射（封装引脚 → 端口引脚 → 网络 → 推断的外设功能）以及电源/地网络——作为自动框架设计的输入契约。
- Added `validate_board`: check a BoardDescription for structural faults — a package pin wired to multiple nets (short), a peripheral signal routed to multiple pins, a port pin driven by multiple nets — plus missing power/ground/debug/reset nets, and (with an optional CubeMX-derived pin-capability DB via `db_path`/`STM32_GDB_MCP_PIN_DB`) alternate-function legality; unknown pins degrade to `unverified` rather than a false conflict. / 新增 `validate_board`：检测 BoardDescription 的结构性错误——同一封装引脚接到多个网络（短路）、同一外设信号布到多个引脚、同一端口引脚被多个网络驱动——以及缺失的电源/地/调试/复位网络，并在提供 CubeMX 引脚能力库（`db_path`/`STM32_GDB_MCP_PIN_DB`）时校验复用功能合法性；未知引脚降级为`unverified` 而非误报冲突。

### Toolchain & robustness / 工具链与健壮性

- Added `build_firmware`: build with Keil uVision (UV4), CMake, make, or a custom command; Keil `.axf` (ELF/DWARF) debugs through the existing tools like a `.elf`. / 新增 `build_firmware`,支持 Keil uVision(UV4)、CMake、make 或自定义命令构建;Keil 的 `.axf` 与 `.elf` 一样可被现有工具调试。
- `start_debug_session` now rejects openocd with empty `server_args` up front (clear guidance), and openocd config errors are classified as non-retryable `invalid_server_args` instead of a misleading `probe_unavailable`. / `start_debug_session` 现在对 openocd 缺少 `server_args` 提前给出清晰报错,openocd 配置错误被正确分类为不可重试的 `invalid_server_args`。

### Single-target excellence / 单端极致 (Phase 2)

- Comprehension layer: `read_core_registers`, `read_call_stack`, `read_frame_variables` now return decoded structured data + a one-line summary, with raw output opt-in via `include_raw`. / 理解层:核心读取工具返回解码后的结构化数据与一行摘要,原始输出通过 `include_raw` 可选。
- Minimal-step composites: `debug_until`, `capture_state`, `flash_and_run` collapse multi-step repro sequences into one call. / 最少步骤复合工具,将多步复现压缩为一次调用。
- Determinism: append-only session journal and declarative `run_scenario` replay (`get_session_journal`, `clear_session_journal`, `run_scenario`). / 确定性:仅追加会话日志与声明式 `run_scenario` 回放。
- Reliability: `self_check` (byte-order / Cortex-M core / device-family validation) and a structured error taxonomy with actionable next-actions. / 可靠性:`self_check` 链路自检与结构化错误分类。
- Observability: per-tool metrics (`get_session_metrics`), `get_session_timeline`, and run-id-correlated structured logging. / 可观测性:逐工具指标、会话时间线与按 run-id 关联的结构化日志。
- Reproducibility: `export_debug_report` bundles journal + metrics + profile (+ optional snapshot/coredump) into one run-id-keyed JSON artifact. / 可复现:`export_debug_report` 将日志+指标+profile 打包为单一工件。
- Reliability: retry/backoff for transient probe failures and `recover_session` to restart a dropped/wedged probe; centralized overridable timeouts (`get_timeouts`/`set_timeouts`). / 可靠性:瞬时探针失败的重试退避、`recover_session` 会话恢复、集中可覆盖的超时配置。
- Fixed a byte-order bug in 32-bit memory word reads, and stale first-read after reset, both found via HIL on STM32L431. / 修复 32 位内存字读取字节序 bug 与复位后首次读脏数据(均在 STM32L431 真机验证中发现)。

### Autonomous debug loop / 自主调试闭环

- Added `run_and_wait` / `wait_for_stop` structured stop events to close the observe loop. / 新增 `run_and_wait`/`wait_for_stop` 结构化停止事件以闭合观察环。
- Added source symbolization and frame navigation: `select_frame`, `read_frame_variables`, `list_source`, `resolve_address`. / 新增源码符号化和栈帧导航工具。
- Extended `set_breakpoint` with condition, temporary, and ignore_count. / 为 `set_breakpoint` 增加条件、临时和忽略计数选项。
- Added `reconstruct_fault_context` to unwind the stacked exception frame and recover the faulting PC's source line. / 新增 `reconstruct_fault_context`，展开异常压栈帧并还原出错 PC 的源码行。
- Added memory-write guardrails and audit log (`set_write_policy`, `get_write_audit_log`). / 新增内存写入护栏和审计日志。
- Added `configure_debug_freeze` to freeze IWDG/WWDG/timers via DBGMCU while halted. / 新增 `configure_debug_freeze`，halt 时通过 DBGMCU 冻结看门狗/定时器。
- Added `check_session_health` with optional reconnect for long autonomous runs. / 新增 `check_session_health` 及可选重连。
- Added Tier 3 depth tools: execution control (`step_out`, `step_instruction`, `run_to_line`), `disassemble`, symbol/type discovery, coredump capture/load, `verify_flash`, and DWT timing/PC sampling. / 新增第三梯队深度工具:执行控制、反汇编、符号/类型发现、coredump、flash 校验、DWT 计时与 PC 采样。

### Earlier in Unreleased / 早前未发布内容

- Added probe-specific reset strategy profiles and YAML reset config. / 新增面向不同调试器的复位策略 profile 和 YAML reset 配置。
- Migrated MCP tool responses to the stable JSON envelope. / 将 MCP 工具响应迁移到稳定 JSON 包络。
- Added SWO/ITM process-output log capture tools. / 新增 SWO/ITM 进程输出日志采集工具。
- Added skipped-by-default HIL smoke regression tests and STM32L431 OpenOCD config. / 新增默认跳过的 HIL 烟测回归测试和 STM32L431 OpenOCD 配置。
- Added a minimal STM32L431 example firmware project. / 新增最小 STM32L431 示例固件工程。

## 0.2.0 - 2026-06-21

- Added Cortex-M fault diagnosis and structured debug snapshots. / 新增 Cortex-M 故障诊断和结构化调试快照。
- Added SVD register bitfield decoding. / 新增 SVD 寄存器位域解码。
- Added FreeRTOS task, list, queue, mutex, and heap inspection. / 新增 FreeRTOS 任务、链表、队列、互斥量和堆检查。
- Added SEGGER RTT and UART log capture. / 新增 SEGGER RTT 和 UART 日志采集。
- Added automated debug experiment tools. / 新增自动化调试实验工具。
- Added YAML debug config load/save/validation. / 新增 YAML 调试配置加载、保存和校验。
- Added CI, examples, and repository hygiene files. / 新增 CI、示例和仓库维护文件。

## 0.1.0 - 2026-06-21

- Initial STM32 GDB MCP server prototype. / 初始 STM32 GDB MCP 服务器原型。
- Added debug server startup, GDB connection, flashing, reset, breakpoints, stepping, memory, variables, call stack, watchpoints, and basic SVD access. / 新增调试服务器启动、GDB 连接、烧录、复位、断点、单步、内存、变量、调用栈、观察点和基础 SVD 访问。
