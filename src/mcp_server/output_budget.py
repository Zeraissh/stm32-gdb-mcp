"""Keep one tool result inside an agent's context budget.

A single ``get_session(view=journal)``, ``snapshot(scope=full)`` or a log dump
could return 100k+ characters. The client pastes all of it into the model's
context, where it crowds out the conversation and -- past the client's own
limit -- is cut at an arbitrary byte, often mid-JSON, so the agent loses the
envelope (``ok``, ``error.code``) that tells it what happened.

:func:`fit_to_budget` trims instead, deterministically and visibly:

* only ``data`` and ``raw_response`` are trimmed; ``ok``, ``error``,
  ``suggested_next_actions``, ``core_state`` and ``warnings`` always survive;
* long lists keep their first items and long strings keep their head, on a
  ladder of ever-tighter limits until the result fits;
* the untrimmed payload is kept (last few results only) and a ``truncated``
  block says what was cut and how to page it back with ``get_result``.

``STM32_GDB_MCP_MAX_OUTPUT_CHARS`` sets the budget (default 24000, ``0`` = off).
"""

from __future__ import annotations

import itertools
import json
import os
import re
import threading
from collections import OrderedDict

DEFAULT_MAX_OUTPUT_CHARS = 24000
# Below this the envelope itself (error text, suggestions) no longer fits.
MIN_OUTPUT_CHARS = 2000
STORE_SIZE = 16
# (max string chars, max list items), loosest first.
_LADDER = ((4000, 100), (2000, 50), (1000, 20), (500, 10), (200, 5), (80, 3))
_TRIMMABLE = ("data", "raw_response")
_REPORTED_CUTS = 6


def max_output_chars() -> int:
    """Budget in characters for one serialized result; 0 means unlimited."""
    raw = os.environ.get("STM32_GDB_MCP_MAX_OUTPUT_CHARS", "").strip()
    if not raw:
        return DEFAULT_MAX_OUTPUT_CHARS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_OUTPUT_CHARS
    if value <= 0:
        return 0
    return max(value, MIN_OUTPUT_CHARS)


def _dump(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), default=str)


class ResultStore:
    """The last few untrimmed payloads, by id. Thread-safe; oldest evicted first."""

    def __init__(self, size: int = STORE_SIZE):
        self._size = size
        self._items: OrderedDict[str, dict] = OrderedDict()
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def put(self, payload: dict) -> str:
        with self._lock:
            result_id = f"r{next(self._ids)}"
            self._items[result_id] = payload
            while len(self._items) > self._size:
                self._items.popitem(last=False)
            return result_id

    def get(self, result_id: str) -> dict | None:
        with self._lock:
            return self._items.get(result_id)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


STORE = ResultStore()


def _shrink(node, path: str, max_str: int, max_items: int, cuts: list[dict]):
    if isinstance(node, str):
        if len(node) <= max_str:
            return node
        cuts.append({"path": path, "kept_chars": max_str, "total_chars": len(node)})
        return f"{node[:max_str]}...[+{len(node) - max_str} chars]"
    if isinstance(node, list):
        items = node
        if len(node) > max_items:
            cuts.append({"path": path, "kept": max_items, "total": len(node)})
            items = node[:max_items]
        return [_shrink(value, f"{path}[{index}]", max_str, max_items, cuts) for index, value in enumerate(items)]
    if isinstance(node, dict):
        return {key: _shrink(value, f"{path}.{key}", max_str, max_items, cuts) for key, value in node.items()}
    return node


def _cut_weight(cut: dict) -> int:
    return cut.get("total_chars", 0) or cut.get("total", 0) * 100


def _outline(node) -> dict:
    """Type and size of each top-level field -- the last resort for huge dicts."""
    if not isinstance(node, dict):
        return {"type": type(node).__name__, "chars": len(_dump(node))}
    return {key: {"type": type(value).__name__, "chars": len(_dump(value))} for key, value in node.items()}


def _next_action(result_id: str, cuts: list[dict]) -> str:
    lists = [cut for cut in cuts if "total" in cut]
    target = max(lists or cuts, key=_cut_weight) if cuts else None
    if target is None:
        return f"get_result(result_id={result_id})"
    offset = target.get("kept", target.get("kept_chars", 0))
    return f"get_result(result_id={result_id}, path={target['path']}, offset={offset})"


def fit_to_budget(payload: dict, limit: int | None = None) -> dict:
    """Return ``payload`` unchanged when it fits, else a trimmed copy with ``truncated``."""
    limit = max_output_chars() if limit is None else limit
    if not limit or not isinstance(payload, dict):
        return payload
    original_chars = len(_dump(payload))
    if original_chars <= limit:
        return payload

    result_id = STORE.put(payload)
    base = {key: value for key, value in payload.items() if key not in _TRIMMABLE}

    def _finish(trimmed: dict, cuts: list[dict], note: str | None = None) -> dict:
        ranked = sorted(cuts, key=_cut_weight, reverse=True)
        info: dict = {
            "result_id": result_id,
            "chars": original_chars,
            "limit": limit,
            "cuts": ranked[:_REPORTED_CUTS],
        }
        if len(ranked) > _REPORTED_CUTS:
            info["more_cuts"] = len(ranked) - _REPORTED_CUTS
        if note:
            info["note"] = note
        out = {**trimmed, "truncated": info}
        suggestions = list(out.get("suggested_next_actions") or [])
        from .tool_surface import structured_call, tool_ref  # lazy: heavier, and imports nothing from here

        raw_page = _next_action(result_id, ranked)
        page = tool_ref(raw_page)
        if page not in suggestions:
            suggestions.insert(0, page)
        out["suggested_next_actions"] = suggestions
        page_call = structured_call(raw_page)
        if page_call is not None:
            out["next_calls"] = [page_call, *[c for c in out.get("next_calls") or [] if c != page_call]]
        return out

    candidate: dict = {}
    for max_str, max_items in _LADDER:
        cuts: list[dict] = []
        trimmed = dict(base)
        for key in _TRIMMABLE:
            if key in payload:
                trimmed[key] = _shrink(payload[key], key, max_str, max_items, cuts)
        candidate = _finish(trimmed, cuts)
        if len(_dump(candidate)) <= limit:
            return candidate

    # Still too big: many keys rather than long values. Evidence goes first, then
    # the data is replaced by an outline the agent can page field by field.
    cuts = [{"path": "raw_response", "omitted": True}] if "raw_response" in payload else []
    trimmed = dict(base)
    if "data" in payload:
        trimmed["data"] = {"_outline": _outline(payload["data"])}
        cuts.append({"path": "data", "outlined": True, "total_chars": len(_dump(payload["data"]))})
    candidate = _finish(trimmed, cuts, note="data replaced by an outline; page each field with get_result(path=data.<field>)")
    return candidate


_PATH_TOKEN = re.compile(r"\.?([A-Za-z_][\w-]*)|\[(\d+)\]")


def resolve_path(payload, path: str | None):
    """Walk ``data.results[3].error`` style paths. Raises KeyError/IndexError on a miss."""
    node = payload
    if not path:
        return node
    position = 0
    while position < len(path):
        match = _PATH_TOKEN.match(path, position)
        if not match or match.end() == position:
            raise KeyError(f"cannot parse path at {path[position:]!r}")
        key, index = match.group(1), match.group(2)
        if key is not None:
            if not isinstance(node, dict) or key not in node:
                raise KeyError(f"no field {key!r} at {path[:position] or '(top)'}")
            node = node[key]
        else:
            if not isinstance(node, list):
                raise KeyError(f"{path[:position]} is not a list")
            node = node[int(index)]
        position = match.end()
    return node
