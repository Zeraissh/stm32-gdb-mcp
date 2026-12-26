"""Shared variable substitution, path lookup, and expectation matchers for scenarios.

Used by both ``mcp_server.scenario`` (in-server ``run_scenario`` + ``stm32-gdb-mcp-replay``
CLI) and ``evals/renode/run_evals.py`` so user-authored, exported, and Renode eval
scenarios share one declarative assertion grammar.
"""

from __future__ import annotations

import json
import re
from typing import Any

EXPECT_KEYS = {
    "ok", "is_error", "error_code", "max_chars", "text_contains", "text_not_contains",
    "has_suggestions", "suggestions_contain", "paths", "core_state",
}
MATCHER_OPS = {
    "eq", "ne", "in", "not_in", "contains", "icontains", "not_contains", "regex", "exists",
    "type", "gt", "gte", "lt", "lte", "len_gte", "len_lte", "any",
}

MISSING = object()
_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_TOKEN_RE = re.compile(r"[^.\[\]]+|\[(-?\d+)\]")
_TYPES: dict[str, type[Any] | tuple[type[Any], ...]] = {
    "str": str, "int": int, "float": float, "bool": bool, "list": list, "dict": dict,
    "number": (int, float), "null": type(None),
}


def is_op_matcher(matcher: Any) -> bool:
    """True when ``matcher`` is a non-empty dict whose keys are all matcher operators."""
    return isinstance(matcher, dict) and bool(matcher) and set(matcher) <= MATCHER_OPS


def validate_matcher(matcher: Any, where: str, error_cls: type[Exception] = ValueError) -> None:
    if not isinstance(matcher, dict) or not matcher:
        return
    ops = set(matcher) & MATCHER_OPS
    if ops and ops != set(matcher):
        raise error_cls(
            f"{where} mixes matcher ops {sorted(ops)} with field names {sorted(set(matcher) - ops)}; "
            f"use either ops ({sorted(MATCHER_OPS)}) or a partial {{field: matcher}} mapping"
        )
    if not ops:
        for key, sub in matcher.items():
            validate_matcher(sub, f"{where}.{key}", error_cls=error_cls)
    elif "any" in matcher:
        validate_matcher(matcher["any"], f"{where}.any", error_cls=error_cls)


def substitute(value: Any, variables: dict[str, Any]) -> Any:
    """Replace ``${NAME}`` recursively. A string that is exactly one variable keeps its type."""
    if isinstance(value, str):
        whole = _VAR_RE.fullmatch(value)
        if whole:
            if whole.group(1) not in variables:
                raise KeyError(f"undefined variable ${{{whole.group(1)}}}")
            return variables[whole.group(1)]

        def repl(match: re.Match) -> str:
            if match.group(1) not in variables:
                raise KeyError(f"undefined variable ${{{match.group(1)}}}")
            return str(variables[match.group(1)])

        return _VAR_RE.sub(repl, value)
    if isinstance(value, list):
        return [substitute(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, variables) for key, item in value.items()}
    return value


def get_path(obj: Any, path: str) -> Any:
    """``data.frames[0].function`` style lookup. Returns :data:`MISSING` when absent."""
    current = obj
    for match in _TOKEN_RE.finditer(path):
        index, key = match.group(1), match.group(0)
        if index is not None:
            if not isinstance(current, list):
                return MISSING
            position = int(index)
            if not -len(current) <= position < len(current):
                return MISSING
            current = current[position]
        elif isinstance(current, dict):
            if key not in current:
                return MISSING
            current = current[key]
        elif isinstance(current, list) and key.lstrip("-").isdigit():
            position = int(key)
            if not -len(current) <= position < len(current):
                return MISSING
            current = current[position]
        else:
            return MISSING
    return current


