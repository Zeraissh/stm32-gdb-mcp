"""Pure-local JSONL flight recorder, automatic friction tagger, and usage digest CLI.

Records sanitized tool-call telemetry locally under ``~/.stm32-gdb-mcp/flight.jsonl``
(or ``$STM32_GDB_MCP_LOG_DIR``) with automatic size rotation so real-world friction
— errors, retry loops, schema misses, slow calls, and compact-mode ``call`` escapes —
survives server restarts and can be reviewed offline via ``stm32-gdb-mcp-digest``.
Never sends anything over the network.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOG_DIR_ENV = "STM32_GDB_MCP_LOG_DIR"
ENABLE_ENV = "STM32_GDB_MCP_FLIGHT_RECORDER"

DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB per file (<= 10 MiB with .1 rotation)
SLOW_CALL_THRESHOLD_MS = 5000.0

SCHEMA_MISS_CODES = {
    "invalid_argument",
    "missing_argument",
    "unknown_tool",
    "invalid_call",
}

_SAFE_ARG_KEYS = {
    "action",
    "what",
    "scope",
    "tool",
    "kind",
    "channel",
    "server_type",
    "mode",
    "parallel",
    "build",
    "configure",
    "rebuild",
    "remember",
    "view",
    "stop_on_error",
    "rx_mode",
    "append",
    "framing",
    "access_type",
    "strategy",
}

# Redact absolute POSIX (/home/alice/...) and Windows (C:\Users\alice\...) paths to <path>/<basename>.
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n\s]+\\)+([^\\/:*?\"<>|\r\n\s]+)")
_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s]+(?:/[^\s'\",;)}\]]*)*")


def default_log_dir() -> Path:
    override = os.environ.get(LOG_DIR_ENV)
    if override and override.strip():
        return Path(override).expanduser().resolve()
    return (Path.home() / ".stm32-gdb-mcp").resolve()


def is_enabled() -> bool:
    flag = os.environ.get(ENABLE_ENV)
    if flag is not None:
        return flag.strip().lower() not in ("0", "false", "no", "off")
    # During pytest runs, stay quiet unless STM32_GDB_MCP_LOG_DIR is explicitly directed at a test dir.
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get(LOG_DIR_ENV):
        return False
    return True


def sanitize_text(text: str | None) -> str:
    """Redact user-specific absolute paths from free text while keeping filenames."""
    if not text:
        return ""
    out = _WIN_PATH_RE.sub(lambda m: f"<path>/{m.group(1)}", text)

    def _posix_sub(m: re.Match[str]) -> str:
        raw = m.group(0).rstrip("/")
        base = raw.rsplit("/", 1)[-1]
        return f"<path>/{base}" if base else "<path>"

    return _POSIX_HOME_RE.sub(_posix_sub, out)


def sanitize_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only structural/enum keys; redact paths, payloads, and user secrets."""
    if not isinstance(arguments, dict):
        return {}
    clean: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in _SAFE_ARG_KEYS:
            if isinstance(value, (bool, int, float)) or value is None:
                clean[key] = value
            elif isinstance(value, str):
                clean[key] = sanitize_text(value)[:120]
            else:
                clean[key] = f"<{type(value).__name__}>"
        else:
            if isinstance(value, str):
                clean[key] = f"<str:{len(value)}>"
            elif isinstance(value, (list, dict)):
                clean[key] = f"<{type(value).__name__}:{len(value)}>"
            elif isinstance(value, (bool, int, float)):
                clean[key] = value
            else:
                clean[key] = f"<{type(value).__name__}>"
    return clean


