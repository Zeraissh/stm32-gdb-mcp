"""server_type="remote": attach GDB to a server someone else runs (Renode, QEMU, a
hand-started OpenOCD). Nothing is spawned, nothing is ever shut down."""

import asyncio
import json
import socket

import pytest

import mcp_server.gdb_manager as gm
from mcp_server.gdb_manager import GdbServerManager, is_local_host, parse_remote_endpoint
from mcp_server.server import handle_call_tool, handle_list_tools


def _listener():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(50)
    return srv, srv.getsockname()[1]


def _closed_port() -> int:
    srv, port = _listener()
    srv.close()
    return port


def _payload(result):
    content = result.content if hasattr(result, "content") else result
    return json.loads(content[0].text)


# --- endpoint parsing ---------------------------------------------------------

@pytest.mark.parametrize("args, expected", [
    ([], ("localhost", 3333)),
    (None, ("localhost", 3333)),
    (["4444"], ("localhost", 4444)),
    ([":4444"], ("localhost", 4444)),
    (["127.0.0.1:2331"], ("127.0.0.1", 2331)),
    (["sim-host:3333"], ("sim-host", 3333)),
    (["[::1]:3333"], ("[::1]", 3333)),
    (["--host", "localhost", "--port", "5555"], ("localhost", 5555)),
    (["--port", "5555"], ("localhost", 5555)),
])
def test_parse_remote_endpoint_accepts_documented_forms(args, expected):
    assert parse_remote_endpoint(args) == expected


@pytest.mark.parametrize("args", [["-f", "interface/stlink.cfg"], ["localhost:abc"], ["localhost:70000"], ["0"]])
def test_parse_remote_endpoint_rejects_anything_else_with_the_accepted_forms(args):
    with pytest.raises(ValueError) as excinfo:
        parse_remote_endpoint(args)
    message = str(excinfo.value)
    assert "port" in message.lower() or "host:port" in message


def test_is_local_host():
    assert is_local_host("localhost") and is_local_host("127.0.0.1") and is_local_host("[::1]")
    assert is_local_host(None)
    assert not is_local_host("sim-host")


# --- manager ------------------------------------------------------------------

def test_start_remote_spawns_nothing_and_locks_no_probe(monkeypatch):
    srv, port = _listener()
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("remote must not spawn"))
    monkeypatch.setattr(gm.probe_lock_manager, "acquire", lambda *a, **k: pytest.fail("remote must not lock"))
    manager = GdbServerManager()
    try:
        assert manager.start("remote", [f"localhost:{port}"], adopt=False) == port
        assert manager.server_type == "remote"
        assert manager.host == "localhost"
        assert manager.adopted is False
        assert manager.process is None
        assert manager.is_alive() is True
        assert "remote" in manager.get_logs()
    finally:
        srv.close()


def test_start_remote_refuses_an_endpoint_that_is_not_listening():
    port = _closed_port()
    manager = GdbServerManager()
    with pytest.raises(RuntimeError, match="does not start a server"):
        manager.start("remote", [str(port)])
    assert manager.port is None or manager.server_type != "remote"


def test_remote_liveness_follows_the_endpoint():
    srv, port = _listener()
    manager = GdbServerManager()
    manager.start("remote", [str(port)])
    info = manager.liveness()
    assert info["alive"] is True and info["port_listening"] is True and info["mismatch"] is None
    srv.close()
    info = manager.liveness()
    assert info["alive"] is False and info["port_listening"] is False


@pytest.mark.parametrize("stop_adopted", [False, True])
def test_stop_never_shuts_down_a_remote_server(monkeypatch, stop_adopted):
    srv, port = _listener()
    monkeypatch.setattr(gm, "_tcl_shutdown", lambda *a, **k: pytest.fail("must not send shutdown"))
    monkeypatch.setattr(gm, "_telnet_shutdown", lambda *a, **k: pytest.fail("must not send shutdown"))
    manager = GdbServerManager()
    try:
        manager.start("remote", [str(port)])
        manager.stop(stop_adopted=stop_adopted)
        result = manager.last_stop_result
        assert result["remote"] is True
        assert result["was_adopted"] is False
        assert result["shutdown_sent"] is False
        assert "left running" in result["detail"]
        assert ("no effect" in result["detail"]) is stop_adopted
        assert manager.port is None
        assert manager.is_alive() is False
        # Still listening: we did not touch it.
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            pass
    finally:
        srv.close()


