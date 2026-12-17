# 在其他 IDE 中安装 STM32 调试套件

[English](install-ides.md) | **简体中文**

## 可移植的两层能力

套件由提供调试工具的 MCP 服务器和提供操作规则的引导层组成。Claude Code 可通过插件同时加载；其他客户端需要配置 MCP，并在固件仓库中放置规则文件。

| 层 | Claude Code | Cursor / VS Code / Codex / Windsurf / Trae |
|---|---|---|
| MCP 服务器 | 插件 | 客户端 MCP 配置 |
| 调试引导 | Skills + SessionStart hook | 项目规则文件 |

## 0. 一键部署

```bash
python scripts/deploy.py --project "D:/path/to/firmware" --ide vscode,cursor
```

从 PyPI 安装后，可使用等价的 console 命令：

```bash
stm32-gdb-mcp-deploy --project "D:/path/to/firmware" --ide vscode,cursor
```

部署命令会在需要时安装服务器、写入所选客户端配置，并生成带项目上下文的 `AGENTS.md` 和 `.github/copilot-instructions.md`。它复用 `inspect_project` 识别 MCU、调试配置、OpenOCD 参数和 ELF 候选；只有一个 ELF 时自动采用，多个 ELF 时仅列出候选并要求明确选择。默认保留已有规则文件；使用 `--force` 时会先备份再覆盖。

常用参数：

- `--no-install`：不安装 Python 包
- `--upgrade`：版本或 console script 漂移时重新安装或升级
- `--no-rules`：不写项目规则
- `--ide codex`：通过 Codex CLI 安装并验证
- `--force`：替换冲突的 Codex 或规则配置

包安装或客户端安装失败时会立即停止，不会输出虚假的完成提示。

## 1. 安装 MCP 服务器

源码辅助命令会安全合并 JSON 配置，并备份已有文件：

```bash
python scripts/install_mcp.py --list
python scripts/install_mcp.py cursor
python scripts/install_mcp.py vscode --project .
python scripts/install_mcp.py windsurf
python scripts/install_mcp.py claude-desktop
python scripts/install_mcp.py trae
python scripts/install_mcp.py codex
```

PyPI 安装提供同样的功能：

```bash
stm32-gdb-mcp-install --list
stm32-gdb-mcp-check-env --json
stm32-gdb-mcp-install codex
```

`stm32-gdb-mcp-check-env --json` 将主机就绪状态与安装健康度分开：主机只需 GDB 加任一受支持 server；`installation` 对象报告模块路径/版本、发行版本和缺失的 console script，`build_tools` 列出本机检测到的可选编译工具链。只有主机调试前置工具未就绪时命令才返回非零。

对于 Codex，安装器优先执行 `codex mcp add`，再用 `codex mcp get --json` 验证；配置相同时可幂等成功，配置冲突时需显式传入 `--force`。若只需输出 TOML 而不修改 Codex，请执行 `stm32-gdb-mcp-install codex --print`。

## 手动配置客户端

Cursor、Windsurf、Trae 和 Claude Desktop 等 JSON 客户端使用 `mcpServers`：

```json
{
  "mcpServers": {
    "stm32-gdb-mcp": {
      "command": "C:\\Users\\<you>\\AppData\\Local\\Programs\\Python\\Python313\\Scripts\\stm32-gdb-mcp.exe",
      "args": [],
      "env": { "STM32_GDB_MCP_COMPACT": "1" }
    }
  }
}
```

VS Code 使用 `servers` 和显式 stdio transport：

```json
{
  "servers": {
    "stm32-gdb-mcp": {
      "type": "stdio",
      "command": "C:\\path\\to\\Scripts\\stm32-gdb-mcp.exe",
      "args": [],
      "env": { "STM32_GDB_MCP_COMPACT": "1" }
    }
  }
}
```

Codex 使用 TOML：

```toml
[mcp_servers.stm32-gdb-mcp]
command = "C:/path/to/Scripts/stm32-gdb-mcp.exe"
args = []
env = { STM32_GDB_MCP_COMPACT = "1" }
```

请使用可执行文件绝对路径，因为 GUI 应用通常不会继承终端的 `PATH`；安装器会自动解析该路径。compact 模式只限制可见工具，隐藏工具仍可由 `call` / `call_read` 调用，并可由 `tool_help` 查询。网表、时钟树、框架生成和验收工具需要额外设置 `STM32_GDB_MCP_DESIGN=1` 才会出现在列表中。

## 单轮往返配置启动

客户端加载服务器后，使用 `batch` 读取板卡 profile，从中取得 `server_type`、`server_args` 和 `serial`，随后立即执行 `self_check`：

```text
batch(steps=[
  {"tool": "debug_config", "args": {"action": "load", "path": "mcp/board.yaml"}},
  {"tool": "session", "args": {"action": "start"}},
  {"tool": "self_check", "args": {}}
], stop_on_error=true)
```

固件、SVD、项目根目录、构建路径和 SWO 日志的相对路径均以 profile 文件目录为基准。

## 2. 添加项目调试引导

规则文件应放在固件仓库，而不是本 MCP 仓库：

| 客户端 | 自动读取的规则文件 |
|---|---|
| Codex、Cursor 及多数智能体 | `AGENTS.md` |
| Cursor | `.cursor/rules/stm32.mdc` |
| VS Code + Copilot | `.github/copilot-instructions.md` |

最小规则模板：

```md
# STM32 硬件调试

按“观察 → 定位 → 假设 → 安全操作 → 验证”的闭环使用 `stm32-gdb-mcp`。

- `session(action=start)` 后立即运行 `self_check`。
- 读取要求内核暂停；遇到 `target_unresponsive` 先调用 `execution(action=halt)`。
- 断点超时表示路径未到达，应检查门控条件，不要原样重试。
- 写操作受保护；烧录或修改目标安全状态前必须明确确认。
- 使用 `session(action=recover)`，不要强杀进程；ST-Link SWD 是独占连接。
- 使用 `call` / `call_read` 调用隐藏工具，使用 `tool_help` 查询 schema。
```

## 3. Claude Code 插件

```text
/plugin marketplace add Zeraissh/stm32-gdb-mcp
/plugin install stm32-debug-kit@zeraissh-stm32
```

插件同时包含 MCP 服务器、两项 skill 和 SessionStart hook。
