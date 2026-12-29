from __future__ import annotations

import json
import re
from copy import deepcopy

from mcp.types import Tool, ToolAnnotations

from .env_flags import compact_mode_enabled, design_mode_enabled  # noqa: F401 - re-exported

RENAMED_TOOLS = {
    **{
        f"{action}_{channel}_log{suffix}": f'{action}_log{suffix}(channel="{channel}")'
        for channel in ("rtt", "swo", "uart")
        for action, suffix in (("start", "ging"), ("stop", "ging"), ("get", "s"), ("clear", "s"))
    },
    "step_over": 'step(kind="over")',
    "step_into": 'step(kind="into")',
    "step_out": 'step(kind="out")',
    "step_instruction": 'step(kind="instruction")',
    "read_current_task": 'read_freertos(what="current_task")',
    "read_freertos_tasks": 'read_freertos(what="tasks")',
    "read_freertos_task_lists": 'read_freertos(what="task_lists")',
    "read_freertos_queue": 'read_freertos(what="queue", handle=...)',
    "read_freertos_mutex": 'read_freertos(what="mutex", handle=...)',
    "read_freertos_heap": 'read_freertos(what="heap")',
    "start_variable_tracking": 'track_variable(action="start")',
    "stop_variable_tracking": 'track_variable(action="stop")',
    "get_tracked_data": 'track_variable(action="get")',
    "get_session_journal": 'get_session(view="journal")',
    "get_session_timeline": 'get_session(view="timeline")',
    "get_session_metrics": 'get_session(view="metrics")',
    "detect_rtos": 'read_freertos(what="detect")',
}


CORE_TOOLS = {
    "detect_probe", "session", "self_check", "debug_profile",
    "build_firmware", "flash_and_run",
    "reset_target", "execution", "breakpoint",
    "debug_until", "capture_state",
    "read_memory", "write_memory", "read_variable",
    "reconstruct_fault_context",
    "logging", "serial", "read_peripheral_register",
    "batch", "batch_read", "call", "call_read", "tool_help",
    # Compact mode hides most of the surface, which is itself the leading
    # explanation for "the tool I want is missing" -- so the one tool that reports
    # both the running build AND compact_mode has to survive compact mode.
    "mcp_info",
    # The only tool that can cut target power -- the documented cure for a wedged
    # probe, and useless if compact mode hides it exactly when things go wrong.
    "hub",
    # Project discovery and FreeRTOS inspection have no overlapping compact sibling.
    "inspect_project", "read_freertos",
}


# Spec-to-silicon tools (netlist, clock/timer solvers, framework render, acceptance).
# A debug session does not need them in the tool list. They stay callable through
# `call` either way; listing them requires STM32_GDB_MCP_DESIGN=1.
DESIGN_TOOLS = {
    "import_netlist", "describe_board", "validate_board", "load_device_pack",
    "load_acceptance", "run_acceptance", "describe_acceptance",
    "start_acceptance_loop", "run_acceptance_iteration", "acceptance_loop_status",
    "import_spec", "design_framework", "describe_framework", "render_framework",
    "synthesize_acceptance", "solve_clock_tree", "solve_timer", "run_pipeline",
}


