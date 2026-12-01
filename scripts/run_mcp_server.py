#!/usr/bin/env python3
"""Plugin entry point: run the stm32-gdb-mcp server from this checkout's src/.

The plugin starts the server through this file (rather than ``python -m``) so the
command is a plain file inside the plugin folder. ``__file__`` locates ``src/``
after the host has expanded ``${CLAUDE_PLUGIN_ROOT}`` or ``${CURSOR_PLUGIN_ROOT}``.
Import and startup failures are written to the startup log: the MCP client only
reports that tool discovery failed.
"""
import sys
import traceback
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))

from mcp_server.startup_log import write_startup_log  # noqa: E402


def _fail(heading: str) -> None:
    text = (
        f"{heading}\n{traceback.format_exc()}\n"
        f"python: {sys.executable}\n"
        f"plugin root: {_ROOT}\n"
        "Install the package (pip install -e . or pip install stm32-gdb-mcp) in this "
        "interpreter, and run stm32-gdb-mcp-check-env for a missing GDB or OpenOCD.\n"
    )
    write_startup_log(text)
    sys.stderr.write(text)
    raise SystemExit(1)


try:
    from mcp_server.server import cli_main
except Exception:
    _fail("stm32-gdb-mcp failed to import.")

if __name__ == "__main__":
    try:
        cli_main()
    except SystemExit:
        raise
    except Exception:
        _fail("stm32-gdb-mcp crashed during startup.")
