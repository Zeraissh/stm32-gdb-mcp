import asyncio
import inspect
import json
import logging
import os
import sys
import threading
import time
import types
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool

from . import process_guard as _process_guard
from . import progress as _progress
from . import resources_prompts as _resources_prompts
from .arg_validation import check_arguments as _check_arguments

# Composites look statically unused once their handlers move to domain modules, but they
# must stay module globals: _make_context reads them via globals() on every dispatch so
# tests that monkeypatch mcp_server.server.<name> keep working (ctx.fns.<name>).
from .composites import capture_state, debug_until, flash_and_run, run_for_duration  # noqa: F401
from .debug_config import load_debug_config as _load_debug_config_file
from .debug_profile import DebugProfileStore
from .debug_session import SessionManager
from .error_taxonomy import classify_error
from .flight_recorder import FlightRecorder
from .freertos_inspector import FreeRTOSInspector
from .gdb_client import GdbClientManager
from .gdb_manager import GdbServerManager
from .hub_dashboard import hub_dashboard

# hub_manager stays a module global for the same reason as the composites above:
# _make_context reads it via globals() on every dispatch so tests that monkeypatch
# mcp_server.server.hub_manager keep working (ctx.fns.hub_manager). It is the
# selector, which routes to the shared hub daemon or the in-process manager
# (STM32_GDB_MCP_HUB_MODE) on first hub use.
from .hub_remote import hub_manager  # noqa: F401
from .log_reader import FileLogReader, ProcessLogReader, SerialLogReader
from .memory_guard import MemoryWriteGuard

# detect_probe/suggest_server_args/find_openocd_scripts stay module globals for the same
# reason as the composites above: _make_context reads them via globals() on every dispatch
# so tests that monkeypatch mcp_server.server.<name> keep working (ctx.fns.<name>).
from .openocd_config import detect_probe, find_openocd_scripts, set_probe_cache_generation, suggest_server_args  # noqa: F401
from .profile_memory import remembered_config as _remembered_config
from .profile_memory import restore_enabled as _restore_enabled
from .scenario import (
    extract_stable_assertions,
    load_scenario_document,
    replay_scenario,
    step_summary,
)
from .serial_comm import SerialChannelManager
from .server_metadata import render_server_instructions
from .session_journal import SessionJournal
from .svd_parser import SVDParser
from .tool_response import call_tool_result, content_error, content_success
from .tool_response import fit_content as _fit_content
from .tool_response import with_warnings as _with_warnings
from .tool_surface import (
    RENAMED_TOOLS as _RENAMED_TOOLS,
)
from .tool_surface import (
    advertised_tools as _advertised_tools,
)
from .tool_surface import (
    client_visible as _client_visible,
)
from .tool_surface import (
    family_spec as _family_spec,
)
from .tool_surface import (
    read_only_actions as _read_only_actions,
)
from .tool_surface import (
    read_only_arg_hint as _read_only_arg_hint,
)
from .tool_surface import (
    read_only_dispatch_target as _read_only_dispatch_target,
)
from .tools import REGISTRY as _TOOL_REGISTRY
from .tools import TOOL_ORDER as _TOOL_ORDER
from .tools import load_all as _load_tool_modules
from .tools.context import ToolContext
from .tracker import VariableTracker

_load_tool_modules()  # populate the tool registry (schema + handler per domain module)

server = Server("stm32-gdb-mcp", instructions=render_server_instructions())
gdb_manager = GdbServerManager()
gdb_client = GdbClientManager()
svd_parser = SVDParser()
variable_tracker = VariableTracker(gdb_client)
debug_profile = DebugProfileStore()
flight_recorder = FlightRecorder()
freertos_inspector = FreeRTOSInspector(gdb_client)
rtt_log_reader = ProcessLogReader("rtt")
swo_log_reader = ProcessLogReader("swo")
swo_file_reader = FileLogReader("swo")
uart_log_reader = SerialLogReader()
serial_manager = SerialChannelManager()
memory_guard = MemoryWriteGuard()
session_journal = SessionJournal()
_last_session: dict = {"server_type": None, "server_args": []}
_board = {"current": None}  # imported BoardDescription (netlist -> BSP model) for the default session
_acceptance = {"current": None, "last_result": None}  # loaded AcceptanceSpec + last verdict (default session)
_loop = {"current": None}  # bounded acceptance-loop state (Pillar C) for the default session
_design = {"current": None, "last_render": None}  # FrameworkPlan + last render (Pillar D) for default session
_spec = {"current": None}  # translated product spec (spec_model -> design params) for the default session
_tool_catalog: dict[str, Tool] = {}
_base_catalog: dict[str, Tool] = {}

# Phase 3: named per-target sessions for multi-board / CI. The "default" session reuses
# the module globals above (single-target back-compat + existing tests); named sessions get
# fully isolated objects from the SessionManager.
session_manager = SessionManager()
_SESSION_ATTRS = ("gdb_manager", "gdb_client", "svd_parser", "variable_tracker",
                  "debug_profile", "freertos_inspector", "rtt_log_reader", "swo_log_reader",
                  "swo_file_reader", "uart_log_reader", "serial_manager", "memory_guard", "last_session", "board",
                  "acceptance", "loop", "design", "spec")
