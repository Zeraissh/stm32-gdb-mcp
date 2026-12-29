"""Native headless Renode simulator backend and Monitor client.

Provides hardware-free STM32 simulation for:
- ``session(action="start", server_type="renode", ...)`` via ``GdbServerManager``,
- ``session(action="simulate", command=...)`` Monitor stimulus / fault injection,
- ``stm32-gdb-mcp-replay --simulator renode`` unattended CI regression runs, and
- ``evals/renode/run_evals.py`` end-to-end simulator evals.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import process_guard

RENODE_SERVER_TYPE = "renode"
RENODE_DOWNLOAD_URL = "https://github.com/renode/renode/releases"

# Ordered prefix table mapping STM32 MCU/family names to stock Renode CPU .repl
# descriptions bundled inside every standard Renode installation.
MCU_PLATFORM_MAP: tuple[tuple[str, str, str], ...] = (
    ("STM32WBA", "@platforms/cpus/stm32wba.repl", "stm32wba"),
    ("STM32WB", "@platforms/cpus/stm32wb.repl", "stm32wb"),
    ("STM32L1", "@platforms/cpus/stm32l151.repl", "stm32l151"),
    ("STM32L0", "@platforms/cpus/stm32l072.repl", "stm32l072"),
    ("STM32L4", "@platforms/cpus/stm32l475.repl", "stm32l475"),
    ("STM32F0", "@platforms/cpus/stm32f072.repl", "stm32f072"),
    ("STM32F1", "@platforms/cpus/stm32f103.repl", "stm32f103"),
    ("STM32F4", "@platforms/cpus/stm32f4.repl", "stm32f4"),
    ("STM32F7", "@platforms/cpus/stm32f746.repl", "stm32f746"),
    ("STM32G0", "@platforms/cpus/stm32g0.repl", "stm32g0"),
    ("STM32H7", "@platforms/cpus/stm32h743.repl", "stm32h743"),
    ("STM32U5", "@platforms/cpus/stm32u575.repl", "stm32u575"),
)

_TELNET_IAC_RE = re.compile(rb"\xff[\xfb-\xfe].|\xff[\xf0-\xfa]")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_telnet_and_ansi(raw: bytes) -> str:
    """Decode Renode monitor bytes with Telnet IAC negotiations and ANSI escapes removed."""
    cleaned = _TELNET_IAC_RE.sub(b"", raw)
    return _ANSI_CSI_RE.sub("", cleaned.decode("utf-8", "replace")).strip()


def free_port() -> int:
    """Reserve and return an unused ephemeral localhost TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def port_listening(port: int) -> bool:
    """Check whether ``port`` is in LISTEN state without poking the GDB stub on Linux."""
    if not port:
        return False
    hex_port = f":{port:04X}"
    found_table = False
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, encoding="utf-8") as handle:
                found_table = True
                next(handle, None)
                for line in handle:
                    parts = line.split()
                    if len(parts) > 3 and parts[1].upper().endswith(hex_port) and parts[3] == "0A":
                        return True
        except OSError:
            continue
    if found_table:
        return False
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.2):
        return True
    return False


def find_renode(explicit: str | None = None) -> str | None:
    """Locate a Renode executable from explicit path, ``$RENODE``, ``PATH``, or common dirs."""
    candidates: list[str | None] = [
        explicit,
        os.environ.get("RENODE"),
        shutil.which("renode"),
        shutil.which("renode.exe"),
    ]
    home = Path.home()
    candidates += [str(p) for p in sorted(home.glob("renode*/renode*/renode"))]
    candidates += [str(p) for p in sorted(home.glob("renode*/renode"))]
    candidates += [str(p) for p in sorted(Path("/opt").glob("renode*/renode"))]
    if sys.platform == "win32":
        program_files = os.environ.get("ProgramFiles")
        if program_files:
            candidates.append(str(Path(program_files) / "Renode" / "bin" / "Renode.exe"))
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(str(Path(local_app) / "Renode" / "bin" / "Renode.exe"))
    for candidate in candidates:
        if not candidate:
            continue
        p = Path(candidate)
        if p.is_file() and (sys.platform == "win32" or os.access(p, os.X_OK)):
            return str(p)
    return None


def renode_missing_message() -> str:
    """Actionable error message when no Renode binary can be located."""
    return (
        "Renode executable not found on PATH or $RENODE. "
        f"Install Renode (portable or system package) from {RENODE_DOWNLOAD_URL}, "
        "then add 'renode' to PATH or set the RENODE environment variable to its path."
    )


