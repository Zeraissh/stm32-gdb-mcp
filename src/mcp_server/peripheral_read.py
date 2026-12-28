"""Safe span coalescing, fault isolation, and clock-gating diagnostics for peripheral reads.

Reading a whole STM32 peripheral (e.g. GPIOA's 10 contiguous 32-bit registers or
RCC's 40+ registers) one register at a time amplifies SWD + GDB/MI round-trips.
Conversely, reading across a reserved gap or a side-effecting data register
(DR/RDR) can corrupt hardware state or fault the bus, and aborting the entire
batch on a single unreadable register throws away every valid register.

This module sits between ``tools/peripheral_tools.py`` and ``gdb_client``:

1. ``coalesce_register_spans`` groups strictly contiguous, side-effect-free
   registers within the same peripheral into bounded block reads (never
   bridging reserved gaps, never touching write-only or read-side-effect
   registers).
2. ``read_registers_coalesced`` executes each span, automatically falls back to
   per-register reads if a coalesced span fails, isolates unreadable registers
   instead of discarding the batch, and attaches an STM32 RCC clock-gating
   diagnostic hint when a peripheral's registers all fail with bus/memory
   access errors.
"""

from __future__ import annotations

from typing import Any

from .gdb_decode import decode_memory_bytes
from .mi_guard import find_mi_error

# Keep individual coalesced block reads modest so slow SWD links or GDB packet
# limits do not time out on very wide peripheral blocks.
MAX_COALESCED_SPAN_BYTES = 256

# Lowercase substrings typical of GDB/OpenOCD bus or memory access errors when
# an STM32 peripheral is clock-gated, held in reset, or access-restricted.
_BUS_ERROR_MARKERS = (
    "cannot access memory",
    "error reading memory",
    "failed to read memory",
    "memory read failed",
    "bus fault",
    "busfault",
    "hard fault",
    "hardfault",
    "transfer error",
    "sticky error",
    "mem-ap",
    "swd-dp",
    "jtag-dp",
    "cannot read memory",
)


def is_bus_access_error(error_text: str | None) -> bool:
    """Return True when ``error_text`` looks like a target bus/memory access failure."""
    if not error_text:
        return False
    lowered = str(error_text).lower()
    return any(marker in lowered for marker in _BUS_ERROR_MARKERS)


def clock_gating_hint(
    peripherals: list[str],
    errors: list[str] | None = None,
) -> dict[str, Any] | None:
    """Return an STM32 RCC clock-gating diagnostic hint when applicable.

    Triggered when one or more non-RCC peripherals fail with bus/memory access
    errors (or when an entire non-RCC peripheral read fails with no readable
    registers). Never blames RCC clock gating when RCC itself failed.
    """
    unique_periphs: list[str] = []
    for name in peripherals:
        cleaned = str(name).strip()
        if cleaned and cleaned not in unique_periphs:
            unique_periphs.append(cleaned)
    non_rcc = [p for p in unique_periphs if p.upper() != "RCC"]
    if not non_rcc:
        return None
    if errors is not None and not any(is_bus_access_error(err) for err in errors):
        return None
    joined = ", ".join(non_rcc)
    return {
        "likely_cause": "peripheral_clock_gated_or_in_reset",
        "peripherals": non_rcc,
        "message": (
            f"Register access failed for {joined}. On STM32, reading a peripheral whose "
            "RCC clock is disabled (clock-gated) or held in reset triggers a bus fault / "
            "memory access error. Verify the corresponding RCC AHBxENR / APBxENR enable "
            "bit and AHBxRSTR / APBxRSTR reset bit."
        ),
        "suggested_next_actions": [
            'read_peripheral_register(peripheral="RCC")',
            "halt_execution",
            "self_check",
        ],
    }


def _is_coalesce_safe(item: dict[str, Any]) -> bool:
    """Only strictly safe, non-side-effecting registers may join a coalesced block read."""
    return item.get("access") != "write-only" and not bool(item.get("read_side_effect"))


