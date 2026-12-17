# Installing the STM32 Debug Kit in Other IDEs

**English** | [简体中文](install-ides.zh-CN.md)

## Portable layers

The kit has an MCP server for tools and a guidance layer for operating rules.
Claude Code loads both from the plugin. Other clients use their MCP configuration plus a
rules file in the firmware repository.

| Layer | Claude Code | Cursor / VS Code / Codex / Windsurf / Trae |
|---|---|---|
| MCP server | Plugin | Client MCP config |
| Guidance | Skills + SessionStart hook | Project rules file |

## 0. One-command deployment

```bash
python scripts/deploy.py --project "D:/path/to/firmware" --ide vscode,cursor
```

After a PyPI install, use the equivalent console command:

```bash
stm32-gdb-mcp-deploy --project "D:/path/to/firmware" --ide vscode,cursor
```

Deployment installs the server if needed, writes each requested client configuration, and
creates a project-aware `AGENTS.md` plus `.github/copilot-instructions.md`. It reuses
`inspect_project` to detect the MCU, debug config, OpenOCD arguments, and ELF candidates.
One ELF is selected automatically; multiple ELF files are listed for explicit selection.
Existing rules are kept unless `--force` is supplied, in which case they are backed up first.

Useful flags:

- `--no-install`: do not install the package
- `--upgrade`: reinstall/upgrade when versions or console scripts drift
- `--no-rules`: do not write project rules
- `--ide codex`: install and verify through the Codex CLI
- `--force`: replace conflicting Codex/rules configuration

Deployment stops immediately when package or client installation fails and never prints a
false success message.

## 1. Install the MCP server

The source helpers safely merge JSON clients and back up existing files:

```bash
python scripts/install_mcp.py --list
python scripts/install_mcp.py cursor
python scripts/install_mcp.py vscode --project .
python scripts/install_mcp.py windsurf
python scripts/install_mcp.py claude-desktop
python scripts/install_mcp.py trae
python scripts/install_mcp.py codex
```

PyPI installs expose the same functions:

```bash
stm32-gdb-mcp-install --list
stm32-gdb-mcp-check-env --json
stm32-gdb-mcp-install codex
```

`stm32-gdb-mcp-check-env --json` separates host readiness from installation health. Host
readiness requires GDB plus any one supported server; the `installation` object reports the
module path/version, distribution version, and missing console scripts, and `build_tools`
lists optional build toolchains detected on the host. The command exits nonzero only when
host debug prerequisites are not ready.

For Codex, the installer prefers `codex mcp add`, verifies with `codex mcp get --json`, and
is idempotent when the existing entry matches. A conflicting entry requires `--force`.
Use `stm32-gdb-mcp-install codex --print` to print valid TOML without changing Codex.

## Manual client configuration

JSON clients such as Cursor, Windsurf, Trae, and Claude Desktop use `mcpServers`:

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

VS Code uses `servers` and an explicit stdio transport:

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

Codex uses TOML:

```toml
[mcp_servers.stm32-gdb-mcp]
command = "C:/path/to/Scripts/stm32-gdb-mcp.exe"
args = []
env = { STM32_GDB_MCP_COMPACT = "1" }
```

Use the absolute executable path because GUI applications often do not inherit the terminal
`PATH`. The installer resolves it automatically. Compact mode limits the visible surface;
every hidden tool remains callable through `call` / `call_read` and discoverable through
`tool_help`. Set `STM32_GDB_MCP_DESIGN=1` as well when the client should list the netlist,
clock, framework, and acceptance tools.

## One-round-trip profile bring-up

After the client loads the server, use `batch` to load the board profile, start from its
`server_type`, `server_args`, and `serial`, then immediately run `self_check`:

```text
batch(steps=[
  {"tool": "debug_config", "args": {"action": "load", "path": "mcp/board.yaml"}},
  {"tool": "session", "args": {"action": "start"}},
  {"tool": "self_check", "args": {}}
], stop_on_error=true)
```

Relative firmware, SVD, project-root, build, and SWO log paths resolve from the profile
file's directory.

## 2. Add project guidance

Place the rules in the firmware repository, not in this MCP repository:

| Client | Auto-read rules file |
|---|---|
| Codex, Cursor, and many agents | `AGENTS.md` |
| Cursor | `.cursor/rules/stm32.mdc` |
| VS Code + Copilot | `.github/copilot-instructions.md` |

Minimal rules template:

```md
# STM32 hardware debugging

Drive `stm32-gdb-mcp` as: observe → orient → hypothesize → act safely → verify.

- Run `self_check` immediately after `session(action=start)`.
- Reads need a HALTED core; call `execution(action=halt)` after `target_unresponsive`.
- A breakpoint timeout means the path was not reached. Inspect the gate; do not just retry.
- Writes are guarded. Ask before flashing or changing target security state.
- Use `session(action=recover)`, not a hard kill. ST-Link SWD is exclusive.
- Reach hidden tools with `call` / `call_read`; inspect their schema with `tool_help`.
```

## 3. Claude Code plugin

```text
/plugin marketplace add Zeraissh/stm32-gdb-mcp
/plugin install stm32-debug-kit@zeraissh-stm32
```

The plugin bundles the MCP server, both skills, and the SessionStart hook.
