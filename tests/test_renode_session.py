"""MCP tool-level tests for server_type='renode' and session(action='simulate')."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

import mcp_server.renode_backend as rb
from mcp_server.server import handle_call_tool, handle_list_tools


def _payload(result):
    content = result.content if hasattr(result, "content") else result
    return json.loads(content[0].text)


def _make_executable(path: Path) -> Path:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class _FakeClient:
    def __init__(self):
        self.connected = None
        self.stopped = 0

    def start_gdb(self):
        pass

    def stop_gdb(self):
        self.stopped += 1

    def connect(self, host, port):
        self.connected = (host, port)
        return [{"type": "result", "message": "connected"}]

    def is_alive(self):
        return self.connected is not None


class _FakeRenodeManager:
    def __init__(self, *, port: int = 55501, monitor_port: int = 55502):
        self.server_type: str | None = None
        self.port: int | None = None
        self.monitor_port: int | None = None
        self.adopted = False
        self.started_args: list[str] = []
        self.monitor_commands: list[tuple[str, float]] = []
        self._port = port
        self._monitor_port = monitor_port
        self._alive = False
        self.last_stopped_port: int | None = None
        self.last_stop_result: dict | None = None

    def start(self, server_type: str, args: list[str] | None = None, adopt: bool = True):
        self.server_type = server_type
        self.started_args = list(args or [])
        self.port = self._port
        self.monitor_port = self._monitor_port
        self._alive = True
        return self.port

    def monitor(self, command: str, timeout: float = 10.0) -> str:
        self.monitor_commands.append((command, timeout))
        return f"OK: {command}"

    def is_alive(self) -> bool:
        return self._alive

    def stop(self, stop_adopted: bool = False):
        self.last_stopped_port = self.port
        self._alive = False
        self.port = None
        self.monitor_port = None
        self.last_stop_result = {"renode": True, "detail": "renode simulator stopped", "port_free": True}

    def get_logs(self) -> str:
        return "renode log"


class _Profile:
    def __init__(self, data=None):
        self.data = dict(data or {})

    def get(self):
        return dict(self.data)

    def update(self, updates):
        self.data.update(updates)


def _install(monkeypatch, manager, client, profile=None):
    import mcp_server.server as server_module

    monkeypatch.setattr(server_module, "gdb_manager", manager)
    monkeypatch.setattr(server_module, "gdb_client", client)
    monkeypatch.setattr(server_module, "debug_profile", profile or _Profile())


def test_session_start_renode_missing_binary_returns_tool_missing(monkeypatch):
    _install(monkeypatch, _FakeRenodeManager(), _FakeClient(), _Profile({"mcu": "STM32F407VG"}))
    monkeypatch.setattr(rb, "find_renode", lambda _e=None: None)
    payload = _payload(asyncio.run(handle_call_tool("session", {
        "action": "start",
        "server_type": "renode",
    })))
    assert payload["ok"] is False
    assert payload["error"]["code"] == "tool_missing"
    assert rb.RENODE_DOWNLOAD_URL in payload["error"]["message"]


def test_session_start_renode_and_simulate_roundtrip(monkeypatch, tmp_path: Path):
    fake_bin = _make_executable(tmp_path / "renode")
    monkeypatch.setattr(rb, "find_renode", lambda _e=None: str(fake_bin))
    mgr = _FakeRenodeManager()
    client = _FakeClient()
    _install(monkeypatch, mgr, client, _Profile({"mcu": "STM32F407VG", "elf_path": "/tmp/app.elf"}))

    started = _payload(asyncio.run(handle_call_tool("session", {
        "action": "start",
        "server_type": "renode",
    })))
    assert started["ok"] is True, started
    assert started["data"]["server_type"] == "renode"
    assert started["data"]["port"] == 55501
    assert started["data"]["monitor_port"] == 55502
    assert "--mcu" in mgr.started_args and "STM32F407VG" in mgr.started_args
    assert "--firmware" in mgr.started_args and "/tmp/app.elf" in mgr.started_args
    assert client.connected == ("localhost", 55501)

    sim_res = _payload(asyncio.run(handle_call_tool("session", {
        "action": "simulate",
        "command": "sysbus.gpioPortA OnGPIO 0 true",
        "timeout_sec": 5,
    })))
    assert sim_res["ok"] is True, sim_res
    assert sim_res["data"]["output"] == "OK: sysbus.gpioPortA OnGPIO 0 true"
    assert sim_res["data"]["monitor_port"] == 55502
    assert mgr.monitor_commands == [("sysbus.gpioPortA OnGPIO 0 true", 5.0)]

    # call_read must refuse session(action=simulate) since monitor commands can mutate target state.
    blocked = _payload(asyncio.run(handle_call_tool("call_read", {
        "tool": "session",
        "args": {"action": "simulate", "command": "start"},
    })))
    assert blocked["ok"] is False
    assert blocked["error"]["code"] == "not_read_only"

    stopped = _payload(asyncio.run(handle_call_tool("session", {"action": "stop"})))
    assert stopped["ok"] is True


def test_session_simulate_rejects_non_renode_session(monkeypatch):
    mgr = _FakeRenodeManager()
    mgr.server_type = "openocd"
    mgr._alive = True
    _install(monkeypatch, mgr, _FakeClient())

    payload = _payload(asyncio.run(handle_call_tool("session", {
        "action": "simulate",
        "command": "start",
    })))
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_session_state"
    assert "server_type='renode'" in payload["error"]["message"]


def test_compact_surface_remains_27_tools_with_renode_and_simulate(monkeypatch):
    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "1")
    tools = asyncio.run(handle_list_tools())
    assert len(tools) == 27
    session_tool = next(t for t in tools if t.name == "session")
    assert "simulate" in session_tool.inputSchema["properties"]["action"]["enum"]
    assert "renode" in session_tool.inputSchema["properties"]["server_type"]["enum"]
    assert "platform" in session_tool.inputSchema["properties"]
    assert "firmware" in session_tool.inputSchema["properties"]
    assert "command" in session_tool.inputSchema["properties"]