def coalesce_register_spans(
    items: list[dict[str, Any]],
    *,
    max_span_bytes: int = MAX_COALESCED_SPAN_BYTES,
) -> list[dict[str, Any]]:
    """Group strictly contiguous, safe registers in the same peripheral into read spans.

    Rules:
    - Never bridges gaps (reserved holes may fault or hide side-effecting registers).
    - Never merges registers marked ``write-only`` or ``read_side_effect=True``.
    - Never merges across different peripheral names.
    - Never merges overlapping addresses (e.g. union/alias registers).
    - Caps each coalesced span to ``max_span_bytes``.
    """
    if not items:
        return []
    limit = max(1, int(max_span_bytes))

    safe_items: list[dict[str, Any]] = []
    unsafe_spans: list[dict[str, Any]] = []
    for item in items:
        if _is_coalesce_safe(item):
            safe_items.append(item)
        else:
            unsafe_spans.append({
                "peripheral": item["peripheral"],
                "address_int": item["address_int"],
                "length": item["byte_len"],
                "items": [item],
                "coalesced": False,
            })

    safe_items.sort(key=lambda it: (it["address_int"], it["index"]))

    spans: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for item in safe_items:
        addr = item["address_int"]
        byte_len = item["byte_len"]
        if current is not None:
            span_end = current["address_int"] + current["length"]
            same_periph = item["peripheral"] == current["peripheral"]
            contiguous = addr == span_end
            within_limit = (current["length"] + byte_len) <= limit
            if same_periph and contiguous and within_limit:
                current["items"].append(item)
                current["length"] += byte_len
                current["coalesced"] = True
                continue
        current = {
            "peripheral": item["peripheral"],
            "address_int": addr,
            "length": byte_len,
            "items": [item],
            "coalesced": False,
        }
        spans.append(current)

    spans.extend(unsafe_spans)
    spans.sort(key=lambda sp: sp["items"][0]["index"])
    return spans


def slice_span_values(hex_bytes: str | None, span: dict[str, Any]) -> dict[int, int] | None:
    """Slice little-endian register values from a coalesced block read's hex payload.

    Returns ``{original_index: int_value}`` on success, or ``None`` if the payload
    is missing, malformed, or shorter than the span length.
    """
    if not isinstance(hex_bytes, str):
        return None
    cleaned = hex_bytes.strip().replace(" ", "")
    expected_len = span["length"]
    if len(cleaned) < expected_len * 2:
        return None
    try:
        raw = bytes.fromhex(cleaned[: expected_len * 2])
    except ValueError:
        return None

    base = span["address_int"]
    values: dict[int, int] = {}
    for item in span["items"]:
        rel = item["address_int"] - base
        byte_len = item["byte_len"]
        chunk = raw[rel : rel + byte_len]
        if len(chunk) != byte_len:
            return None
        values[item["index"]] = int.from_bytes(chunk, "little")
    return values


