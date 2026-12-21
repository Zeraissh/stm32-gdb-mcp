# 故障排查

[English](TROUBLESHOOTING.md) | **简体中文**

`stm32-gdb-mcp` 的常见故障、恢复路径与降级方式。

## `no_session`：GDB 未运行

会话已经结束或从未启动。按以下顺序恢复：

1. 再次调用 **`session(action=start)`**。它会清理上一次未完成的启动，并只重试瞬时 USB/探针占用故障。
2. 遇到 `probe_unavailable` 或 `connection_lost` 时调用 **`session(action=recover)`**，复用上次成功参数。
3. 旧版独立工具名（如 `start_debug_session`）仍可直接调用，或通过 `call(tool="start_debug_session", args={...})` 调用。
4. 若省略 OpenOCD `server_args`，请先设置 profile 的 `mcu`；同时设置 `probe`，或只连接一个受支持探针以便安全自动识别。

正常情况下无需重启整个 MCP 服务器。

## 工具缺失或 `Unknown tool`

部分 MCP 客户端会限制可展示的工具。服务器提供稳定的兜底入口：

- `call(tool="<name>", args={...})` 可按名称调用任意工具；`call_read` / `batch_read` 可免审批调用只读工具；`batch` 可批量调用。
- `tool_help(name="<name>")` 返回隐藏工具的完整说明与 schema；`tool_help(query="<text>")` 可搜索目录。
- `mcp_info` 返回当前正在服务的服务器版本、git commit、安装路径与 compact 模式状态。当你预期的工具完全不存在时先调用它，而不是去查客户端插件清单或重启客户端。

旧版独立工具名仍可直接或通过 `call` 调用；错误信息也会指出新的合并形式：

| 旧名 | 新形式 |
|---|---|
| `start_debug_session` / `stop_debug_session` / `recover_session` / `get_session` / `list_sessions` / `close_session` | `session(action=...)` |
| `continue_execution` / `halt_execution` / `run_and_wait` / `run_for_duration` / `step` | `execution(action=...)` |
| `detect_rtos` / `read_freertos_*` / `read_current_task` | `read_freertos(what=...)` |
| `start/stop/get/clear_{rtt,swo,uart}_log*` | `logging(action=..., channel=...)` |
| `step_over` / `step_into` / `step_out` / `step_instruction` | `execution(action=step, kind=...)` |
| `start/stop_variable_tracking`、`get_tracked_data` | `track_variable(action=...)` |
| `get_session_{journal,timeline,metrics}` | `session(action=get, view=...)` |

## Compact 模式与工具发现

compact 模式默认开启（未设置 `STM32_GDB_MCP_COMPACT` 或设为 `1`），展示调试闭环所需的核心工具（会话、构建烧录、执行控制、断点、状态检查、故障诊断、RTOS、日志、串口、USB Hub、批处理/call），其余调试工具仍可通过 `call` / `call_read` 调用、通过 `tool_help` 查询。设置 `STM32_GDB_MCP_COMPACT=0`（或 `false` / `off`）会展示调试工具的完整目录。网表、时钟树、框架生成和验收工具仍需 `STM32_GDB_MCP_DESIGN=1` 才会出现在列表中；不设置时 `call` 仍可调用。修改环境变量后需重启客户端。若工具列表还没出来就发现失败，请读系统临时目录中的 `stm32-gdb-mcp/startup.log`。

```json
"stm32-gdb-mcp": {
  "type": "stdio",
  "command": "C:/path/to/stm32-gdb-mcp.exe",
  "args": [],
  "env": { "STM32_GDB_MCP_COMPACT": "1" }
}
```

## 硬件连接错误码

探针身份不清楚时先调用 `detect_probe`。它读取主机 USB 状态，而不是 OpenOCD 编译进来的 adapter 驱动列表。仅唯一探针可自动采用；零个探针会返回发现证据，多个探针会返回 `multiple_probes`，直到明确提供类型/序列号或 server 参数。

- **`probe_busy`**：探针被其他调试器占用，或 USB 返回 busy/open failure。关闭冲突进程后重试。
- **`probe_unavailable`**：探针消失或 USB 瞬时断连。检查线缆与供电，再用 `session(action=recover)`。
- **`target_unreachable`**：探针已打开，但无法识别目标。检查目标供电、SWD 接线、复位状态、target 配置和适配器速率；服务器不会做无意义的同参重试。
- **`debug_auth_required`**：目标被锁定，或 Debug Authentication/RDP 阻止访问。认证和安全状态修改必须由操作者明确执行。
- **`invalid_target_config`**：目标或接口参数无效。用 `suggest_server_args` 重新生成，或加载已验证的调试配置。
- **`tool_missing`**：缺少 GDB 或所选 GDB Server。运行 `stm32-gdb-mcp-check-env --json`，再安装缺失的主机工具。

启动错误会返回尝试过的 backend、适配器速率、服务器参数和受限长度的日志尾部。改变硬件状态前先检查这些证据。

## 安装版本或命令漂移

运行 `stm32-gdb-mcp-check-env --json`，对比 `installation.module_version`、`distribution_version` 和 `console_scripts`；warning 会指出过期元数据或缺失入口。使用 `stm32-gdb-mcp-deploy --upgrade --project <path>` 修复后，重启 MCP 客户端以重新加载可执行文件。

## `self_check` 报告未知器件

先更新 MCP。未知 DBGMCU ID 本身不会阻止调试，但 `dbgmcu_dev_id` 检查失败表示配置的 MCU 系列尚未得到验证。

对于 STM32U5，如果 CPUID 仍识别为 Cortex-M33 且 `expected_family` 以 `STM32U5` 开头，DBGMCU IDCODE 为 `0x00000000` 会作为 advisory 处理。

## `missing_argument`（缺少参数）

错误信息会指出缺少的字段。补齐后重试；compact 模式下可用 `tool_help(name="<tool>")` 查询精确 schema。

## ST-Link 占用冲突

- 不要强杀 OpenOCD；使用 `session(action=stop)` 或 `session(action=recover)`。本会话领养而非拉起的 server 会继续运行，除非传入 `stop_adopted=true`：它会向 telnet/tcl 端口发送 `shutdown`，并确认 gdb 端口已关闭。
- SWD 活跃时，不要从串口验证脚本启动第二个 OpenOCD；使用 `reset_target` 复位。
- ST-Link 虚拟串口是独立 USB 端点，可与 SWD 同时使用。

## 自助报告与本地飞行记录仪

- **本地飞行记录仪**：默认将脱敏后的工具调用指标与摩擦标签记录在 `~/.stm32-gdb-mcp/flight.jsonl`（5 MiB 自动轮转；可设 `STM32_GDB_MCP_FLIGHT_LOG=0` 关闭）。运行以下命令即可汇总近期高频报错、重试循环与慢调用：
  ```bash
  stm32-gdb-mcp-digest --days 7
  ```
- **离线问题本**：调用 `call(tool="report_issue", args={"title": ..., "description": ..., "mode": "local", "tags": ["..."]})` 可把脱敏问题笔记仅保存到本机 `~/.stm32-gdb-mcp/issues.jsonl`，完全不联网。
- **GitHub Issue**：遇到疑似 MCP 缺陷时调用 `call(tool="report_issue", args={"title": ..., "description": ...})`。它会附带会话日志创建 GitHub issue；提交前请脱敏专有路径、符号、序列号和内存内容。