# Session attrs whose "default" backing global is named differently from the attribute.
_DEFAULT_SESSION_GLOBALS = {"last_session": "_last_session", "board": "_board",
                            "acceptance": "_acceptance", "loop": "_loop", "design": "_design",
                            "spec": "_spec"}


def _shutdown_all_sessions():
    """Tear down every session's GDB server and client.

    Without this the spawned OpenOCD and GDB outlive the server whenever the
    client kills it, keep holding the probe, and the next session fails with
    "ST-Link in use" until the probe is physically unplugged.
    """
    for sid in list(session_manager.sessions):
        try:
            session_manager.close(sid)
        except Exception:  # noqa: BLE001 - shutdown must not raise
            pass
    for obj, method in ((gdb_client, "stop_gdb"), (gdb_manager, "stop"),
                        (variable_tracker, "stop"), (rtt_log_reader, "stop"),
                        (swo_log_reader, "stop"), (swo_file_reader, "stop"),
                        (uart_log_reader, "stop"), (serial_manager, "stop")):
        try:
            getattr(obj, method)()
        except Exception:  # noqa: BLE001
            pass
    # Stop the dashboard's sampler first, or it would reconnect the hub right
    # after close() below hands it back.
    try:
        hub_dashboard.stop()
    except Exception:  # noqa: BLE001 - shutdown must not raise
        pass
    # Re-power any hub port this process switched off. A client that kills the
    # server must not leave a bench board dark with no way to notice.
    try:
        hub_manager.close(restore_power=True)
    except Exception:  # noqa: BLE001 - shutdown must not raise
        pass


_process_guard.install()
_process_guard.register_shutdown(_shutdown_all_sessions)


def _hub_session_bundles() -> list:
    """Every session bundle in this server: default first, then the named ones."""
    return [_resolve_session({})] + [sess for sid, sess in list(session_manager.sessions.items())
                                     if sid != "default"]


def _report_hub_sessions() -> None:
    """Tell the shared hub daemon which of our sessions are live on which channel.

    Runs after every tool call, synchronously, so a GDB server that
    start_debug_session just launched is registered BEFORE its result reaches
    the agent -- another server's power cut on that channel then needs confirm.
    Does nothing (and decides nothing, spawns nothing) until a session here has
    a hub block. Never raises: this is bookkeeping, not part of the tool call.
    """
    try:
        if not any((sess.debug_profile.get() or {}).get("hub") for sess in _hub_session_bundles()):
            return
        report = getattr(globals()["hub_manager"], "report_sessions", None)
        if report is not None:
            report()
    except Exception:  # noqa: BLE001 - a daemon hiccup must never fail the tool call
        logger.debug("hub session report failed", exc_info=True)


_hub_selector = hub_manager
if hasattr(_hub_selector, "set_session_provider"):
    _hub_selector.set_session_provider(_hub_session_bundles)
set_probe_cache_generation(lambda: globals()["hub_manager"].bus_generation()
                           if hasattr(globals()["hub_manager"], "bus_generation") else None)


def _resolve_session(arguments: dict) -> Any:
    """Return the per-target object bundle for arguments['session'] (default 'default')."""
    sid = arguments.get("session") or "default"
    if sid == "default":
        g = globals()
        sess: Any = types.SimpleNamespace(id="default", **{a: g[_DEFAULT_SESSION_GLOBALS.get(a, a)]
                                                            for a in _SESSION_ATTRS})
    else:
        sess = session_manager.get(sid)
    _maybe_restore_profile(sess)
    return sess


def _maybe_restore_profile(sess) -> None:
    """Reload the last valid YAML for this session when its profile is empty.

    Runs on the first use after a process start. A profile that already holds
    fields is left alone, so an explicit set() in this process is not overwritten.
    A missing file, a failed read, or STM32_GDB_MCP_RESTORE_PROFILE=0 leaves the
    profile empty and lets the tool call proceed.
    """
    if not _restore_enabled():
        return
    try:
        if sess.debug_profile.get():
            return
    except Exception:  # noqa: BLE001 - a broken profile must not take down every tool
        return
    path = _remembered_config(sess.id)
    if not path or not os.path.isfile(path):
        return
    try:
        result = _load_debug_config_file(path)
        if not result.get("validation", {}).get("valid"):
            return
        allowed = sess.debug_profile.ALLOWED_FIELDS
        sess.debug_profile.update({
            key: value
            for key, value in result["config"].items()
            if key in allowed
        })
        svd_path = result["config"].get("svd_path")
        if svd_path:
            sess.svd_parser.load(svd_path)
    except Exception:  # noqa: BLE001 - a stale path must not fail an unrelated tool
        logger.warning("stored debug config %s could not be restored", path, exc_info=True)


# One threading.Lock per session id. GDB dispatch is synchronous and blocking, and every
# session owns a single GdbController pipe, so calls targeting the SAME session must be
# serialized to avoid interleaving on that pipe; different sessions (boards) still run
# concurrently. The lock is acquired inside the dispatch worker thread (see handle_call_tool),
# so a waiting call blocks that thread — never the event loop — and it stays loop-agnostic
# (module-global asyncio.Locks would break across the many event loops the tests create).
# _lock_for_session is only ever called from the event-loop thread, so the dict needs no guard.
_session_locks: dict[str, threading.Lock] = {}