# Action-dispatched families: {name: (discriminator, {choice: tool}, summary, arg_help)}.
#
# CONTRACT for arg_help, enforced by test_merged_family_arg_help_names_real_arguments:
# a "choice(...)" group lists that action's REAL argument names — required ones
# first, optional ones inside [brackets]. Prose belongs outside the parentheses.
# These strings are how the model learns to call a family, and when they named
# arguments that did not exist ("watch(expression)" when the schema wants
# location+access_type) every such call was rejected and had to be retried.
MERGED = {
    "session": ("action",
        {"start": "start_debug_session", "stop": "stop_debug_session", "recover": "recover_session",
         "get": "get_session", "list": "list_sessions", "close": "close_session",
         "clear_journal": "clear_session_journal", "simulate": "simulate_renode"},
        "Debug session lifecycle and inspection. Use detect_probe before action=start and self_check right after; prefer flash_and_run for one-call bring-up.",
        "action=start([server_type,server_args,speed_khz,probe,serial,hub_channel,usb_location,platform,firmware]) | "
        "stop([stop_adopted]) | recover([deep,escalate]) | get([view,limit,output_path,name]) | list | "
        "close(session_id[,stop_adopted]) | clear_journal | simulate(command[,timeout_sec])."),
    "execution": ("action",
        {"continue": "continue_execution", "halt": "halt_execution", "run_and_wait": "run_and_wait",
         "run_for_duration": "run_for_duration", "step": "step",
         "run_to_line": "run_to_line", "wait_for_stop": "wait_for_stop"},
        "Target execution control. Prefer debug_until for one-call breakpoint+run+backtrace, or flash_and_run after rebuilding.",
        "action=continue | halt | run_and_wait([timeout_sec]) | "
        "run_for_duration(duration_sec[,sample,capture,resume_after,then]) | step([kind,over,locals]) | "
        "run_to_line(location) | wait_for_stop([timeout_sec]). step kind=over|into|out|instruction."),
    "logging": ("action",
        {"start": "start_logging", "stop": "stop_logging", "get": "get_logs", "clear": "clear_logs"},
        "Passive firmware log capture (rtt|swo|uart). Prefer serial for interactive AT or binary request-response frames.",
        "action=start(channel[,port,baudrate,command,args,file,timeout]) | stop(channel) | "
        "get(channel[,limit,since_index,clear]) | clear(channel)."),
    "target_config": ("action",
        {"set_speed": "set_adapter_speed", "freeze": "configure_debug_freeze", "setup_swo": "setup_swo"},
        "Low-frequency SWD/target hardware tuning: adapter clock, DBGMCU peripheral freeze, and SWO/ITM setup.",
        "action=set_speed(khz) | freeze(peripherals[,family,apply]) | "
        "setup_swo(hclk_hz[,swo_hz,port,output,tpiu_name,apply_openocd])."),
    "serial": ("action",
        {"ports": "list_serial_ports", "open": "open_serial_port", "close": "close_serial_port",
         "exchange": "serial_exchange", "send": "serial_send", "read": "serial_read"},
        "Interactive serial / RS-485 / BLE-UART frame exchange and monitoring. Prefer logging(channel=uart) for passive one-way log streams.",
        "action=ports | open([name,port,baudrate,framing,idle_gap_ms,dtr,rts]) | close([name,all]) | "
        "exchange([name,port,baudrate,framing,idle_gap_ms,dtr,rts,tx_text,tx_hex,append,"
        "rx_mode,timeout_ms,expected_len,until,expect,expect_hex,flush_rx]) | "
        "send([name,tx_text,tx_hex,append]) | read([name,limit,since_index,clear,wait_ms])."),
    "breakpoint": ("action",
        {"set": "set_breakpoint", "delete": "delete_breakpoint", "list": "list_breakpoints", "watch": "set_watchpoint"},
        "Persistent/conditional breakpoint and watchpoint management. Prefer debug_until for a one-shot breakpoint-and-run repro.",
        "action=set([location,breakpoints,condition,temporary,ignore_count]) | "
        "delete([breakpoint_id,breakpoint_ids,all]) | list | watch(location,access_type). "
        "access_type=r|w|a."),
    "flash": ("action",
        {"program": "flash_firmware", "erase": "flash_erase", "verify": "verify_flash",
         "load_symbols": "load_symbols"},
        "Flash programming, erase, verification, and symbol loading. Prefer flash_and_run for one-call build+flash+run-to-main.",
        "action=program(file_path[,address,symbols,reset_run]) | erase(address,length[,sector_size_bytes,verify]) | "
        "verify(file_path[,include_writable]) | load_symbols([elf_path])."),
    "svd": ("action",
        {"load": "load_svd", "decode": "decode_peripheral_register"},
        "SVD loading and peripheral register decoding. Prefer read_peripheral_register for everyday named register reads (it auto-discovers SVD).",
        "action=load([filepath,mcu]) | decode([peripheral,register,registers])."),
    "expressions": ("action",
        {"assert": "assert_expressions", "capture": "capture_expressions", "compare": "compare_expressions_after_action"},
        "Batch C/GDB expression assertions and before/after comparisons. Prefer read_variable for one variable or time-series sampling.",
        "action=assert(assertions) | capture([expressions,table]) | compare(expressions,action)."),
    "coredump": ("action",
        {"capture": "capture_coredump", "load": "load_coredump"},
        "Core-dump capture / load.",
        "action=capture(path) | load(path)."),
    "timeouts": ("action",
        {"get": "get_timeouts", "set": "set_timeouts"},
        "GDB operation timeouts.",
        "action=get | set(overrides)."),
    "debug_profile": ("action",
        {"get": "get_debug_profile", "set": "set_debug_profile",
         "load": "load_debug_config", "save": "save_debug_config", "validate": "validate_debug_config"},
        "Active debug profile and YAML debug-config files (mcu/elf/svd/probe/build/hub).",
        "action=get | set([mcu,elf_path,svd_path,board,probe,server_type,server_args,project_root,hub,build,notes,merge]) | "
        "load(path) | save(path,config) | validate(config). "
        "Nested blocks replace by default; pass merge=true to deep-merge."),
    "read_registers": ("what",
        {"core": "read_core_registers", "fault": "read_fault_registers", "cycle": "read_cycle_counter"},
        "Read CPU register groups.",
        "what=core([include_raw]) | fault | cycle([enable])."),
    "inspect_symbol": ("what",
        {"size": "sizeof", "type": "lookup_type", "address": "address_of",
         "resolve": "resolve_address", "functions": "list_functions", "variables": "list_variables"},
        "ELF symbol and type metadata introspection. Prefer read_variable or read_memory to inspect live target values.",
        "what=size(expr) | type(expr) | address(symbol) | resolve(expr) | functions([regex]) | variables([regex])."),
    "write_guard": ("action",
        {"policy": "set_write_policy", "audit": "get_write_audit_log"},
        "Memory-write guardrail.",
        "action=policy([mode,add_allow,add_protected]) | audit([limit]). mode=enforce|dry_run."),
    "snapshot": ("scope",
        {"full": "capture_debug_snapshot", "rtos": "capture_rtos_snapshot"},
        "Full exportable diagnostic snapshot (including optional logs/project/RTOS). Prefer capture_state for fast halted PC/stack/locals triage.",
        "scope=full([include_project,include_rtos,include_logs,log_limit,project_root]) | rtos."),
    "frame": ("action",
        {"backtrace": "read_call_stack", "select": "select_frame", "source": "list_source", "variables": "read_frame_variables"},
        "Call stack backtrace, frame navigation, and per-frame source/locals. Prefer capture_state for fast innermost-frame triage.",
        "action=backtrace([include_raw]) | select(level) | source([location,count]) | variables([level,include_raw])."),
    "session_diagnostics": ("what",
        {"health": "check_session_health", "events": "get_gdb_events", "server_logs": "get_gdb_server_logs"},
        "Session/transport diagnostics.",
        "what=health([reconnect]) | events | server_logs."),
    "hub": ("action",
        {"describe": "describe_hub", "power": "set_hub_power", "data": "set_hub_data",
         "cycle": "power_cycle_target", "measure": "measure_hub_channel",
         "discover": "discover_hub_map", "dashboard": "hub_dashboard"},
        "Programmable USB hub: per-port power, USB2 data lines, cold boot, and V/I sampling. Prefer reset_target(strategy='cold') for a self-confirming cold reboot with automatic GDB reconnect.",
        "action=describe | power(state[,channel,channels,confirm]) | "
        "data(state[,channel,channels,exclusive,confirm]) | "
        "cycle([channel,channels,off_ms,settle_ms,confirm]) | "
        "measure([channel,duration_sec,interval_sec,all_channels]) | "
        "discover([apply,force,settle_sec]) | dashboard([state,port,interval_sec,open_browser]). "
        "state=on|off; power/data/cycle require confirm=true while THIS session's own GDB server is live "
        "(local mode checks only the calling session; reset_target(strategy=cold) and session(action=recover) are "
        "the one deliberate self-confirming exception). hub(action=data, exclusive=true) isolates the rack."),
}