class FlightRecorder:
    """Thread-safe rolling JSONL recorder with automatic friction tagging."""

    def __init__(self, log_dir: str | Path | None = None, max_bytes: int = DEFAULT_MAX_BYTES):
        self._explicit_dir = Path(log_dir).expanduser().resolve() if log_dir else None
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._last_failed_tool: str | None = None
        self._consecutive_failures = 0

    @property
    def log_dir(self) -> Path:
        return self._explicit_dir if self._explicit_dir is not None else default_log_dir()

    @property
    def log_path(self) -> Path:
        return self.log_dir / "flight.jsonl"

    def record(
        self,
        *,
        run_id: str,
        tool: str,
        arguments: dict[str, Any] | None,
        ok: bool,
        error: dict[str, Any] | str | None = None,
        duration_ms: float | None = None,
    ) -> dict[str, Any] | None:
        if self._explicit_dir is None and not is_enabled():
            return None

        error_code: str | None = None
        error_msg: str | None = None
        if isinstance(error, dict):
            code = error.get("code")
            error_code = str(code) if code is not None else None
            msg = error.get("message")
            error_msg = sanitize_text(str(msg))[:240] if msg else None
        elif isinstance(error, str) and error:
            error_msg = sanitize_text(error)[:240]

        friction: list[str] = []
        escaped_tool: str | None = None
        if tool in ("call", "call_read") and isinstance(arguments, dict):
            target = arguments.get("tool")
            if isinstance(target, str) and target.strip():
                escaped_tool = target.strip()
                friction.append("compact_escape")

        if duration_ms is not None and duration_ms >= SLOW_CALL_THRESHOLD_MS:
            friction.append("slow")

        with self._lock:
            if not ok:
                friction.append("error")
                if error_code in SCHEMA_MISS_CODES:
                    friction.append("schema_miss")
                if self._last_failed_tool == tool:
                    self._consecutive_failures += 1
                else:
                    self._last_failed_tool = tool
                    self._consecutive_failures = 1
                if self._consecutive_failures >= 2:
                    friction.append("retry_loop")
            else:
                self._last_failed_tool = None
                self._consecutive_failures = 0

            entry: dict[str, Any] = {
                "ts": time.time(),
                "run_id": run_id,
                "tool": tool,
                "ok": bool(ok),
                "duration_ms": round(float(duration_ms), 2) if duration_ms is not None else None,
                "args": sanitize_arguments(arguments),
            }
            if error_code:
                entry["error_code"] = error_code
            if error_msg:
                entry["error_message"] = error_msg
            if escaped_tool:
                entry["escaped_tool"] = escaped_tool
            if friction:
                entry["friction"] = friction

            self._append_locked(entry)
            return entry

    def _append_locked(self, entry: dict[str, Any]) -> None:
        path = self.log_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size >= self._max_bytes:
                rotated = path.with_name("flight.1.jsonl")
                path.replace(rotated)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
        except OSError:
            pass


