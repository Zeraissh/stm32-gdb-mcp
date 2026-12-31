"""Tests for Issue #119: GDB/MI monotonic transaction token tracking, orphan
response draining, pipe desync watchdog, and resync_pipe self-healing."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess

import pytest

import mcp_server.gdb_client as gdb_client_module
from mcp_server.error_taxonomy import classify_error
from mcp_server.gdb_client import GdbClientManager, strip_mi_token, tag_mi_command
from mcp_server.gdb_decode import decode_evaluated_value
from mcp_server.mi_guard import GdbCommandError, GdbPipeDesyncError


class FakeGdbTimeoutError(Exception):
    """Mirrors pygdbmi's GdbTimeoutError without requiring pygdbmi at test time."""


class QueuePipeGdb:
    """Deterministic FIFO GDB/MI pipe double with per-write scripted outcomes.

    Each entry in ``write_outcomes`` is either an Exception to raise or a list
    of MI record dicts returned by ``write()``. Each entry in ``async_batches``
    is popped on subsequent ``get_gdb_response()`` calls.
    """

    def __init__(self, write_outcomes=None, async_batches=None):
        self.raw_commands: list[tuple[str, float]] = []
        self.parsed_commands: list[tuple[int | None, str, float]] = []
        self._write_outcomes = list(write_outcomes or [])
        self._async_batches = list(async_batches or [])
        self.exited = False
        self.permissions = {
            "may-write-memory": "on",
            "may-write-registers": "on",
            "may-call-functions": "on",
        }

    def write(self, command, timeout_sec=1.0, raise_error_on_timeout=True):
        tok, body = strip_mi_token(command)
        self.raw_commands.append((command, timeout_sec))
        self.parsed_commands.append((tok, body, timeout_sec))
        if self._write_outcomes:
            outcome = self._write_outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            if callable(outcome):
                return outcome(tok, body)
            return list(outcome)
        parts = body.split()
        if len(parts) == 3 and parts[0] == "-gdb-set" and parts[1] in self.permissions:
            self.permissions[parts[1]] = parts[2]
            return [{"type": "result", "message": "done", "payload": None, "token": tok}]
        if len(parts) == 2 and parts[0] == "-gdb-show" and parts[1] in self.permissions:
            return [{
                "type": "result",
                "message": "done",
                "payload": {"value": self.permissions[parts[1]]},
                "token": tok,
            }]
        return [{"type": "result", "message": "done", "payload": None, "token": tok}]

    def get_gdb_response(self, timeout_sec=0.1, raise_error_on_timeout=False):
        if self._async_batches:
            return list(self._async_batches.pop(0))
        return []

    def exit(self):
        self.exited = True


# --------------------------------------------------------------------------- #
# 1. Pure token tagging / stripping helpers
# --------------------------------------------------------------------------- #


def test_tag_and_strip_mi_command_preserve_mi_and_cli_syntax():
    assert tag_mi_command(1, "-data-evaluate-expression \"x\"") == '1-data-evaluate-expression "x"'
    assert tag_mi_command(42, "info registers") == "42info registers"
    # Leading whitespace is stripped so GDB never misparses "42 -gdb-show" as CLI.
    assert tag_mi_command(7, "  -gdb-version") == "7-gdb-version"
    assert tag_mi_command(3, "") == ""

    assert strip_mi_token('42-data-evaluate-expression "x"') == (42, '-data-evaluate-expression "x"')
    assert strip_mi_token("105info symbol 0x08000000") == (105, "info symbol 0x08000000")
    assert strip_mi_token("-exec-continue") == (None, "-exec-continue")


# --------------------------------------------------------------------------- #
# 2. Monotonic tokens & orphan response draining (classic off-by-one hazard)
# --------------------------------------------------------------------------- #


