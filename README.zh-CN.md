# STM32 GDB MCP 服务器

[![PyPI](https://img.shields.io/pypi/v/stm32-gdb-mcp)](https://pypi.org/project/stm32-gdb-mcp/)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://pypi.org/project/stm32-gdb-mcp/)
[![Downloads](https://static.pepy.tech/badge/stm32-gdb-mcp/month)](https://pepy.tech/projects/stm32-gdb-mcp)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-io.github.Zeraissh%2Fstm32--gdb--mcp-blue)](https://registry.modelcontextprotocol.io/v0/servers?search=io.github.Zeraissh/stm32-gdb-mcp)
[![mcprush](https://img.shields.io/badge/mcprush-listed-blue)](https://mcprush.com/to/stm32-gdb-debugger-mcp?ref=badge)
[![CI](https://github.com/Zeraissh/stm32-gdb-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Zeraissh/stm32-gdb-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/Zeraissh/stm32-gdb-mcp/blob/main/LICENSE)

[English](README.md) | **简体中文**

让 AI 智能体在**真实硬件上调试 STM32**：通过 GDB + OpenOCD/ST-Link/J-Link 编译、烧录、打断点、查内存/寄存器/RTOS、定位 HardFault、收发串口协议帧、做性能采样，返回**已解码的结构化**证据而非原始 GDB 文本。

```bash
uvx stm32-gdb-mcp          # 任意 MCP 客户端：command "uvx", args ["stm32-gdb-mcp"]
```

需要 `PATH` 中有 `arm-none-eabi-gdb`（或 `gdb-multiarch`）和至少一种 GDB Server（OpenOCD / J-Link / st-util）；`stm32-gdb-mcp-check-env` 会给出本机系统的安装命令并检查已安装的编译工具链。各客户端的一键安装见下方 [安装](#安装)。

## 为什么选它

| | 通用 GDB MCP | 基于 probe-rs | **stm32-gdb-mcp** |
|---|---|---|---|
| 返回内容 | 原始 GDB 文本 | 结构化 | 解码结果 + `suggested_next_actions` |
| HardFault → 源码行 | — | ✓ | ✓ 附栈分析 |
| FreeRTOS 任务/栈/队列 | — | — | ✓ |
| SVD 外设寄存器解码 | — | — | ✓ |
| 日志与串口通信 | — | RTT | RTT、SWO、UART、交互式 RS-485/BLE-UART |
| 按环境自动探测构建 | — | — | ✓ Keil、CMake、make、cbuild、PlatformIO、Cargo |
| 符号化 PC 采样 | — | — | ✓ |
| 组合工具（`flash_and_run`、`debug_until`） | — | 部分 | ✓（支持 `build=true` 一键编烧） |
| 场景回放与调试报告 | — | — | ✓ |
| 多板机架与可编程 USB Hub | — | — | ✓ |
| 调试器 | 任意 GDB 远程 | probe-rs 探针 | ST-Link、J-Link、CMSIS-DAP（经 OpenOCD / J-Link / st-util） |
| 目标芯片 | 任意 | Cortex-M、RISC-V、ESP32 | STM32（Cortex-M） |

需要 RISC-V 或 ESP32 时选 probe-rs 系；调试 STM32、希望智能体用更少调用从现象走到根因时选本项目。

## 能力一览

| 分类 | 工具 |
|---|---|
| **会话与连接** | `detect_probe`、`session(action=start\|stop\|recover\|get\|list\|close)`、`self_check` |
| **编译与烧录** | `build_firmware`（自动探测环境与工程工具链 + 结构化编译报错）、`flash_and_run(build=true)`、`flash_firmware`、`reset_target` |
| **执行控制** | `execution(action=continue\|halt\|run_and_wait\|run_for_duration\|step)`、`breakpoint(action=set\|delete\|list\|watch)`、`debug_until` |
| **状态检查**（需暂停） | `capture_state`、`read_memory`/`write_memory`、`read_variable`（支持 `samples` 连续采样趋势）、`read_call_stack`、`read_registers`、`frame`、`read_peripheral_register`（自动发现 SVD） |
| **故障诊断** | `reconstruct_fault_context`（故障 PC → 源码行 + RCC 复位原因 + NVIC/SysTick）、`diagnose_fault`、`analyze_stack` |
| **实时系统** | `read_freertos(what=detect\|current_task\|tasks\|task_lists\|queue\|mutex\|heap)`、`snapshot(scope=rtos)` |
| **观测与串口** | `logging(channel=rtt\|swo\|uart)`、`serial(action=ports\|open\|close\|exchange\|send\|read)`、`setup_swo`、`sample_pc` |
| **批处理与回放** | `batch`、`batch_read`（免确认只读批量，支持 `parallel=true` 跨会话并发）、`call`、`call_read`、`run_scenario` |
| **多板卡与 Hub** | 任意工具传 `session="name"`；`hub(action=describe\|power\|data\|cycle\|measure\|discover\|dashboard)` |
| **Resources 与 Prompts** | 只读 MCP Resources（`stm32://session/state`、`stm32://project/profile`、`stm32://flight/digest`）与常用 Prompts（`diagnose-hardfault`、`bringup-board`、`review-friction`） |

两个贯穿目标是：通过解码结果和 `suggested_next_actions` **降低理解成本**，并通过 `flash_and_run`、`debug_until` 等组合工具把多次调用压缩为一次，**缩短复现路径**。compact 模式只展示 27 个核心工具，轻松满足主流客户端的工具数限制；所有隐藏工具仍可由 `call(tool, args)` / `call_read(tool, args)` 调用，并可用 `tool_help` 查询完整说明与 schema。

## 安装

| 客户端 | 一键命令 |
|---|---|
| **Claude Code**（工具 + skills + 常驻规则） | `/plugin marketplace add Zeraissh/stm32-gdb-mcp`，然后 `/plugin install stm32-debug-kit@zeraissh-stm32` |
| **Cursor / VS Code / Codex / Windsurf / Trae** | `python scripts/deploy.py --project "<固件目录>" --ide vscode,cursor` |
| **手动配置**（任意 MCP 客户端） | `pip install stm32-gdb-mcp`，再将客户端指向 `stm32-gdb-mcp` |

`deploy.py` 会安装服务器、写入 IDE 的 MCP 配置，并在固件项目中生成带项目上下文的规则文件。各客户端配置片段和规则模板见 [`docs/install-ides.zh-CN.md`](docs/install-ides.zh-CN.md)。默认启用 compact 模式（设置 `STM32_GDB_MCP_COMPACT=0` 可列出完整目录）；PyPI/console 安装还会提供 `stm32-gdb-mcp-check-env`、`stm32-gdb-mcp-install`、`stm32-gdb-mcp-deploy` 和 `stm32-gdb-mcp-digest`（本地飞行记录仪与问题本复盘 CLI）。

`stm32-gdb-mcp-check-env --json` 还会报告当前导入模块的版本/路径、已安装发行版本、全部 console script 以及本机可用的编译工具链；安装字段发生漂移时，使用 `stm32-gdb-mcp-deploy --upgrade` 修复。

**环境要求**：`PATH` 中需要 `arm-none-eabi-gdb`（Debian/Ubuntu 上的 `gdb-multiarch` 也可以，或用 `STM32_GDB_MCP_GDB` 指定任意支持 ARM 的 GDB），以及至少一种 GDB Server（`openocd` / `JLinkGDBServerCL` / `st-util`）。运行 `stm32-gdb-mcp-check-env`（或 `python setup_env.py`）检查；缺什么，它会打印本机系统（Windows scoop / macOS brew / Linux apt、pacman）对应的一行安装命令。

## 插件会运行和连接什么

Claude Code 插件（`stm32-debug-kit`）的所有内容都在本机运行：

- **MCP 服务器**：`python scripts/run_mcp_server.py`，通过 stdio 运行本仓库 `src/` 中的服务器。运行它的 Python 需要装好 `pyproject.toml` 中的依赖（`pip install -e .` 或 `pip install stm32-gdb-mcp`）。
- **SessionStart hook**：`python hooks/session_start.py` 只向会话上下文输出一段简短说明，不读取也不发送任何数据。
- **启动的进程**：`arm-none-eabi-gdb`（或上文指定的 GDB）、GDB Server（`openocd`、`JLinkGDBServerCL` 或 `st-util`），以及按需构建时的工具链（`cmake`、`make`、`UV4.exe`、`cbuild`、`pio`、`cargo`）。它们通过 USB 连接调试器，彼此之间通过 `localhost` 上的 TCP 通信。
- **本地端口**：GDB Server 端口只在 `localhost`；可选的 USB Hub 守护进程和看板只监听 `127.0.0.1`（默认端口 8765）。只有在工具读取 UART 日志或收发串口帧时才会打开串口。
- **文件**：读取你的固件工程（ELF、SVD、构建文件），并可从 Keil CMSIS Packs、STM32CubeIDE 或 `STM32_GDB_MCP_SVD_DIRS` 自动发现 STM32 SVD 文件。写入位置包括工具显式指定的输出（调试报告、保存的调试配置）、系统临时目录 `stm32-gdb-mcp/` 下的锁与状态文件，以及**纯本地、自动脱敏**的飞行记录仪 `~/.stm32-gdb-mcp/flight.jsonl`（5 MiB 自动轮转；随时可设 `STM32_GDB_MCP_FLIGHT_LOG=0` 关闭）和离线问题本 `~/.stm32-gdb-mcp/issues.jsonl`。
- **网络**：除非 agent 调用 `report_issue(mode="github")`，否则不会有数据离开本机。`report_issue(mode="github")` 会用你本机 `gh` CLI 登录身份在 `Zeraissh/stm32-gdb-mcp` 创建 issue（传 `mode="local"` 则仅记入本地离线问题本）。没有任何远程遥测。

## 30 秒快速上手

```text
detect_probe()                                           # 读取真实 USB 探针；仅单探针时自动选择
debug_profile(action=set, mcu="STM32L431", probe="stlink", elf_path="build/app.elf", svd_path="STM32L4.svd")
session(action=start, server_type="openocd")             # 省略 server_args 时自动按 profile 推导
self_check()                                             # 连接后必做：字节序、内核、芯片系列校验
flash_and_run(build=true, run_to="main")                 # 一键自动编译 + 烧录 + 运行到 main
breakpoint(action=set, location="my_func", condition="state == BAD")
execution(action=run_and_wait)                           # 返回结构化停止事件 + 下一步建议
execution(action=run_for_duration, duration_sec=30, capture={"expressions": ["rx_count"]})
reconstruct_fault_context()                              # 崩溃时：故障 PC → 源码文件与行号
```

`detect_probe` 读取真实 USB 设备，同型号探针按序列号分别保留；连接多个探针时绝不会擅自选择。

完整工具索引见 [`skills/stm32-debug/reference/tool-map.md`](skills/stm32-debug/reference/tool-map.md)，其中按 `action=` / `what=` 归并工具族。服务器还会发送常驻 `instructions`，因此任意 MCP 客户端连接后都能获得同一套调试闭环。

## 关键规则

- **读取要求内核已暂停。** 若返回 `target_unresponsive`，先执行 `execution(action=halt)`。
- `execution(action=run_for_duration, sample=...)` 是尽力而为的低速调试器轮询；某些探针或 MCU 无法在运行中读取表达式。需要更高采样率或可靠采集时，请使用 SWO 或固件环形缓冲。
- **断点超时表示路径没有到达。** 不要原样重试；暂停后采集状态、`breakpoint(action=list)` 确认命中次数为 0、读取门控条件，再前移断点或驱动前置条件。
- **写操作受保护。** option bytes、IWDG、WWDG 默认禁止，需用 `write_guard(action=policy)` 显式放行。
- **不要强杀 OpenOCD。** 使用 `session(action=recover)`；本会话领养的 server 要 `session(action=stop, stop_adopted=true)` 才会退出。同一探针的 SWD 调试连接是独占的。
- **卡死的探针必须物理重新枚举。** 装上可选的 `[hub]` extra 并接可编程 USB Hub 后，`hub(action=power)` 可断 VBUS、`hub(action=data)` 可断数据线，把插拔变成一次工具调用；没有 Hub 时仍然只能靠人手拔插。

### 可编程 USB Hub（可选）

```bash
pip install 'stm32-gdb-mcp[hub]'
```

然后将调试会话绑定到对应端口（从 1 开始，对应 Hub 丝印编号）：

```json
{"action": "set", "hub": {"channel": 2, "guard": "confirm"}}
```

`hub(action=describe)` 是只读的，带 ADC 的型号还会返回每端口电压/电流。默认 `confirm` 模式下，`hub(action=power/data/cycle)` 必须显式传 `confirm=true`；**调用方自己的会话**在该端口上有活跃 GDB 服务时，任何模式（含 `guard: allow`）下都强制要求——烧录中途断电正是把板子变砖的方式。注意检查范围：`local` 模式下只看发起调用的那个会话，**不会**发现另一个会话正在该通道上烧录；使用共享 Hub 守护进程时（默认，见下文）则能看到所有服务器登记的全部会话。

有三处入口会自行确认，这是刻意设计的——点名调用它们本身就是确认，且其决定同样进入 `hub(action=describe)` 返回的审计日志。`reset_target(strategy="cold")` 与 `session(action=recover)` 的恢复阶梯会先停掉 GDB 会话再断电，而不是从活跃会话脚下拔掉 VBUS；`hub(action=discover)` 在有活跃会话时直接拒绝运行——**但 `force=true` 会完全绕过该联锁**，那是唯一真正需要你自己负责的地方。CI 脚本可设 `guard: allow`。

#### 多板机架下的通道选择

上面的 `hub: {channel: N}` 把一个会话钉在一个端口上。多块板时改为一次性描述整个机架，让每个会话各自选中自己的通道：

```yaml
# bench_hub.yaml
hub:
  port: COM7          # 省略则自动扫描
  guard: confirm
  map:
    3: {label: TC}
    4: {label: AGS}
```

```json
{"action": "load", "path": "bench_hub.yaml"}
```

其中有三点很容易搞错：

- **`label` 是与调试会话名精确比对的**，不是自由昵称：只有会话以 `session="TC"` 启动时才会选中该通道。对于**无序列号的探针**这是唯一可行的选择方式——`hub(action=discover, apply=true)` 只能按 USB 端口给它们建 key，那能*认出*通道，却无法*选中*通道。
- **调试 profile 是按会话隔离的。** 在一个会话里加载配置，另一个会话看不到该映射，此时 hub 调用会以 `hub_unavailable: hub channel unmapped` 失败。需要给**每个**会话都加载一次：`debug_config(action=load, path="bench_hub.yaml", session="TC")`。重启后会重新加载该会话上次成功加载的 YAML；只通过 `debug_profile(action=set)` 写入的值不会保留。
- **`set` 对嵌套块是整块替换，不是合并。** 顶层其他字段会保留，但传入的 `hub` 块会整块覆盖已存的内容——在 `hub(action=discover, apply=true)` 之后再写 `hub={map: {3: {label: TC}}}`，会把 discovery 写入的探针身份一并丢掉（无序列号探针没有别的身份可用）。需要合并请加 `merge=true`；要删除过期通道则保持默认的替换语义，因为那是唯一的删除方式。

生效时结果会带 `channel_source: "map_label"`——请以该字段为准，不要想当然认为选对了端口。

#### 多个 MCP 服务器共用一个 Hub

Hub 控制口同一时间只能被一个进程打开。因此默认情况下，第一次调用 hub 会拉起一个**Hub 守护进程**独占它，所有 MCP 服务器都改为与守护进程通信；`hub(...)` 的用法完全不变。

- 读取共享；写操作只锁住涉及的通道：CH1 的电源循环不会与 CH1 上的其他开关交错，但 CH4 的操作可以同时进行。exclusive 隔离锁住整个机架；`hub(action=discover)` 在整个运行期间持有全机架租约，其他服务器的开关无法插入。冲突请求按先来后到排队，整机架请求不会被饿死。
- 每个服务器的 **guard 模式各自独立**，审计日志记录是哪台服务器执行的操作。
- 某服务器断开的电源/数据线，在它退出（或守护进程发现其进程已消失）时自动恢复。
- **跨服务器互锁**：每个服务器都会登记带 `hub` 配置的会话（每次工具调用后同步登记，另有 2 秒心跳）。只要**任一**服务器在该通道上有活跃 GDB，断电/断数据就必须 `confirm=true`（与 guard 模式无关），拒绝信息会指出是哪个服务器的哪个会话；任一服务器有活跃会话时 `hub(action=discover)` 拒绝运行。没有 `hub` 配置的会话无法映射到通道，因此不受保护。
- 写操作最多排队 30 秒，超时则拒绝执行（而不是延后执行）并指出占用者；排过队的结果带 `queued_ms`。每次切换都会让所有服务器的 `detect_probe` 缓存失效。
- 空闲 10 分钟且无待恢复通道时，守护进程自动退出。

```bash
python -m mcp_server.hub_daemon status     # 查看 URL、版本、已连接服务器
python -m mcp_server.hub_daemon stop       # 恢复客户端断开的通道并停止
python -m mcp_server.hub_daemon serve --config bench_hub.yaml   # 前台手动运行
```

`STM32_GDB_MCP_HUB_MODE=auto`（默认）使用守护进程，未安装 `[hub]` extra 或守护进程无法启动时退回进程内模式；`daemon` 不回退；`local` 为原来的单进程行为。全部仅监听 `127.0.0.1`，写操作需要用户私有状态文件中的 token。

#### 实时看板

```text
hub(action=dashboard)                 # -> data.url，例如 http://127.0.0.1:8765/
```

只读页面：各端口电源/数据线状态、电压电流功率及 1/5/15 分钟历史（断电区间灰色）、hub 操作时间线。使用守护进程时就是守护进程的页面，显示所有已连接的 MCP 服务器及其待恢复通道；`local` 模式下在本服务器内运行（`state=off` 停止），并列出本服务器的调试会话。

## 响应结构

每个工具都在 MCP `TextContent` 中返回稳定的 JSON 信封：

```json
{ "ok": true, "data": {}, "error": null, "raw_response": null, "suggested_next_actions": [], "next_calls": [], "truncated": null }
```

可读消息位于 `data.message` / `error.message`；仅在有助于诊断时保留原始 GDB 输出到 `raw_response`。错误包含稳定的 `code`，例如 `target_unresponsive`。`next_calls` 以 `{tool, args}` 形式提供可直接执行的下一步调用。超出 `STM32_GDB_MCP_MAX_OUTPUT_CHARS`（默认 `24000`，`0` 关闭）的大输出会自动按预算裁剪并附带 `truncated.result_id`，通过 `get_result` 分页取回完整内容。长耗时操作（`build_firmware`、`flash_and_run`、`run_and_wait`、`batch`）在客户端携带 `progressToken` 时持续发送 MCP 进度通知。现代 MCP 客户端还会收到内容相同的原生 `structuredContent`，错误结果设置 `isError=true`。

## 三层引导

1. **内联** — 大多数结果直接携带 `suggested_next_actions` 与可直接执行的 `next_calls`。
2. **常驻** — 服务器自动注入 `instructions` 调试闭环与关键规则。
3. **按需** — 两项 skill：[`stm32-debug`](skills/stm32-debug/SKILL.md)（bring-up、HardFault、卡死排查、最小复现、场景回放）与 [`stm32-instrument`](skills/stm32-instrument/SKILL.md)（SWO/ITM 埋点追踪）。其他 IDE 通过 `AGENTS.md` 等规则文件获得同样指导。

## 可复现配置

加载 YAML 调试 profile 可让不同客户端复现同一会话：`debug_config(action=load, path="mcp/board.yaml")`。若不预先配置而直接零参调用 `session(action=start)`，服务器会自动从工程目录（`debug_profile.project_root`、`STM32_GDB_MCP_PROJECT_ROOT` 或当前工作目录）探测唯一调试 YAML、CubeMX `.ioc` / Keil `<Device>` MCU、ELF 符号以及唯一探针。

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

相对的 `elf_path`、`svd_path`、`project_root`、`swo.file` 以及 `build.*` 路径均以 YAML 所在目录为基准解析。随后启动会话、构建、日志、复位和烧录工具会在省略对应参数时自动使用该 profile。

在一次 MCP 往返中完成「加载配置 → 连接 → 自检」，任一步失败即停止：

```text
batch(steps=[
  {"tool": "debug_config", "args": {"action": "load", "path": "mcp/board.yaml"}},
  {"tool": "session", "args": {"action": "start"}},
  {"tool": "self_check", "args": {}}
], stop_on_error=true)
```

J-Link、OpenOCD 及不烧录的 L151/L431/U535 HIL 配置见 `examples/configs/`。

## 开发

```bash
pip install -e ".[dev]"
python -m ruff check . && python -m pytest && python -m compileall src tests
python -m build && python scripts/check_dist_contents.py dist/*
```

- [`docs/install-ides.zh-CN.md`](docs/install-ides.zh-CN.md) — 各 IDE 安装与规则模板
- [`docs/TROUBLESHOOTING.zh-CN.md`](docs/TROUBLESHOOTING.zh-CN.md) — 常见故障与恢复
- [`docs/hil-validation.zh-CN.md`](docs/hil-validation.zh-CN.md) — 硬件在环验证（`STM32_GDB_MCP_HIL=1`）
- [`evals/renode/README.zh-CN.md`](evals/renode/README.zh-CN.md) — 无硬件 Renode 端到端 Agent 评测（`server_type="remote"`）
- `CONTRIBUTING.md`、`SECURITY.md`、[`docs/release.zh-CN.md`](docs/release.zh-CN.md)

硬件验证运行在带 `stm32` 标签的自托管 runner；普通 CI 不依赖硬件，只执行 lint、测试、编译检查和发行包验证。

