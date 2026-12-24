#!/usr/bin/env python3
"""End-to-end evals for stm32-gdb-mcp against a Renode-simulated STM32.

The harness builds (or reuses) a firmware ELF, boots it in Renode with a GDB
server, launches ``stm32-gdb-mcp`` as a stdio MCP server, and drives it through
scripted SCENARIOS -- sequences of tool calls with assertions on the JSON
envelope every tool returns::

    {ok, data, error{code,message}, suggested_next_actions, next_calls, warnings, core_state}

Each scenario gets a fresh Renode instance and a fresh MCP server process, so
scenarios cannot leak state into each other. Results are written as JSON plus a
human-readable summary (pass/fail per scenario, per-step latency, response size
in characters -- response size is an agent-UX metric: every char lands in the
model's context window).

Quick start::

    python evals/renode/run_evals.py                 # all scenarios
    python evals/renode/run_evals.py -k fault        # scenarios whose name contains "fault"
    python evals/renode/run_evals.py --list          # show scenarios and exit

The scenario loader, variable substitution and assertion engine are pure Python
and importable without Renode (tests/test_renode_evals.py unit-tests them).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import datetime
import importlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
SCENARIO_DIR = HERE / "scenarios"
DEFAULT_OUT_DIR = HERE / "out"
RENODE_VERSION = "1.17.1"

# Firmware the scenarios may name. ``platform`` is the Renode script that boots it.
FIRMWARE: dict[str, dict[str, str]] = {
    "stm32l151_faultdemo": {
        "source": "examples/firmware/stm32l151_faultdemo",
        "elf": "stm32l151_faultdemo.elf",
        "platform": "platforms/stm32l151_eval.resc",
        "mcu": "STM32L151RC",
    },
    "stm32l151_evalkit": {
        "source": "evals/renode/firmware/stm32l151_evalkit",
        "elf": "stm32l151_evalkit.elf",
        "platform": "platforms/stm32l151_eval.resc",
        "uart_platform": "platforms/stm32l151_uart_eval.resc",
        "mcu": "STM32L151RC",
    },
}

STEP_KINDS = ("tool", "renode", "sleep")
EXPECT_KEYS = {
    "ok", "is_error", "error_code", "max_chars", "text_contains", "text_not_contains",
    "has_suggestions", "suggestions_contain", "paths", "core_state",
}
MATCHER_OPS = {
    "eq", "ne", "in", "not_in", "contains", "icontains", "not_contains", "regex", "exists",
    "type", "gt", "gte", "lt", "lte", "len_gte", "len_lte", "any",
}


class ScenarioError(ValueError):
    """A scenario file is malformed."""


# --------------------------------------------------------------------------- #
# Scenario loading
# --------------------------------------------------------------------------- #

def load_scenario(path: str | Path) -> dict:
    """Load and validate one scenario file (YAML or JSON)."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    raw = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    return validate_scenario(raw, source=str(path))


def validate_scenario(raw: Any, source: str = "<scenario>") -> dict:
    """Normalise a scenario dict, raising ScenarioError with the offending location."""
    if not isinstance(raw, dict):
        raise ScenarioError(f"{source}: top level must be a mapping")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ScenarioError(f"{source}: 'name' is required")
    simulator = raw.get("simulator", "renode")
    if simulator not in ("renode", "none"):
        raise ScenarioError(f"{source}: simulator must be 'renode' or 'none', got {simulator!r}")
    firmware = raw.get("firmware")
    if simulator == "renode":
        if firmware not in FIRMWARE:
            raise ScenarioError(f"{source}: firmware must be one of {sorted(FIRMWARE)}, got {firmware!r}")
    nodes = int(raw.get("nodes", 1))
    if nodes < 1 or nodes > 8:
        raise ScenarioError(f"{source}: nodes must be between 1 and 8, got {nodes!r}")
    uart_pty = bool(raw.get("uart_pty", False))
    steps = raw.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ScenarioError(f"{source}: 'steps' must be a non-empty list")
    normalised = []
    for index, step in enumerate(steps):
        where = f"{source}: steps[{index}]"
        if not isinstance(step, dict):
            raise ScenarioError(f"{where} must be a mapping")
        kinds = [kind for kind in STEP_KINDS if kind in step]
        if len(kinds) != 1:
            raise ScenarioError(f"{where} needs exactly one of {STEP_KINDS}, got {kinds or 'none'}")
        kind = kinds[0]
        if kind == "renode" and simulator != "renode":
            raise ScenarioError(f"{where}: 'renode' steps need simulator: renode")
        expect = step.get("expect", {}) or {}
        if not isinstance(expect, dict):
            raise ScenarioError(f"{where}.expect must be a mapping")
        unknown = set(expect) - EXPECT_KEYS
        if unknown:
            raise ScenarioError(f"{where}.expect has unknown keys {sorted(unknown)}; known: {sorted(EXPECT_KEYS)}")
        for path_expr, matcher in (expect.get("paths") or {}).items():
            _validate_matcher(matcher, f"{where}.expect.paths[{path_expr!r}]")
        args = step.get("args", {}) or {}
        if kind == "tool" and not isinstance(args, dict):
            raise ScenarioError(f"{where}.args must be a mapping")
        save = step.get("save", {}) or {}
        if not isinstance(save, dict):
            raise ScenarioError(f"{where}.save must map variable names to paths")
        normalised.append({
            "kind": kind,
            "target": step[kind],
            "name": step.get("name") or (f"{kind}:{step[kind]}"),
            "args": args,
            "expect": expect,
            "save": save,
            "node": step.get("node", 1),
            "timeout_sec": float(step.get("timeout_sec", 60)),
            "continue_on_failure": bool(step.get("continue_on_failure", False)),
            "always_run": bool(step.get("always_run", False)),
        })
    return {
        "name": name.strip(),
        "description": str(raw.get("description", "")).strip(),
        "simulator": simulator,
        "firmware": firmware,
        "nodes": nodes,
        "uart_pty": uart_pty,
        "xfail": raw.get("xfail"),
        "skip": raw.get("skip"),
        "env": {str(k): str(v) for k, v in (raw.get("env") or {}).items()},
        "agent": raw.get("agent"),
        "steps": normalised,
        "source": source,
    }


