"""Where a failed plugin launch writes its traceback.

The MCP client only reports "tool discovery failed". The traceback has to land
somewhere an agent can open without the server having come up, so this module
imports nothing beyond the standard library.
"""

from __future__ import annotations

import os
import tempfile


def startup_log_path() -> str:
    override = os.environ.get("STM32_GDB_MCP_STARTUP_LOG")
    if override:
        return override
    return os.path.join(tempfile.gettempdir(), "stm32-gdb-mcp", "startup.log")


def write_startup_log(text: str) -> None:
    try:
        path = startup_log_path()
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
    except Exception:
        return
