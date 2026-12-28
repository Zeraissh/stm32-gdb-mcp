"""Parse GDB/MI responses into a single structured stop event.

The autonomous debug loop needs one call that says *why the target stopped* —
breakpoint, watchpoint, signal/fault, finished stepping, exited, or timeout —
together with the symbolized frame. ``parse_stop_event`` turns the list of
pygdbmi records into that structured form so the model never has to poll and
re-assemble async records itself.
"""

TIMEOUT_REASON = "timeout"

# Synthetic notify record appended by halt_execution when the target was found
# already halted, so no -exec-interrupt was sent (a pending interrupt on an
# already-halted target fires as a spurious SIGINT on the next resume).
ALREADY_HALTED_MESSAGE = "target-already-halted"
ALREADY_HALTED_RECORD = {
    "type": "notify",
    "message": ALREADY_HALTED_MESSAGE,
    "payload": None,
    "stream": "stdout",
}


# The mirror image, for continue_execution: resuming a target that is already
# running is a no-op the caller should be able to express without eating a
# spurious "not halted" error (issue #33).
ALREADY_RUNNING_MESSAGE = "target-already-running"
ALREADY_RUNNING_RECORD = {
    "type": "notify",
    "message": ALREADY_RUNNING_MESSAGE,
    "payload": None,
    "stream": "stdout",
}


def was_already_halted(records) -> bool:
    return any(record.get("message") == ALREADY_HALTED_MESSAGE for record in records or [])


def was_already_running(records) -> bool:
    return any(record.get("message") == ALREADY_RUNNING_MESSAGE for record in records or [])


def _coerce_line(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _parse_frame(frame):
    if not isinstance(frame, dict):
        return None
    return {
        "func": frame.get("func"),
        "file": frame.get("file") or frame.get("fullname"),
        "line": _coerce_line(frame.get("line")),
        "addr": frame.get("addr"),
    }


def parse_stop_event(records) -> dict:
    """Return ``{stopped, reason, signal, breakpoint_id, frame, raw}``.

    ``records`` is the list of dicts returned by pygdbmi. When no ``*stopped``
    async record is present the event is reported as a timeout so the caller can
    distinguish "still running / nothing happened" from a real halt.
    """
    for record in records or []:
        if record.get("message") != "stopped":
            continue
        payload = record.get("payload") or {}
        return {
            "stopped": True,
            "reason": payload.get("reason"),
            "signal": payload.get("signal-name"),
            "breakpoint_id": payload.get("bkptno"),
            "frame": _parse_frame(payload.get("frame")),
            "raw": payload,
        }

    return {
        "stopped": False,
        "reason": TIMEOUT_REASON,
        "signal": None,
        "breakpoint_id": None,
        "frame": None,
        "raw": None,
    }


# Common Cortex-M / STM32Cube / CMSIS exception and fault handler names.
# Stepping into any of these means execution derailed into a fault/trap handler
# rather than advancing normally through user code.
FAULT_HANDLER_NAMES = frozenset({
    "hardfault_handler",
    "busfault_handler",
    "memmanage_handler",
    "usagefault_handler",
    "securefault_handler",
    "nmi_handler",
    "error_handler",
    "default_handler",
    "assert_failed",
})


def is_fault_stop(event: dict | None) -> bool:
    """True when a stop event indicates a CPU fault/signal rather than normal stepping."""
    if not isinstance(event, dict) or not event.get("stopped"):
        return False
    reason = event.get("reason")
    signal = event.get("signal")
    if reason in ("signal-received", "exited-signalled") and signal not in (None, "SIGINT"):
        return True
    frame = event.get("frame")
    if isinstance(frame, dict):
        func = frame.get("func")
        if isinstance(func, str) and func.strip().lower() in FAULT_HANDLER_NAMES:
            return True
    return False


def format_frame_location(frame: dict | None) -> str | None:
    """Compact human-readable location string from a decoded frame dict."""
    if not isinstance(frame, dict):
        return None
    file = frame.get("file")
    line = frame.get("line")
    if file and line is not None:
        return f"{file}:{line}"
    if frame.get("func"):
        return str(frame["func"])
    if frame.get("addr"):
        return str(frame["addr"])
    return None


def _basename(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def location_matches_frame(target: str, frame: dict | None) -> bool:
    """Return True if ``frame`` matches a GDB linespec target (``file:line``, ``func``, or ``*0xADDR``)."""
    if not isinstance(frame, dict) or not isinstance(target, str):
        return False
    spec = target.strip()
    if not spec:
        return False

    # Address form: '*0x08001234' or '0x08001234'
    addr_spec = spec[1:].strip() if spec.startswith("*") else spec
    if addr_spec.lower().startswith("0x"):
        frame_addr = frame.get("addr")
        if not frame_addr:
            return False
        try:
            return int(addr_spec, 16) == int(str(frame_addr), 0)
        except ValueError:
            return False

    # file:line form (split on the last ':' to tolerate Windows drive letters)
    if ":" in spec:
        file_part, line_part = spec.rsplit(":", 1)
        try:
            target_line = int(line_part.strip())
        except ValueError:
            return False
        frame_line = frame.get("line")
        if frame_line != target_line:
            return False
        frame_file = frame.get("file")
        if not frame_file:
            return True
        return _basename(str(frame_file)) == _basename(file_part.strip())

    # Bare line number in current file
    if spec.isdigit():
        return frame.get("line") == int(spec)

    # Function name
    frame_func = frame.get("func")
    return bool(frame_func) and str(frame_func) == spec