def _lock_for_session(session_id: str) -> threading.Lock:
    lock = _session_locks.get(session_id)
    if lock is None:
        lock = threading.Lock()
        _session_locks[session_id] = lock
    return lock


# Structured logging to stderr (stdout is the MCP transport), correlated by run-id.
logger = logging.getLogger("stm32-gdb-mcp")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)


def _make_context(sess) -> ToolContext:
    """Build the per-dispatch ToolContext for registered handlers.

    Reads this module's globals at CALL time so tests that monkeypatch
    mcp_server.server attributes (gdb_client, detect_probe, _dispatch_tool, ...)
    keep working — the context is a per-call view, never a cached snapshot.
    """
    g = globals()
    return ToolContext(
        session_id=sess.id,
        sess=sess,
        gdb_manager=sess.gdb_manager,
        gdb_client=sess.gdb_client,
        svd_parser=sess.svd_parser,
        variable_tracker=sess.variable_tracker,
        debug_profile=sess.debug_profile,
        freertos_inspector=sess.freertos_inspector,
        memory_guard=sess.memory_guard,
        rtt_log_reader=sess.rtt_log_reader,
        swo_log_reader=sess.swo_log_reader,
        swo_file_reader=sess.swo_file_reader,
        uart_log_reader=sess.uart_log_reader,
        serial_manager=sess.serial_manager,
        last_session=sess.last_session,
        board=sess.board,
        acceptance=sess.acceptance,
        loop=sess.loop,
        design=sess.design,
        spec=sess.spec,
        session_journal=g["session_journal"],
        session_manager=g["session_manager"],
        tool_catalog=lambda: g["_tool_catalog"],
        logger=logger,
        fns=types.SimpleNamespace(
            detect_probe=g["detect_probe"],
            suggest_server_args=g["suggest_server_args"],
            find_openocd_scripts=g["find_openocd_scripts"],
            flash_and_run=g["flash_and_run"],
            run_for_duration=g["run_for_duration"],
            capture_state=g["capture_state"],
            debug_until=g["debug_until"],
            hub_manager=g["hub_manager"],
        ),
        dispatch=lambda tool_name, tool_args: g["_dispatch_tool"](tool_name, tool_args),
        default_session=lambda: _resolve_session({}),
    )


# (_probe_selection moved to tools/session_tools.py)


@server.list_resources()
async def handle_list_resources():
    return _resources_prompts.list_resources()


@server.read_resource()
async def handle_read_resource(uri):
    return _resources_prompts.read_resource(uri, ctx=_make_context(_resolve_session({})))


@server.list_prompts()
async def handle_list_prompts():
    return _resources_prompts.list_prompts()


@server.get_prompt()
async def handle_get_prompt(name: str, arguments: dict[str, str] | None = None):
    return _resources_prompts.get_prompt(name, arguments)