# Retired family names kept as dispatch-only aliases so existing callers/scripts
# never break. Not advertised in list_tools().
LEGACY_FAMILIES: dict[str, tuple[str, dict[str, str]]] = {
    "debug_config": ("action", {
        "load": "load_debug_config",
        "save": "save_debug_config",
        "validate": "validate_debug_config",
    }),
    "typed_memory": ("action", {
        "read": "read_typed_memory",
        "write": "write_typed_memory",
    }),
}


def family_spec(name: str) -> tuple[str, dict[str, str]] | None:
    """(discriminator, choice->tool mapping) for any advertised or retired family."""
    entry = MERGED.get(name)
    if entry is not None:
        return entry[0], entry[1]
    return LEGACY_FAMILIES.get(name)


MERGED_AWAY = (
    {old for _, mapping, *_ in MERGED.values() for old in mapping.values()}
    | {"detect_rtos", "read_typed_memory", "write_typed_memory"}
)

_CANONICAL_ACTION_MAP: dict[str, tuple[str, str, str]] = {
    old: (family, disc, choice)
    for family, (disc, mapping, *_rest) in MERGED.items()
    for choice, old in mapping.items()
}
_CANONICAL_ACTION_MAP["detect_rtos"] = ("read_freertos", "what", "detect")


_LEGACY_TOOL_REPLACEMENTS: dict[str, str] = {
    "debug_config": "debug_profile",
    "read_typed_memory": "read_memory",
    "write_typed_memory": "write_memory",
}