def resolve_platform_for_mcu(mcu: str | None = None, *, platform: str | None = None) -> dict[str, str]:
    """Resolve a Renode ``.resc`` script or ``.repl`` CPU description from ``platform`` or ``mcu``.

    Returns ``{"mode": "resc"|"repl", "path": str, "machine": str}``.
    """
    if platform:
        raw = str(platform).strip()
        if not raw:
            raise ValueError("Renode 'platform' must be a non-empty .resc or .repl path.")
        if raw.startswith("@"):
            lower = raw.lower()
            mode = "resc" if lower.endswith(".resc") else "repl"
            machine = Path(raw.lstrip("@")).stem.replace("-", "_")
            return {"mode": mode, "path": raw, "machine": machine or "stm32"}
        candidate = Path(raw).expanduser()
        if candidate.is_file():
            resolved = str(candidate.resolve())
            mode = "resc" if candidate.suffix.lower() == ".resc" else "repl"
            machine = candidate.stem.replace("-", "_")
            return {"mode": mode, "path": resolved, "machine": machine or "stm32"}
        if raw.lower().endswith(".repl") and raw.startswith("platforms/"):
            machine = Path(raw).stem.replace("-", "_")
            return {"mode": "repl", "path": f"@{raw}", "machine": machine or "stm32"}
        raise ValueError(
            f"Renode platform file not found: {platform!r}. Pass an existing .resc/.repl path "
            "or a built-in Renode resource like '@platforms/cpus/stm32f4.repl'."
        )

    if mcu:
        norm = str(mcu).strip().upper()
        for prefix, repl_path, machine in MCU_PLATFORM_MAP:
            if norm.startswith(prefix):
                return {"mode": "repl", "path": repl_path, "machine": machine}
        supported = ", ".join(prefix for prefix, _, _ in MCU_PLATFORM_MAP)
        raise ValueError(
            f"No default Renode platform mapping for MCU {mcu!r}. Supported families: {supported}. "
            "Pass 'platform' pointing to a custom .resc or .repl file."
        )

    raise ValueError(
        "server_type='renode' requires 'platform' (.resc/.repl) or an STM32 'mcu' in debug_profile "
        "(e.g. 'STM32F407VG' or 'STM32L151RC')."
    )


def _parse_renode_port(raw: str, label: str) -> int:
    try:
        port = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"Renode {label} must be an integer, got {raw!r}.") from None
    if not 0 < port < 65536:
        raise ValueError(f"Renode {label} must be 1-65535, got {port}.")
    return port


def parse_renode_args(
    args: list[str] | None,
    *,
    platform: str | None = None,
    firmware: str | None = None,
    mcu: str | None = None,
    port: int | None = None,
    monitor_port: int | None = None,
    renode_bin: str | None = None,
    uart_pty: str | None = None,
    autostart: bool = True,
) -> dict[str, Any]:
    """Parse ``server_args`` + explicit kwargs into a normalized Renode launch spec.

    Accepted ``server_args`` tokens:
    - ``--platform <path>`` / ``-p <path>`` (or a bare ``.resc`` / ``.repl`` / ``@platforms/...`` token)
    - ``--firmware <path>`` / ``--elf <path>`` (or a bare ``.elf`` token)
    - ``--mcu <name>``
    - ``--port <N>`` / ``--gdb-port <N>``
    - ``--monitor-port <N>``
    - ``--renode <binary>``
    - ``--uart-pty <path>``
    - ``--autostart`` / ``--no-autostart``
    """
    tokens = [str(t).strip() for t in (args or []) if str(t).strip()]
    spec: dict[str, Any] = {
        "platform": platform,
        "firmware": firmware,
        "mcu": mcu,
        "port": port,
        "monitor_port": monitor_port,
        "renode_bin": renode_bin,
        "uart_pty": uart_pty,
        "autostart": autostart,
    }
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--platform", "-p") and i + 1 < len(tokens):
            spec["platform"] = tokens[i + 1]
            i += 2
            continue
        if tok in ("--firmware", "--elf") and i + 1 < len(tokens):
            spec["firmware"] = tokens[i + 1]
            i += 2
            continue
        if tok == "--mcu" and i + 1 < len(tokens):
            spec["mcu"] = tokens[i + 1]
            i += 2
            continue
        if tok in ("--port", "--gdb-port") and i + 1 < len(tokens):
            spec["port"] = _parse_renode_port(tokens[i + 1], "GDB port")
            i += 2
            continue
        if tok == "--monitor-port" and i + 1 < len(tokens):
            spec["monitor_port"] = _parse_renode_port(tokens[i + 1], "monitor port")
            i += 2
            continue
        if tok == "--renode" and i + 1 < len(tokens):
            spec["renode_bin"] = tokens[i + 1]
            i += 2
            continue
        if tok == "--uart-pty" and i + 1 < len(tokens):
            spec["uart_pty"] = tokens[i + 1]
            i += 2
            continue
        if tok == "--autostart":
            spec["autostart"] = True
            i += 1
            continue
        if tok == "--no-autostart":
            spec["autostart"] = False
            i += 1
            continue
        lower = tok.lower()
        if tok.startswith("@") or lower.endswith((".resc", ".repl")):
            spec["platform"] = tok
            i += 1
            continue
        if lower.endswith(".elf"):
            spec["firmware"] = tok
            i += 1
            continue
        raise ValueError(
            f"Unrecognised Renode server_args token {tok!r}. Supported flags: "
            "--platform <path>, --firmware/--elf <path>, --mcu <name>, --port <N>, "
            "--monitor-port <N>, --renode <bin>, --uart-pty <path>, --autostart/--no-autostart."
        )

    if spec["port"] is not None:
        spec["port"] = _parse_renode_port(str(spec["port"]), "GDB port")
    if spec["monitor_port"] is not None:
        spec["monitor_port"] = _parse_renode_port(str(spec["monitor_port"]), "monitor port")
    return spec


