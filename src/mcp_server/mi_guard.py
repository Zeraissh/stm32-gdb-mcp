"""Derive an honest ok/error verdict from raw GDB/MI records.

GDB reports many hard failures outside the ``^error`` result record: flash and
monitor errors arrive as log/console/target stream text while the surrounding
MI command still "completes". Tools that blindly wrapped those records in
ok:true taught agents to trust a flash that never happened (issue #21). These
helpers centralize the verdict so the client layer can raise instead.
"""

from __future__ import annotations


class GdbCommandError(RuntimeError):
    """A GDB/MI command whose records show the operation actually failed."""


class GdbPipeDesyncError(GdbCommandError):
    """The GDB/MI command/response pipe fell out of sync and failed to resync."""


# Failures GDB emits as stream text rather than an ^error record. Matched
# case-insensitively as substrings. Keep this list conservative: a false
# "error" verdict on a healthy operation is worse than a missed one.
STREAM_ERROR_MARKERS = (
    "no such file or directory",
    "no symbol table is loaded",
    "error erasing flash",
    "error writing to flash",
    "error finishing flash operation",
    "failed to erase memory",
    "load failed",
    # OpenOCD `program` reports a failed BIN write this way, while the monitor
    # command's MI result is still ^done (the same shape as issue #21).
    "programming failed",
    "couldn't open",
    "verify failed",
)


def record_token(record) -> int | None:
    """Return the integer MI transaction token carried by ``record``, or None."""
    if not isinstance(record, dict):
        return None
    raw = record.get("token")
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            return int(text)
    return None


def _token_matches(record, expected_token: int | None) -> bool:
    """True when ``record`` applies to ``expected_token`` (or carries no token)."""
    if expected_token is None:
        return True
    tok = record_token(record)
    return tok is None or tok == expected_token


def find_mi_error(records, expected_token: int | None = None) -> str | None:
    """Return the failure message shown by ``records``, or None if they look ok.

    When ``expected_token`` is supplied, ``^error`` result records carrying a
    different explicit token (stale orphans from an earlier timed-out command)
    are ignored so they cannot fail the current transaction.
    """
    for record in records or []:
        if record.get("type") == "result" and record.get("message") == "error":
            if not _token_matches(record, expected_token):
                continue
            payload = record.get("payload")
            msg = payload.get("msg") if isinstance(payload, dict) else None
            return str(msg) if msg else "GDB reported an error"
    for record in records or []:
        payload = record.get("payload")
        if isinstance(payload, str):
            lowered = payload.lower()
            if any(marker in lowered for marker in STREAM_ERROR_MARKERS):
                return payload.strip()
    return None


def has_terminal_result(records, expected_token: int | None = None) -> bool:
    """True when GDB sent a terminal MI result record (``^done``/``^error``/...).

    When ``expected_token`` is supplied, result records tagged with a different
    token do not satisfy completion. Untokenized result records still satisfy
    completion for backward compatibility with minimal test doubles.
    """
    return any(
        record.get("type") == "result" and _token_matches(record, expected_token)
        for record in records or []
    )


def ensure_ok(
    records,
    operation: str,
    require_result: bool = False,
    expected_token: int | None = None,
):
    """Raise ``GdbCommandError`` when ``records`` show ``operation`` failed.

    ``require_result=True`` additionally demands a terminal MI result record —
    used for long-running transfers (flash download) where returning early on a
    timeout must not read as success.
    """
    error = find_mi_error(records, expected_token=expected_token)
    if error:
        raise GdbCommandError(f"{operation} failed: {error}")
    if require_result and not has_terminal_result(records, expected_token=expected_token):
        raise GdbCommandError(
            f"{operation} did not report completion (no terminal MI result record) — "
            "treat it as NOT done"
        )
    return records
