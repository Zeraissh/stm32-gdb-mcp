"""Tests for Issue #112: step/run_to_line stop-frame passthrough, fault detection,
and breakpoint(action=set) metadata backfill."""

from __future__ import annotations

import asyncio
import json

import mcp_server.server as server
from mcp_server.gdb_client import GdbClientManager
from mcp_server.gdb_decode import decode_breakpoint_insert
from mcp_server.stop_event import (
    format_frame_location,
    is_fault_stop,
    location_matches_frame,
)
from tests.conftest import FakeGdbClient


def _payload(result) -> dict:
    return json.loads(result[0].text)


def _stopped(reason="end-stepping-range", *, func="loop", file="main.c", line="42", addr="0x08001040", **extra):
    payload = {
        "reason": reason,
        "frame": {"func": func, "file": file, "line": line, "addr": addr},
        **extra,
    }
    return [{"type": "notify", "message": "stopped", "payload": payload}]


def _bkpt_record(number="1", addr="0x08001234", func="main", file="main.c", line="42", orig="main.c:42"):
    return [{
        "type": "result",
        "message": "done",
        "payload": {
            "bkpt": {
                "number": number,
                "type": "breakpoint",
                "enabled": "y",
                "addr": addr,
                "func": func,
                "file": file,
                "line": line,
                "original-location": orig,
            }
        },
    }]


class _AsyncStepGdb:
    """Minimal pygdbmi double that emits ^running first and *stopped on async poll."""

    def __init__(self, stop_records):
        self.commands = []
        self._stop_records = list(stop_records)
        self._emitted = False

    def write(self, cmd, timeout_sec=1.0, raise_error_on_timeout=True):
        self.commands.append((cmd, timeout_sec))
        return [
            {"type": "result", "message": "running", "payload": None},
            {"type": "notify", "message": "running", "payload": {"thread-id": "all"}},
        ]

    def get_gdb_response(self, timeout_sec=0.1, raise_error_on_timeout=False):
        if not self._emitted:
            self._emitted = True
            return self._stop_records
        return []


# --------------------------------------------------------------------------- #
# Pure helper unit tests
# --------------------------------------------------------------------------- #


def test_is_fault_stop_classifies_signals_and_fault_handlers():
    normal = {"stopped": True, "reason": "end-stepping-range", "signal": None, "frame": {"func": "main"}}
    sigint = {"stopped": True, "reason": "signal-received", "signal": "SIGINT", "frame": {"func": "main"}}
    sigsegv = {"stopped": True, "reason": "signal-received", "signal": "SIGSEGV", "frame": {"func": "foo"}}
    hardfault = {"stopped": True, "reason": "end-stepping-range", "signal": None, "frame": {"func": "HardFault_Handler"}}
    assert_fail = {"stopped": True, "reason": "breakpoint-hit", "signal": None, "frame": {"func": "assert_failed"}}

    assert is_fault_stop(normal) is False
    assert is_fault_stop(sigint) is False
    assert is_fault_stop(sigsegv) is True
    assert is_fault_stop(hardfault) is True
    assert is_fault_stop(assert_fail) is True
    assert is_fault_stop({"stopped": False, "reason": "timeout"}) is False


def test_format_frame_location_and_location_matches_frame():
    frame = {"func": "app_tick", "file": "Core/Src/main.c", "line": 42, "addr": "0x08001040"}
    assert format_frame_location(frame) == "Core/Src/main.c:42"
    assert format_frame_location({"func": "app_tick"}) == "app_tick"
    assert format_frame_location({"addr": "0x08001040"}) == "0x08001040"
    assert format_frame_location(None) is None

    assert location_matches_frame("main.c:42", frame) is True
    assert location_matches_frame(r"C:\proj\Core\Src\main.c:42", frame) is True
    assert location_matches_frame("main.c:43", frame) is False
    assert location_matches_frame("other.c:42", frame) is False
    assert location_matches_frame("42", frame) is True
    assert location_matches_frame("app_tick", frame) is True
    assert location_matches_frame("other_fn", frame) is False
    assert location_matches_frame("*0x08001040", frame) is True
    assert location_matches_frame("0x8001040", frame) is True
    assert location_matches_frame("*0x08001044", frame) is False