def _renode_path_literal(path_str: str) -> str:
    """Format a filesystem or @resource path for a Renode ``-e`` script."""
    if path_str.startswith("@"):
        return path_str
    posix = path_str.replace("\\", "/")
    return f"@{posix}"


def build_renode_script(
    platform_spec: dict[str, str],
    *,
    gdb_port: int,
    firmware: str | None = None,
    uart_pty: str | None = None,
    autostart: bool = True,
) -> str:
    """Construct the ``renode -e "<script>"`` bootstrap command string."""
    parts: list[str] = []
    if platform_spec["mode"] == "resc":
        if firmware:
            parts.append(f"$elf={_renode_path_literal(firmware)}")
        parts.append(f"$gdb_port={gdb_port}")
        if uart_pty:
            parts.append(f"$uart_pty={_renode_path_literal(uart_pty)}")
        parts.append(f"include {_renode_path_literal(platform_spec['path'])}")
        return "; ".join(parts)

    machine = platform_spec.get("machine") or "stm32"
    parts.extend([
        "using sysbus",
        f'mach create "{machine}"',
        f"machine LoadPlatformDescription {_renode_path_literal(platform_spec['path'])}",
        "logLevel 3",
    ])
    if firmware:
        parts.append(f"sysbus LoadELF {_renode_path_literal(firmware)}")
    autostart_str = "true" if autostart else "false"
    parts.append(f"machine StartGdbServer {gdb_port} {autostart_str}")
    return "; ".join(parts)


