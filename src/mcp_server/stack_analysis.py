"""Stack headroom / overflow analysis for Cortex-M.

The missing primitive for diagnosing stack overflows: instead of the agent
hand-computing SP against linker bounds, this reports used/free bytes and a clear
overflow verdict. The stack grows DOWN from ``stack_top`` (the initial MSP, i.e.
the first word of the vector table or linker ``_estack``) toward ``stack_limit``;
SP below the limit means the stack has overflowed into whatever lives beneath it.
"""

from __future__ import annotations

import re
from typing import Any

from .gdb_decode import decode_evaluated_value

# Standard Cortex-M linker script symbol names across STM32CubeIDE (GNU LD),
# CMSIS/ARM GCC, Keil ARMCC/ARMCLANG, and Newlib.
_STACK_TOP_SYMBOLS = ("_estack", "__StackTop", "__initial_sp", "__stack")
_STACK_LIMIT_SYMBOLS = (
    "_sstack",
    "__StackLimit",
    "Image$$ARM_LIB_STACK$$ZI$$Base",
    "__stack_start__",
)
_STACK_SIZE_SYMBOLS = ("_Min_Stack_Size", "__stack_size__")
_BSS_END_SYMBOLS = ("_end", "_ebss", "__bss_end__", "__end__")

_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_INT_RE = re.compile(r"\b\d+\b")

# Plausible on-chip RAM address range on Cortex-M (CCM/DTCM 0x1000_0000.. or SRAM 0x2000_0000..).
_RAM_MIN = 0x10000000
_RAM_MAX = 0x3FFFFFFF
_MAX_PLAUSIBLE_STACK_SIZE = 0x00100000  # 1 MiB


def _parse_symbol_int(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
    else:
        text = decode_evaluated_value(raw) or ""
    if not text:
        return None
    hex_match = _HEX_RE.search(text)
    if hex_match:
        return int(hex_match.group(0), 16)
    int_match = _INT_RE.search(text)
    if int_match:
        return int(int_match.group(0), 10)
    return None


def _eval_symbol_address(gdb_client: Any, symbol: str) -> int | None:
    """Best-effort resolve ``&symbol`` via ``gdb_client.address_of``; returns None on miss."""
    addr_fn = getattr(gdb_client, "address_of", None)
    if not callable(addr_fn):
        return None
    try:
        resp = addr_fn(symbol)
    except Exception:
        return None
    return _parse_symbol_int(resp)


def auto_stack_bounds(gdb_client: Any, *, vector_table_addr: int = 0x08000000) -> dict[str, Any]:
    """Discover stack bounds automatically from ELF linker symbols and/or the vector table.

    Never raises: missing symbols or unavailable target reads yield ``None`` for
    the unknown fields so callers can cleanly degrade.
    """
    stack_top: int | None = None
    top_source: str | None = None
    for sym in _STACK_TOP_SYMBOLS:
        val = _eval_symbol_address(gdb_client, sym)
        if val is not None and _RAM_MIN <= val <= _RAM_MAX:
            stack_top = val
            top_source = f"symbol:{sym}"
            break

    if stack_top is None:
        read_word = getattr(gdb_client, "read_word", None)
        if callable(read_word):
            try:
                vt_msp = int(read_word(vector_table_addr)) & 0xFFFFFFFF
                if _RAM_MIN <= vt_msp <= _RAM_MAX:
                    stack_top = vt_msp
                    top_source = f"vector_table:0x{vector_table_addr:08x}"
            except Exception:
                pass

    stack_limit: int | None = None
    limit_source: str | None = None
    for sym in _STACK_LIMIT_SYMBOLS:
        val = _eval_symbol_address(gdb_client, sym)
        if val is not None and _RAM_MIN <= val <= _RAM_MAX:
            if stack_top is None or val < stack_top:
                stack_limit = val
                limit_source = f"symbol:{sym}"
                break

    if stack_limit is None and stack_top is not None:
        for sym in _STACK_SIZE_SYMBOLS:
            size_val = _eval_symbol_address(gdb_client, sym)
            if size_val is not None and 0 < size_val <= _MAX_PLAUSIBLE_STACK_SIZE:
                candidate = stack_top - size_val
                if _RAM_MIN <= candidate < stack_top:
                    stack_limit = candidate
                    limit_source = f"symbol:{sym}"
                    break

    bss_end: int | None = None
    bss_source: str | None = None
    for sym in _BSS_END_SYMBOLS:
        val = _eval_symbol_address(gdb_client, sym)
        if val is not None and _RAM_MIN <= val <= _RAM_MAX:
            if stack_top is None or val < stack_top:
                bss_end = val
                bss_source = f"symbol:{sym}"
                break

    stack_size = (stack_top - stack_limit) if (stack_top is not None and stack_limit is not None) else None
    return {
        "stack_top": stack_top,
        "stack_limit": stack_limit,
        "stack_size": stack_size,
        "bss_end": bss_end,
        "top_source": top_source,
        "limit_source": limit_source,
        "bss_source": bss_source,
    }


def stack_report(
    sp,
    stack_top,
    stack_limit=None,
    *,
    bss_end: int | None = None,
    top_source: str | None = None,
    limit_source: str | None = None,
) -> dict[str, Any]:
    used = stack_top - sp if stack_top is not None else None
    free = (sp - stack_limit) if stack_limit is not None else None
    size = (stack_top - stack_limit) if (stack_top is not None and stack_limit is not None) else None
    bss_collision = bool(
        bss_end is not None and (stack_top is None or bss_end < stack_top) and sp < bss_end
    )
    overflow = bool((stack_limit is not None and sp < stack_limit) or bss_collision)
    pct = round(100.0 * used / size, 1) if (used is not None and size) else None

    if used is not None and used < 0:
        summary = (f"SP {hex(sp)} is ABOVE stack_top {hex(stack_top)} — wrong stack pointer? "
                   f"check $msp vs $psp")
    elif stack_limit is not None and sp < stack_limit:
        assert free is not None  # overflow requires stack_limit, which makes free known
        summary = (f"STACK OVERFLOW: SP {hex(sp)} is {abs(free)} bytes below the stack limit "
                   f"{hex(stack_limit)} (size {size} B)")
    elif bss_collision:
        assert bss_end is not None
        summary = (f"STACK OVERFLOW: SP {hex(sp)} has collided with static .bss/.data end "
                   f"{hex(bss_end)} ({bss_end - sp} B below .bss end)")
    elif free is not None:
        summary = (f"stack OK: used {used} / {size} B ({pct}%), {free} B free "
                   f"(SP {hex(sp)}, limit {hex(stack_limit)})")
    else:
        summary = (f"SP {hex(sp)}, stack_top {hex(stack_top)}, used {used} B — "
                   f"provide stack_size or stack_limit for an overflow verdict")

    report: dict[str, Any] = {
        "sp": hex(sp),
        "stack_top": hex(stack_top) if stack_top is not None else None,
        "stack_limit": hex(stack_limit) if stack_limit is not None else None,
        "used_bytes": used,
        "free_bytes": free,
        "size_bytes": size,
        "pct_used": pct,
        "overflow": overflow,
        "summary": summary,
    }
    if bss_end is not None:
        report["bss_end"] = hex(bss_end)
        report["bss_collision"] = bss_collision
    if top_source or limit_source:
        report["bounds_source"] = {
            "top": top_source,
            "limit": limit_source,
        }
    return report

