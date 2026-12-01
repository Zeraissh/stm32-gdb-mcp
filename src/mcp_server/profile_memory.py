"""Remember the last debug YAML each session loaded, and reload it next time.

The profile values themselves stay in memory. What survives a server restart is
the path of the last config that validated, keyed by session name. Unsaved
``debug_profile(action=set)`` edits are not stored: a nested replace is the only
way to drop a stale ``hub.map`` entry, and a crash must not resurrect one.
"""

from __future__ import annotations

import json
import os
import tempfile


def state_dir() -> str:
    override = os.environ.get("STM32_GDB_MCP_STATE_DIR")
    if override:
        return override
    return os.path.join(tempfile.gettempdir(), "stm32-gdb-mcp")


def _memory_path() -> str:
    return os.path.join(state_dir(), "loaded-configs.json")


def restore_enabled() -> bool:
    return os.environ.get("STM32_GDB_MCP_RESTORE_PROFILE", "1") != "0"


def remember_loaded_config(session_id: str, path: str) -> None:
    """Record that ``session_id`` successfully loaded ``path``."""
    sid = session_id or "default"
    directory = state_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    current = _read()
    current[sid] = path
    target = _memory_path()
    temporary = target + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(current, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, target)


def remembered_config(session_id: str) -> str | None:
    path = _read().get(session_id or "default")
    if isinstance(path, str) and path:
        return path
    return None


def _read() -> dict:
    try:
        with open(_memory_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}