def test_timeout_followed_by_late_orphan_never_poisons_next_command():
    """Command 1 times out; its late console + 1^done arrive during Command 2.
    Command 2 must discard the stale segment and return only token 2's value."""
    gdb = QueuePipeGdb(
        write_outcomes=[
            # Command 1 (token=1): read_variable("slow") times out
            FakeGdbTimeoutError("Did not get response from gdb after 1.0 seconds"),
            # Command 2 (token=2): write() immediately gets stale token 1 reply!
            [
                {"type": "console", "payload": "stale console from cmd 1\n"},
                {"type": "result", "message": "done", "payload": {"value": "111"}, "token": 1},
            ],
        ],
        async_batches=[
            # Next async read delivers Command 2's real answer
            [
                {"type": "console", "payload": "fresh console from cmd 2\n"},
                {"type": "result", "message": "done", "payload": {"value": "222"}, "token": 2},
            ],
        ],
    )
    client = GdbClientManager()
    client.gdb = gdb

    with pytest.raises(FakeGdbTimeoutError):
        client.read_variable("slow")
    assert client.pipe_health()["consecutive_timeouts"] == 1
    assert client.pipe_health()["tx_token"] == 1
    assert client.pipe_health()["rx_token"] == 0

    resp = client.read_variable("fresh")
    assert decode_evaluated_value(resp) == "222"
    assert not any("stale console" in str(r.get("payload", "")) for r in resp)
    assert any("fresh console" in str(r.get("payload", "")) for r in resp)

    health = client.pipe_health()
    assert health["tx_token"] == 2
    assert health["rx_token"] == 2
    assert health["orphans_drained"] == 1
    assert health["consecutive_timeouts"] == 0
    assert health["desync_detected"] is False


def test_orphan_and_current_reply_in_same_batch_split_cleanly():
    """Both stale token 1 (with error!) and fresh token 2 arrive in one batch."""
    gdb = QueuePipeGdb(
        write_outcomes=[
            FakeGdbTimeoutError("Did not get response from gdb after 1.0 seconds"),
            [
                {"type": "log", "payload": "No symbol table is loaded.\n"},
                {"type": "result", "message": "error", "payload": {"msg": "stale error"}, "token": 1},
                {"type": "result", "message": "done", "payload": {"value": "0x20001000"}, "token": 2},
            ],
        ],
    )
    client = GdbClientManager()
    client.gdb = gdb

    with pytest.raises(FakeGdbTimeoutError):
        client.read_variable("a")

    # Stale token-1 error and log stream must be completely discarded; token 2 succeeds.
    assert client.read_register_value("$sp") == 0x20001000
    assert client.pipe_health()["orphans_drained"] == 1
    assert client.pipe_health()["rx_token"] == 2


def test_stacked_multiple_orphans_are_all_drained_and_async_state_preserved():
    """Two stale results (tokens 1 & 2) plus an interleaved *stopped notification
    arrive before token 3; async run-state must still update to halted."""
    gdb = QueuePipeGdb(
        write_outcomes=[
            [
                {"type": "notify", "message": "stopped", "payload": {"reason": "breakpoint-hit"}},
                {"type": "result", "message": "done", "payload": {"value": "old1"}, "token": 1},
            ],
        ],
        async_batches=[
            [{"type": "result", "message": "done", "payload": {"value": "old2"}, "token": 2}],
            [{"type": "result", "message": "done", "payload": {"value": "real3"}, "token": 3}],
        ],
    )
    client = GdbClientManager()
    client.gdb = gdb
    client._cmd_seq = 2  # simulate two prior commands that timed out
    client._running = True

    resp = client.read_variable("g_val")
    assert decode_evaluated_value(resp) == "real3"
    assert client.is_running() is False  # *stopped was NOT dropped by orphan filtering
    assert client.pipe_health()["orphans_drained"] == 2
    assert client.pipe_health()["rx_token"] == 3


def test_execute_until_result_ignores_orphan_done_during_download():
    """load_firmware waits for its own token's ^done across +download progress
    and must NOT mistake an earlier orphan ^done for flash completion."""
    gdb = QueuePipeGdb(
        write_outcomes=[
            # 1: load_symbols -> succeeds cleanly
            lambda tok, _b: [{"type": "result", "message": "done", "payload": None, "token": tok}],
            # 2-5: write_window may-write-memory/registers set + show -> default ok
            lambda tok, _b: [{"type": "result", "message": "done", "payload": None, "token": tok}],
            lambda tok, _b: [{"type": "result", "message": "done", "payload": None, "token": tok}],
            lambda tok, _b: [{"type": "result", "message": "done", "payload": {"value": "on"}, "token": tok}],
            lambda tok, _b: [{"type": "result", "message": "done", "payload": {"value": "on"}, "token": tok}],
            # 6: -target-download receives a stale orphan token=1 ^done + progress
            [
                {"type": "result", "message": "done", "payload": None, "token": 1},
                {"type": "output", "message": "download", "payload": "+download,{section=\".text\"}"},
            ],
        ],
        async_batches=[
            # Actual token=6 download completion arrives in a later batch
            [{"type": "result", "message": "done", "payload": None, "token": 6}],
        ],
    )
    client = GdbClientManager()
    client.gdb = gdb

    records = client.load_firmware("fw.elf")
    assert any(r.get("type") == "result" and r.get("token") == 6 for r in records)
    assert client.pipe_health()["orphans_drained"] == 1


