"""SVD-backed peripheral register tools (load, read, and bitfield-decode)."""

from mcp.types import TextContent, Tool

from ..gdb_decode import decode_memory_bytes
from ..mi_guard import find_mi_error
from ..peripheral_read import clock_gating_hint, read_registers_coalesced
from ..svd_discovery import discover_svd
from ..tool_response import content_error, content_success
from ._helpers import core_state
from .context import ToolContext
from .registry import register


def _split_spec(spec: str, default_peripheral: str | None) -> tuple[str, str]:
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("register name must be a non-empty string")
    cleaned = spec.strip()
    if "." in cleaned:
        periph, reg = cleaned.split(".", 1)
        if not periph or not reg:
            raise ValueError(f"invalid 'PERIPHERAL.REGISTER' selector: {spec!r}")
        return periph, reg
    if not default_peripheral:
        raise ValueError(
            f"register {cleaned!r} requires 'peripheral', or qualify it as 'PERIPHERAL.{cleaned}'"
        )
    return default_peripheral, cleaned


def _resolve_targets(svd_parser, arguments: dict) -> tuple[str, list[tuple[str, str]], list[dict]]:
    """Return ``(mode, [(peripheral, register), ...], skipped)``.

    - ``single``: ``register`` was supplied (keeps the single-register response shape).
    - ``list``: ``registers`` list was supplied (explicit register names or ``PERIPH.REG``).
    - ``peripheral``: neither was supplied, so dump every safe-to-read register on
      ``peripheral`` — skipping write-only registers and registers whose read has
      hardware side effects (e.g. ``DR``/``RDR`` clearing ``RXNE`` or popping a FIFO).
    """
    peripheral = arguments.get("peripheral")
    single = arguments.get("register")
    many = arguments.get("registers")

    if single is not None and many is not None:
        raise ValueError("pass either 'register' or 'registers', not both")

    if single is not None:
        return "single", [_split_spec(single, peripheral)], []

    if many is not None:
        if not isinstance(many, list) or not many:
            raise ValueError("'registers' must be a non-empty list of register names")
        return "list", [_split_spec(item, peripheral) for item in many], []

    if not peripheral or not isinstance(peripheral, str):
        raise ValueError("provide 'peripheral' (optionally with 'register'/'registers') or dotted 'registers'")

    targets: list[tuple[str, str]] = []
    skipped: list[dict] = []
    for meta in svd_parser.list_registers(peripheral):
        reg_name = meta["register"]
        if meta.get("access") == "write-only":
            skipped.append({"peripheral": peripheral, "register": reg_name, "reason": "write_only"})
            continue
        if meta.get("read_side_effect"):
            skipped.append({"peripheral": peripheral, "register": reg_name, "reason": "read_side_effect"})
            continue
        targets.append((peripheral, reg_name))
    return "peripheral", targets, skipped