def _build_tool_catalogs() -> list[Tool]:
    """Assemble the advertised surface and refresh both catalogs; returns the full advertised list."""
    global _tool_catalog, _base_catalog
    _tools = [
        # --- Step 4: Basic Control and Flashing ---
        # (start_debug_session .. set_adapter_speed moved to tools/session_tools.py)
        Tool(
            name="batch",
            description="Runs several tool calls in ONE round trip and returns ALL their full "
                        "results. Prefer batch_read when every step only reads (no approval "
                        "prompt). parallel=true runs steps for different sessions concurrently, "
                        "keeping each session's steps in order. ok is false if ANY step failed; "
                        "data.succeeded/data.failed count outcomes (count/total: steps run vs "
                        "requested). session applies to every step.",
            inputSchema={
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "description": "Ordered tool calls, each {tool, args}.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "tool": {"type": "string"},
                                "args": {"type": "object"}
                            },
                            "required": ["tool"]
                        }
                    },
                    "stop_on_error": {"type": "boolean", "description": "Stop at the first failing step (default false)."},
                    "parallel": {
                        "type": "boolean",
                        "description": "Run steps targeting different sessions concurrently while preserving order within each session (default false).",
                    },
                },
                "required": ["steps"]
            }
        ),
        Tool(
            name="batch_read",
            description="Like batch, but restricted to steps that only READ state — so it carries "
                        "readOnlyHint=true and skips the approval prompt that batch's destructive "
                        "annotation raises. Every step is checked up front with the same per-action "
                        "gate as call_read (e.g. debug_profile action='get' passes, action='set' is "
                        "refused before any step runs). Supports stop_on_error and parallel=true "
                        "across sessions.",
            inputSchema={
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "description": "Ordered read-only tool calls, each {tool, args}.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "tool": {"type": "string"},
                                "args": {"type": "object"}
                            },
                            "required": ["tool"]
                        }
                    },
                    "stop_on_error": {"type": "boolean", "description": "Stop at the first failing step (default false)."},
                    "parallel": {
                        "type": "boolean",
                        "description": "Run steps targeting different sessions concurrently while preserving order within each session (default false).",
                    },
                },
                "required": ["steps"]
            }
        ),
        Tool(
            name="call",
            description="Invoke ANY stm32-gdb-mcp tool by name — including one that is NOT in your "
                        "current tool list (compact mode and clients with tool-count limits hide some). "
                        "Use this to reach e.g. snapshot when it isn't directly listed: "
                        "call(tool='snapshot', args={'scope': 'full'}). Prefer call_read for reads. "
                        "Returns that tool's result.",
            inputSchema={
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "description": "Name of the tool to invoke."},
                    "args": {"type": "object", "description": "Arguments for that tool."}
                },
                "required": ["tool"]
            }
        ),
        Tool(
            name="call_read",
            description="Like call, but restricted to tools that only READ state — so it needs no "
                        "approval prompt where call, which can reach anything, does. Prefer it for "
                        "hidden read-only tools: call_read(tool='read_core_registers', args={}). "
                        "The gate is per-ACTION, not per-tool: a family's reading action goes "
                        "through even though the family also writes, so "
                        "call_read(tool='debug_profile', args={'action':'get'}) works while "
                        "action='set' does not. A refusal names the actions it would accept. "
                        "Refuses anything that writes; use call for those.",
            inputSchema={
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "description": "Name of the read-only tool to invoke."},
                    "args": {"type": "object", "description": "Arguments for that tool."}
                },
                "required": ["tool"]
            }
        ),
        # (tool_help moved to tools/meta_tools.py)
        # (recover_session .. check_session_health moved to tools/session_tools.py)
        # (build_firmware .. flash_firmware moved to tools/firmware_tools.py)
        # (reset_target moved to tools/execution_tools.py)
        # --- Step 5: Core Debug Interaction ---
        # (set_breakpoint .. delete_breakpoint moved to tools/breakpoint_tools.py)
        # (continue_execution .. capture_state moved to tools/execution_tools.py)
        # (flash_and_run moved to tools/firmware_tools.py)
        # (run_for_duration .. step moved to tools/execution_tools.py)
        # (read_variable .. get_write_audit_log moved to tools/memory_tools.py)
        # (get_gdb_events .. get_gdb_server_logs moved to tools/session_tools.py)
        # --- Step 6: Advanced Analysis ---
        # (read_call_stack .. resolve_address moved to tools/inspect_tools.py)
        # (read_fault_registers .. capture_debug_snapshot moved to tools/fault_tools.py)
        # (inspect_project moved to tools/config_tools.py)
        # (detect_rtos .. capture_rtos_snapshot moved to tools/rtos_tools.py)
        # (start_logging .. clear_logs moved to tools/logging_tools.py)
        # (capture_expressions .. compare_expressions_after_action moved to tools/memory_tools.py)
        # (set_watchpoint moved to tools/breakpoint_tools.py)
        # (load_svd .. decode_peripheral_register moved to tools/peripheral_tools.py)
        # (read_typed_memory .. write_typed_memory moved to tools/memory_tools.py)
        # (set_debug_profile .. validate_debug_config moved to tools/config_tools.py)
        # --- Step 7: Tracing ---
        # (track_variable moved to tools/memory_tools.py)
        # --- Phase 2: determinism (journal + replayable scenarios) ---
        # (get_session .. clear_session_journal moved to tools/meta_tools.py)
        # (list_sessions .. close_session moved to tools/session_tools.py)
        # (get_timeouts .. report_issue moved to tools/meta_tools.py)
        # (export_debug_report moved to tools/fault_tools.py)
        Tool(
            name="run_scenario",
            description="Replays a declarative scenario — a list of {tool, args[, expect, save, always_run]} steps — "
                        "deterministically and returns a per-step pass/fail report. Provide inline "
                        "'steps' or a 'path' to a YAML/JSON scenario file (e.g. exported via "
                        "session(action=get, view=scenario)).",
            inputSchema={
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "description": "Ordered steps, each {tool, args, expect?, save?, always_run?}.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "tool": {"type": "string"},
                                "args": {"type": "object"},
                                "expect": {"type": "object"},
                                "save": {"type": "object"},
                                "always_run": {"type": "boolean"}
                            },
                            "required": ["tool"]
                        }
                    },
                    "path": {"type": "string", "description": "Path to a YAML or JSON scenario file (alternative to inline steps)."},
                    "variables": {"type": "object", "description": "Optional ${VAR} substitution map merged with scenario variables."},
                    "stop_on_failure": {"type": "boolean", "description": "Stop at the first failing step (default true)."}
                }
            }
        ),
        # --- Tier 3: Execution control, symbol discovery, postmortem, timing ---
        # (run_to_line moved to tools/execution_tools.py)
        # (disassemble .. address_of moved to tools/inspect_tools.py)
        # (capture_coredump .. load_coredump moved to tools/fault_tools.py)
        # (verify_flash moved to tools/firmware_tools.py)
        # (read_cycle_counter moved to tools/memory_tools.py)
        # (setup_swo moved to tools/logging_tools.py)
        # (sample_pc moved to tools/memory_tools.py)
        # (import_netlist .. validate_board moved to tools/board_tools.py)
        # (load_acceptance .. acceptance_loop_status moved to tools/acceptance_tools.py)
        # (import_spec .. solve_timer moved to tools/design_tools.py)
        # (load_device_pack moved to tools/board_tools.py)
        # (run_pipeline moved to tools/pipeline_tools.py)
    ]
    # Assemble the advertised base list in the pinned TOOL_ORDER: inline schemas above
    # plus registry-provided ones (domain modules). Extraction order never changes the
    # advertised order; the golden surface snapshot test holds this constant.
    by_name = {tool.name: tool for tool in _tools}
    by_name.update({tool_name: spec.tool for tool_name, spec in _TOOL_REGISTRY.items()})
    missing = [n for n in _TOOL_ORDER if n not in by_name]
    assert not missing, f"tools in TOOL_ORDER with no schema (inline or registered): {missing}"
    _tools = [by_name[tool_name] for tool_name in _TOOL_ORDER]
    # Compact mode (default; STM32_GDB_MCP_COMPACT=0 disables it): expose only a small core so nothing gets
    # truncated under tight client tool-count caps. Every other tool is still reachable
    # via call(tool, args).
    advertised = _advertised_tools(_tools)
    _tool_catalog = {tool.name: tool for tool in advertised}
    # Every single tool, including the ones merged into families: argument checks
    # validate a family call against the schema of the action it selects.
    _base_catalog = {tool.name: tool for tool in _tools}
    return advertised