def test_decode_breakpoint_insert_extracts_metadata():
    decoded = decode_breakpoint_insert(_bkpt_record(number="7", addr="0x08002000", func="foo", file="app.c", line="88"))
    assert decoded == {
        "number": "7",
        "addr": "0x08002000",
        "func": "foo",
        "file": "app.c",
        "line": 88,
        "original_location": "main.c:42",
        "enabled": True,
        "resolved_location": "app.c:88",
    }
    assert decode_breakpoint_insert([{"type": "result", "message": "done"}]) is None


# --------------------------------------------------------------------------- #
# GdbClientManager async *stopped collection
# --------------------------------------------------------------------------- #


def test_gdb_client_step_over_waits_for_async_stopped_record():
    client = GdbClientManager()
    client.gdb = _AsyncStepGdb(_stopped(func="compute", file="math.c", line="19", addr="0x08000500"))

    records = client.step_over()
    assert any(r.get("message") == "stopped" for r in records)
    assert client._running is False


def test_gdb_client_run_to_line_waits_for_async_stopped_record():
    client = GdbClientManager()
    client.gdb = _AsyncStepGdb(_stopped(func="main", file="main.c", line="99", addr="0x08000900"))

    records = client.run_to_line("main.c:99")
    assert any(r.get("message") == "stopped" for r in records)
    assert client._running is False


# --------------------------------------------------------------------------- #
# Tool-layer end-to-end tests via handle_call_tool
# --------------------------------------------------------------------------- #


class _StepFakeGdb(FakeGdbClient):
    def __init__(self, *, step_records=None, run_to_records=None, bp_records_seq=None, locals_map=None):
        super().__init__()
        self._step_records = step_records if step_records is not None else _stopped()
        self._run_to_records = run_to_records if run_to_records is not None else _stopped()
        self._bp_records_seq = list(bp_records_seq) if bp_records_seq is not None else []
        self._locals_map = locals_map if locals_map is not None else {"i": "5", "state": "2"}
        self._running = False

    def step_over(self):
        self.calls.append(("step_over",))
        return self._step_records

    def step_into(self):
        self.calls.append(("step_into",))
        return self._step_records

    def step_out(self):
        self.calls.append(("step_out",))
        return self._step_records

    def step_instruction(self, over=False):
        self.calls.append(("step_instruction", over))
        return self._step_records

    def run_to_line(self, location):
        self.calls.append(("run_to_line", location))
        return self._run_to_records

    def read_frame_variables_decoded(self, level=None):
        self.calls.append(("read_frame_variables_decoded", level))
        return dict(self._locals_map)

    def set_breakpoint(self, location, condition=None, temporary=False, ignore_count=None):
        self.calls.append(("set_breakpoint", location, condition, temporary, ignore_count))
        if self._bp_records_seq:
            return self._bp_records_seq.pop(0)
        return _bkpt_record(number="1", orig=location)


def test_step_returns_stop_frame_and_optional_locals(monkeypatch):
    fake = _StepFakeGdb(step_records=_stopped(func="process", file="app.c", line="55", addr="0x08001120"))
    monkeypatch.setattr(server, "gdb_client", fake)

    payload = _payload(asyncio.run(server.handle_call_tool(
        "execution", {"action": "step", "kind": "over", "locals": True},
    )))

    assert payload["ok"] is True
    data = payload["data"]
    assert data["location"] == "app.c:55"
    assert data["stop"]["reason"] == "end-stepping-range"
    assert data["stop"]["frame"] == {
        "func": "process", "file": "app.c", "line": 55, "addr": "0x08001120",
    }
    assert data["locals"] == {"i": "5", "state": "2"}
    assert "fault_detected" not in data
    assert payload["core_state"] == "halted"


def test_step_detects_hardfault_and_guides_to_reconstruct_fault_context(monkeypatch):
    fake = _StepFakeGdb(step_records=_stopped(
        reason="signal-received",
        func="HardFault_Handler",
        file="stm32l1xx_it.c",
        line="72",
        addr="0x08000200",
        **{"signal-name": "SIGSEGV"},
    ))
    monkeypatch.setattr(server, "gdb_client", fake)

    payload = _payload(asyncio.run(server.handle_call_tool(
        "execution", {"action": "step", "kind": "into"},
    )))

    assert payload["ok"] is True
    data = payload["data"]
    assert data["fault_detected"] is True
    assert data["location"] == "stm32l1xx_it.c:72"
    assert "fault detected" in data["message"].lower()
    assert "reconstruct_fault_context" in payload["suggested_next_actions"]