def _is_op_matcher(matcher: Any) -> bool:
    """A dict whose keys are all matcher ops. Any other dict is a partial structural match."""
    return isinstance(matcher, dict) and bool(matcher) and set(matcher) <= MATCHER_OPS


def _validate_matcher(matcher: Any, where: str) -> None:
    if not isinstance(matcher, dict) or not matcher:
        return
    ops = set(matcher) & MATCHER_OPS
    if ops and ops != set(matcher):
        raise ScenarioError(
            f"{where} mixes matcher ops {sorted(ops)} with field names {sorted(set(matcher) - ops)}; "
            f"use either ops ({sorted(MATCHER_OPS)}) or a partial {{field: matcher}} mapping"
        )
    if not ops:
        for key, sub in matcher.items():
            _validate_matcher(sub, f"{where}.{key}")
    elif "any" in matcher:
        _validate_matcher(matcher["any"], f"{where}.any")


def discover_scenarios(directory: Path = SCENARIO_DIR, keyword: str | None = None) -> list[dict]:
    files = sorted(p for p in directory.iterdir() if p.suffix in (".yaml", ".yml", ".json"))
    scenarios = [load_scenario(p) for p in files]
    if keyword:
        scenarios = [s for s in scenarios if keyword.lower() in s["name"].lower()]
    return scenarios


# --------------------------------------------------------------------------- #
# Variables and paths
# --------------------------------------------------------------------------- #

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def substitute(value: Any, variables: dict[str, Any]) -> Any:
    """Replace ``${NAME}`` recursively. A string that is exactly one variable keeps its type."""
    if isinstance(value, str):
        whole = _VAR_RE.fullmatch(value)
        if whole:
            if whole.group(1) not in variables:
                raise KeyError(f"undefined variable ${{{whole.group(1)}}}")
            return variables[whole.group(1)]

        def repl(match: re.Match) -> str:
            if match.group(1) not in variables:
                raise KeyError(f"undefined variable ${{{match.group(1)}}}")
            return str(variables[match.group(1)])

        return _VAR_RE.sub(repl, value)
    if isinstance(value, list):
        return [substitute(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, variables) for key, item in value.items()}
    return value


_MISSING = object()
_TOKEN_RE = re.compile(r"[^.\[\]]+|\[(-?\d+)\]")


def get_path(obj: Any, path: str) -> Any:
    """``data.frames[0].function`` style lookup. Returns the sentinel _MISSING when absent."""
    current = obj
    for match in _TOKEN_RE.finditer(path):
        index, key = match.group(1), match.group(0)
        if index is not None:
            if not isinstance(current, list):
                return _MISSING
            position = int(index)
            if not -len(current) <= position < len(current):
                return _MISSING
            current = current[position]
        elif isinstance(current, dict):
            if key not in current:
                return _MISSING
            current = current[key]
        elif isinstance(current, list) and key.lstrip("-").isdigit():
            position = int(key)
            if not -len(current) <= position < len(current):
                return _MISSING
            current = current[position]
        else:
            return _MISSING
    return current


