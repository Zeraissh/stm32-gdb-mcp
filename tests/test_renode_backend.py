"""Unit tests for the native headless Renode backend, GdbServerManager integration,
and unattended scenario replay CLI simulator lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import socket
import stat
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import mcp_server.gdb_manager as gm
import mcp_server.renode_backend as rb
from mcp_server import scenario


def _make_executable(path: Path) -> Path:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class _FakePopen:
    """Minimal Popen double with controllable exit, kill, and stdout lines."""

    def __init__(self, *, lines: list[str] | None = None, exit_code: int | None = None, hang_on_terminate: bool = False):
        self.pid = 424242
        self._exit_code = exit_code
        self._hang_on_terminate = hang_on_terminate
        self.stdout = io.StringIO("".join(f"{line}\n" for line in (lines or [])))
        self.terminated = False
        self.killed = False
        self.signals: list[int] = []

    def poll(self):
        return self._exit_code

    @property
    def returncode(self):
        return self._exit_code

    def send_signal(self, sig: int):
        self.signals.append(sig)
        if not self._hang_on_terminate:
            self._exit_code = 0

    def terminate(self):
        self.terminated = True
        if not self._hang_on_terminate:
            self._exit_code = 0

    def kill(self):
        self.killed = True
        self._exit_code = -9

    def wait(self, timeout: float | None = None):
        if self._exit_code is None:
            raise subprocess.TimeoutExpired(cmd="renode", timeout=timeout or 1.0)
        return self._exit_code


class _FakeMonitorServer:
    """Local TCP server emulating Renode's Telnet Monitor with IAC + ANSI sequences."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = int(self.sock.getsockname()[1])
        self.received: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self.sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.sendall(b"\xff\xfb\x01\x1b[32m(monitor) \x1b[0m")
                conn.settimeout(0.5)
                buf = b""
                while not self._stop.is_set():
                    try:
                        chunk = conn.recv(4096)
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        cmd = line.decode("utf-8", "replace").strip()
                        self.received.append(cmd)
                        if cmd == "quit":
                            return
                        conn.sendall(f"\x1b[36mOK: {cmd}\x1b[0m\n".encode())

    def wait_for(self, expected: str, timeout: float = 1.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if expected in self.received:
                return True
            time.sleep(0.01)
        return expected in self.received

    def close(self):
        self._stop.set()
        with contextlib.suppress(OSError):
            self.sock.close()
        self._thread.join(timeout=1.0)


def _tcp_listener():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    return srv, int(srv.getsockname()[1])


# ------------------------------------------------------------------ discovery & platform resolution


def test_find_renode_respects_explicit_env_and_missing(monkeypatch, tmp_path: Path):
    fake_bin = _make_executable(tmp_path / "renode")
    monkeypatch.delenv("RENODE", raising=False)
    monkeypatch.setattr(rb.shutil, "which", lambda _name: None)
    monkeypatch.setattr(rb.Path, "home", classmethod(lambda cls: tmp_path / "nohome"))

    assert rb.find_renode(str(fake_bin)) == str(fake_bin)

    monkeypatch.setenv("RENODE", str(fake_bin))
    assert rb.find_renode() == str(fake_bin)

    monkeypatch.delenv("RENODE", raising=False)
    assert rb.find_renode() is None
    msg = rb.renode_missing_message()
    assert "executable not found" in msg.lower()
    assert rb.RENODE_DOWNLOAD_URL in msg


def test_resolve_platform_for_mcu_and_files(tmp_path: Path):
    resc = tmp_path / "custom.resc"
    resc.write_text("mach create\n", encoding="utf-8")
    repl = tmp_path / "board.repl"
    repl.write_text("cpu: CPU.CortexM @ sysbus\n", encoding="utf-8")

    assert rb.resolve_platform_for_mcu(platform=str(resc))["mode"] == "resc"
    assert rb.resolve_platform_for_mcu(platform=str(repl))["mode"] == "repl"
    assert rb.resolve_platform_for_mcu(platform="@platforms/cpus/stm32f4.repl") == {
        "mode": "repl",
        "path": "@platforms/cpus/stm32f4.repl",
        "machine": "stm32f4",
    }
    assert rb.resolve_platform_for_mcu("STM32F407VG")["path"] == "@platforms/cpus/stm32f4.repl"
    assert rb.resolve_platform_for_mcu("STM32L151RC")["path"] == "@platforms/cpus/stm32l151.repl"
    assert rb.resolve_platform_for_mcu("STM32H743VI")["path"] == "@platforms/cpus/stm32h743.repl"

    with pytest.raises(ValueError, match="platform file not found"):
        rb.resolve_platform_for_mcu(platform=str(tmp_path / "missing.resc"))
    with pytest.raises(ValueError, match="No default Renode platform"):
        rb.resolve_platform_for_mcu("UNKNOWN999")
    with pytest.raises(ValueError, match="requires 'platform'"):
        rb.resolve_platform_for_mcu()


def test_parse_renode_args_and_script_builder(tmp_path: Path):
    spec = rb.parse_renode_args([
        "--platform", "@platforms/cpus/stm32f4.repl",
        "--elf", "/tmp/fw.elf",
        "--port", "4321",
        "--monitor-port", "4322",
        "--no-autostart",
    ])
    assert spec["platform"] == "@platforms/cpus/stm32f4.repl"
    assert spec["firmware"] == "/tmp/fw.elf"
    assert spec["port"] == 4321
    assert spec["monitor_port"] == 4322
    assert spec["autostart"] is False

    # Bare .resc / .elf tokens also work.
    resc = tmp_path / "demo.resc"
    resc.write_text("", encoding="utf-8")
    bare = rb.parse_renode_args([str(resc), "/tmp/app.elf"])
    assert bare["platform"] == str(resc)
    assert bare["firmware"] == "/tmp/app.elf"

    script_repl = rb.build_renode_script(
        {"mode": "repl", "path": "@platforms/cpus/stm32f4.repl", "machine": "stm32f4"},
        gdb_port=4321,
        firmware="/tmp/fw.elf",
        autostart=True,
    )
    assert "machine LoadPlatformDescription @platforms/cpus/stm32f4.repl" in script_repl
    assert "sysbus LoadELF @/tmp/fw.elf" in script_repl
    assert "machine StartGdbServer 4321 true" in script_repl

    script_resc = rb.build_renode_script(
        {"mode": "resc", "path": str(resc), "machine": "demo"},
        gdb_port=4321,
        firmware="/tmp/fw.elf",
        uart_pty="/tmp/uart.pty",
    )
    assert "$elf=@/tmp/fw.elf" in script_resc
    assert "$gdb_port=4321" in script_resc
    assert "$uart_pty=@/tmp/uart.pty" in script_resc
    assert "include @" in script_resc

    with pytest.raises(ValueError, match="Unrecognised Renode"):
        rb.parse_renode_args(["--bogus-flag"])
    with pytest.raises(ValueError, match="1-65535"):
        rb.parse_renode_args(["--port", "70000"])


def test_strip_telnet_and_ansi():
    raw = b"\xff\xfb\x01\xff\xfd\x03\x1b[32mHello\x1b[0m \x1b[1;31mWorld\x1b[0m\r\n"
    assert rb.strip_telnet_and_ansi(raw) == "Hello World"


# ------------------------------------------------------------------ RenodeProcess & managed_renode


def test_renode_process_start_monitor_and_graceful_stop(monkeypatch):
    gdb_srv, gdb_port = _tcp_listener()
    mon_srv = _FakeMonitorServer()
    fake_proc = _FakePopen(lines=["Renode booted", "GDB listening"], hang_on_terminate=True)
    monkeypatch.setattr(rb.subprocess, "Popen", lambda *a, **k: fake_proc)
    monkeypatch.setattr(rb.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0))

    sim = rb.RenodeProcess(
        renode_bin="/usr/bin/renode",
        script="mach create",
        gdb_port=gdb_port,
        monitor_port=mon_srv.port,
    )
    try:
        assert sim.start(timeout=5.0) == gdb_port
        assert sim.is_alive() is True
        reply = sim.monitor("sysbus.gpioPortA OnGPIO 0 true", timeout=3.0)
        assert "OK: sysbus.gpioPortA OnGPIO 0 true" in reply
        assert "sysbus.gpioPortA OnGPIO 0 true" in mon_srv.received
        assert "Renode booted" in sim.get_logs()
    finally:
        sim.stop()
        mon_srv.wait_for("quit", timeout=1.0)
        gdb_srv.close()
        mon_srv.close()

    assert "quit" in mon_srv.received
    assert fake_proc.killed is True
    assert sim.is_alive() is False


