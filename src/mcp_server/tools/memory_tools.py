"""Memory, variable, and expression tools (guarded writes, typed access, tracking,
expression experiments, DWT cycle counting, and statistical PC profiling)."""

import time

from mcp.types import TextContent, Tool

from ..debug_experiments import (
    assert_expressions as run_expression_assertions,
)
from ..debug_experiments import (
    capture_expressions as run_expression_capture,
)
from ..debug_experiments import (
    compare_expressions_after_action as run_expression_comparison,
)
from ..gdb_client import parse_int_literal
from ..gdb_decode import decode_evaluated_value, decode_memory_bytes
from ..mi_guard import find_mi_error
from ..tool_response import content_error, content_success
from ._helpers import core_state
from .context import ToolContext
from .registry import register

_MAX_VARIABLE_SAMPLES = 200
_MAX_SAMPLE_INTERVAL_MS = 5000


def _parse_numeric_sample(raw_value: str) -> int | float | None:
    """Parse a GDB formatted scalar value into int/float when possible."""
    text = str(raw_value).strip()
    if not text:
        return None
    token = text.split()[0].rstrip(",")
    try:
        return int(token, 0)
    except ValueError:
        pass
    try:
        return float(token)
    except ValueError:
        return None


@register(Tool(
    name="read_variable",
    description="Reads the value of a C variable currently in scope (requires a halted core). "
                "Optionally set samples > 1 to sample the variable repeatedly over time "
                "and return trend statistics (min, max, avg, delta, changed_count). "
                "Prefer expressions for batch assertions/comparisons, or read_memory for raw addresses.",
    inputSchema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the variable to read."},
            "samples": {
                "type": "integer",
                "description": f"Number of samples to collect (default 1, max {_MAX_VARIABLE_SAMPLES}). When > 1, returns series and trend statistics.",
            },
            "interval_ms": {
                "type": "integer",
                "description": f"Delay between samples in milliseconds when samples > 1 (default 50, 0..{_MAX_SAMPLE_INTERVAL_MS}).",
            },
        },
        "required": ["name"]
    }
))
def read_variable(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    name = arguments["name"]
    samples = arguments.get("samples", 1)
    if not isinstance(samples, int) or isinstance(samples, bool) or samples < 1 or samples > _MAX_VARIABLE_SAMPLES:
        return [content_error(
            f"'samples' must be an integer between 1 and {_MAX_VARIABLE_SAMPLES}.",
            code="invalid_argument",
        )]
    interval_ms = arguments.get("interval_ms", 50)
    if not isinstance(interval_ms, int) or isinstance(interval_ms, bool) or interval_ms < 0 or interval_ms > _MAX_SAMPLE_INTERVAL_MS:
        return [content_error(
            f"'interval_ms' must be an integer between 0 and {_MAX_SAMPLE_INTERVAL_MS}.",
            code="invalid_argument",
        )]

    if samples == 1:
        resp = ctx.gdb_client.read_variable(name)
        value = decode_evaluated_value(resp)
        if value is None:
            # GDB usually says exactly what went wrong ("No symbol \"foo\" in current
            # context."). Overwriting that with a guess about target state sent agents
            # to halt the core and reload symbols for what was a quoting bug (issue #38).
            gdb_error = find_mi_error(resp)
            if gdb_error:
                return [content_error(
                    f"GDB could not evaluate {name!r}: {gdb_error}",
                    code="gdb_error",
                    raw_response=resp,
                    suggested_next_actions=["inspect_symbol", "load_symbols"],
                )]
            return [content_error(
                f"No value returned for expression {name!r}. Target may be running or symbols may be missing.",
                code="no_value_returned",
                raw_response=resp,
                suggested_next_actions=["halt_execution", "load_symbols", "expressions"],
                core_state=core_state(ctx.gdb_client),
            )]
        return [content_success(
            {"message": "Variable read", "name": name, "value": value},
            raw_response=resp,
            core_state=core_state(ctx.gdb_client),
        )]

    t0 = time.monotonic()
    series: list[dict] = []
    last_resp = None
    for idx in range(samples):
        if idx > 0 and interval_ms > 0:
            time.sleep(interval_ms / 1000.0)
        resp = ctx.gdb_client.read_variable(name)
        last_resp = resp
        value = decode_evaluated_value(resp)
        if value is None:
            gdb_error = find_mi_error(resp)
            if gdb_error:
                return [content_error(
                    f"GDB could not evaluate {name!r} on sample {idx + 1}/{samples}: {gdb_error}",
                    code="gdb_error",
                    raw_response=resp,
                    suggested_next_actions=["inspect_symbol", "load_symbols"],
                )]
            return [content_error(
                f"No value returned for expression {name!r} on sample {idx + 1}/{samples}.",
                code="no_value_returned",
                raw_response=resp,
                suggested_next_actions=["halt_execution", "load_symbols", "expressions"],
                core_state=core_state(ctx.gdb_client),
            )]
        series.append({
            "index": idx,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
            "value": value,
        })

    duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
    raw_values = [item["value"] for item in series]
    changed_count = sum(1 for a, b in zip(raw_values, raw_values[1:], strict=False) if a != b)
    unique_count = len(set(raw_values))
    data: dict = {
        "message": "Variable sampled",
        "name": name,
        "value": raw_values[-1],
        "first": raw_values[0],
        "last": raw_values[-1],
        "samples_requested": samples,
        "samples_collected": len(series),
        "interval_ms": interval_ms,
        "duration_ms": duration_ms,
        "unique_values_count": unique_count,
        "changed_count": changed_count,
        "constant": unique_count == 1,
        "series": series,
    }
    numeric = [_parse_numeric_sample(v) for v in raw_values]
    if all(n is not None for n in numeric):
        nums = [n for n in numeric if n is not None]
        data["min"] = min(nums)
        data["max"] = max(nums)
        data["avg"] = round(sum(nums) / len(nums), 6)
        data["delta"] = nums[-1] - nums[0]

    return [content_success(
        data,
        raw_response=last_resp,
        core_state=core_state(ctx.gdb_client),
    )]


@register(Tool(
    name="read_memory",
    description="Reads raw or typed memory from the target (requires a halted core). Pass length "
                "for raw bytes (with little-endian value_le for 1/2/4/8 bytes), or width_bits "
                "(8/16/32/64) + count for typed integer reads. Prefer read_peripheral_register for "
                "named SVD registers or read_variable for C symbols.",
    inputSchema={
        "type": "object",
        "properties": {
            "address": {"type": "string", "description": "Hex address or expression, e.g., '0x20000000'."},
            "length": {"type": "integer", "description": "Number of raw bytes to read (required unless width_bits is set)."},
            "width_bits": {"type": "integer", "enum": [8, 16, 32, 64], "description": "Typed element width in bits (delegates to typed read)."},
            "count": {"type": "integer", "description": "Number of typed elements to read when width_bits is set (default 1)."},
        },
        "required": ["address"]
    }
))
def read_memory(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    if arguments.get("width_bits") is not None:
        return read_typed_memory(ctx, {
            "address": arguments["address"],
            "width_bits": arguments["width_bits"],
            "count": arguments.get("count", 1),
        })
    if arguments.get("length") is None:
        return [content_error(
            "read_memory requires 'length' (raw byte count) or 'width_bits' (8/16/32/64).",
            code="missing_argument",
            suggested_next_actions=["tool_help(name=read_memory)"],
        )]
    resp = ctx.gdb_client.read_memory(arguments["address"], arguments["length"])
    contents = decode_memory_bytes(resp)
    if contents is None:
        gdb_error = find_mi_error(resp)
        if gdb_error:
            return [content_error(
                f"GDB could not read memory at {arguments['address']}: {gdb_error}",
                code="gdb_error",
                raw_response=resp,
                suggested_next_actions=["self_check", "capture_state"],
            )]
        return [content_error(
            f"No memory bytes returned for address {arguments['address']}. Target may be running or inaccessible.",
            code="no_value_returned",
            raw_response=resp,
            suggested_next_actions=["halt_execution", "self_check", "capture_state"],
            core_state=core_state(ctx.gdb_client),
        )]
    data = {
        "message": "Memory read",
        "address": arguments["address"],
        "length": arguments["length"],
        "bytes": contents,
    }
    word = _little_endian_word(contents, arguments["length"])
    if word is not None:
        data["value_le"] = word
    return [content_success(
        data,
        raw_response=resp,
        core_state=core_state(ctx.gdb_client),
    )]


def _little_endian_word(hex_bytes, length):
    """``hex_bytes`` re-read as one little-endian value, when they form a word.

    Cortex-M is little-endian, so a register read as raw bytes comes back least
    significant byte FIRST: RCC_CSR = 0x0C000000 arrives as "0000000c". Reversing
    that by hand is easy to get wrong, and getting it wrong changes which BITS you
    think are set -- on RCC_CSR that is the difference between "a sticky reset flag
    cleared" and "nothing happened", i.e. between a proven power cycle and a
    misread one.

    Only 1/2/4/8-byte reads get this. For any other length a single scalar would be
    an interpretation nobody asked for, so the field is simply absent rather than
    guessed -- and a caller that wants raw order still has ``bytes``.
    """
    if length not in (1, 2, 4, 8) or not isinstance(hex_bytes, str):
        return None
    cleaned = hex_bytes.strip().replace(" ", "")
    if len(cleaned) != length * 2:
        return None
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError:
        return None
    return f"0x{int.from_bytes(raw, 'little'):0{length * 2}x}"


@register(Tool(
    name="write_memory",
    description="Writes a value to a target memory address (requires a halted core; protected "
                "regions like option bytes/IWDG/WWDG are blocked by default). Pass width_bits "
                "(8/16/32/64) for explicit typed width or symbol expressions like '&var'. "
                "Use call(tool='write_guard', args={'action':'policy', ...}) to allow or dry-run.",
    inputSchema={
        "type": "object",
        "properties": {
            "address": {"type": "string", "description": "Hex address or C expression (with width_bits), e.g., '0x20000000' or '&g_var'."},
            "value": {"type": "string", "description": "Value to write, e.g., '0xFF' or '1234'."},
            "width_bits": {"type": "integer", "enum": [8, 16, 32, 64], "description": "Explicit write width in bits (8/16/32/64)."},
        },
        "required": ["address", "value"]
    }
))
def write_memory(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    if arguments.get("width_bits") is not None:
        return write_typed_memory(ctx, {
            "address": arguments["address"],
            "value": arguments["value"],
            "width_bits": arguments["width_bits"],
        })
    address = arguments["address"]
    value = arguments["value"]
    decision = ctx.memory_guard.evaluate(int(address, 0), width_bits=32)
    ctx.memory_guard.audit("write_memory", address, value, decision)
    if decision["action"] == "blocked":
        return [content_error(
            f"Write to {address} blocked: {decision['reason']}",
            code="memory_write_blocked",
            raw_response=decision,
            suggested_next_actions=["set_write_policy", "get_write_audit_log"],
        )]
    if decision["action"] == "simulated":
        return [content_success(
            {"message": "Memory write simulated (dry_run)", "address": address, "value": value, "guard": decision},
        )]
    resp = ctx.gdb_client.write_memory(address, value)
    return [content_success(
        {"message": "Memory written", "address": address, "value": value, "guard": decision},
        raw_response=resp,
    )]


@register(Tool(
    name="set_write_policy",
    description="Configures memory-write guardrails: mode ('enforce' or 'dry_run'), and "
                "optional allow/protected regions. Protected regions (option bytes, IWDG, "
                "WWDG) block writes by default; dry_run simulates every write.",
    inputSchema={
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["enforce", "dry_run"], "description": "Guard mode."},
            "add_allow": {
                "type": "array",
                "description": "Regions to explicitly allow, overriding protection.",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "start": {"type": "integer"},
                        "end": {"type": "integer"}
                    }
                }
            },
            "add_protected": {
                "type": "array",
                "description": "Additional regions to protect from writes.",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "start": {"type": "integer"},
                        "end": {"type": "integer"}
                    }
                }
            }
        }
    }
))
def set_write_policy(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    policy = ctx.memory_guard.set_policy(
        mode=arguments.get("mode"),
        add_allow=arguments.get("add_allow"),
        add_protected=arguments.get("add_protected"),
    )
    return [content_success({"message": "Write policy updated", "policy": policy})]


@register(Tool(
    name="get_write_audit_log",
    description="Returns the append-only audit log of every memory-write decision "
                "(written, blocked, or simulated).",
    inputSchema={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "description": "Return only the most recent N entries."}
        }
    }
))
def get_write_audit_log(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    log = ctx.memory_guard.get_audit_log(limit=arguments.get("limit"))
    return [content_success({"audit_log": log, "count": len(log)})]


@register(Tool(
    name="capture_expressions",
    description="Reads GDB expressions and returns parsed values. Optionally builds an indexed table from "
                "array-like expression prefixes while preserving the raw per-expression values.",
    inputSchema={
        "type": "object",
        "properties": {
            "expressions": {"type": "array", "items": {"type": "string"}, "description": "GDB/C expressions to evaluate."},
            "table": {
                "type": "object",
                "description": "Optional indexed table request, e.g. columns=['count'], index_range=[2,6].",
                "properties": {
                    "index_range": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Inclusive [start, end] index range.",
                    },
                    "columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Expression prefixes; each cell reads prefix[index].",
                    },
                },
            },
        },
    }
))
def capture_expressions(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    result = run_expression_capture(
        ctx.gdb_client,
        expressions=arguments.get("expressions"),
        table=arguments.get("table"),
    )
    return [content_success(result)]


@register(Tool(
    name="assert_expressions",
    description="Reads GDB expressions and evaluates assertions with operators ==, !=, >, >=, <, <=.",
    inputSchema={
        "type": "object",
        "properties": {
            "assertions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "expression": {"type": "string"},
                        "operator": {"type": "string", "enum": ["==", "!=", ">", ">=", "<", "<="]},
                        "expected": {}
                    },
                    "required": ["expression", "expected"]
                }
            }
        },
        "required": ["assertions"]
    }
))
def assert_expressions(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    result = run_expression_assertions(ctx.gdb_client, arguments["assertions"])
    return [content_success(result)]


@register(Tool(
    name="compare_expressions_after_action",
    description="Captures expressions, performs one debug action, captures them again, and reports changes.",
    inputSchema={
        "type": "object",
        "properties": {
            "expressions": {"type": "array", "items": {"type": "string"}},
            "action": {"type": "string", "enum": ["step_over", "step_into", "continue", "halt", "reset_halt"]}
        },
        "required": ["expressions", "action"]
    }
))
def compare_expressions_after_action(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    gdb_client = ctx.gdb_client
    action_name = arguments["action"]
    action_map = {
        "step_over": gdb_client.step_over,
        "step_into": gdb_client.step_into,
        "continue": gdb_client.continue_execution,
        "halt": gdb_client.halt_execution,
        "reset_halt": lambda: gdb_client.reset_halt("monitor reset halt"),
    }
    action = action_map[action_name]
    result = run_expression_comparison(gdb_client, arguments["expressions"], action_name, action)
    return [content_success(result)]


@register(Tool(
    name="read_typed_memory",
    description="Reads memory with an explicit element width and count.",
    inputSchema={
        "type": "object",
        "properties": {
            "address": {"type": "string", "description": "Hex address to read from, e.g., '0x20000000'."},
            "width_bits": {"type": "integer", "enum": [8, 16, 32, 64], "description": "Element width in bits."},
            "count": {"type": "integer", "description": "Number of elements to read."}
        },
        "required": ["address", "width_bits", "count"]
    }
))
def read_typed_memory(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    resp = ctx.gdb_client.read_typed_memory(arguments["address"], arguments["width_bits"], arguments["count"])
    return [content_success(
        {
            "message": "Typed memory read",
            "address": arguments["address"],
            "width_bits": arguments["width_bits"],
            "count": arguments["count"],
        },
        raw_response=resp,
        core_state=core_state(ctx.gdb_client),
    )]


@register(Tool(
    name="write_typed_memory",
    description="Writes memory with an explicit C integer width.",
    inputSchema={
        "type": "object",
        "properties": {
            "address": {"type": "string", "description": "Hex address to write to, e.g., '0x20000000'."},
            "value": {"type": "string", "description": "Value to write, e.g., '0x12345678'."},
            "width_bits": {"type": "integer", "enum": [8, 16, 32, 64], "description": "Element width in bits."}
        },
        "required": ["address", "value", "width_bits"]
    }
))
def write_typed_memory(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    address = arguments["address"]
    value = arguments["value"]
    width_bits = arguments["width_bits"]
    # This used to be a two-line passthrough that never consulted the guard, so
    # typed_memory(action=write) reached the IWDG key register that write_memory
    # refuses -- the same region DEFAULT_PROTECTED_REGIONS exists to protect --
    # and left no audit entry. Two write tools, one of them guarded, is not a
    # policy; it is a bypass with a different name.
    resolved, resolve_error = _resolve_write_address(ctx, address)
    if resolved is None:
        # Fail closed. Refusing an unresolvable address is the only honest option:
        # the alternative is writing to somewhere the policy was never asked about.
        return [content_error(
            f"Cannot check the write guard for address {address!r}: {resolve_error}. "
            "typed_memory(action=write) resolves its address before writing so the "
            "protected-region policy applies to it, and refuses when it cannot.",
            code="address_unresolved",
            suggested_next_actions=["read_memory", "inspect_symbol"],
        )]
    decision = ctx.memory_guard.evaluate(resolved, width_bits=width_bits)
    ctx.memory_guard.audit("write_typed_memory", address, value, decision)
    if decision["action"] == "blocked":
        return [content_error(
            f"Write to {address} (resolved 0x{resolved:08x}) blocked: {decision['reason']}",
            code="memory_write_blocked",
            raw_response=decision,
            suggested_next_actions=["set_write_policy", "get_write_audit_log"],
        )]
    if decision["action"] == "simulated":
        return [content_success({
            "message": "Typed memory write simulated (dry_run)",
            "address": address, "resolved_address": f"0x{resolved:08x}",
            "value": value, "width_bits": width_bits, "guard": decision,
        })]
    resp = ctx.gdb_client.write_typed_memory(address, value, width_bits)
    return [content_success(
        {
            "message": "Typed memory written",
            "address": address,
            "resolved_address": f"0x{resolved:08x}",
            "value": value,
            "width_bits": width_bits,
            "guard": decision,
        },
        raw_response=resp,
    )]


def _resolve_write_address(ctx: ToolContext, address):
    """The numeric address a typed write will land on, or (None, why-not).

    A plain literal is taken as-is. Anything else is an expression -- ``&buf``,
    ``main + 4``, and equally ``(char *)0x40003000``, which is why a literal-only
    check would be a bypass rather than a guard -- so GDB resolves it. That read is
    permitted under the target-write lockdown; only writes are denied.
    """
    literal = parse_int_literal(address)
    if literal is not None:
        return literal, None
    try:
        resp = ctx.gdb_client.read_variable(f"(unsigned long)({address})")
    except Exception as exc:  # noqa: BLE001 - reported to the caller, not swallowed
        return None, f"{type(exc).__name__}: {exc}"
    gdb_error = find_mi_error(resp)
    if gdb_error:
        return None, gdb_error
    decoded = decode_evaluated_value(resp)
    if decoded is None:
        return None, "GDB returned no value for it"
    resolved = parse_int_literal(decoded)
    if resolved is None:
        return None, f"GDB evaluated it to {decoded!r}, which is not an address"
    return resolved, None


@register(Tool(
    name="track_variable",
    description="Background variable tracking: action='start' (needs variable + interval_ms), "
                "'stop', or 'get' (returns the sampled data for trend/leak analysis).",
    inputSchema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "stop", "get"], "description": "What to do."},
            "variable": {"type": "string", "description": "For 'start': the variable/expression to sample."},
            "interval_ms": {"type": "integer", "description": "For 'start': polling interval in ms."}
        },
        "required": ["action"]
    }
))
def track_variable(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    action = arguments["action"]
    if action == "start":
        ctx.variable_tracker.start(arguments["variable"], arguments["interval_ms"])
        return [content_success({
            "message": "Variable tracking started",
            "variable": arguments["variable"],
            "interval_ms": arguments["interval_ms"],
        })]
    if action == "stop":
        ctx.variable_tracker.stop()
        return [content_success({"message": "Tracking stopped"})]
    if action == "get":
        return [content_success({"data": ctx.variable_tracker.get_data()})]
    raise ValueError(f"Unknown track_variable action '{action}'. Use start, stop, or get.")


@register(Tool(
    name="read_cycle_counter",
    description="Enables (if needed) and reads the DWT cycle counter (DWT_CYCCNT) for "
                "on-chip timing measurements.",
    inputSchema={
        "type": "object",
        "properties": {
            "enable": {"type": "boolean", "description": "If true, enable and zero the counter before reading."}
        }
    }
))
def read_cycle_counter(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    if arguments.get("enable"):
        ctx.gdb_client.enable_cycle_counter()
    cycles = ctx.gdb_client.read_cycle_counter()
    return [content_success({"message": "Cycle counter read", "cycles": cycles})]


@register(Tool(
    name="sample_pc",
    description="Statistical PC profiler: enables DWT and samples the program counter while "
                "the core RUNS (non-intrusive, over SWD — no SWO pin or firmware change). "
                "Returns a symbolized hot-spot histogram (top functions by %), not raw hex — "
                "the fast way to find where firmware spends time or what loop it is stuck in. "
                "A high 'unsampleable' count means the core is halted/asleep; a high "
                "'zero_samples' count means nothing was profiled at all. Leave enable=true: "
                "GDB cannot write the enable bit while the core runs, so this halts briefly to "
                "set it and resumes, and only when it is not already set. Note some links "
                "cannot serve memory reads while the core runs at all (measured: OpenOCD + "
                "ST-Link + STM32L1) — there PC sampling is unavailable and the result says so "
                "rather than inventing a hot spot.",
    inputSchema={
        "type": "object",
        "properties": {
            "count": {"type": "integer", "description": "Number of samples (default 128; more = better statistics, slower)."},
            "enable": {"type": "boolean", "description": "Enable DWT trace before sampling (default true). With false, a target whose trace unit is off yields nothing."}
        }
    }
))
def sample_pc(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    profile = ctx.gdb_client.profile_pc(
        count=arguments.get("count", 128),
        enable=arguments.get("enable", True),
    )
    top = profile["hotspots"][0]["function"] if profile["hotspots"] else None
    if profile["sampled"] == 0 and profile.get("zero_samples"):
        # All-zero PCSR reads used to be counted as PCs and reported as a 100% hot
        # spot at address 0 — a confident wrong answer, and worse than saying
        # nothing. Which of the two causes it is depends on whether we know the
        # trace unit got enabled.
        zeros = profile["zero_samples"]
        if profile.get("trace", {}).get("enabled"):
            msg = (f"Nothing was profiled: all {zeros} samples read back 0x00000000 even though "
                   f"the trace unit IS enabled. This probe/target cannot serve memory reads "
                   f"while the core runs — measured on OpenOCD + ST-Link + STM32L1, where every "
                   f"read returns 0 while running and the correct value the moment the core "
                   f"halts. PC sampling is not available on this link; use breakpoints, or "
                   f"halt-and-inspect, to find where the firmware is.")
            actions = ["capture_state", "read_call_stack"]
        else:
            msg = (f"Nothing was profiled: all {zeros} samples read back 0x00000000, which is "
                   f"not a program counter. The trace unit was not enabled (enable=false). "
                   f"Re-run with enable=true (the default).")
            actions = ["sample_pc", "capture_state"]
    elif profile["sampled"] == 0:
        # Nothing sampled: the core was halted or asleep the whole time, not running.
        msg = ("No PC samples hit running code — the core is halted, in WFI/sleep, or "
               "stuck in a low-power state. Resume it (continue_execution) or check why "
               "it is not running before profiling.")
        actions = ["continue_execution", "capture_state"]
    else:
        msg = (f"Profiled {profile['total_samples']} PC samples while running; "
               f"hottest: {top} ({profile['hotspots'][0]['percent']}%).")
        actions = ["frame", "disassemble"]
    return [content_success({"message": msg, **profile},
                            suggested_next_actions=actions)]