# --------------------------------------------------------------------------- #
# Assertions
# --------------------------------------------------------------------------- #

_TYPES = {
    "str": str, "int": int, "float": float, "bool": bool, "list": list, "dict": dict,
    "number": (int, float), "null": type(None),
}


def match_value(actual: Any, matcher: Any) -> str | None:
    """None when ``actual`` satisfies ``matcher``, else a one-line reason."""
    if isinstance(matcher, dict) and not _is_op_matcher(matcher):
        if actual is _MISSING:
            return f"missing (expected {_short(matcher)})"
        if not isinstance(actual, dict):
            return f"expected a mapping like {_short(matcher)}, got {_short(actual)}"
        for key, sub in matcher.items():
            reason = match_value(actual.get(key, _MISSING), sub)
            if reason:
                return f"{key}: {reason}"
        return None
    if not isinstance(matcher, dict):
        if actual is _MISSING:
            return f"missing (expected {matcher!r})"
        return None if actual == matcher else f"expected {matcher!r}, got {_short(actual)}"
    if "exists" in matcher:
        exists = actual is not _MISSING
        if exists != bool(matcher["exists"]):
            return "expected to exist" if matcher["exists"] else f"expected absent, got {_short(actual)}"
        if not exists:
            return None
    if actual is _MISSING:
        return "missing"
    for op, expected in matcher.items():
        reason = _apply_op(op, actual, expected)
        if reason:
            return reason
    return None


def _apply_op(op: str, actual: Any, expected: Any) -> str | None:  # noqa: C901 - flat dispatch
    if op == "exists":
        return None
    if op == "eq":
        return None if actual == expected else f"expected == {expected!r}, got {_short(actual)}"
    if op == "ne":
        return None if actual != expected else f"expected != {expected!r}"
    if op == "in":
        return None if actual in expected else f"expected one of {expected!r}, got {_short(actual)}"
    if op == "not_in":
        return None if actual not in expected else f"expected none of {expected!r}, got {_short(actual)}"
    if op in ("contains", "icontains", "not_contains"):
        wanted = expected if isinstance(expected, list) else [expected]
        fold = op == "icontains"
        haystack = actual
        if isinstance(actual, (dict, list)) and not isinstance(actual, list):
            haystack = json.dumps(actual)
        missing = [w for w in wanted if not _contains(haystack, w, fold)]
        if op == "not_contains":
            present = [w for w in wanted if _contains(haystack, w, False)]
            return None if not present else f"expected not to contain {present!r}, got {_short(actual)}"
        return None if not missing else f"expected to contain {missing!r}, got {_short(actual)}"
    if op == "regex":
        text = actual if isinstance(actual, str) else json.dumps(actual)
        return None if re.search(expected, text) else f"expected /{expected}/, got {_short(actual)}"
    if op == "type":
        kind = _TYPES.get(expected)
        if kind is None:
            return f"unknown type {expected!r}"
        if expected in ("int", "number") and isinstance(actual, bool):
            return f"expected {expected}, got bool"
        return None if isinstance(actual, kind) else f"expected {expected}, got {type(actual).__name__}"
    if op in ("gt", "gte", "lt", "lte"):
        try:
            ok = {"gt": actual > expected, "gte": actual >= expected,
                  "lt": actual < expected, "lte": actual <= expected}[op]
        except TypeError:
            return f"cannot compare {_short(actual)} with {expected!r}"
        return None if ok else f"expected {op} {expected!r}, got {_short(actual)}"
    if op in ("len_gte", "len_lte"):
        try:
            size = len(actual)
        except TypeError:
            return f"{_short(actual)} has no length"
        ok = size >= expected if op == "len_gte" else size <= expected
        return None if ok else f"expected length {op[4:]} {expected}, got {size}"
    if op == "any":
        if not isinstance(actual, list):
            return f"'any' needs a list, got {type(actual).__name__}"
        return None if any(match_value(item, expected) is None for item in actual) else \
            f"no element matched {expected!r} in {_short(actual)}"
    return f"unknown matcher op {op!r}"


def _contains(haystack: Any, needle: Any, fold: bool) -> bool:
    if isinstance(haystack, list):
        for item in haystack:
            if item == needle:
                return True
            if isinstance(item, str) and isinstance(needle, str):
                if (needle.lower() in item.lower()) if fold else (needle in item):
                    return True
        return False
    if isinstance(haystack, str) and isinstance(needle, str):
        return (needle.lower() in haystack.lower()) if fold else (needle in haystack)
    return False


def _short(value: Any, limit: int = 160) -> str:
    text = repr(value) if not isinstance(value, (dict, list)) else json.dumps(value)
    return text if len(text) <= limit else text[:limit] + "..."