def _ensure_tool_catalogs() -> None:
    if not _base_catalog:
        _build_tool_catalogs()


@server.list_tools()
async def handle_list_tools() -> list[Tool]:
    advertised = _build_tool_catalogs()
    # Compact mode hides everything outside the debug loop. Design tools
    # (netlist, clocks, acceptance) stay unlisted unless STM32_GDB_MCP_DESIGN=1.
    # The catalog keeps the full surface so tool_help and call still work.
    return [t for t in advertised if _client_visible(t.name)]


# (_adapter_speed_khz moved to tools/session_tools.py)
# (_pipeline_stage_summary / _pipeline_next moved to tools/pipeline_tools.py)


def _dispatch_tool(name: str, arguments: dict | None) -> list[TextContent]:
    if arguments is None:
        arguments = {}

    # Resolve the per-target session; registered handlers get its objects via ToolContext.
    # The "default" session reads the module globals (back-compat).
    _sess = _resolve_session(arguments)
    if "session" in arguments:
        arguments = {k: v for k, v in arguments.items() if k != "session"}  # handlers don't see the selector

    try:
        # Action-dispatched families (including retired aliases): translate to the underlying tool.
        _fam = _family_spec(name)
        if _fam is not None:
            disc, mapping = _fam
            choice = arguments.get(disc)
            if choice not in mapping:
                return [content_error(
                    f"{name} requires '{disc}' to be one of {list(mapping)}.",
                    code="missing_argument",
                    suggested_next_actions=[f"call {name} with {disc}=<one of {list(mapping)}>"],
                )]
            forwarded = {k: v for k, v in arguments.items() if k != disc}
            forwarded["session"] = _sess.id  # preserve session across the internal hop
            return _dispatch_tool(mapping[choice], forwarded)

        # Registry-backed tools (domain modules under mcp_server/tools/).
        _spec_entry = _TOOL_REGISTRY.get(name)
        if _spec_entry is not None:
            return _spec_entry.handler(_make_context(_sess), arguments)

        # (tool_help moved to tools/meta_tools.py)
        # (start_debug_session .. check_session_health moved to tools/session_tools.py)
        # (build_firmware .. flash_firmware moved to tools/firmware_tools.py)
        # (reset_target .. capture_state moved to tools/execution_tools.py)
        # (flash_and_run moved to tools/firmware_tools.py)
        # (run_for_duration .. step moved to tools/execution_tools.py)
        # (get_gdb_events .. get_gdb_server_logs moved to tools/session_tools.py)
        # (get_session .. clear_session_journal moved to tools/meta_tools.py)
        # (list_sessions .. close_session moved to tools/session_tools.py)
        # (get_timeouts .. report_issue moved to tools/meta_tools.py)
        # (run_to_line moved to tools/execution_tools.py)
        # (verify_flash moved to tools/firmware_tools.py)
        # (import_netlist .. validate_board moved to tools/board_tools.py)
        # (load_acceptance .. acceptance_loop_status moved to tools/acceptance_tools.py)
        # (import_spec .. solve_timer moved to tools/design_tools.py)
        # (load_device_pack moved to tools/board_tools.py)
        # (run_pipeline moved to tools/pipeline_tools.py)
        hint = _RENAMED_TOOLS.get(name)
        msg = f"Unknown tool: {name}." + (f" It was renamed — use {hint}." if hint
                                          else " Reach any tool via call(tool=..., args=...).")
        return [content_error(msg, code="unknown_tool",
                              suggested_next_actions=["call"])]

    except KeyError as e:
        # A handler indexed a required argument that the caller omitted.
        return [content_error(
            f"Missing required argument: {e}. Provide it and retry.",
            code="missing_argument",
        )]
    except Exception as e:
        classification = classify_error(str(e))
        message = str(e)
        if classification.get("hint"):
            message = f"{message} — {classification['hint']}"
        return [content_error(
            message,
            code=classification["code"],
            raw_response={"retryable": classification["retryable"]},
            suggested_next_actions=classification["suggested_next_actions"],
        )]