def test_orphan_drained_then_real_reply_times_out_raises_timeout():
    """If an orphan arrives quickly but the current token never arrives before
    deadline, execute_command raises TimeoutError rather than returning empty."""
    gdb = QueuePipeGdb(
        write_outcomes=[
            [{"type": "result", "message": "done", "payload": {"value": "stale"}, "token": 1}],
        ],
        async_batches=[],  # token 2 never arrives
    )
    client = GdbClientManager()
    client.gdb = gdb
    client._cmd_seq = 1  # next command will be token 2
    client.timeouts.set({"evaluate": 0.08})

    with pytest.raises(TimeoutError, match="token 2"):
        client.read_variable("stuck")
    assert client.pipe_health()["orphans_drained"] == 1
    assert client.pipe_health()["consecutive_timeouts"] == 1


# --------------------------------------------------------------------------- #
# 3. Desync watchdog & resync_pipe self-healing
# --------------------------------------------------------------------------- #


def test_two_consecutive_timeouts_trigger_resync_and_recover_clean_pipe():
    """2 consecutive timeouts trigger resync_pipe(-gdb-version fence). When the
    fence succeeds, the pipe is re-synchronized (resync_count=1, desync=False)
    while the 2nd caller still gets its timeout error."""
    gdb = QueuePipeGdb(
        write_outcomes=[
            # Cmd 1 times out
            FakeGdbTimeoutError("Did not get response from gdb after 0.1 seconds"),
            # Cmd 2 times out -> triggers watchdog resync_pipe()
            FakeGdbTimeoutError("Did not get response from gdb after 0.1 seconds"),
            # Cmd 3 (internal -gdb-version fence) drains orphan & answers cleanly
            lambda tok, body: [
                {"type": "result", "message": "done", "payload": None, "token": 2},
                {"type": "console", "payload": "GNU gdb 15.1\n"},
                {"type": "result", "message": "done", "payload": None, "token": tok},
            ],
            # Cmd 4: normal command after recovery
            lambda tok, _b: [{"type": "result", "message": "done", "payload": {"value": "77"}, "token": tok}],
        ],
        async_batches=[
            # Pre-fence drain catches late token 1
            [{"type": "result", "message": "done", "payload": None, "token": 1}],
        ],
    )
    client = GdbClientManager()
    client.gdb = gdb
    client.timeouts.set({"default": 0.2, "evaluate": 0.1})

    with pytest.raises(FakeGdbTimeoutError):
        client.read_variable("x")
    assert client.pipe_health()["resync_count"] == 0

    with pytest.raises(FakeGdbTimeoutError):
        client.read_variable("y")

    health = client.pipe_health()
    assert health["resync_count"] == 1
    assert health["consecutive_timeouts"] == 0
    assert health["desync_detected"] is False
    assert health["orphans_drained"] == 2
    assert any(body == "-gdb-version" for _, body, _ in gdb.parsed_commands)

    # Next command runs cleanly on the recovered pipe.
    assert decode_evaluated_value(client.read_variable("z")) == "77"


def test_two_consecutive_timeouts_with_wedged_fence_trip_pipe_desync_breaker():
    """When the -gdb-version fence also times out, raise GdbPipeDesyncError and
    classify as pipe_desync with recover_session guidance."""
    gdb = QueuePipeGdb(
        write_outcomes=[
            FakeGdbTimeoutError("Did not get response from gdb after 0.1 seconds"),
            FakeGdbTimeoutError("Did not get response from gdb after 0.1 seconds"),
            # Internal -gdb-version fence also times out
            FakeGdbTimeoutError("Did not get response from gdb after 0.1 seconds"),
        ],
    )
    client = GdbClientManager()
    client.gdb = gdb
    client.timeouts.set({"default": 0.1, "evaluate": 0.1})

    with pytest.raises(FakeGdbTimeoutError):
        client.read_variable("a")

    with pytest.raises(GdbPipeDesyncError) as excinfo:
        client.read_variable("b")

    assert isinstance(excinfo.value, GdbCommandError)
    assert client.pipe_health()["desync_detected"] is True
    classified = classify_error(str(excinfo.value))
    assert classified["code"] == "pipe_desync"
    assert classified["retryable"] is True
    assert "recover_session" in classified["suggested_next_actions"]