def check_expectations(envelope: Any, text: str, is_error: bool, expect: dict) -> list[str]:
    """All assertion failures for one tool response (empty list = pass)."""
    failures: list[str] = []
    env = envelope if isinstance(envelope, dict) else {}
    if not isinstance(envelope, dict):
        failures.append(f"response is not a JSON object: {_short(text)}")
    if "ok" in expect and env.get("ok") is not bool(expect["ok"]):
        detail = env.get("error") if env.get("ok") is False else None
        failures.append(f"ok: expected {expect['ok']}, got {env.get('ok')!r}"
                        + (f" (error={_short(detail)})" if detail else ""))
    if "is_error" in expect and bool(is_error) != bool(expect["is_error"]):
        failures.append(f"isError: expected {expect['is_error']}, got {is_error}")
    if "error_code" in expect:
        codes = expect["error_code"] if isinstance(expect["error_code"], list) else [expect["error_code"]]
        actual = (env.get("error") or {}).get("code")
        if actual not in codes:
            failures.append(f"error.code: expected one of {codes}, got {actual!r}")
    if "max_chars" in expect and len(text) > int(expect["max_chars"]):
        failures.append(f"response size {len(text)} chars exceeds budget {expect['max_chars']}")
    for needle in expect.get("text_contains", []) or []:
        if needle.lower() not in text.lower():
            failures.append(f"text does not contain {needle!r}")
    for needle in expect.get("text_not_contains", []) or []:
        if needle.lower() in text.lower():
            failures.append(f"text unexpectedly contains {needle!r}")
    suggestions = env.get("suggested_next_actions") or []
    if "has_suggestions" in expect and bool(suggestions) != bool(expect["has_suggestions"]):
        failures.append(f"suggested_next_actions: expected {'some' if expect['has_suggestions'] else 'none'}, "
                        f"got {suggestions!r}")
    for needle in expect.get("suggestions_contain", []) or []:
        if not any(needle in s for s in suggestions):
            failures.append(f"no suggested_next_action contains {needle!r} (got {suggestions!r})")
    if "core_state" in expect and env.get("core_state") != expect["core_state"]:
        failures.append(f"core_state: expected {expect['core_state']!r}, got {env.get('core_state')!r}")
    for path_expr, matcher in (expect.get("paths") or {}).items():
        reason = match_value(get_path(env, path_expr), matcher)
        if reason:
            failures.append(f"{path_expr}: {reason}")
    return failures