def _with_forwarded_session(outer: dict, inner_args):
    """Carry a dispatcher's ``session`` selector into the step it forwards to.

    call/call_read/batch/run_scenario all advertise ``session`` — the pinned tool
    surface lists it and the server instructions tell agents to pass it to any
    tool — but they forwarded only ``args``, so every step silently ran against
    the "default" session. On a multi-board rig that sends reads to the wrong
    board and, worse, ``batch(session="rackB", steps=[flash_firmware...])`` to the
    wrong board's flash.

    A step that names its own session wins; nothing is injected when the outer
    call did not select one.
    """
    session = outer.get("session")
    if not session or not isinstance(inner_args, dict) or "session" in inner_args:
        return inner_args
    return {**inner_args, "session": session}


# Meta tools that operate on the journal itself are not journaled (avoids noise/recursion).
_JOURNAL_SKIP = {"get_session", "clear_session_journal"}


def _read_only_refusal_detail(inner: object, inner_args: object, *, missing_msg: str) -> str:
    readable = _read_only_actions(inner, inner_args)
    arg_hint = _read_only_arg_hint(inner, inner_args)
    if inner is None:
        return missing_msg
    if arg_hint:
        # An argument-guarded tool IS read-only in another form. Saying only "not a
        # read-only tool" would be false and would hide the form that works -- and in
        # compact mode, where the tool is hidden, call_read/batch_read is the route to it.
        return arg_hint
    fam = _family_spec(inner) if isinstance(inner, str) else None
    if readable and fam is not None:
        return (f"'{inner}' is read-only only for "
                f"{fam[0]}={'|'.join(readable)}; this call is not.")
    return f"'{inner}' is not a read-only tool."


# validate_input=False: the SDK's check answered with a protocol error outside the
# envelope and never looked at argument names; check_arguments below replaces it.
# SDKs older than the keyword (the 1.7 floor) do not validate input at all.
_CALL_TOOL_OPTIONS = (
    {"validate_input": False} if "validate_input" in inspect.signature(Server.call_tool).parameters else {}
)


@server.call_tool(**_CALL_TOOL_OPTIONS)
async def handle_call_tool(name: str, arguments: dict | None) -> CallToolResult:
    if arguments is None:
        arguments = {}
    # Bound before any dispatch so worker threads (asyncio.to_thread copies the
    # context) and re-entered inner calls report against the same request.
    reporter = _progress.install_for_request(server)

    # Every result leaves through _fit_content: one oversized answer (a journal,
    # a full snapshot, a log dump) must not flood the agent's context.
    if name == "run_scenario":
        return call_tool_result(_fit_content(await _run_scenario(arguments)))

    if name == "batch":
        return call_tool_result(_fit_content(await _run_batch(arguments, read_only=False)))

    if name == "batch_read":
        return call_tool_result(_fit_content(await _run_batch(arguments, read_only=True)))

    if name in ("call", "call_read"):
        # `args` is forwarded as the inner tool's whole argument mapping, so a
        # non-object here reached `arguments.get("session")` on a str/list and
        # raised AttributeError OUT of handle_call_tool -- a protocol-level crash
        # where every other bad input gets a structured envelope. Checked once for
        # both dispatchers, before either looks at anything else.
        forwarded = arguments.get("args", {})
        if forwarded is not None and not isinstance(forwarded, dict):
            return call_tool_result([content_error(
                f"{name} needs 'args' to be an object mapping the inner tool's arguments, "
                f"got {type(forwarded).__name__}. Example: "
                f"{name}(tool=\"read_memory\", args={{\"address\": \"0x20000000\", \"length\": 4}}).",
                code="invalid_arguments",
                suggested_next_actions=["tool_help"])])

    if name == "call":
        inner = arguments.get("tool")
        if inner in (None, "call", "call_read", "batch", "batch_read"):
            return call_tool_result([content_error(
                "call needs a 'tool' name (not call/call_read/batch/batch_read).", code="invalid_call")])
        return await handle_call_tool(inner, _with_forwarded_session(arguments, arguments.get("args", {})))

    if name == "call_read":
        inner = arguments.get("tool")
        # Judge the ACTION, not just the tool name: debug_profile(action=get) reads
        # and debug_profile(action=set) writes. Refusing both taught agents to fall
        # back to `call` -- the approval-prompting path -- for pure reads, which
        # inverts the whole point of call_read. Unknown/missing action => refused.
        inner_args = arguments.get("args")
        if _read_only_dispatch_target(inner, inner_args) is None:
            detail = _read_only_refusal_detail(inner, inner_args, missing_msg="call_read needs a 'tool' name.")
            return call_tool_result([content_error(
                f"{detail} call_read only forwards to tools that read state; "
                f"use call(tool=..., args=...) for anything that writes.",
                code="not_read_only",
                suggested_next_actions=["call", "tool_help"])])
        return await handle_call_tool(inner, _with_forwarded_session(arguments, inner_args or {}))

    _ensure_tool_catalogs()
    check = _check_arguments(name, arguments, catalog=_tool_catalog, base_catalog=_base_catalog)

    sid = arguments.get("session") or "default"
    if sid != "default" and check.error is None:
        session_manager.get(sid)  # create on the loop thread (race-free) before threading out
    lock = _lock_for_session(sid)
    start = time.monotonic()

    def _locked_dispatch():
        # Hold the per-session lock for the whole blocking dispatch so concurrent calls to the
        # same session can't interleave on its single GDB pipe. Waiting happens on this worker
        # thread, so the event loop keeps servicing other sessions and protocol messages.
        with lock:
            return _dispatch_tool(name, arguments)

    # GDB dispatch is synchronous and blocking (pipe IO, TCP port polling, multi-second waits
    # like run_and_wait/verify_flash); run it off the event loop so the loop stays responsive.
    if check.error is not None:
        result = check.error  # nothing ran; still journaled below as friction evidence
    else:
        async with _progress.heartbeat_while(reporter, name):
            result = _with_warnings(await asyncio.to_thread(_locked_dispatch), check.warnings)
    duration_ms = round((time.monotonic() - start) * 1000, 1)
    await asyncio.to_thread(_report_hub_sessions)

    # Prune the closed session's lock so _session_locks doesn't grow forever. Safe here:
    # this runs on the event-loop thread (the only thread that touches the dict) and only
    # after the dispatch above released the lock. The "default" lock is kept — that session
    # object is never removed, only stopped.
    if name == "close_session":
        closed_sid = arguments.get("session_id")
        if closed_sid and closed_sid != "default" and closed_sid not in session_manager.sessions:
            _session_locks.pop(closed_sid, None)

    if name not in _JOURNAL_SKIP:
        try:
            payload = json.loads(result[0].text)
            ok = payload.get("ok")
            err_obj = payload.get("error") if not ok else None
            session_journal.record(
                name,
                arguments,
                ok=ok,
                summary=step_summary(payload),
                error=err_obj,
                duration_ms=duration_ms,
                snapshot=extract_stable_assertions(name, arguments, payload) if ok else None,
            )
            flight_recorder.record(
                run_id=session_journal.run_id,
                tool=name,
                arguments=arguments,
                ok=bool(ok),
                error=err_obj,
                duration_ms=duration_ms,
            )
            logger.info("[%s] %s ok=%s %sms", session_journal.run_id, name, ok, duration_ms)
        except (ValueError, IndexError, AttributeError):
            pass

    return call_tool_result(_fit_content(result))


