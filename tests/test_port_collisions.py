"""Regression tests for issue #77 item 5: cross-session / cross-process port collisions,
J-Link per-session ports, explicit gdb_port conflicts, and Windows shim process-tree cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess

import mcp_server.debug_session as debug_session_module
import mcp_server.gdb_manager as gdb_manager_module
import mcp_server.server as server_module
from mcp_server.debug_session import SessionManager
from mcp_server.gdb_manager import GdbServerManager
from mcp_server.server import handle_call_tool


def _payload(result):
    content = result.content if hasattr(result, "content") else result
    return json.loads(content[0].text)


def test_two_session_managers_reserve_distinct_ports_across_processes():
    # Two independent SessionManager instances model two separate MCP server processes:
    # neither has spawned OpenOCD yet, yet the second must not pick 3343.
    mgr_a = SessionManager()
    mgr_b = SessionManager()
    try:
        sess_a = mgr_a.get("stl")
        sess_b = mgr_b.get("dap")
        assert sess_a.gdb_port == 3343
        assert sess_b.gdb_port == 3353

        # Closing sess_a releases its cross-process lease so a later session can reuse 3343.
        assert mgr_a.close("stl") is True
        sess_c = mgr_b.get("board3")
        assert sess_c.gdb_port == 3343
    finally:
        for sid in list(mgr_a.sessions):
            mgr_a.close(sid)
        for sid in list(mgr_b.sessions):
            mgr_b.close(sid)


def test_stale_port_lease_from_dead_process_is_reclaimed(monkeypatch):
    lease_dir = debug_session_module._port_lease_dir()
    os.makedirs(lease_dir, exist_ok=True)
    stale = os.path.join(lease_dir, "port-3343.lock")
    with open(stale, "w", encoding="utf-8") as fh:
        json.dump({"pid": 99999999, "session_id": "dead", "port": 3343, "created_at": 0}, fh)

    monkeypatch.setattr(debug_session_module, "_pid_alive", lambda pid: False if pid == 99999999 else True)

    mgr = SessionManager()
    try:
        sess = mgr.get("fresh")
        assert sess.gdb_port == 3343
    finally:
        mgr.close("fresh")


def test_jlink_extracts_port_and_named_sessions_get_distinct_jlink_ports(monkeypatch):
    mgr = GdbServerManager()
    assert mgr._extract_jlink_port(["-device", "STM32F407VG"], default=2331) == 2331
    assert mgr._extract_jlink_port(["-device", "STM32F407VG", "-port", "3343"], default=2331) == 3343
    assert mgr._extract_jlink_port(["-Port", "3353"], default=2331) == 3353

    seen_args: dict[str, list[str]] = {}

    class RecordingManager:
        def __init__(self, sid: str):
            self.sid = sid
            self.port = None
            self.adopted = False

        def is_alive(self):
            return False

        def start(self, server_type, args, adopt=True):
            seen_args[self.sid] = list(args)
            self.port = GdbServerManager()._extract_jlink_port(args, default=2331)
            return self.port

        def stop(self):
            pass

        def get_logs(self):
            return ""

    class FakeClient:
        def start_gdb(self):
            pass

        def connect(self, host, port):
            return [{"message": "connected"}]

        def stop_gdb(self):
            pass

    sess_a = server_module.session_manager.get("jlinkA")
    sess_b = server_module.session_manager.get("jlinkB")
    try:
        monkeypatch.setattr(sess_a, "gdb_manager", RecordingManager("jlinkA"))
        monkeypatch.setattr(sess_a, "gdb_client", FakeClient())
        monkeypatch.setattr(sess_b, "gdb_manager", RecordingManager("jlinkB"))
        monkeypatch.setattr(sess_b, "gdb_client", FakeClient())

        res_a = _payload(asyncio.run(handle_call_tool("start_debug_session", {
            "session": "jlinkA", "server_type": "jlink", "server_args": ["-device", "STM32F407VG"],
        })))
        res_b = _payload(asyncio.run(handle_call_tool("start_debug_session", {
            "session": "jlinkB", "server_type": "jlink", "server_args": ["-device", "STM32L431CC"],
        })))

        assert res_a["ok"] is True
        assert res_b["ok"] is True
        assert res_a["data"]["port"] == sess_a.gdb_port
        assert res_b["data"]["port"] == sess_b.gdb_port
        assert res_a["data"]["port"] != res_b["data"]["port"]
        assert "-port" in seen_args["jlinkA"] and "-swoport" in seen_args["jlinkA"] and "-telnetport" in seen_args["jlinkA"]
        assert "-port" in seen_args["jlinkB"]
    finally:
        server_module.session_manager.close("jlinkA")
        server_module.session_manager.close("jlinkB")


def test_explicit_gdb_port_colliding_with_another_session_is_refused(monkeypatch):
    sess_stl = server_module.session_manager.get("stl_collide")
    server_module.session_manager.get("dap_collide")
    try:
        stl_port = sess_stl.gdb_port
        res = _payload(asyncio.run(handle_call_tool("start_debug_session", {
            "session": "dap_collide",
            "server_type": "openocd",
            "server_args": ["-f", "interface/cmsis-dap.cfg", "-f", "target/stm32l1.cfg", "-c", f"gdb_port {stl_port}"],
        })))

        assert res["ok"] is False
        assert res["error"]["code"] == "port_in_use"
        assert "stl_collide" in res["error"]["message"]
        assert str(stl_port) in res["error"]["message"]
    finally:
        server_module.session_manager.close("stl_collide")
        server_module.session_manager.close("dap_collide")


def test_windows_shim_teardown_kills_process_tree_when_port_stays_open(monkeypatch):
    killed_pids: list[int] = []
    port_open = [True]

    class ShimProcess:
        pid = 42424

        def poll(self):
            # Shim already exited, leaving real openocd.exe child listening on the port.
            return 0

    def fake_tree_kill(pid):
        killed_pids.append(pid)
        port_open[0] = False
        return True

    monkeypatch.setattr(gdb_manager_module.sys, "platform", "win32")
    monkeypatch.setattr(gdb_manager_module, "_port_accepts", lambda port, timeout=0.2: port_open[0])
    monkeypatch.setattr(GdbServerManager, "_kill_process_tree_windows", staticmethod(fake_tree_kill))

    mgr = GdbServerManager()
    mgr.process = ShimProcess()
    mgr.port = 3353
    mgr.stop()

    assert killed_pids == [42424]
    assert mgr.last_stop_result["port_free"] is True


def test_windows_stop_kills_process_tree_on_ctrl_break_timeout(monkeypatch):
    killed_pids: list[int] = []

    class HungProcess:
        pid = 51515
        killed = False

        def poll(self):
            return None

        def send_signal(self, sig):
            pass

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="openocd", timeout=timeout)

        def kill(self):
            self.killed = True

    monkeypatch.setattr(gdb_manager_module.sys, "platform", "win32")
    monkeypatch.setattr(gdb_manager_module.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    monkeypatch.setattr(gdb_manager_module, "_port_accepts", lambda port, timeout=0.2: False)
    monkeypatch.setattr(GdbServerManager, "_kill_process_tree_windows", staticmethod(lambda pid: killed_pids.append(pid) or True))

    proc = HungProcess()
    mgr = GdbServerManager()
    mgr.process = proc
    mgr.port = 3363
    mgr.stop()

    assert killed_pids == [51515]
    assert proc.killed is True