def parse_tool_text(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Result records
# --------------------------------------------------------------------------- #

@dataclasses.dataclass
class StepResult:
    index: int
    name: str
    kind: str
    target: str
    passed: bool
    latency_ms: float
    chars: int = 0
    ok: bool | None = None
    error_code: str | None = None
    failures: list[str] = dataclasses.field(default_factory=list)
    args: dict = dataclasses.field(default_factory=dict)
    excerpt: str = ""


@dataclasses.dataclass
class ScenarioResult:
    name: str
    status: str  # pass | fail | xfail | xpass | skip | error
    description: str = ""
    reason: str = ""
    duration_s: float = 0.0
    steps: list[StepResult] = dataclasses.field(default_factory=list)
    tool_list: dict = dataclasses.field(default_factory=dict)

    @property
    def total_chars(self) -> int:
        return sum(step.chars for step in self.steps)


def finalize_status(scenario: dict, failed: bool, reason: str = "") -> tuple[str, str]:
    """Map a raw pass/fail onto pass/fail/xfail/xpass honoring the scenario's xfail marker."""
    if scenario.get("xfail"):
        return ("xfail", f"{scenario['xfail']} ({reason})" if reason else str(scenario["xfail"])) if failed \
            else ("xpass", f"expected failure did not occur: {scenario['xfail']}")
    return ("fail", reason) if failed else ("pass", "")


# --------------------------------------------------------------------------- #
# Environment discovery and firmware build
# --------------------------------------------------------------------------- #

def find_renode(explicit: str | None = None) -> str | None:
    candidates = [explicit, os.environ.get("RENODE"), shutil.which("renode")]
    candidates += [str(p) for p in sorted(Path.home().glob("renode*/renode*/renode"))]
    candidates += [str(p) for p in sorted(Path("/opt").glob("renode*/renode"))]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def find_server_command(explicit: str | None = None) -> list[str]:
    if explicit:
        return explicit.split()
    exe = Path(sys.executable).with_name("stm32-gdb-mcp")
    if exe.exists():
        return [str(exe)]
    found = shutil.which("stm32-gdb-mcp")
    if found:
        return [found]
    return [sys.executable, "-c", "from mcp_server.server import cli_main; cli_main()"]


def toolchain_missing() -> list[str]:
    missing = [tool for tool in ("arm-none-eabi-gcc", "cmake") if not shutil.which(tool)]
    if not (shutil.which("arm-none-eabi-gdb") or shutil.which("gdb-multiarch")
            or os.environ.get("STM32_GDB_MCP_GDB")):
        missing.append("arm-none-eabi-gdb or gdb-multiarch")
    return missing


def build_firmware(name: str, build_root: Path, log=print) -> Path:
    spec = FIRMWARE[name]
    source = REPO_ROOT / spec["source"]
    build_dir = build_root / name
    elf = build_dir / spec["elf"]
    generator = ["-G", "Ninja"] if shutil.which("ninja") else []
    if not (build_dir / "CMakeCache.txt").exists():
        subprocess.run(
            ["cmake", "-S", str(source), "-B", str(build_dir), *generator,
             f"-DCMAKE_TOOLCHAIN_FILE={source / 'cmake' / 'arm-none-eabi.cmake'}"],
            check=True, capture_output=True, text=True,
        )
    proc = subprocess.run(["cmake", "--build", str(build_dir)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"firmware build failed for {name}:\n{proc.stdout}\n{proc.stderr}")
    log(f"[build] {name}: {elf}")
    return elf


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def port_listening(port: int) -> bool:
    """LISTEN state from /proc/net/tcp*, without connecting (a connect can poke the GDB stub)."""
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


# --------------------------------------------------------------------------- #
# Renode
# --------------------------------------------------------------------------- #

class RenodeSim:
    """One headless Renode instance with a telnet monitor and a GDB server."""

    def __init__(self, renode: str, platform: Path, elf: Path, log_path: Path, uart_pty: Path | None = None):
        self.renode = renode
        self.platform = platform
        self.elf = elf
        self.log_path = log_path
        self.uart_pty = uart_pty
        self.gdb_port = free_port()
        self.monitor_port = free_port()
        self.process: subprocess.Popen | None = None
        self._monitor: socket.socket | None = None
        self._log_handle = None

    def start(self, timeout: float = 90.0) -> None:
        parts = [f"$elf=@{self.elf}", f"$gdb_port={self.gdb_port}"]
        if self.uart_pty is not None:
            with contextlib.suppress(OSError):
                self.uart_pty.unlink()
            parts.append(f"$uart_pty=@{self.uart_pty}")
        parts.append(f"include @{self.platform}")
        script = "; ".join(parts)
        self._log_handle = open(self.log_path, "w", encoding="utf-8")  # noqa: SIM115 - closed in stop()
        self.process = subprocess.Popen(
            [self.renode, "--disable-xwt", "--plain", "-P", str(self.monitor_port), "-e", script],
            stdin=subprocess.DEVNULL, stdout=self._log_handle, stderr=subprocess.STDOUT,
            cwd=tempfile.gettempdir(), start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"Renode exited early (code {self.process.returncode}); see {self.log_path}")
            pty_ready = self.uart_pty is None or self.uart_pty.exists()
            if port_listening(self.gdb_port) and port_listening(self.monitor_port) and pty_ready:
                return
            time.sleep(0.2)
        raise RuntimeError(f"Renode GDB port {self.gdb_port} not listening after {timeout}s; see {self.log_path}")

    def monitor(self, command: str, timeout: float = 10.0) -> str:
        """Send one monitor command over telnet and return Renode's reply text."""
        if self._monitor is None:
            self._monitor = socket.create_connection(("127.0.0.1", self.monitor_port), timeout=timeout)
            self._read_quiet(1.0)  # banner + telnet negotiation
        self._monitor.sendall(command.encode() + b"\n")
        return self._read_quiet(timeout, settle=0.4)

    def _read_quiet(self, timeout: float, settle: float = 0.3) -> str:
        assert self._monitor is not None
        chunks: list[bytes] = []
        deadline = time.monotonic() + timeout
        self._monitor.settimeout(settle)
        while time.monotonic() < deadline:
            try:
                data = self._monitor.recv(4096)
            except TimeoutError:
                if chunks:
                    break
                continue
            if not data:
                break
            chunks.append(data)
        raw = re.sub(rb"\xff[\xfb-\xfe].|\xff[\xf0-\xfa]", b"", b"".join(chunks))
        return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw.decode("utf-8", "replace")).strip()

    def stop(self) -> None:
        if self._monitor is not None:
            with contextlib.suppress(OSError):
                self._monitor.sendall(b"quit\n")
            with contextlib.suppress(OSError):
                self._monitor.close()
            self._monitor = None
        if self.process is not None and self.process.poll() is None:
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGTERM)
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(self.process.pid, signal.SIGKILL)
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None