def test_renode_process_cleans_up_on_early_exit(monkeypatch):
    fake_proc = _FakePopen(lines=["fatal error"], exit_code=1)
    monkeypatch.setattr(rb.subprocess, "Popen", lambda *a, **k: fake_proc)
    sim = rb.RenodeProcess(renode_bin="/usr/bin/renode", script="bad", gdb_port=rb.free_port())
    with pytest.raises(RuntimeError, match="exited early"):
        sim.start(timeout=2.0)
    assert sim.process is None


def test_managed_renode_tears_down_on_exception(monkeypatch, tmp_path: Path):
    fake_bin = _make_executable(tmp_path / "renode")
    stopped: list[bool] = []

    class _StubSim:
        def __init__(self, **kwargs):
            self.gdb_port = 51001
            self.monitor_port = 51002
            self.uart_pty = None

        def start(self, timeout=90.0):
            return self.gdb_port

        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(rb, "RenodeProcess", _StubSim)
    with pytest.raises(RuntimeError, match="boom"):
        with rb.managed_renode(mcu="STM32F407VG", renode_bin=str(fake_bin)) as sim:
            assert sim.gdb_port == 51001
            raise RuntimeError("boom")
    assert stopped == [True]


# ------------------------------------------------------------------ GdbServerManager integration