def _extract_word(gdb_client, resp, width_bits: int) -> int | None:
    extractor = getattr(gdb_client, "_extract_first_memory_word", None)
    contents = decode_memory_bytes(resp)
    if contents is not None:
        byte_len = max(1, width_bits // 8)
        cleaned = contents.strip().replace(" ", "")[: byte_len * 2]
        if cleaned and len(cleaned) % 2 == 0:
            try:
                return int.from_bytes(bytes.fromhex(cleaned), "little")
            except ValueError:
                pass
    if extractor is not None:
        return extractor(resp)
    return None


def _ensure_svd_loaded(ctx: ToolContext, mcu_override: str | None = None) -> str | None:
    """Auto-load an SVD file from profile or local packs/CubeIDE if none is loaded yet."""
    peripherals = getattr(ctx.svd_parser, "peripherals", None)
    if peripherals:
        return None
    profile = ctx.debug_profile.get() if ctx.debug_profile is not None else {}
    svd_path = profile.get("svd_path")
    if svd_path:
        try:
            ctx.svd_parser.load(svd_path)
            return str(svd_path)
        except OSError:
            pass
    mcu = mcu_override or profile.get("mcu")
    if not mcu:
        return None
    found = discover_svd(mcu, project_root=profile.get("project_root"))
    best = found.get("best")
    if not best:
        return None
    ctx.svd_parser.load(best["path"])
    if ctx.debug_profile is not None:
        ctx.debug_profile.update({"svd_path": best["path"]})
    return str(best["path"])


@register(Tool(
    name="load_svd",
    description="Loads an SVD file for peripheral parsing. Omit filepath to auto-discover a matching "
                ".svd for the MCU from the project or local Keil CMSIS Packs / STM32CubeIDE installs.",
    inputSchema={
        "type": "object",
        "properties": {
            "filepath": {"type": "string", "description": "Path to the .svd file (optional if mcu or debug_profile.mcu is set)."},
            "mcu": {"type": "string", "description": "MCU name for auto-discovery when filepath is omitted (defaults to debug_profile.mcu)."},
        },
    }
))
def load_svd(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    filepath = arguments.get("filepath")
    if filepath:
        ctx.svd_parser.load(filepath)
        return [content_success({"message": "SVD file loaded successfully", "filepath": filepath})]

    profile = ctx.debug_profile.get() if ctx.debug_profile is not None else {}
    mcu = arguments.get("mcu") or profile.get("mcu")
    if not mcu:
        return [content_error(
            "load_svd requires 'filepath' or an MCU name (pass mcu=... or set debug_profile.mcu) for auto-discovery.",
            code="missing_argument",
            suggested_next_actions=["inspect_project", "debug_profile(action=set)"],
        )]
    found = discover_svd(mcu, project_root=profile.get("project_root"))
    best = found.get("best")
    if not best:
        return [content_error(
            f"No matching .svd file found locally for MCU '{mcu}'. Pass an explicit filepath or set STM32_GDB_MCP_SVD_DIRS.",
            code="svd_not_found",
            raw_response=found,
            suggested_next_actions=["inspect_project"],
        )]
    ctx.svd_parser.load(best["path"])
    if ctx.debug_profile is not None:
        ctx.debug_profile.update({"svd_path": best["path"]})
    return [content_success({
        "message": "SVD file auto-discovered and loaded",
        "filepath": best["path"],
        "auto_discovered": True,
        "source": best["source"],
        "score": best["score"],
    })]


def _single_read_error(periph: str, reg: str, addr: int, gdb_err: str, resp) -> list[TextContent]:
    hint = clock_gating_hint([periph], [gdb_err])
    message = f"GDB could not read {periph}.{reg} at {hex(addr)}: {gdb_err}"
    next_actions = ["halt_execution", "self_check"]
    data = None
    if hint is not None:
        message = f"{message}. {hint['message']}"
        next_actions = list(hint["suggested_next_actions"])
        data = {"diagnosis": hint}
    return [content_error(
        message,
        code="gdb_error",
        data=data,
        raw_response=resp,
        suggested_next_actions=next_actions,
    )]


def _format_batch_response(
    ctx: ToolContext,
    arguments: dict,
    batch: dict,
    skipped: list[dict],
    *,
    verb: str,
    include_core_state: bool,
) -> list[TextContent]:
    registers = batch["registers"]
    stats = batch["read_stats"]
    hint = batch["clock_gating_hint"]
    state = core_state(ctx.gdb_client) if include_core_state else None

    data: dict = {
        "count": len(registers),
        "registers": registers,
        "read_stats": stats,
    }
    if arguments.get("peripheral"):
        data["peripheral"] = arguments["peripheral"]
    if skipped:
        data["skipped"] = skipped

    if batch["all_unreadable"]:
        data["readable_count"] = 0
        data["unreadable_count"] = batch["unreadable_count"]
        target_label = arguments.get("peripheral") or f"{len(registers)} peripheral register(s)"
        message = f"All {len(registers)} register read(s) failed for {target_label}"
        next_actions = ["halt_execution", "self_check"]
        if hint is not None:
            data["diagnosis"] = hint
            message = f"{message}. {hint['message']}"
            next_actions = list(hint["suggested_next_actions"])
        return [content_error(
            message,
            code="gdb_error",
            data=data,
            suggested_next_actions=next_actions,
            core_state=state,
        )]

    if batch["partial"]:
        data["partial"] = True
        data["readable_count"] = batch["readable_count"]
        data["unreadable_count"] = batch["unreadable_count"]
        data["message"] = (
            f"{verb} {batch['readable_count']} of {len(registers)} peripheral register(s) "
            f"({batch['unreadable_count']} unreadable)"
        )
        next_actions = []
        if hint is not None:
            data["diagnosis"] = hint
            next_actions = list(hint["suggested_next_actions"])
        return [content_success(
            data,
            suggested_next_actions=next_actions or None,
            core_state=state,
        )]

    data["message"] = f"{verb} {len(registers)} peripheral register(s)"
    return [content_success(data, core_state=state)]


@register(Tool(
    name="read_peripheral_register",
    description=(
        "Reads and bitfield-decodes one peripheral register, a list of registers, or an entire "
        "peripheral from SVD (auto-discovers installed STM32 SVD files from the profile MCU). "
        "Pass peripheral + register for one register, peripheral + registers=['CR1','ISR'] (or dotted "
        "registers=['RCC.CR','USART1.ISR']) for several in one call, or peripheral alone to dump every "
        "safe-to-read register (skipping write-only/side-effecting DR/RDR). Use read_memory when no SVD "
        "is available or you need a raw address."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "peripheral": {"type": "string", "description": "Peripheral name (e.g., 'GPIOA')."},
            "register": {"type": "string", "description": "Single register name (e.g., 'ODR' or 'GPIOA.ODR')."},
            "registers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Multiple register names (e.g., ['MODER', 'ODR'] or ['RCC.CR', 'GPIOA.MODER']).",
            },
        },
    }
))
def read_peripheral_register(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    _ensure_svd_loaded(ctx)
    try:
        mode, targets, skipped = _resolve_targets(ctx.svd_parser, arguments)
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]

    if mode == "single":
        periph, reg = targets[0]
        meta = ctx.svd_parser.get_register(periph, reg)
        addr = meta["address_int"]
        width_bits = meta.get("size", 32)
        byte_len = max(1, width_bits // 8)
        resp = ctx.gdb_client.read_memory(hex(addr), byte_len)
        gdb_err = find_mi_error(resp)
        if gdb_err:
            return _single_read_error(periph, reg, addr, gdb_err, resp)
        payload = {
            "message": "Peripheral register read",
            "peripheral": periph,
            "register": reg,
            "address": hex(addr),
        }
        word = _extract_word(ctx.gdb_client, resp, width_bits)
        if word is not None and decode_memory_bytes(resp) is not None:
            payload["value"] = f"0x{word:0{byte_len * 2}x}"
        return [content_success(
            payload,
            raw_response=resp,
            core_state=core_state(ctx.gdb_client),
        )]

    batch = read_registers_coalesced(
        ctx.gdb_client,
        ctx.svd_parser,
        targets,
        decode_fields=False,
    )
    return _format_batch_response(
        ctx, arguments, batch, skipped, verb="Read", include_core_state=True,
    )


@register(Tool(
    name="decode_peripheral_register",
    description=(
        "Reads and decodes one peripheral register, a list of registers, or an entire peripheral with SVD "
        "bitfield names and enumerated values. Pass peripheral + register for one register, "
        "peripheral + registers=['CR1','ISR'] (or dotted registers=['RCC.CFGR','USART1.CR1']) for a batch, "
        "or peripheral alone to decode every safe-to-read register (skipping write-only and side-effecting "
        "data registers like DR/RDR)."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "peripheral": {"type": "string", "description": "Peripheral name (e.g., 'GPIOA')."},
            "register": {"type": "string", "description": "Single register name (e.g., 'MODER' or 'GPIOA.MODER')."},
            "registers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Multiple register names (e.g., ['CR1', 'ISR'] or ['RCC.CR', 'USART1.CR1']).",
            },
        },
    }
))
def decode_peripheral_register(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    _ensure_svd_loaded(ctx)
    try:
        mode, targets, skipped = _resolve_targets(ctx.svd_parser, arguments)
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]

    if mode == "single":
        periph, reg = targets[0]
        register = ctx.svd_parser.get_register(periph, reg)
        resp = ctx.gdb_client.read_typed_memory(hex(register["address_int"]), width_bits=register["size"], count=1)
        gdb_err = find_mi_error(resp)
        if gdb_err:
            return _single_read_error(periph, reg, register["address_int"], gdb_err, resp)
        value = _extract_word(ctx.gdb_client, resp, register["size"]) or 0
        decoded = ctx.svd_parser.decode_register_value(periph, reg, value)
        decoded["raw_response"] = resp
        return [content_success(decoded, raw_response=resp)]

    batch = read_registers_coalesced(
        ctx.gdb_client,
        ctx.svd_parser,
        targets,
        decode_fields=True,
    )
    return _format_batch_response(
        ctx, arguments, batch, skipped, verb="Decoded", include_core_state=False,
    )