# --------------------------------------------------------------------------- #
# Running scenarios
# --------------------------------------------------------------------------- #

@dataclasses.dataclass
class RunConfig:
    renode: str | None
    server_cmd: list[str]
    out_dir: Path
    build_dir: Path
    elf_override: Path | None = None
    verbose: bool = False
    mode: str = "scripted"
    agent_factory: str | None = None


def server_env(state_dir: Path, extra: dict[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        # The surface agents actually see. Hidden tools are reached via call/call_read,
        # exactly as an agent in compact mode would.
        "STM32_GDB_MCP_COMPACT": "1",
        "STM32_GDB_MCP_STATE_DIR": str(state_dir / "state"),
        "STM32_GDB_MCP_LOG_DIR": str(state_dir / "logs"),
        "STM32_GDB_MCP_HUB_DAEMON_DIR": str(state_dir / "hub"),
        "STM32_GDB_MCP_RESTORE_PROFILE": "0",
        "PYTHONUNBUFFERED": "1",
    })
    src = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.update(extra)
    return env


async def run_scenario(scenario: dict, config: RunConfig, log=print) -> ScenarioResult:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    result = ScenarioResult(name=scenario["name"], status="error", description=scenario["description"])
    if scenario.get("skip"):
        result.status, result.reason = "skip", str(scenario["skip"])
        return result
    scenario_out = config.out_dir / scenario["name"]
    scenario_out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    variables: dict[str, Any] = {"REPO_ROOT": str(REPO_ROOT)}
    sims: list[RenodeSim] = []
    try:
        if scenario["simulator"] == "renode":
            if not config.renode:
                result.status, result.reason = "skip", "renode not found (set RENODE or pass --renode)"
                return result
            spec = FIRMWARE[scenario["firmware"]]
            elf = config.elf_override or build_firmware(scenario["firmware"], config.build_dir, log=log)
            use_pty = bool(scenario.get("uart_pty"))
            platform_rel = spec["uart_platform"] if use_pty and "uart_platform" in spec else spec["platform"]
            node_count = int(scenario.get("nodes", 1))
            for idx in range(1, node_count + 1):
                log_name = "renode.log" if node_count == 1 else f"renode_node{idx}.log"
                pty_path = (scenario_out / (f"uart_node{idx}.pty" if node_count > 1 else "uart1.pty")) if use_pty else None
                node_sim = RenodeSim(config.renode, HERE / platform_rel, elf, scenario_out / log_name, uart_pty=pty_path)
                node_sim.start()
                sims.append(node_sim)
                variables[f"GDB_PORT_{idx}"] = node_sim.gdb_port
                if pty_path is not None:
                    variables[f"UART_PTY_{idx}"] = str(pty_path)
            variables.update(GDB_PORT=sims[0].gdb_port, ELF=str(elf), MCU=spec["mcu"],
                             FIRMWARE_SRC=str(REPO_ROOT / spec["source"]))
            if sims[0].uart_pty is not None:
                variables["UART_PTY"] = str(sims[0].uart_pty)
        state_dir = Path(tempfile.mkdtemp(prefix=f"evals-{scenario['name']}-"))
        params = StdioServerParameters(
            command=config.server_cmd[0], args=config.server_cmd[1:],
            env=server_env(state_dir, scenario["env"]), cwd=str(REPO_ROOT),
        )
        with open(scenario_out / "server.stderr.log", "w", encoding="utf-8") as errlog, \
                open(scenario_out / "responses.jsonl", "w", encoding="utf-8") as transcript:
            async with stdio_client(params, errlog=errlog) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                tool_names = sorted(t.name for t in listed.tools)
                result.tool_list = {
                    "count": len(listed.tools),
                    "chars": len(json.dumps([t.model_dump(mode="json", exclude_none=True) for t in listed.tools])),
                    "names": tool_names,
                }
                if config.mode == "agent" and scenario.get("agent"):
                    await _run_agent_phase(scenario, session, listed.tools, variables, config, result, log)
                failed = await _run_steps(scenario, session, sims, variables, result, transcript, config, log)
        reason = next((f"step {s.index} ({s.name}): {s.failures[0]}" for s in result.steps if not s.passed), "")
        result.status, result.reason = finalize_status(scenario, failed, reason)
    except Exception as exc:  # noqa: BLE001 - one broken scenario must not stop the run
        failed_reason = f"{type(exc).__name__}: {exc}"
        result.status, result.reason = finalize_status(scenario, True, failed_reason)
        if result.status == "fail":
            result.status = "error"
    finally:
        for node_sim in sims:
            node_sim.stop()
        result.duration_s = round(time.monotonic() - started, 2)
    return result


