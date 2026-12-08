"""Per-target debug session and a manager for several concurrent sessions.

Phase 3 foundation: the server used module-level singletons (one gdb_manager,
gdb_client, profile, log readers, ...), so only ONE target could be debugged at a
time. A DebugSession bundles all per-target state; SessionManager keeps a named
set of them so a test rack / CI can drive multiple boards at once. Tools select a
session via the ``session`` argument (default ``"default"``).
"""

import json
import os
import socket
import tempfile
import time
from typing import Any

from .debug_profile import DebugProfileStore
from .freertos_inspector import FreeRTOSInspector
from .gdb_client import GdbClientManager
from .gdb_manager import GdbServerManager, server_liveness
from .log_reader import FileLogReader, ProcessLogReader, SerialLogReader
from .memory_guard import MemoryWriteGuard
from .probe_lock import _pid_alive
from .serial_comm import SerialChannelManager
from .svd_parser import SVDParser
from .tracker import VariableTracker

# Default GDB-server port; per-session offset keeps concurrent OpenOCD instances apart.
_BASE_GDB_PORT = 3333
# Named sessions scan _BASE_GDB_PORT+10, +20, ... — bounded so a pathological
# environment (e.g. a firewall swallowing every bind) fails loudly, not forever.
_MAX_PORT_SLOTS = 100


def _port_lease_dir() -> str:
    base = os.environ.get("STM32_GDB_MCP_STATE_DIR")
    if base:
        return os.path.join(base, "port-leases")
    return os.path.join(tempfile.gettempdir(), "stm32-gdb-mcp", "port-leases")


def _acquire_port_lease(port: int, session_id: str) -> str | None:
    """Atomically reserve ``port`` across MCP server processes (issue #77 item 5).

    Two separate MCP server processes start with empty in-memory session maps and
    both used to see 3343 as free before either spawned OpenOCD. An exclusive
    lease file closes that window; leases whose owner PID has exited are reclaimed.
    """
    lease_dir = _port_lease_dir()
    try:
        os.makedirs(lease_dir, exist_ok=True)
    except OSError:
        return None
    path = os.path.join(lease_dir, f"port-{port}.lock")
    payload = json.dumps({
        "pid": os.getpid(),
        "session_id": session_id,
        "port": port,
        "created_at": time.time(),
    })

    for _attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if _reclaim_stale_port_lease(path):
                continue
            return None
        except OSError:
            return None
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        return path
    return None


def _reclaim_stale_port_lease(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        owner_pid = data.get("pid") if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        owner_pid = None

    if isinstance(owner_pid, int) and _pid_alive(owner_pid):
        return False
    try:
        os.unlink(path)
        return True
    except OSError:
        return False


def _release_port_lease(path: str | None) -> None:
    if not path:
        return
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("pid") not in (None, os.getpid()):
            return
    except (OSError, json.JSONDecodeError):
        pass
    try:
        os.unlink(path)
    except OSError:
        pass


def _port_is_free(port: int) -> bool:
    """True if nothing is listening on the port (catches zombie OpenOCD/foreign servers)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


def teardown_debug_session(session, stop_adopted: bool = False):
    resources = (
        (session.gdb_client, "stop_gdb"),
        (session.gdb_manager, "stop"),
        (session.variable_tracker, "stop"),
        (session.rtt_log_reader, "stop"),
        (session.swo_log_reader, "stop"),
        (session.swo_file_reader, "stop"),
        (session.uart_log_reader, "stop"),
        (getattr(session, "serial_manager", None), "stop"),
    )
    for obj, method in resources:
        if obj is None:
            continue
        try:
            # Only the adopted-server opt-in takes an argument. Passing it to
            # every stop() would break stand-ins whose stop() takes none.
            if stop_adopted and method == "stop" and obj is session.gdb_manager:
                obj.stop(stop_adopted=True)
            else:
                getattr(obj, method)()
        except Exception:
            pass
    lease = getattr(session, "_port_lease", None)
    if lease:
        _release_port_lease(lease)
        session._port_lease = None


class DebugSession:
    """All per-target objects for one debug session."""

    def __init__(self, session_id: str = "default", gdb_port: int | None = None,
                 port_lease: str | None = None):
        self.id = session_id
        self.gdb_port = gdb_port
        self._port_lease = port_lease
        self.serial = None  # ST-Link/probe serial, for selecting a specific board
        self.gdb_manager = GdbServerManager()
        self.gdb_client = GdbClientManager()
        self.svd_parser = SVDParser()
        self.variable_tracker = VariableTracker(self.gdb_client)
        self.debug_profile = DebugProfileStore()
        self.freertos_inspector = FreeRTOSInspector(self.gdb_client)
        self.rtt_log_reader = ProcessLogReader("rtt")
        self.swo_log_reader = ProcessLogReader("swo")
        self.swo_file_reader = FileLogReader("swo")  # OpenOCD-internal ITM decode (no external tool)
        self.uart_log_reader = SerialLogReader()
        self.serial_manager = SerialChannelManager()
        self.memory_guard = MemoryWriteGuard()
        self.last_session: dict[str, Any] = {"server_type": None, "server_args": []}
        self.board = {"current": None}  # imported BoardDescription (netlist -> BSP model)
        self.acceptance = {"current": None, "last_result": None}  # loaded AcceptanceSpec + last verdict
        self.loop = {"current": None}  # bounded acceptance-loop state (Pillar C)
        self.design = {"current": None, "last_render": None}  # FrameworkPlan + last render (Pillar D)
        self.spec = {"current": None}  # translated product spec (spec_model, upstream of Pillar D)

    def teardown(self, stop_adopted: bool = False):
        teardown_debug_session(self, stop_adopted=stop_adopted)


class SessionManager:
    def __init__(self):
        self.sessions = {}

    def get(self, session_id: str = "default") -> DebugSession:
        sid = session_id or "default"
        if sid not in self.sessions:
            lease: str | None = None
            if sid == "default":
                port = _BASE_GDB_PORT
            else:
                used = {session.gdb_port for session in self.sessions.values()}
                port = None
                for slot in range(1, _MAX_PORT_SLOTS + 1):
                    candidate = _BASE_GDB_PORT + 10 * slot
                    if candidate in used or not _port_is_free(candidate):
                        continue
                    lease = _acquire_port_lease(candidate, sid)
                    if lease is None:
                        continue
                    port = candidate
                    break
                if port is None:
                    raise RuntimeError(
                        f"No free GDB-server port in {_BASE_GDB_PORT + 10}.."
                        f"{_BASE_GDB_PORT + 10 * _MAX_PORT_SLOTS} (step 10); "
                        "close unused sessions or stray OpenOCD/gdb-server processes."
                    )
            self.sessions[sid] = DebugSession(sid, gdb_port=port, port_lease=lease)
        return self.sessions[sid]

    def list(self) -> list:
        out = []
        for sid, s in self.sessions.items():
            out.append({
                "session": sid,
                **server_liveness(s.gdb_manager),
                "gdb_alive": s.gdb_client.is_alive(),
                "server_type": s.gdb_manager.server_type,
                "port": s.gdb_manager.port,
            })
        return out

    def close(self, session_id: str) -> bool:
        s = self.sessions.pop(session_id, None)
        if s is None:
            return False
        s.teardown()
        return True