def test_resync_pipe_only_interrupts_when_target_is_running():
    """resync_pipe(interrupt=True) must never send -exec-interrupt to a halted
    target (issue #22), and MUST send it when the target is known running."""
    halted_gdb = QueuePipeGdb()
    halted_client = GdbClientManager()
    halted_client.gdb = halted_gdb
    halted_client._running = False

    res_halted = halted_client.resync_pipe(interrupt=True, drain_rounds=1, drain_timeout_sec=0.01)
    assert res_halted["synced"] is True
    assert not any(body == "-exec-interrupt" for _, body, _ in halted_gdb.parsed_commands)
    assert any(body == "-gdb-version" for _, body, _ in halted_gdb.parsed_commands)

    running_gdb = QueuePipeGdb()
    running_client = GdbClientManager()
    running_client.gdb = running_gdb
    running_client._running = True

    res_running = running_client.resync_pipe(interrupt=True, drain_rounds=1, drain_timeout_sec=0.01)
    assert res_running["synced"] is True
    bodies = [body for _, body, _ in running_gdb.parsed_commands]
    assert "-exec-interrupt" in bodies
    assert "-gdb-version" in bodies
    assert bodies.index("-exec-interrupt") < bodies.index("-gdb-version")


def test_write_window_restore_is_not_spoofed_by_timed_out_write_orphan():
    """A timed-out write inside write_window whose stale reply arrives during
    finally must not fool -gdb-set may-write-memory off."""
    gdb = QueuePipeGdb(
        write_outcomes=[
            # 1: -gdb-set may-write-memory on
            lambda tok, _b: [{"type": "result", "message": "done", "payload": None, "token": tok}],
            # 2: -gdb-show may-write-memory -> on
            lambda tok, _b: [{"type": "result", "message": "done", "payload": {"value": "on"}, "token": tok}],
            # 3: -data-write-memory-bytes times out!
            FakeGdbTimeoutError("Did not get response from gdb after 1.0 seconds"),
            # 4: finally -> -gdb-set may-write-memory off gets token 3's stale error first!
            [{"type": "result", "message": "error", "payload": {"msg": "stale write err"}, "token": 3}],
            # 5: finally -> -gdb-set may-write-registers off
            lambda tok, _b: [{"type": "result", "message": "done", "payload": None, "token": tok}],
        ],
        async_batches=[
            # Real token 4 ^done for may-write-memory off
            [{"type": "result", "message": "done", "payload": None, "token": 4}],
        ],
    )
    client = GdbClientManager()
    client.gdb = gdb

    with pytest.raises(FakeGdbTimeoutError):
        client.write_typed_memory("0x20000000", "0x1", width_bits=32)

    # Session must stay alive (restore succeeded after draining stale token 3 error!)
    assert client.is_alive() is True
    assert gdb.exited is False
    assert client.pipe_health()["orphans_drained"] == 1
    assert client._write_window_depth == 0


def test_start_and_stop_gdb_reset_pipe_state(monkeypatch):
    fake = QueuePipeGdb()
    monkeypatch.setattr(gdb_client_module, "GdbController", lambda command: fake)
    client = GdbClientManager()
    client._cmd_seq = 99
    client._orphans_drained = 5
    client._desync_detected = True

    client.start_gdb()
    health = client.pipe_health()
    # start_gdb resets counters then runs startup commands (mi-async, charset, lockdown)
    assert health["orphans_drained"] == 0
    assert health["desync_detected"] is False
    assert health["tx_token"] == health["rx_token"] > 0

    client.stop_gdb()
    assert client.pipe_health() == {
        "tx_token": 0,
        "rx_token": 0,
        "orphans_drained": 0,
        "consecutive_timeouts": 0,
        "desync_detected": False,
        "resync_count": 0,
    }


# --------------------------------------------------------------------------- #
# 4. Health & metrics tool integration
# --------------------------------------------------------------------------- #


def _payload(result) -> dict:
    content = result.content if hasattr(result, "content") else result
    return json.loads(content[0].text)