def test_spawned_types_reset_host_to_localhost(monkeypatch):
    srv, port = _listener()
    manager = GdbServerManager()
    try:
        manager.start("remote", [f"127.0.0.1:{port}"])
        assert manager.host == "127.0.0.1"
        manager.stop()
        assert manager.host == "localhost"
    finally:
        srv.close()


# --- start_debug_session / stop_debug_session ---------------------------------

class _Client:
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


class _Profile:
    def __init__(self, data=None):
        self.data = data or {}

    def get(self):
        return dict(self.data)


def _install(monkeypatch, manager, client, profile=None):
    import mcp_server.server as server_module

    monkeypatch.setattr(server_module, "gdb_manager", manager)
    monkeypatch.setattr(server_module, "gdb_client", client)
    monkeypatch.setattr(server_module, "debug_profile", profile or _Profile())


def test_start_debug_session_remote_attaches_without_spawning(monkeypatch):
    srv, port = _listener()
    manager, client = GdbServerManager(), _Client()
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("remote must not spawn"))
    _install(monkeypatch, manager, client)
    try:
        payload = _payload(asyncio.run(handle_call_tool("start_debug_session", {
            "server_type": "remote", "server_args": [f"localhost:{port}"],
        })))
    finally:
        srv.close()
    assert payload["ok"] is True, payload
    assert payload["data"]["server_type"] == "remote"
    assert payload["data"]["port"] == port
    assert payload["data"]["adopted_server"] is False
    assert client.connected == ("localhost", port)


def test_start_debug_session_remote_reports_an_unreachable_endpoint(monkeypatch):
    port = _closed_port()
    _install(monkeypatch, GdbServerManager(), _Client())
    payload = _payload(asyncio.run(handle_call_tool("start_debug_session", {
        "server_type": "remote", "server_args": [str(port)],
    })))
    assert payload["ok"] is False
    assert "does not start a server" in payload["error"]["message"]
    assert str(port) in payload["error"]["message"]


def test_start_debug_session_remote_rejects_a_malformed_endpoint(monkeypatch):
    _install(monkeypatch, GdbServerManager(), _Client())
    payload = _payload(asyncio.run(handle_call_tool("start_debug_session", {
        "server_type": "remote", "server_args": ["-f", "interface/stlink.cfg"],
    })))
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_argument"
    assert "host:port" in payload["error"]["message"]
    assert payload["suggested_next_actions"]


def test_start_debug_session_remote_refuses_non_local_hosts_for_now(monkeypatch):
    _install(monkeypatch, GdbServerManager(), _Client())
    payload = _payload(asyncio.run(handle_call_tool("start_debug_session", {
        "server_type": "remote", "server_args": ["sim-host:3333"],
    })))
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_argument"
    assert "ssh -L" in payload["error"]["message"]


def test_stop_debug_session_leaves_the_remote_server_running(monkeypatch):
    srv, port = _listener()
    manager, client = GdbServerManager(), _Client()
    _install(monkeypatch, manager, client)
    try:
        manager.start("remote", [str(port)])
        payload = _payload(asyncio.run(handle_call_tool("stop_debug_session", {"stop_adopted": True})))
        assert payload["ok"] is True, payload
        assert "left running" in payload["data"]["detail"]
        assert manager.port is None
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            pass
    finally:
        srv.close()


def test_remote_is_advertised_in_the_session_start_schema():
    tools = asyncio.run(handle_list_tools())
    text = json.dumps([t.model_dump(mode="json") for t in tools])
    assert '"remote"' in text