async def _run_steps(scenario, session, sims, variables, result, transcript, config, log) -> bool:
    failed = False
    stopped = False
    for index, step in enumerate(scenario["steps"]):
        if stopped and not step["always_run"]:
            continue
        began = time.monotonic()
        record = StepResult(index=index, name=step["name"], kind=step["kind"], target=str(step["target"]),
                            passed=True, latency_ms=0.0)
        try:
            if step["kind"] == "sleep":
                await asyncio.sleep(float(step["target"]))
            elif step["kind"] == "renode":
                command = substitute(str(step["target"]), variables)
                target_node = step.get("node", 1)
                targets = sims if target_node == "all" else [sims[int(target_node) - 1]]
                replies = [await asyncio.to_thread(node_sim.monitor, command) for node_sim in targets]
                record.excerpt = "\n".join(replies)[-500:]
                record.args = {"command": command, "node": target_node}
            else:
                args = substitute(step["args"], variables)
                record.args = args
                call = await session.call_tool(
                    step["target"], args, read_timeout_seconds=datetime.timedelta(seconds=step["timeout_sec"]),
                )
                text = "".join(getattr(item, "text", "") for item in call.content)
                envelope = parse_tool_text(text)
                record.chars = len(text)
                if isinstance(envelope, dict):
                    record.ok = envelope.get("ok")
                    record.error_code = (envelope.get("error") or {}).get("code")
                record.excerpt = text[:1500]
                record.failures = check_expectations(envelope, text, bool(call.isError),
                                                     substitute(step["expect"], variables))
                transcript.write(json.dumps({"step": index, "tool": step["target"], "args": args,
                                             "is_error": bool(call.isError), "response": envelope or text}) + "\n")
                for var, path_expr in step["save"].items():
                    value = get_path(envelope, path_expr)
                    if value is _MISSING:
                        record.failures.append(f"save {var}: path {path_expr!r} missing")
                    else:
                        variables[var] = value
        except Exception as exc:  # noqa: BLE001
            record.failures.append(f"{type(exc).__name__}: {exc}")
        record.latency_ms = round((time.monotonic() - began) * 1000, 1)
        record.passed = not record.failures
        result.steps.append(record)
        mark = "ok " if record.passed else "FAIL"
        log(f"  [{mark}] {index:02d} {record.name:<44} {record.latency_ms:>8.1f} ms {record.chars:>7} chars")
        if config.verbose or not record.passed:
            for failure in record.failures:
                log(f"         - {failure}")
            if not record.passed and record.excerpt:
                log(f"         response: {record.excerpt[:600]}")
        if not record.passed:
            failed = True
            if not step["continue_on_failure"]:
                stopped = True
    return failed


# --------------------------------------------------------------------------- #
# Agent mode (pluggable)
# --------------------------------------------------------------------------- #

class AgentDriver:
    """Interface for an LLM-driven agent. Implement ``run`` and pass ``--agent module:factory``.

    ``run`` receives the scenario's natural-language task, the advertised tool list
    and an async ``call_tool(name, args) -> dict`` bound to the live MCP session.
    It drives the session however it likes and returns a free-form transcript
    dict, which is stored in the report. The scenario's scripted ``steps`` then
    run as the success checker against the state the agent left behind.
    """

    async def run(self, task: str, tools: list, call_tool) -> dict:  # pragma: no cover - interface
        raise NotImplementedError


async def _run_agent_phase(scenario, session, tools, variables, config, result, log) -> None:
    if not config.agent_factory:
        raise RuntimeError("--mode agent needs --agent module:factory returning an AgentDriver")
    module_name, _, attr = config.agent_factory.partition(":")
    driver: AgentDriver = getattr(importlib.import_module(module_name), attr or "create_agent")()
    task = substitute(str(scenario["agent"].get("task", "")), variables)

    async def call_tool(name: str, args: dict) -> dict:
        call = await session.call_tool(name, args)
        text = "".join(getattr(item, "text", "") for item in call.content)
        return parse_tool_text(text) or {"ok": False, "raw": text}

    began = time.monotonic()
    transcript = await driver.run(task, tools, call_tool)
    log(f"  [agent] finished in {time.monotonic() - began:.1f}s")
    (config.out_dir / scenario["name"] / "agent_transcript.json").write_text(json.dumps(transcript, indent=2))


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #

def build_report(results: list[ScenarioResult], meta: dict) -> dict:
    counts: dict[str, int] = {}
    for res in results:
        counts[res.status] = counts.get(res.status, 0) + 1
    return {
        "meta": meta,
        "summary": counts,
        "passed": all(r.status in ("pass", "xfail", "skip") for r in results),
        "scenarios": [
            {
                **{k: v for k, v in dataclasses.asdict(r).items() if k != "steps"},
                "total_chars": r.total_chars,
                "steps": [dataclasses.asdict(s) for s in r.steps],
            }
            for r in results
        ],
    }


def render_summary(report: dict) -> str:
    lines = ["# stm32-gdb-mcp Renode eval report", ""]
    meta = report["meta"]
    lines.append(f"- started: {meta.get('started')}  renode: {meta.get('renode') or 'n/a'}  "
                 f"mode: {meta.get('mode')}")
    lines.append(f"- summary: {json.dumps(report['summary'])}  overall: {'PASS' if report['passed'] else 'FAIL'}")
    lines.append("")
    lines.append("| scenario | status | steps | duration s | total chars | max step chars | tool list |")
    lines.append("|---|---|---|---|---|---|---|")
    for sc in report["scenarios"]:
        biggest = max((s["chars"] for s in sc["steps"]), default=0)
        tools = sc.get("tool_list") or {}
        lines.append(f"| {sc['name']} | {sc['status'].upper()} | {len(sc['steps'])} | {sc['duration_s']} | "
                     f"{sc['total_chars']} | {biggest} | {tools.get('count', '-')} tools / {tools.get('chars', '-')} chars |")
    for sc in report["scenarios"]:
        lines += ["", f"## {sc['name']} -- {sc['status'].upper()}"]
        if sc.get("description"):
            lines.append(sc["description"])
        if sc.get("reason"):
            lines.append(f"\nReason: {sc['reason']}")
        if sc["steps"]:
            lines += ["", "| # | step | result | latency ms | chars | ok | error.code |", "|---|---|---|---|---|---|---|"]
            for st in sc["steps"]:
                lines.append(f"| {st['index']} | {st['name']} | {'pass' if st['passed'] else 'FAIL'} | "
                             f"{st['latency_ms']} | {st['chars']} | {st['ok']} | {st['error_code'] or ''} |")
            for st in sc["steps"]:
                for failure in st["failures"]:
                    lines.append(f"- step {st['index']}: {failure}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-k", "--keyword", help="only run scenarios whose name contains this")
    parser.add_argument("--scenarios", type=Path, default=SCENARIO_DIR, help="scenario directory")
    parser.add_argument("--renode", help="path to the renode executable (default: $RENODE, PATH, ~/renode*)")
    parser.add_argument("--server-cmd", help="command that starts the MCP server (default: stm32-gdb-mcp)")
    parser.add_argument("--elf", type=Path, help="prebuilt firmware ELF (skips the CMake build)")
    parser.add_argument("--build-dir", type=Path, default=None, help="firmware build directory")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="report directory")
    parser.add_argument("--list", action="store_true", help="list scenarios and exit")
    parser.add_argument("--mode", choices=("scripted", "agent"), default="scripted")
    parser.add_argument("--agent", dest="agent_factory", help="module:factory returning an AgentDriver")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    scenarios = discover_scenarios(args.scenarios, args.keyword)
    if args.list:
        for sc in scenarios:
            print(f"{sc['name']:<32} simulator={sc['simulator']:<6} {sc['description'][:80]}")
        return 0
    if not scenarios:
        print("no scenarios matched", file=sys.stderr)
        return 2
    renode = find_renode(args.renode)
    needs_sim = any(sc["simulator"] == "renode" for sc in scenarios)
    if needs_sim and not args.elf:
        missing = toolchain_missing()
        if missing:
            print(f"missing tools for firmware build: {missing} (or pass --elf)", file=sys.stderr)
            return 2
    args.out.mkdir(parents=True, exist_ok=True)
    config = RunConfig(
        renode=renode, server_cmd=find_server_command(args.server_cmd), out_dir=args.out,
        build_dir=args.build_dir or (args.out / "build"), elf_override=args.elf,
        verbose=args.verbose, mode=args.mode, agent_factory=args.agent_factory,
    )
    meta = {"started": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "renode": renode, "server_cmd": config.server_cmd, "mode": args.mode,
            "python": sys.version.split()[0]}
    results = []
    for sc in scenarios:
        print(f"== {sc['name']} ({sc['simulator']})")
        res = asyncio.run(run_scenario(sc, config))
        print(f"   -> {res.status.upper()} in {res.duration_s}s" + (f": {res.reason}" if res.reason else ""))
        results.append(res)
    report = build_report(results, meta)
    (args.out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    summary = render_summary(report)
    (args.out / "report.md").write_text(summary, encoding="utf-8")
    print()
    print(summary)
    print(f"report: {args.out / 'report.json'}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