def canonicalize_suggested_action(action: str) -> str:
    """Rewrite merged-away legacy tool names in suggested_next_actions to their advertised family form."""
    if not isinstance(action, str):
        return action
    text = action.strip()
    if not text:
        return action
    if "(" in text and text.endswith(")"):
        name, rest = text.split("(", 1)
        name = name.strip()
        args = rest[:-1].strip()
    else:
        name = text
        args = ""
    if name in _LEGACY_TOOL_REPLACEMENTS:
        replacement = _LEGACY_TOOL_REPLACEMENTS[name]
        return f"{replacement}({args})" if args else replacement
    target = _CANONICAL_ACTION_MAP.get(name)
    if target is None:
        return action
    family, disc, choice = target
    if args:
        return f"{family}({disc}={choice}, {args})"
    return f"{family}({disc}={choice})"


# Dispatchers defined inline in server.py rather than through the registry.
_INLINE_TOOL_NAMES = frozenset({"batch", "batch_read", "call", "call_read", "run_scenario"})
_CALL_EXPR = re.compile(r"^([a-z][a-z0-9_]*)(?:\((.*)\))?$", re.DOTALL)


def known_tool_names() -> set[str]:
    """Every name ``call`` can dispatch: registered singles, families, inline dispatchers."""
    from .tools.registry import REGISTRY  # lazy: the tools package imports this module

    return set(REGISTRY) | set(MERGED) | set(LEGACY_FAMILIES) | set(_INLINE_TOOL_NAMES)