def short_repr(value: Any, limit: int = 160) -> str:
    text = repr(value) if not isinstance(value, (dict, list)) else json.dumps(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _contains(haystack: Any, needle: Any, fold: bool) -> bool:
    if isinstance(haystack, list):
        for item in haystack:
            if item == needle:
                return True
            if isinstance(item, str) and isinstance(needle, str):
                if (needle.lower() in item.lower()) if fold else (needle in item):
                    return True
        return False
    if isinstance(haystack, str) and isinstance(needle, str):
        return (needle.lower() in haystack.lower()) if fold else (needle in haystack)
    return False


def _apply_op(op: str, actual: Any, expected: Any) -> str | None:  # noqa: C901 - flat dispatch
    if op == "exists":
        return None
    if op == "eq":
        return None if actual == expected else f"expected == {expected!r}, got {short_repr(actual)}"
    if op == "ne":
        return None if actual != expected else f"expected != {expected!r}"
    if op == "in":
        return None if actual in expected else f"expected one of {expected!r}, got {short_repr(actual)}"
    if op == "not_in":
        return None if actual not in expected else f"expected none of {expected!r}, got {short_repr(actual)}"
    if op in ("contains", "icontains", "not_contains"):
        wanted = expected if isinstance(expected, list) else [expected]
        fold = op == "icontains"
        haystack = actual
        if isinstance(actual, dict):
            haystack = json.dumps(actual)
        missing = [w for w in wanted if not _contains(haystack, w, fold)]
        if op == "not_contains":
            present = [w for w in wanted if _contains(haystack, w, False)]
            return None if not present else f"expected not to contain {present!r}, got {short_repr(actual)}"
        return None if not missing else f"expected to contain {missing!r}, got {short_repr(actual)}"
    if op == "regex":
        text = actual if isinstance(actual, str) else json.dumps(actual)
        return None if re.search(expected, text) else f"expected /{expected}/, got {short_repr(actual)}"
    if op == "type":
        kind = _TYPES.get(expected)
        if kind is None:
            return f"unknown type {expected!r}"
        if expected in ("int", "number") and isinstance(actual, bool):
            return f"expected {expected}, got bool"
        return None if isinstance(actual, kind) else f"expected {expected}, got {type(actual).__name__}"
    if op in ("gt", "gte", "lt", "lte"):
        try:
            ok = {"gt": actual > expected, "gte": actual >= expected,
                  "lt": actual < expected, "lte": actual <= expected}[op]
        except TypeError:
            return f"cannot compare {short_repr(actual)} with {expected!r}"
        return None if ok else f"expected {op} {expected!r}, got {short_repr(actual)}"
    if op in ("len_gte", "len_lte"):
        try:
            size = len(actual)
        except TypeError:
            return f"{short_repr(actual)} has no length"
        ok = size >= expected if op == "len_gte" else size <= expected
        return None if ok else f"expected length {op[4:]} {expected}, got {size}"
    if op == "any":
        if not isinstance(actual, list):
            return f"'any' needs a list, got {type(actual).__name__}"
        return None if any(match_value(item, expected) is None for item in actual) else \
            f"no element matched {expected!r} in {short_repr(actual)}"
    return f"unknown matcher op {op!r}"


def match_value(actual: Any, matcher: Any) -> str | None:
    """None when ``actual`` satisfies ``matcher``, else a one-line reason."""
    if isinstance(matcher, dict) and not is_op_matcher(matcher):
        if actual is MISSING:
            return f"missing (expected {short_repr(matcher)})"
        if not isinstance(actual, dict):
            return f"expected a mapping like {short_repr(matcher)}, got {short_repr(actual)}"
        for key, sub in matcher.items():
            reason = match_value(actual.get(key, MISSING), sub)
            if reason:
                return f"{key}: {reason}"
        return None
    if not isinstance(matcher, dict):
        if actual is MISSING:
            return f"missing (expected {matcher!r})"
        return None if actual == matcher else f"expected {matcher!r}, got {short_repr(actual)}"
    if "exists" in matcher:
        exists = actual is not MISSING
        if exists != bool(matcher["exists"]):
            return "expected to exist" if matcher["exists"] else f"expected absent, got {short_repr(actual)}"
        if not exists:
            return None
    if actual is MISSING:
        return "missing"
    for op, expected in matcher.items():
        reason = _apply_op(op, actual, expected)
        if reason:
            return reason
    return None


def check_expectations(envelope: Any, text: str, is_error: bool, expect: dict) -> list[str]:
    """All assertion failures for one tool response (empty list = pass)."""
    failures: list[str] = []
    env = envelope if isinstance(envelope, dict) else {}
    if not isinstance(envelope, dict):
        failures.append(f"response is not a JSON object: {short_repr(text)}")
    if "ok" in expect and env.get("ok") is not bool(expect["ok"]):
        detail = env.get("error") if env.get("ok") is False else None
        failures.append(f"ok: expected {expect['ok']}, got {env.get('ok')!r}"
                        + (f" (error={short_repr(detail)})" if detail else ""))
    if "is_error" in expect and bool(is_error) != bool(expect["is_error"]):
        failures.append(f"isError: expected {expect['is_error']}, got {is_error}")
    if "error_code" in expect:
        codes = expect["error_code"] if isinstance(expect["error_code"], list) else [expect["error_code"]]
        actual = (env.get("error") or {}).get("code")
        if actual not in codes:
            failures.append(f"error.code: expected one of {codes}, got {actual!r}")
    if "max_chars" in expect and len(text) > int(expect["max_chars"]):
        failures.append(f"response size {len(text)} chars exceeds budget {expect['max_chars']}")
    for needle in expect.get("text_contains", []) or []:
        if needle.lower() not in text.lower():
            failures.append(f"text does not contain {needle!r}")
    for needle in expect.get("text_not_contains", []) or []:
        if needle.lower() in text.lower():
            failures.append(f"text unexpectedly contains {needle!r}")
    suggestions = env.get("suggested_next_actions") or []
    if "has_suggestions" in expect and bool(suggestions) != bool(expect["has_suggestions"]):
        failures.append(f"suggested_next_actions: expected {'some' if expect['has_suggestions'] else 'none'}, "
                        f"got {suggestions!r}")
    for needle in expect.get("suggestions_contain", []) or []:
        if not any(needle in s for s in suggestions):
            failures.append(f"no suggested_next_action contains {needle!r} (got {suggestions!r})")
    if "core_state" in expect and env.get("core_state") != expect["core_state"]:
        failures.append(f"core_state: expected {expect['core_state']!r}, got {env.get('core_state')!r}")
    for path_expr, matcher in (expect.get("paths") or {}).items():
        reason = match_value(get_path(env, path_expr), matcher)
        if reason:
            failures.append(f"{path_expr}: {reason}")
    return failures