def _step_entry(tool: str, ok: bool, payload: dict) -> dict:
    entry = {"tool": tool, "ok": ok, "data": payload.get("data"), "error": payload.get("error")}
    if payload.get("truncated"):
        # The step was trimmed on its own; keep the handle that pages it back.
        entry["truncated"] = payload["truncated"]
    return entry


async def _run_batch(arguments: dict, *, read_only: bool = False) -> list[TextContent]:
    """Execute several tool calls in one round trip, returning all full results."""
    caller = "batch_read" if read_only else "batch"
    raw_steps = arguments.get("steps")
    if raw_steps is None:
        steps: list[dict] = []
    elif isinstance(raw_steps, list):
        steps = raw_steps
    else:
        return [content_error(
            f"{caller} needs 'steps' to be an array of {{tool, args}} objects, got {type(raw_steps).__name__}.",
            code="invalid_arguments",
            suggested_next_actions=["tool_help"],
        )]

    stop_on_error = arguments.get("stop_on_error", False)
    if not isinstance(stop_on_error, bool):
        return [content_error(
            f"{caller} needs 'stop_on_error' to be a boolean, got {type(stop_on_error).__name__}.",
            code="invalid_argument",
        )]
    parallel = arguments.get("parallel", False)
    if not isinstance(parallel, bool):
        return [content_error(
            f"{caller} needs 'parallel' to be a boolean, got {type(parallel).__name__}.",
            code="invalid_argument",
        )]

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            return [content_error(
                f"{caller} step {idx} must be an object {{tool, args}}, got {type(step).__name__}.",
                code="invalid_arguments",
                suggested_next_actions=["tool_help"],
            )]
        step_args = step.get("args", {})
        if step_args is not None and not isinstance(step_args, dict):
            return [content_error(
                f"{caller} step {idx} needs 'args' to be an object, got {type(step_args).__name__}.",
                code="invalid_arguments",
                suggested_next_actions=["tool_help"],
            )]
        if not isinstance(step.get("tool"), str) or not step["tool"].strip():
            return [content_error(
                f"{caller} step {idx} needs a non-empty 'tool' string.",
                code="invalid_arguments",
                suggested_next_actions=["tool_help"],
            )]

    # Fail closed BEFORE running step 0: a batch_read containing a write at step N
    # must execute zero steps rather than half-running and refusing mid-way.
    if read_only:
        for idx, step in enumerate(steps):
            inner = step["tool"]
            inner_args = step.get("args") or {}
            if _read_only_dispatch_target(inner, inner_args) is None:
                detail = _read_only_refusal_detail(
                    inner, inner_args, missing_msg=f"step {idx} needs a 'tool' name."
                )
                return [content_error(
                    f"step {idx}: {detail} batch_read only runs tools that read state; "
                    f"use batch(steps=...) for sequences that write.",
                    code="not_read_only",
                    suggested_next_actions=["batch", "call", "tool_help"],
                )]

    results: list[dict] = []
    next_actions: list[str] = []

    def _collect_actions(suggested) -> None:
        for action in suggested or []:
            if action not in next_actions:
                next_actions.append(action)

    by_session: dict[str, list[int]] = {}
    if parallel and len(steps) > 1:
        for idx, step in enumerate(steps):
            eff = _with_forwarded_session(arguments, step.get("args") or {})
            sid = (eff.get("session") if isinstance(eff, dict) else None) or "default"
            by_session.setdefault(sid, []).append(idx)

    if parallel and len(by_session) > 1:
        slot_results: dict[int, tuple[dict, list[str]]] = {}
        abort = False

        async def _run_session_queue(indices: list[int]) -> None:
            nonlocal abort
            for idx in indices:
                if stop_on_error and abort:
                    break
                step = steps[idx]
                args = _with_forwarded_session(arguments, step.get("args") or {})
                payload = json.loads((await handle_call_tool(step["tool"], args))[0].text)
                ok = bool(payload.get("ok"))
                slot_results[idx] = (
                    _step_entry(step["tool"], ok, payload),
                    list(payload.get("suggested_next_actions") or []) if not ok else [],
                )
                if not ok and stop_on_error:
                    abort = True
                    break

        await asyncio.gather(*(_run_session_queue(idxs) for idxs in by_session.values()))
        for idx in sorted(slot_results):
            entry, suggested = slot_results[idx]
            results.append(entry)
            if not entry["ok"]:
                _collect_actions(suggested)
    else:
        for idx, step in enumerate(steps):
            _progress.report_progress(f"{caller} step {idx + 1}/{len(steps)}: {step['tool']}",
                                      progress=idx, total=len(steps))
            args = _with_forwarded_session(arguments, step.get("args") or {})
            payload = json.loads((await handle_call_tool(step["tool"], args))[0].text)
            ok = bool(payload.get("ok"))
            results.append(_step_entry(step["tool"], ok, payload))
            if not ok:
                _collect_actions(payload.get("suggested_next_actions"))
            if stop_on_error and not ok:
                break

    failed = [r for r in results if not r["ok"]]
    data = {
        # count = steps executed, total = steps requested (they differ under
        # stop_on_error); neither counts successes, so add the two that do.
        "results": results,
        "count": len(results),
        "total": len(steps),
        "succeeded": len(results) - len(failed),
        "failed": len(failed),
    }
    if parallel:
        data["parallel"] = True
    if not failed:
        return [content_success(data)]

    # Every failing step used to repeat the same ~250-char remediation verbatim.
    # When they are identical, say it once at the top and leave the codes per step.
    messages = {r["error"]["message"] for r in failed if isinstance(r.get("error"), dict)}
    shared = messages.pop() if len(messages) == 1 else None
    if shared and len(failed) > 1:
        for r in failed:
            r["error"] = {**r["error"], "message": "(see the batch error above)"}

    summary = f"{len(failed)} of {len(results)} batch steps failed"
    return [content_error(
        f"{summary}: {shared}" if shared else summary,
        code="batch_step_failed",
        data=data,
        suggested_next_actions=next_actions[:4],
    )]