def _split_top_level(text: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def _literal(value: str) -> object:
    """``true``/``false``/``null``/numbers as JSON values; anything else stays a string."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    lowered = value.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if lowered in ("null", "none"):
        return None
    if re.fullmatch(r"-?(0x[0-9a-fA-F]+|\d+)", value):
        return int(value, 0)
    return value


def _parse_simple_args(text: str) -> dict[str, object] | None:
    """``"action=load, enable=false"`` -> ``{"action": "load", "enable": False}``; None if not k=v pairs."""
    args: dict[str, object] = {}
    for part in _split_top_level(text):
        key, sep, value = part.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            return None
        args[key] = _literal(value.strip())
    return args


def tool_ref(expr: str) -> str:
    """How an agent on THIS surface should write the call ``expr``.

    Legacy names become their family form first. A tool the client can see is
    returned as-is; a tool compact mode hides is wrapped in ``call_read`` (when
    the call only reads) or ``call`` -- many clients refuse to send a tool name
    that is not in their list, so ``snapshot(scope=rtos)`` is not something a
    compact-mode agent can actually do, while
    ``call_read(tool="snapshot", args={"scope": "rtos"})`` is.

    Anything that is not a ``name`` / ``name(args)`` expression naming a real
    tool (prose such as "halt the core") is returned unchanged.
    """
    if not isinstance(expr, str):
        return expr
    canon = canonicalize_suggested_action(expr)
    match = _CALL_EXPR.match(canon.strip())
    if not match:
        return canon
    name, args_text = match.group(1), (match.group(2) or "").strip()
    if name in MERGED_AWAY or name not in known_tool_names() or client_visible(name):
        return canon
    args = _parse_simple_args(args_text) if args_text else {}
    wrapper = "call_read" if read_only_dispatch_target(name, args or {}) is not None else "call"
    if args is None:
        return f'{wrapper}(tool="{name}", args={{{args_text}}})'
    if not args:
        return f'{wrapper}(tool="{name}")'
    rendered = ", ".join(f'"{key}": {json.dumps(value)}' for key, value in args.items())
    return f'{wrapper}(tool="{name}", args={{{rendered}}})'


_PLACEHOLDER = re.compile(r"\.\.\.|^<.*>$|^[A-Z]$")


def _concrete(value: object) -> bool:
    if isinstance(value, str):
        return not _PLACEHOLDER.search(value.strip())
    if isinstance(value, list):
        return all(_concrete(v) for v in value)
    if isinstance(value, dict):
        return all(_concrete(v) for v in value.values())
    return True


def _required_args(name: str, args: dict) -> list[str] | None:
    """Required arguments of ``name`` as called with ``args``; None if the call cannot resolve."""
    from .tools.registry import REGISTRY  # lazy: the tools package imports this module

    if name in MERGED:
        discriminator, mapping, *_ = MERGED[name]
        disc = args.get(discriminator)
        target = mapping.get(disc) if isinstance(disc, str) else None
        if target is None:
            return None
        spec = REGISTRY.get(target)
        required = list(spec.tool.inputSchema.get("required") or []) if spec else []
        return [*required, discriminator]
    spec = REGISTRY.get(name)
    return list(spec.tool.inputSchema.get("required") or []) if spec else None


def structured_call(expr: str) -> dict | None:
    """``{"tool", "args"}`` an agent or orchestrator can send as-is, or None.

    Only for a suggestion that names a real tool and supplies every required
    argument with a concrete value -- ``read_memory(address=..., length=4)`` or a
    bare family name is guidance, not a call, and is left to the string form.
    A tool this surface hides is wrapped in call_read/call, exactly like
    :func:`tool_ref`, so the structured form never names an unsendable tool.
    """
    if not isinstance(expr, str):
        return None
    canon = canonicalize_suggested_action(expr)
    match = _CALL_EXPR.match(canon.strip())
    if not match:
        return None
    name, args_text = match.group(1), (match.group(2) or "").strip()
    if name in _INLINE_TOOL_NAMES or name in MERGED_AWAY or name not in known_tool_names():
        return None
    args = _parse_simple_args(args_text) if args_text else {}
    if args is None or not _concrete(args):
        return None
    required = _required_args(name, args)
    if required is None or any(key not in args for key in required):
        return None
    if client_visible(name):
        return {"tool": name, "args": args}
    wrapper = "call_read" if read_only_dispatch_target(name, args) is not None else "call"
    return {"tool": wrapper, "args": {"tool": name, "args": args}}


# A legacy name in prose: not part of a longer identifier, not a quoted tool-name
# literal (call(tool='start_debug_session') still dispatches and is left alone),
# not an attribute/path segment, not already a discriminator value
# (execution(action=run_and_wait), action=continue|halt|run_and_wait). Underscore-free legacy names ("step", "sizeof")
# are ordinary words too often to rewrite blindly, so only names with "_" qualify.
_LEGACY_IN_TEXT = re.compile(
    r"(?<![\w'\"./=|-])("
    + "|".join(sorted((re.escape(n) for n in _CANONICAL_ACTION_MAP if "_" in n), key=len, reverse=True))
    + r")(\(([^()]*)\))?(?![\w'\"|=])"
)


def canonicalize_text(text: str) -> str:
    """Rewrite legacy tool names inside an agent-facing message to their family form.

    ``suggested_next_actions`` were already canonical, but the message beside them
    still said ``start_debug_session`` / ``recover_session`` / ``halt_execution``,
    so one envelope taught two names for the same operation.
    """
    if not isinstance(text, str) or not text:
        return text

    def _sub(match: re.Match) -> str:
        name, call, inner = match.group(1), match.group(2), match.group(3)
        if call is None:
            return canonicalize_suggested_action(name)
        return canonicalize_suggested_action(f"{name}({inner})" if inner.strip() else name)

    return _LEGACY_IN_TEXT.sub(_sub, text)


SESSION_PROPERTY = {
    "type": "string",
    "description": "Named debug session; omit for the default target.",
}

READ_ONLY_TOOLS = {
    "tool_help", "mcp_info", "get_result", "inspect_project", "read_memory", "read_variable", "read_call_stack",
    "read_registers", "read_peripheral_register", "decode_peripheral_register",
    "inspect_symbol", "frame", "snapshot", "get_session",
    "list_sessions", "analyze_stack", "diagnose_fault", "detect_rtos", "read_freertos",
    "detect_probe", "describe_board", "validate_board", "describe_acceptance",
    "acceptance_loop_status", "describe_framework", "disassemble", "verify_flash",
    "sample_pc", "suggest_server_args", "capture_state", "wait_for_stop",
    "call_read", "batch_read",
}

# Read-only singles that no read-only family covers. Admission rule: the tool
# changes neither target nor host state, and carries no option that would (so
# get_logs, whose clear=true drops entries, and export_debug_report, which
# writes a file, stay out).
READ_ONLY_EXTRAS = {
    "get_debug_profile", "get_timeouts", "get_write_audit_log", "list_breakpoints",
    "get_gdb_events", "get_gdb_server_logs", "read_typed_memory", "describe_hub",
    "measure_hub_channel", "list_serial_ports", "serial_read",
    "get_session", "list_sessions", "detect_rtos",
    # A pure function of the caller's own dict -- no session, no file, no hardware
    # (tools/config_tools.py:115). It was the starkest case of the name-only gate
    # refusing something that has nothing to write to.
    "validate_debug_config",
}

HARDWARE_WRITE_TOOLS = {
    "flash", "target_config", "flash_firmware", "flash_and_run", "flash_erase", "reset_target", "write_memory",
    "set_adapter_speed", "setup_swo", "configure_debug_freeze",
    # Family-level: cutting VBUS is at least as destructive as a reset. describe_hub
    # is reachable read-only through call_read (see READ_ONLY_EXTRAS).
    "hub",
}

GENERIC_DISPATCH_TOOLS = {"call", "batch", "run_scenario"}
OPEN_WORLD_TOOLS = {"build_firmware"}

# call_read / batch_read forward only to read-only targets, so they can be annotated
# read-only and skip the permission prompt that call/batch's destructive+open-world
# annotation forces. Compact mode hides ~78 tools, roughly a third of them read-only;
# reaching those through call or batch meant a prompt they would never have triggered.
READ_ONLY_DISPATCH_EXCLUDED = {"call", "call_read", "batch", "batch_read", "run_scenario"}


def client_visible(name: str) -> bool:
    """True when ``list_tools`` should advertise ``name`` to this client.

    Compact mode (the default; ``STM32_GDB_MCP_COMPACT=0`` turns it off) keeps
    the debug loop. Design mode is a separate switch: the netlist/clock/acceptance
    tools stay out of a debug client's list until ``STM32_GDB_MCP_DESIGN`` is set.
    ``call`` can still run a hidden name.
    """
    if name in DESIGN_TOOLS and not design_mode_enabled():
        return False
    if compact_mode_enabled() and name not in CORE_TOOLS:
        return False
    return True


def read_only_tool_names() -> set[str]:
    """Every tool call_read may forward to: the read-only set, the actions of a
    read-only family, and the standalone read-only tools listed above."""
    names = set(READ_ONLY_TOOLS) | set(READ_ONLY_EXTRAS)
    for family, (_discriminator, mapping, *_rest) in MERGED.items():
        if family in READ_ONLY_TOOLS:
            names.update(mapping.values())
    return names - READ_ONLY_DISPATCH_EXCLUDED


# A few tools are read-only only for certain ARGUMENT values. Deliberately tiny
# and hand-written rather than a general mechanism: an argument that flips a tool
# between reading and writing is a design smell, so the table should stay short
# enough to read in one go, and adding to it should feel like a decision.
READ_ONLY_ARG_GUARDS = {
    # enable=true writes DEMCR.TRCENA -- and GDB cannot write it while the core
    # runs, so it HALTS a running target to do so. Reading the counter without
    # enabling it touches nothing.
    "read_cycle_counter": lambda args: not args.get("enable"),
    # Same DWT enable, but here the default is on: the tool description tells
    # callers to leave enable=true, so only an explicit false is read-only.
    "sample_pc": lambda args: args.get("enable") is False,
    # serial_read is pure inspection unless clear=true drops buffered frames.
    "serial_read": lambda args: not args.get("clear"),
    # get_session is pure inspection unless output_path writes a scenario file.
    "get_session": lambda args: not args.get("output_path"),
}


def _args_are_read_only(target: str, args: dict) -> bool:
    guard = READ_ONLY_ARG_GUARDS.get(target)
    return True if guard is None else bool(guard(args))


def read_only_actions(name: object, args: object = None) -> list[str]:
    """The discriminator values of family ``name`` that read, GIVEN these arguments.

    Empty for anything that is not a family, and for a family with no read-only
    action at all. Used to tell a refused caller which actions it could have used,
    so it must agree with the gate: classifying by target-tool membership alone
    reported ``cycle`` as read-only while the gate refused
    ``read_registers(what=cycle, enable=true)`` -- naming the very action the
    caller had just used as the one that would have worked.
    """
    if not isinstance(name, str):
        return []
    family = family_spec(name)
    if family is None:
        return []
    allowed = read_only_tool_names()
    argdict = args if isinstance(args, dict) else {}
    return [choice for choice, target in family[1].items()
            if target in allowed and _args_are_read_only(target, argdict)]


def read_only_arg_hint(name: object, args: object = None) -> str | None:
    """Why an argument-guarded tool was refused, and what to change.

    Without this the refusal for a hidden tool reads "'sample_pc' is not a
    read-only tool" -- which is not what happened, and leaves no way to discover
    that the tool has a form call_read WILL take.
    """
    if not isinstance(name, str) or name not in READ_ONLY_ARG_GUARDS:
        return None
    argdict = args if isinstance(args, dict) else {}
    if _args_are_read_only(name, argdict):
        return None
    if name == "serial_read":
        return (
            "'serial_read' clears the frame buffer when clear=true; omit clear (or pass clear=false) "
            "to keep it prompt-free, or use call(tool='serial', args={'action': 'read', 'clear': true})."
        )
    if name == "get_session":
        return (
            "'get_session' writes a file when output_path is set; omit output_path to keep it "
            "prompt-free, or call session(action='get', view='scenario', output_path=...) directly."
        )
    return (f"'{name}' writes DEMCR (and halts a running core to do it) unless "
            f"enable=false; call it with enable=false to keep it prompt-free, or use "
            f"call(tool='{name}', ...) to enable the DWT.")


def read_only_dispatch_target(name: object, args: object = None) -> str | None:
    """What ``call_read(tool=name, args=args)`` would run, or None if it writes.

    The gate used to judge the tool NAME alone, which is the wrong unit for an
    action-dispatched family: ``debug_profile(action=get)`` only reads and
    ``action=set`` only writes, yet both were refused because the family as a
    whole is not read-only -- so agents fell back to ``call``, the
    approval-prompting path, for operations that can never need approval.
    Resolving the discriminator first and judging the tool it lands on makes the
    verdict per-action, and reuses MERGED as the classification table so it can
    never disagree with what _dispatch_tool actually runs.

    FAILS CLOSED: a missing, non-string, or unknown discriminator resolves to
    nothing and is refused exactly like a write, so a family that grows a new
    action stays on the write side until someone puts its target tool in the
    read-only set. A family whose every action reads (frame, snapshot,
    inspect_symbol, read_registers) is returned by name, leaving its own
    dispatcher to produce the better "requires 'action' to be one of [...]"
    error for a missing discriminator.
    """
    if not isinstance(name, str) or name in READ_ONLY_DISPATCH_EXCLUDED:
        return None
    allowed = read_only_tool_names()
    argdict = args if isinstance(args, dict) else {}
    family = family_spec(name)
    if family is None:
        if name not in allowed or not _args_are_read_only(name, argdict):
            return None
        return name
    discriminator, mapping = family
    choice = argdict.get(discriminator)
    target = mapping.get(choice) if isinstance(choice, str) else None
    if target is None:
        # Missing or unknown discriminator. Returning the family name is only safe
        # when EVERY action reads under these arguments -- checking the arg guards
        # here too is what stops read_registers(enable=true) from riding the
        # all-actions-read shortcut past the guard on read_cycle_counter.
        if all(t in allowed and _args_are_read_only(t, argdict) for t in mapping.values()):
            return name
        return None
    if target not in allowed or not _args_are_read_only(target, argdict):
        return None
    return target


def _with_session(schema: dict) -> dict:
    updated = deepcopy(schema)
    updated.setdefault("type", "object")
    updated.setdefault("properties", {}).setdefault("session", deepcopy(SESSION_PROPERTY))
    return updated


def _annotations(name: str) -> ToolAnnotations | None:
    if name in READ_ONLY_ARG_GUARDS:
        # An annotation describes the TOOL; the gate describes one CALL. These
        # tools can write DEMCR and halt a running core depending on an argument,
        # so readOnlyHint=True would be a promise to the client that the tool
        # cannot keep -- and the client suppresses its prompt on that promise, for
        # a DIRECT call the per-argument gate never sees. Not destructive either:
        # it enables a trace bit, it does not erase anything.
        #
        # They stay in READ_ONLY_TOOLS so call_read can still admit the argument
        # form that provably only reads. Same split, stated twice: the tool may
        # write, this call does not.
        return ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                               idempotentHint=False, openWorldHint=False)
    if name in READ_ONLY_TOOLS:
        return ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    if name in HARDWARE_WRITE_TOOLS:
        return ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
    if name in GENERIC_DISPATCH_TOOLS:
        return ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)
    if name in OPEN_WORLD_TOOLS:
        return ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=name == "build_firmware",
            idempotentHint=False,
            openWorldHint=True,
        )
    return ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


def _decorate(tool: Tool) -> Tool:
    # No per-tool outputSchema: every tool shares the same envelope (see
    # tool_response.OUTPUT_SCHEMA), and advertising it on each tool cost ~460
    # chars x every tool for zero information gain.
    return tool.model_copy(
        deep=True,
        update={
            "inputSchema": _trim_schema(_with_session(tool.inputSchema)),
            "annotations": _annotations(tool.name),
        },
    )


def merged_tools(base: list[Tool]) -> list[Tool]:
    by_name = {tool.name: tool for tool in base}
    return [
        _merged_tool(name, discriminator, mapping, f"{summary} {arg_help}", by_name)
        for name, (discriminator, mapping, summary, arg_help) in MERGED.items()
    ]


def _merged_tool(name: str, discriminator: str, mapping: dict, description: str, by_name: dict) -> Tool:
    """Assemble one action-dispatched family from its per-action tools.

    Each action's arguments are hoisted into a single top-level ``properties``
    map, so a branch carries only its discriminator const and its own
    ``required`` list. Repeating every property (with descriptions, plus
    ``session``) inside all four branches made these the largest schemas on the
    surface — ``logging`` alone was 2.9k chars — while saying nothing the
    hoisted map and the per-branch ``required`` don't already say. Branch
    property names never collide today; ``_hoist`` keeps a colliding one local
    to its branch so a future clash degrades instead of silently merging.
    """
    branches = {
        choice: _with_session(_branch_schema(by_name.get(tool_name)))
        for choice, tool_name in mapping.items()
    }
    properties: dict = {
        # No description: the family's own description already lists every
        # action with its arguments, so "Which operation to perform." was noise.
        discriminator: {"type": "string", "enum": list(mapping)},
        "session": deepcopy(SESSION_PROPERTY),
    }
    local = {choice: _hoist(properties, schema["properties"]) for choice, schema in branches.items()}
    one_of = _compact_branches(discriminator, [
        _merged_branch(discriminator, choice, schema, local[choice])
        for choice, schema in branches.items()
    ])
    input_schema: dict = {"type": "object", "properties": properties, "required": [discriminator]}
    if one_of:
        input_schema["oneOf"] = one_of
    return Tool(name=name, description=description, inputSchema=input_schema)


def _branch_schema(tool: Tool | None) -> dict:
    return tool.inputSchema if tool else {"type": "object", "properties": {}}


def _hoist(shared: dict, branch_properties: dict) -> dict:
    """Move a branch's properties into ``shared``; return the ones that must stay local.

    A property stays in its branch only when two actions genuinely mean different
    things by it — ``breakpoint.location`` is "where to break" for set and "what
    to watch" for watch, and collapsing those would lose real guidance. Differing
    only by one side omitting a description is not a real clash: the described
    copy wins and the bare duplicates are dropped.
    """
    kept_local = {}
    for prop, spec in branch_properties.items():
        existing = shared.get(prop)
        if existing is None:
            shared[prop] = deepcopy(spec)
        elif existing != spec:
            if _same_shape(existing, spec):
                if "description" not in existing and "description" in spec:
                    shared[prop] = deepcopy(spec)
            else:
                kept_local[prop] = deepcopy(spec)
    return kept_local


def _same_shape(left: dict, right: dict) -> bool:
    """True when two property specs differ only by a description one of them omits."""
    if {k: v for k, v in left.items() if k != "description"} != {
        k: v for k, v in right.items() if k != "description"
    }:
        return False
    return "description" not in left or "description" not in right


def _merged_branch(discriminator: str, choice: str, schema: dict, local_properties: dict) -> dict:
    # No "title": it repeated the const beside it, once per branch per family.
    return {
        "properties": {discriminator: {"const": choice}, **local_properties},
        "required": list(dict.fromkeys([discriminator, *schema.get("required", [])])),
    }


def _compact_branches(discriminator: str, branches: list[dict]) -> list[dict]:
    """Fold the branches that say nothing beyond "action is one of these" into one.

    A branch whose only content is its const and ``required: [discriminator]``
    restates the enum already on the top-level property. Over a 27-tool surface
    those were ~two dozen copies of the same three keys. Folding them into a
    single ``enum`` branch keeps the oneOf exactly as strict (the consts were
    already disjoint) while every branch that carries real information -- an
    extra required argument or an action-local property -- keeps its own entry.
    When no branch carries information the oneOf itself is redundant and goes.
    """
    plain: list[str] = []
    rich: list[dict] = []
    for branch in branches:
        props = branch["properties"]
        if set(props) == {discriminator} and branch["required"] == [discriminator]:
            plain.append(props[discriminator]["const"])
        else:
            rich.append(branch)
    if not rich:
        return []
    if len(plain) == 1:
        rich.append({"properties": {discriminator: {"const": plain[0]}}, "required": [discriminator]})
    elif plain:
        rich.append({"properties": {discriminator: {"enum": plain}}, "required": [discriminator]})
    return rich


def branch_for(schema: dict, discriminator: str, choice: str) -> dict | None:
    """The oneOf branch that admits ``choice`` (const or folded enum), if any."""
    for branch in schema.get("oneOf", []):
        spec = branch.get("properties", {}).get(discriminator, {})
        if spec.get("const") == choice or choice in spec.get("enum", ()):
            return branch
    return None


def _trim_description(text: str) -> str:
    # "Optional ..." on a property that is not in `required` says nothing the
    # schema does not; dozens of them add up on every tools/list.
    for prefix in ("Optional: ", "Optional "):
        if text.startswith(prefix) and len(text) > len(prefix):
            rest = text[len(prefix):]
            return rest[0].upper() + rest[1:]
    return text


def _trim_properties(properties: dict, required: list) -> None:
    for prop, spec in properties.items():
        if isinstance(spec, dict) and isinstance(spec.get("description"), str) and prop not in required:
            spec["description"] = _trim_description(spec["description"])


def _trim_schema(schema: dict) -> dict:
    trimmed = deepcopy(schema)
    required = list(trimmed.get("required", []))
    _trim_properties(trimmed.get("properties", {}), required)
    for branch in trimmed.get("oneOf", []):
        _trim_properties(branch.get("properties", {}), required + list(branch.get("required", [])))
    return trimmed


def advertised_tools(base: list[Tool]) -> list[Tool]:
    """Drop merged-away single tools and add the action-dispatched families."""
    visible = [tool for tool in base if tool.name not in MERGED_AWAY] + merged_tools(base)
    return [_decorate(tool) for tool in visible]