def test_run_to_line_reports_reached_true_when_target_matched(monkeypatch):
    fake = _StepFakeGdb(run_to_records=_stopped(func="main", file="Core/Src/main.c", line="42", addr="0x08001040"))
    monkeypatch.setattr(server, "gdb_client", fake)

    payload = _payload(asyncio.run(server.handle_call_tool(
        "execution", {"action": "run_to_line", "location": "main.c:42"},
    )))

    assert payload["ok"] is True
    data = payload["data"]
    assert data["reached"] is True
    assert data["actual_location"] == "Core/Src/main.c:42"
    assert "fault_detected" not in data


def test_run_to_line_reports_reached_false_on_early_stop(monkeypatch):
    fake = _StepFakeGdb(run_to_records=_stopped(
        reason="breakpoint-hit", func="helper", file="main.c", line="30", addr="0x08001010", bkptno="2",
    ))
    monkeypatch.setattr(server, "gdb_client", fake)

    payload = _payload(asyncio.run(server.handle_call_tool(
        "execution", {"action": "run_to_line", "location": "main.c:42"},
    )))

    assert payload["ok"] is True
    data = payload["data"]
    assert data["reached"] is False
    assert data["actual_location"] == "main.c:30"
    assert "before reaching main.c:42" in data["message"]


def test_run_to_line_detects_fault_before_target(monkeypatch):
    fake = _StepFakeGdb(run_to_records=_stopped(
        reason="signal-received", func="HardFault_Handler", file="it.c", line="60", addr="0x08000300",
        **{"signal-name": "SIGTRAP"},
    ))
    monkeypatch.setattr(server, "gdb_client", fake)

    payload = _payload(asyncio.run(server.handle_call_tool(
        "execution", {"action": "run_to_line", "location": "main.c:42"},
    )))

    assert payload["ok"] is True
    data = payload["data"]
    assert data["reached"] is False
    assert data["fault_detected"] is True
    assert "reconstruct_fault_context" in payload["suggested_next_actions"]


def test_breakpoint_set_single_backfills_id_address_and_delete_next_call(monkeypatch):
    fake = _StepFakeGdb(bp_records_seq=[
        _bkpt_record(number="3", addr="0x08001234", func="main", file="main.c", line="42", orig="main.c:42"),
    ])
    monkeypatch.setattr(server, "gdb_client", fake)

    payload = _payload(asyncio.run(server.handle_call_tool(
        "breakpoint", {"action": "set", "location": "main.c:42"},
    )))

    assert payload["ok"] is True
    data = payload["data"]
    assert data["breakpoint_id"] == "3"
    assert data["address"] == "0x08001234"
    assert data["resolved_location"] == "main.c:42"
    assert data["func"] == "main"
    assert data["line"] == 42
    assert any(
        call == {"tool": "breakpoint", "args": {"action": "delete", "breakpoint_id": "3"}}
        for call in payload.get("next_calls", [])
    )


def test_breakpoint_set_batch_backfills_ids_and_cleanup_action(monkeypatch):
    fake = _StepFakeGdb(bp_records_seq=[
        _bkpt_record(number="1", addr="0x08001100", func="foo", file="a.c", line="10", orig="a.c:10"),
        _bkpt_record(number="2", addr="0x08001200", func="bar", file="b.c", line="20", orig="b.c:20"),
    ])
    monkeypatch.setattr(server, "gdb_client", fake)

    payload = _payload(asyncio.run(server.handle_call_tool(
        "breakpoint", {"action": "set", "breakpoints": ["a.c:10", "b.c:20"]},
    )))

    assert payload["ok"] is True
    data = payload["data"]
    assert data["count"] == 2
    assert data["breakpoint_ids"] == ["1", "2"]
    assert data["breakpoints"][0]["id"] == "1"
    assert data["breakpoints"][0]["address"] == "0x08001100"
    assert data["breakpoints"][1]["id"] == "2"
    assert data["breakpoints"][1]["address"] == "0x08001200"
    assert any(
        call == {"tool": "breakpoint", "args": {"action": "delete", "all": True}}
        for call in payload.get("next_calls", [])
    )