def _read_entries(log_dir: Path, since_ts: float | None = None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for name in ("flight.1.jsonl", "flight.jsonl"):
        path = log_dir / name
        if not path.is_file():
            continue
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                if since_ts is not None and float(item.get("ts", 0)) < since_ts:
                    continue
                entries.append(item)
        except OSError:
            continue
    return entries


def compute_digest(
    log_dir: str | Path | None = None,
    *,
    days: float = 7.0,
    top_n: int = 10,
) -> dict[str, Any]:
    """Summarize local flight-recorder logs and saved local issue notes."""
    from .issue_reporter import list_local_issues

    base = Path(log_dir).expanduser().resolve() if log_dir else default_log_dir()
    since_ts = (time.time() - days * 86400.0) if days and days > 0 else None
    entries = _read_entries(base, since_ts=since_ts)

    total_calls = len(entries)
    ok_calls = sum(1 for e in entries if e.get("ok"))
    failed_calls = total_calls - ok_calls
    runs = {str(e.get("run_id")) for e in entries if e.get("run_id")}

    error_codes: Counter[str] = Counter()
    error_tools: dict[str, Counter[str]] = defaultdict(Counter)
    schema_misses: Counter[str] = Counter()
    retry_loops: Counter[str] = Counter()
    compact_escapes: Counter[str] = Counter()
    durations_by_tool: dict[str, list[float]] = defaultdict(list)
    friction_total = 0

    for e in entries:
        tool = str(e.get("tool") or "unknown")
        dur = e.get("duration_ms")
        if isinstance(dur, (int, float)):
            durations_by_tool[tool].append(float(dur))
        friction = e.get("friction") or []
        if friction:
            friction_total += 1
        if not e.get("ok"):
            code = str(e.get("error_code") or "unknown_error")
            error_codes[code] += 1
            error_tools[code][tool] += 1
        if "schema_miss" in friction:
            schema_misses[tool] += 1
        if "retry_loop" in friction:
            retry_loops[tool] += 1
        if "compact_escape" in friction and e.get("escaped_tool"):
            compact_escapes[str(e["escaped_tool"])] += 1

    slowest = []
    for tool, values in durations_by_tool.items():
        values_sorted = sorted(values)
        p95_idx = min(len(values_sorted) - 1, int(0.95 * (len(values_sorted) - 1)))
        slowest.append({
            "tool": tool,
            "calls": len(values_sorted),
            "p95_ms": round(values_sorted[p95_idx], 1),
            "max_ms": round(values_sorted[-1], 1),
        })
    slowest.sort(key=lambda item: (item["p95_ms"], item["max_ms"]), reverse=True)

    issues_dir = base / "issues"
    local_issues = list_local_issues(issues_dir=issues_dir, limit=top_n)

    return {
        "log_dir": str(base),
        "days": days,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "totals": {
            "calls": total_calls,
            "ok": ok_calls,
            "failed": failed_calls,
            "error_rate": round(failed_calls / total_calls, 4) if total_calls else 0.0,
            "runs": len(runs),
            "friction_events": friction_total,
        },
        "top_errors": [
            {
                "code": code,
                "count": count,
                "tools": [t for t, _ in error_tools[code].most_common(3)],
            }
            for code, count in error_codes.most_common(top_n)
        ],
        "schema_misses": [{"tool": t, "count": c} for t, c in schema_misses.most_common(top_n)],
        "retry_loops": [{"tool": t, "count": c} for t, c in retry_loops.most_common(top_n)],
        "compact_escapes": [{"tool": t, "count": c} for t, c in compact_escapes.most_common(top_n)],
        "slowest_tools": slowest[:5],
        "local_issues": local_issues,
    }


def format_digest(digest: dict[str, Any]) -> str:
    totals = digest["totals"]
    lines = [
        "=" * 60,
        f" STM32 GDB MCP Usage Digest (last {digest['days']} days)",
        f" Log dir: {digest['log_dir']}",
        "=" * 60,
        f"Calls: {totals['calls']} (ok={totals['ok']}, failed={totals['failed']}, "
        f"error_rate={totals['error_rate'] * 100:.1f}%, runs={totals['runs']}, "
        f"friction={totals['friction_events']})",
    ]
    if digest["top_errors"]:
        lines.append("\nTop error codes:")
        for item in digest["top_errors"]:
            lines.append(f"  - {item['code']}: {item['count']}x ({', '.join(item['tools'])})")
    if digest["schema_misses"]:
        lines.append("\nSchema misses (invalid/missing args or unknown tool):")
        for item in digest["schema_misses"]:
            lines.append(f"  - {item['tool']}: {item['count']}x")
    if digest["retry_loops"]:
        lines.append("\nRetry loops (>=2 consecutive failures on same tool):")
        for item in digest["retry_loops"]:
            lines.append(f"  - {item['tool']}: {item['count']}x")
    if digest["compact_escapes"]:
        lines.append("\nCompact-mode escapes (hidden tools reached via call/call_read):")
        for item in digest["compact_escapes"]:
            lines.append(f"  - {item['tool']}: {item['count']}x")
    if digest["slowest_tools"]:
        lines.append("\nSlowest tools (p95 / max ms):")
        for item in digest["slowest_tools"]:
            lines.append(
                f"  - {item['tool']}: p95={item['p95_ms']}ms, max={item['max_ms']}ms ({item['calls']} calls)"
            )
    if digest["local_issues"]:
        lines.append(f"\nLocal issue notes ({len(digest['local_issues'])} recent):")
        for item in digest["local_issues"]:
            lines.append(f"  - {item['title']} ({item['file']})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize local stm32-gdb-mcp usage logs and saved issues.")
    parser.add_argument("--days", type=float, default=7.0, help="Lookback window in days (0 = all).")
    parser.add_argument("--log-dir", default=None, help="Override local log directory.")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of human-readable text.")
    args = parser.parse_args(argv)
    digest = compute_digest(log_dir=args.log_dir, days=args.days)
    if args.json:
        print(json.dumps(digest, indent=2))
    else:
        print(format_digest(digest))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
