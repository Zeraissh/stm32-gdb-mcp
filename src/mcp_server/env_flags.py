"""Boolean environment switches, parsed the way a human writes them.

``bool(os.environ.get(NAME))`` treats every non-empty string as true, so
``STM32_GDB_MCP_COMPACT=0`` -- the obvious way to turn compact mode OFF --
turned it on. Every on/off switch goes through :func:`env_flag` instead.
"""

from __future__ import annotations

import os

_FALSE_VALUES = frozenset({"0", "false", "no", "off", "n", "f"})


def env_flag(name: str, default: bool = False) -> bool:
    """``True``/``False`` for an on/off environment variable.

    Unset or blank means ``default``; ``0``/``false``/``no``/``off`` (any case)
    mean off; anything else means on.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in _FALSE_VALUES


def compact_mode_enabled() -> bool:
    """Compact tool surface: ON unless ``STM32_GDB_MCP_COMPACT`` says otherwise.

    It used to be on only when an installer wrote ``STM32_GDB_MCP_COMPACT=1``
    into the client config, so the README's own quickstart (``uvx stm32-gdb-mcp``)
    advertised the full ~60-tool surface (~78 KB of schema) to every agent.
    ``STM32_GDB_MCP_COMPACT=0`` lists everything.
    """
    return env_flag("STM32_GDB_MCP_COMPACT", default=True)


def design_mode_enabled() -> bool:
    """List the netlist/clock/framework/acceptance tools (``STM32_GDB_MCP_DESIGN=1``)."""
    return env_flag("STM32_GDB_MCP_DESIGN")


def verbose_mode_enabled() -> bool:
    """Include raw GDB/MI records on successful results (``STM32_GDB_MCP_VERBOSE=1``)."""
    return env_flag("STM32_GDB_MCP_VERBOSE")