async def _run_scenario(arguments: dict) -> list[TextContent]:
    steps = arguments.get("steps")
    file_vars: dict[str, Any] = {}
    if not steps and arguments.get("path"):
        doc = load_scenario_document(arguments["path"])
        steps = doc.get("steps")
        if isinstance(doc.get("variables"), dict):
            file_vars = dict(doc["variables"])
    if not steps:
        return [content_error("run_scenario needs 'steps' or a 'path' to a scenario file.", code="invalid_scenario")]

    merged_vars = {**file_vars, **(arguments.get("variables") or {})}

    async def run_step(tool, args):
        if tool == "run_scenario":
            return {"ok": False, "error": {"code": "invalid_scenario", "message": "Nested run_scenario steps are not allowed."}}
        res = await handle_call_tool(tool, _with_forwarded_session(arguments, args))
        content = res.content if hasattr(res, "content") else res
        return json.loads(content[0].text)

    report = await replay_scenario(
        steps,
        run_step,
        stop_on_failure=arguments.get("stop_on_failure", True),
        variables=merged_vars or None,
    )
    if not report.get("ok"):
        # The same contract as batch: the envelope is what a caller reliably
        # checks, so a replay whose steps failed must not read as a pass.
        failed = report["total"] - report["passed"]
        return [content_error(
            f"{failed} of {report['total']} scenario steps failed",
            code="scenario_step_failed",
            data=report,
            suggested_next_actions=["get_session", "check_session_health"],
        )]
    return [content_success(report)]


async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def cli_main():
    asyncio.run(main())


if __name__ == "__main__":
    cli_main()