def test_check_session_health_exposes_gdb_pipe_and_flags_desync(monkeypatch):
    pytest.importorskip("mcp")
    from conftest import FakeGdbManager

    import mcp_server.server as server_module

    client = GdbClientManager()
    client.gdb = QueuePipeGdb(
        write_outcomes=[
            # CPUID read inside _target_evidence: valid Cortex-M4 CPUID 0x410fc241
            lambda tok, _b: [{
                "type": "result",
                "message": "done",
                "payload": {"memory": [{"contents": "41c20f41"}]},
                "token": tok,
            }],
        ],
    )
    client._orphans_drained = 3
    client._desync_detected = False

    monkeypatch.setattr(server_module, "gdb_client", client)
    monkeypatch.setattr(server_module, "gdb_manager", FakeGdbManager(alive=True))

    res = _payload(asyncio.run(server_module.handle_call_tool("check_session_health", {})))
    assert res["ok"] is True
    pipe = res["data"]["gdb_pipe"]
    assert pipe["orphans_drained"] == 3
    assert pipe["desync_detected"] is False
    assert pipe["tx_token"] == pipe["rx_token"] >= 1

    metrics = _payload(asyncio.run(server_module.handle_call_tool("get_session", {"view": "metrics"})))
    assert metrics["ok"] is True
    assert metrics["data"]["gdb_pipe"]["orphans_drained"] == 3

    # Now simulate a wedged/desynchronized pipe: health must surface session(action=recover).
    client.gdb = QueuePipeGdb(
        write_outcomes=[
            lambda tok, _b: [{
                "type": "result",
                "message": "done",
                "payload": {"memory": [{"contents": "41c20f41"}]},
                "token": tok,
            }],
        ],
    )
    # Keep desync flag visible via pipe_health override after CPUID read.
    monkeypatch.setattr(
        client,
        "pipe_health",
        lambda: {
            "tx_token": 10,
            "rx_token": 8,
            "orphans_drained": 2,
            "consecutive_timeouts": 2,
            "desync_detected": True,
            "resync_count": 0,
        },
    )
    res2 = _payload(asyncio.run(server_module.handle_call_tool("check_session_health", {})))
    assert res2["data"]["gdb_pipe"]["desync_detected"] is True
    assert "session(action=recover)" in res2["suggested_next_actions"]


# --------------------------------------------------------------------------- #
# 5. Live GDB/MI protocol round-trip verification (when host gdb is installed)
# --------------------------------------------------------------------------- #


class _SubprocessMiGdb:
    """Minimal real GDB/MI driver over host `gdb --interpreter=mi3` for protocol checks."""

    _RESULT_RE = re.compile(r"^(\d+)?\^([a-z-]+)(?:,(.*))?$")

    def __init__(self, gdb_bin: str):
        self._proc = subprocess.Popen(
            [gdb_bin, "--quiet", "--nx", "--interpreter=mi3"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._read_until_prompt()

    def _read_until_prompt(self) -> list[dict]:
        records: list[dict] = []
        assert self._proc.stdout is not None
        while True:
            line = self._proc.stdout.readline()
            if not line:
                break
            stripped = line.strip()
            if stripped == "(gdb)":
                break
            match = self._RESULT_RE.match(stripped)
            if match:
                tok = int(match.group(1)) if match.group(1) else None
                msg = match.group(2)
                rest = match.group(3) or ""
                payload = None
                val_match = re.search(r'value="([^"]*)"', rest)
                if val_match:
                    payload = {"value": val_match.group(1)}
                records.append({"type": "result", "message": msg, "payload": payload, "token": tok})
            elif stripped.startswith("~"):
                records.append({"type": "console", "payload": stripped[1:].strip('"')})
        return records

    def write(self, command: str, timeout_sec: float = 1.0):
        assert self._proc.stdin is not None
        self._proc.stdin.write(command + "\n")
        self._proc.stdin.flush()
        return self._read_until_prompt()

    def get_gdb_response(self, timeout_sec: float = 0.1, raise_error_on_timeout: bool = False):
        return []

    def exit(self):
        try:
            if self._proc.stdin:
                self._proc.stdin.write("-gdb-exit\n")
                self._proc.stdin.flush()
            self._proc.wait(timeout=3)
        finally:
            if self._proc.poll() is None:
                self._proc.kill()


@pytest.mark.skipif(shutil.which("gdb") is None, reason="host gdb not installed")
def test_real_gdb_mi3_echoes_tokens_and_passes_resync_fence():
    gdb_bin = shutil.which("gdb")
    assert gdb_bin is not None
    client = GdbClientManager()
    client.gdb = _SubprocessMiGdb(gdb_bin)
    try:
        # Both MI (-data-evaluate-expression) and CLI (ptype) echo exact tokens.
        r1 = client.read_variable("1 + 2")
        assert decode_evaluated_value(r1) == "3"
        assert client.pipe_health()["tx_token"] == 1
        assert client.pipe_health()["rx_token"] == 1

        r2 = client.lookup_type("int")
        assert any(r.get("type") == "result" and r.get("token") == 2 for r in r2)

        sync = client.resync_pipe(drain_rounds=1, drain_timeout_sec=0.01)
        assert sync["synced"] is True
        assert sync["resync_count"] == 1
        assert sync["tx_token"] == sync["rx_token"] == 3
    finally:
        client.stop_gdb()