def _extract_single_word(gdb_client: Any, resp: Any, width_bits: int) -> int | None:
    contents = decode_memory_bytes(resp)
    if contents is not None:
        byte_len = max(1, width_bits // 8)
        cleaned = contents.strip().replace(" ", "")[: byte_len * 2]
        if cleaned and len(cleaned) % 2 == 0:
            try:
                return int.from_bytes(bytes.fromhex(cleaned), "little")
            except ValueError:
                pass
    extractor = getattr(gdb_client, "_extract_first_memory_word", None)
    if extractor is not None:
        return extractor(resp)
    return None


def _format_readable_entry(
    svd_parser: Any,
    item: dict[str, Any],
    value: int,
    *,
    decode_fields: bool,
) -> dict[str, Any]:
    if decode_fields:
        return svd_parser.decode_register_value(item["peripheral"], item["register"], value)
    byte_len = item["byte_len"]
    return {
        "peripheral": item["peripheral"],
        "register": item["register"],
        "address": hex(item["address_int"]),
        "value": f"0x{value:0{byte_len * 2}x}",
    }


def _format_unreadable_entry(item: dict[str, Any], error: str) -> dict[str, Any]:
    return {
        "peripheral": item["peripheral"],
        "register": item["register"],
        "address": hex(item["address_int"]),
        "status": "unreadable",
        "error": error,
    }


def _read_single_item(
    gdb_client: Any,
    svd_parser: Any,
    item: dict[str, Any],
    *,
    decode_fields: bool,
) -> tuple[dict[str, Any], str | None]:
    """Read one register with exception & GDB error isolation."""
    addr = item["address_int"]
    width_bits = item["size"]
    byte_len = item["byte_len"]
    try:
        if decode_fields and hasattr(gdb_client, "read_typed_memory"):
            resp = gdb_client.read_typed_memory(hex(addr), width_bits=width_bits, count=1)
        else:
            resp = gdb_client.read_memory(hex(addr), byte_len)
    except Exception as exc:  # noqa: BLE001 - isolate per-register bus/GDB failures
        err_msg = str(exc) or type(exc).__name__
        return _format_unreadable_entry(item, err_msg), err_msg

    gdb_err = find_mi_error(resp)
    if gdb_err:
        return _format_unreadable_entry(item, gdb_err), gdb_err

    word = _extract_single_word(gdb_client, resp, width_bits)
    if word is None:
        err_msg = "No memory bytes returned (target may be running or address inaccessible)"
        return _format_unreadable_entry(item, err_msg), err_msg

    return _format_readable_entry(svd_parser, item, word, decode_fields=decode_fields), None


def read_registers_coalesced(
    gdb_client: Any,
    svd_parser: Any,
    targets: list[tuple[str, str]],
    *,
    decode_fields: bool = False,
    max_span_bytes: int = MAX_COALESCED_SPAN_BYTES,
) -> dict[str, Any]:
    """Read a batch of SVD registers using safe span coalescing and per-register fault isolation."""
    items: list[dict[str, Any]] = []
    for index, (periph, reg) in enumerate(targets):
        meta = svd_parser.get_register(periph, reg)
        size = int(meta.get("size", 32))
        items.append({
            "index": index,
            "peripheral": periph,
            "register": reg,
            "address_int": int(meta["address_int"]),
            "size": size,
            "byte_len": max(1, size // 8),
            "access": meta.get("access", ""),
            "read_side_effect": bool(meta.get("read_side_effect", False)),
            "meta": meta,
        })

    spans = coalesce_register_spans(items, max_span_bytes=max_span_bytes)

    results_by_index: dict[int, dict[str, Any]] = {}
    errors_by_index: dict[int, str] = {}
    bus_reads = 0
    coalesced_spans = 0
    fallback_spans = 0

    for span in spans:
        span_items = span["items"]
        if len(span_items) == 1:
            item = span_items[0]
            bus_reads += 1
            entry, err = _read_single_item(gdb_client, svd_parser, item, decode_fields=decode_fields)
            results_by_index[item["index"]] = entry
            if err is not None:
                errors_by_index[item["index"]] = err
            continue

        # Coalesced multi-register span read.
        bus_reads += 1
        span_values: dict[int, int] | None = None
        try:
            resp = gdb_client.read_memory(hex(span["address_int"]), span["length"])
            if not find_mi_error(resp):
                span_values = slice_span_values(decode_memory_bytes(resp), span)
        except Exception:  # noqa: BLE001 - fall back to per-register reads below
            span_values = None

        if span_values is not None:
            coalesced_spans += 1
            for item in span_items:
                val = span_values[item["index"]]
                results_by_index[item["index"]] = _format_readable_entry(
                    svd_parser, item, val, decode_fields=decode_fields,
                )
            continue

        # Fallback: isolate the failing register(s) without losing healthy neighbours.
        fallback_spans += 1
        for item in span_items:
            bus_reads += 1
            entry, err = _read_single_item(gdb_client, svd_parser, item, decode_fields=decode_fields)
            results_by_index[item["index"]] = entry
            if err is not None:
                errors_by_index[item["index"]] = err

    ordered = [results_by_index[i] for i in range(len(items))]
    unreadable_count = len(errors_by_index)
    readable_count = len(ordered) - unreadable_count
    all_unreadable = len(ordered) > 0 and readable_count == 0
    partial = 0 < readable_count < len(ordered)

    # Evaluate clock-gating hint when all requested registers of one or more
    # non-RCC peripherals failed (either the whole batch or an entire peripheral
    # inside a multi-peripheral batch).
    periph_total: dict[str, int] = {}
    periph_errors: dict[str, list[str]] = {}
    for item in items:
        p = item["peripheral"]
        periph_total[p] = periph_total.get(p, 0) + 1
        err = errors_by_index.get(item["index"])
        if err is not None:
            periph_errors.setdefault(p, []).append(err)

    fully_failed_periphs = [
        p for p, total in periph_total.items()
        if len(periph_errors.get(p, [])) == total
    ]
    hint: dict[str, Any] | None = None
    if fully_failed_periphs:
        failed_errors = [err for p in fully_failed_periphs for err in periph_errors[p]]
        hint = clock_gating_hint(fully_failed_periphs, failed_errors)
        if hint is None and all_unreadable and len(ordered) > 1:
            # Even if the stub returned a generic error string, a 100% failure across a
            # multi-register non-RCC peripheral is still strongly indicative of clock gating.
            hint = clock_gating_hint(fully_failed_periphs, None)

    return {
        "registers": ordered,
        "count": len(ordered),
        "readable_count": readable_count,
        "unreadable_count": unreadable_count,
        "all_unreadable": all_unreadable,
        "partial": partial,
        "read_stats": {
            "bus_reads": bus_reads,
            "coalesced_spans": coalesced_spans,
            "fallback_spans": fallback_spans,
            "saved_reads": max(0, len(ordered) - bus_reads),
        },
        "clock_gating_hint": hint,
    }