def test_gdb_manager_renode_lifecycle_and_errors(monkeypatch, tmp_path: Path):
    fake_bin = _make_executable(tmp_path / "renode")
    mgr = gm.GdbServerManager()

    # Missing Renode raises actionable error with download URL.
    monkeypatch.setattr(gm, "find_renode", lambda _e=None: None)
    with pytest.raises(RuntimeError, match="github.com/renode/renode/releases"):
        mgr.start("renode", ["--mcu", "STM32F407VG"])

    # Busy explicit port raises PortInUseError.
    busy_srv, busy_port = _tcp_listener()
    monkeypatch.setattr(gm, "find_renode", lambda _e=None: str(fake_bin))
    try:
        with pytest.raises(gm.PortInUseError, match="refusing to adopt"):
            mgr.start("renode", ["--mcu", "STM32F407VG", "--port", str(busy_port)])
    finally:
        busy_srv.close()

    # Successful start, monitor forwarding, logs, and clean stop.
    gdb_port = rb.free_port()
    mon_srv = _FakeMonitorServer()
    fake_proc = _FakePopen(lines=["started f4"])
    bound_gdb: list[socket.socket] = []

    def _fake_popen(*a, **k):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", gdb_port))
        srv.listen(5)
        bound_gdb.append(srv)
        return fake_proc

    monkeypatch.setattr(rb.subprocess, "Popen", _fake_popen)
    try:
        port = mgr.start("renode", [
            "--mcu", "STM32F407VG",
            "--port", str(gdb_port),
            "--monitor-port", str(mon_srv.port),
        ])
        assert port == gdb_port
        assert mgr.server_type == "renode"
        assert mgr.monitor_port == mon_srv.port
        assert mgr.is_alive() is True
        assert "OK: start" in mgr.monitor("start", timeout=3.0)
        assert "started f4" in mgr.get_logs()
        mgr.stop()
        assert mgr.last_stop_result is not None
        assert mgr.last_stop_result["renode"] is True
        assert mgr.port is None
        assert mgr.monitor_port is None
        assert mgr.is_alive() is False
        with pytest.raises(RuntimeError, match="managed Renode"):
            mgr.monitor("start")
    finally:
        for sock in bound_gdb:
            sock.close()
        mon_srv.close()


# ------------------------------------------------------------------ scenario replay + CLI --simulator renode