class RenodeProcess:
    """Managed headless Renode instance with GDB server and Telnet Monitor access."""

    def __init__(
        self,
        *,
        renode_bin: str,
        script: str,
        gdb_port: int | None = None,
        monitor_port: int | None = None,
        log_path: str | Path | None = None,
        uart_pty: str | Path | None = None,
        use_process_guard: bool = True,
    ) -> None:
        self.renode_bin = renode_bin
        self.script = script
        self.gdb_port = gdb_port if gdb_port is not None else free_port()
        self.monitor_port = monitor_port if monitor_port is not None else free_port()
        while self.monitor_port == self.gdb_port:
            self.monitor_port = free_port()
        self.log_path = Path(log_path) if log_path is not None else None
        self.uart_pty = Path(uart_pty) if uart_pty is not None else None
        self.use_process_guard = use_process_guard

        self.process: subprocess.Popen | None = None
        self._monitor: socket.socket | None = None
        self._monitor_lock = threading.Lock()
        self._log_handle: Any = None
        self.log_buffer: list[str] = []
        self._reader_thread: threading.Thread | None = None

    def build_command(self) -> list[str]:
        return [
            self.renode_bin,
            "--disable-xwt",
            "--plain",
            "-P",
            str(self.monitor_port),
            "-e",
            self.script,
        ]

    def _read_pipe(self) -> None:
        proc = self.process
        if proc is None or proc.stdout is None:
            return
        for line in iter(proc.stdout.readline, ""):
            if line:
                self.log_buffer.append(line.strip())
                if len(self.log_buffer) > 1000:
                    self.log_buffer.pop(0)

    def start(self, timeout: float = 90.0) -> int:
        """Spawn headless Renode and wait until both GDB and Monitor ports are listening."""
        if self.uart_pty is not None:
            with contextlib.suppress(OSError):
                self.uart_pty.unlink()

        cmd = self.build_command()
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stderr": subprocess.STDOUT,
            "cwd": tempfile.gettempdir(),
        }
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_handle = open(self.log_path, "w", encoding="utf-8")  # noqa: SIM115
            popen_kwargs["stdout"] = self._log_handle
        else:
            popen_kwargs["stdout"] = subprocess.PIPE
            popen_kwargs["text"] = True
            popen_kwargs["bufsize"] = 1

        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        elif self.use_process_guard:
            popen_kwargs["preexec_fn"] = process_guard.child_preexec()
        else:
            popen_kwargs["start_new_session"] = True

        try:
            self.process = subprocess.Popen(cmd, **popen_kwargs)
            if self.log_path is None:
                self._reader_thread = threading.Thread(target=self._read_pipe, daemon=True)
                self._reader_thread.start()

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise RuntimeError(
                        f"Renode exited early (code {self.process.returncode}). Logs: {self.get_logs()}"
                    )
                pty_ready = self.uart_pty is None or self.uart_pty.exists()
                if port_listening(self.gdb_port) and port_listening(self.monitor_port) and pty_ready:
                    return self.gdb_port
                time.sleep(0.15)
            raise RuntimeError(
                f"Renode GDB port {self.gdb_port} / monitor port {self.monitor_port} "
                f"not listening after {timeout}s. Logs: {self.get_logs()}"
            )
        except Exception:
            self.stop()
            raise

    def monitor(self, command: str, timeout: float = 10.0) -> str:
        """Send one Monitor command over telnet and return Renode's cleaned reply text."""
        if not self.is_alive():
            raise RuntimeError("Renode simulator is not running.")
        cmd_text = str(command).strip()
        if not cmd_text:
            raise ValueError("Monitor command must be non-empty.")
        with self._monitor_lock:
            if self._monitor is None:
                self._monitor = socket.create_connection(("127.0.0.1", self.monitor_port), timeout=timeout)
                self._read_quiet(1.0, settle=0.25)
            self._monitor.sendall(cmd_text.encode("utf-8") + b"\n")
            return self._read_quiet(timeout, settle=0.35)

    def _read_quiet(self, timeout: float, settle: float = 0.3) -> str:
        sock = self._monitor
        if sock is None:
            return ""
        chunks: list[bytes] = []
        deadline = time.monotonic() + timeout
        sock.settimeout(settle)
        while time.monotonic() < deadline:
            try:
                data = sock.recv(4096)
            except TimeoutError:
                if chunks:
                    break
                continue
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
        return strip_telnet_and_ansi(b"".join(chunks))

    def is_alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def get_logs(self) -> str:
        if self.log_path is not None and self.log_path.is_file():
            with contextlib.suppress(OSError):
                return self.log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        return "\n".join(self.log_buffer)

    def stop(self) -> None:
        """Gracefully ask Renode to quit via Monitor, then escalate to SIGTERM/SIGKILL."""
        with self._monitor_lock:
            if self._monitor is not None:
                with contextlib.suppress(OSError):
                    self._monitor.sendall(b"quit\n")
                with contextlib.suppress(OSError):
                    self._monitor.close()
                self._monitor = None

        proc = self.process
        if proc is not None and proc.poll() is None:
            # Give graceful quit a brief window if monitor was open; otherwise terminate right away.
            if sys.platform == "win32":
                with contextlib.suppress(OSError):
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                with contextlib.suppress(OSError):
                    proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                if sys.platform == "win32":
                    pid = getattr(proc, "pid", None)
                    if pid is not None:
                        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                            subprocess.run(
                                ["taskkill", "/T", "/F", "/PID", str(pid)],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=5,
                                check=False,
                            )
                else:
                    if not self.use_process_guard:
                        with contextlib.suppress(ProcessLookupError, OSError):
                            os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=2.0)

        self.process = None
        self._reader_thread = None
        if self._log_handle is not None:
            with contextlib.suppress(OSError):
                self._log_handle.close()
            self._log_handle = None


@contextlib.contextmanager
def managed_renode(
    *,
    platform: str | None = None,
    mcu: str | None = None,
    firmware: str | None = None,
    renode_bin: str | None = None,
    gdb_port: int | None = None,
    monitor_port: int | None = None,
    uart_pty: str | Path | None = None,
    log_path: str | Path | None = None,
    autostart: bool = True,
    timeout: float = 90.0,
) -> Iterator[RenodeProcess]:
    """Context manager that launches headless Renode and guarantees teardown on exit."""
    binary = find_renode(renode_bin)
    if not binary:
        raise RuntimeError(renode_missing_message())
    platform_spec = resolve_platform_for_mcu(mcu, platform=platform)
    chosen_gdb_port = gdb_port if gdb_port is not None else free_port()
    chosen_mon_port = monitor_port if monitor_port is not None else free_port()
    while chosen_mon_port == chosen_gdb_port:
        chosen_mon_port = free_port()
    script = build_renode_script(
        platform_spec,
        gdb_port=chosen_gdb_port,
        firmware=firmware,
        uart_pty=str(uart_pty) if uart_pty is not None else None,
        autostart=autostart,
    )
    sim = RenodeProcess(
        renode_bin=binary,
        script=script,
        gdb_port=chosen_gdb_port,
        monitor_port=chosen_mon_port,
        log_path=log_path,
        uart_pty=uart_pty,
        use_process_guard=True,
    )
    try:
        sim.start(timeout=timeout)
        yield sim
    finally:
        sim.stop()