def test_replay_scenario_supports_sleep_and_renode_steps():
    mon_calls: list[str] = []
    tool_calls: list[tuple[str, dict]] = []

    async def fake_step(tool: str, args: dict):
        tool_calls.append((tool, args))
        return {"ok": True, "data": {"command": args.get("command"), "echo": True}}

    steps = [
        {"name": "monitor start", "renode": "start"},
        {"name": "brief pause", "sleep": 0.001},
        {"name": "regular tool", "tool": "mcp_info", "args": {}},
    ]

    # With explicit renode_runner
    report = asyncio.run(scenario.replay_scenario(
        steps, fake_step, renode_runner=lambda cmd: (mon_calls.append(cmd) or "started"),
    ))
    assert report["ok"] is True
    assert mon_calls == ["start"]
    assert [c[0] for c in tool_calls] == ["mcp_info"]

    # Without renode_runner: falls back to session(action=simulate)
    tool_calls.clear()
    report2 = asyncio.run(scenario.replay_scenario(steps, fake_step))
    assert report2["ok"] is True
    assert tool_calls[0] == ("session", {"action": "simulate", "command": "start"})


def test_replay_cli_simulator_renode_lifecycle_and_junit(monkeypatch, tmp_path: Path):
    scen_path = tmp_path / "sim_case.yaml"
    scenario.save_scenario(scen_path, {
        "name": "ci_renode_case",
        "steps": [
            {"name": "start clock", "renode": "start"},
            {
                "name": "check injected vars",
                "tool": "probe_vars",
                "args": {"port": "${GDB_PORT}", "mon": "${MONITOR_PORT}", "mcu": "${MCU}"},
                "expect": {"ok": True, "paths": {"data.port": 54321, "data.mcu": "STM32F407VG"}},
            },
        ],
    })

    lifecycle: list[str] = []
    mon_cmds: list[str] = []

    class _FakeSim:
        gdb_port = 54321
        monitor_port = 54322
        uart_pty = None

        def monitor(self, cmd: str, timeout: float = 10.0) -> str:
            mon_cmds.append(cmd)
            return f"ran:{cmd}"

    @contextlib.contextmanager
    def _fake_managed_renode(**kwargs):
        lifecycle.append(f"enter:{kwargs.get('mcu')}")
        try:
            yield _FakeSim()
        finally:
            lifecycle.append("exit")

    monkeypatch.setattr(rb, "managed_renode", _fake_managed_renode)

    # Stub MCP tool call inside scenario._run_cli_async without requiring the mcp package.
    import sys
    import types

    import mcp_server as pkg

    class _FakeText:
        def __init__(self, text: str):
            self.text = text

    async def _fake_handle_call_tool(tool: str, tool_args: dict):
        return [_FakeText(json.dumps({"ok": True, "data": tool_args}))]

    fake_server = types.SimpleNamespace(handle_call_tool=_fake_handle_call_tool)
    monkeypatch.setitem(sys.modules, "mcp_server.server", fake_server)
    monkeypatch.setattr(pkg, "server", fake_server, raising=False)

    junit_out = tmp_path / "junit.xml"
    json_out = tmp_path / "report.json"
    rc = scenario.cli_main([
        str(scen_path),
        "--simulator", "renode",
        "--mcu", "STM32F407VG",
        "--junit", str(junit_out),
        "--json", str(json_out),
    ])
    assert rc == 0
    assert lifecycle == ["enter:STM32F407VG", "exit"]
    assert mon_cmds == ["start"]
    assert junit_out.is_file()
    tree = ET.parse(junit_out)
    root = tree.getroot()
    assert root.attrib["tests"] == "1"
    assert root.attrib["failures"] == "0"
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["ok"] is True

    # Failure during simulator startup still emits JUnit XML and returns 1.
    @contextlib.contextmanager
    def _failing_renode(**kwargs):
        raise RuntimeError("Renode executable not found")
        yield  # pragma: no cover

    monkeypatch.setattr(rb, "managed_renode", _failing_renode)
    junit_fail = tmp_path / "junit_fail.xml"
    rc_fail = scenario.cli_main([
        str(scen_path),
        "--simulator", "renode",
        "--mcu", "STM32F407VG",
        "--junit", str(junit_fail),
    ])
    assert rc_fail == 1
    fail_root = ET.parse(junit_fail).getroot()
    assert fail_root.attrib["failures"] == "1"
