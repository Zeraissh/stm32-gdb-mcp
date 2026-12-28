"""Breakpoint and watchpoint tools (hypothesis traps on the running target)."""

from mcp.types import TextContent, Tool

from ..gdb_decode import decode_breakpoint_insert
from ..tool_response import content_error, content_success
from .context import ToolContext
from .registry import register


def _enrich_breakpoint_entry(entry: dict, decoded: dict | None, *, id_key: str) -> dict:
    """Attach GDB-assigned breakpoint ID, address, and resolved location when present."""
    if not decoded:
        return entry
    if decoded.get("number") is not None:
        entry[id_key] = decoded["number"]
    if decoded.get("addr"):
        entry["address"] = decoded["addr"]
    if decoded.get("resolved_location"):
        entry["resolved_location"] = decoded["resolved_location"]
    for field in ("func", "file", "line"):
        if decoded.get(field) is not None:
            entry[field] = decoded[field]
    return entry


@register(Tool(
    name="set_breakpoint",
    description=(
        "Sets one or more breakpoints at functions, lines, or addresses and returns the "
        "GDB-assigned breakpoint_id, resolved address, and source location. Pass 'location' "
        "for one breakpoint, or 'breakpoints' ([{location, condition?, temporary?, ignore_count?}] "
        "or bare location strings) to arm several hypothesis traps in one call."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "location": {"type": "string", "description": "Location to break at, e.g., 'main', 'main.c:42', or '*0x08001000'."},
            "breakpoints": {
                "type": "array",
                "description": "Batch of breakpoints to set, each a location string or {location, condition?, temporary?, ignore_count?}.",
                "items": {
                    "oneOf": [
                        {"type": "string"},
                        {
                            "type": "object",
                            "properties": {
                                "location": {"type": "string"},
                                "condition": {"type": "string"},
                                "temporary": {"type": "boolean"},
                                "ignore_count": {"type": "integer"},
                            },
                            "required": ["location"],
                        },
                    ]
                },
            },
            "condition": {"type": "string", "description": "Optional C expression; break only when it is non-zero, e.g. 'count > 5'."},
            "temporary": {"type": "boolean", "description": "If true, the breakpoint is deleted after its first hit."},
            "ignore_count": {"type": "integer", "description": "Number of hits to ignore before stopping."}
        },
    }
))
def set_breakpoint(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    location = arguments.get("location")
    batch = arguments.get("breakpoints")
    if location is not None and batch is not None:
        return [content_error("pass either 'location' or 'breakpoints', not both.", code="invalid_argument")]
    if location is None and batch is None:
        return [content_error("set_breakpoint requires 'location' or 'breakpoints'.", code="missing_argument")]

    default_condition = arguments.get("condition")
    default_temporary = arguments.get("temporary", False)
    default_ignore = arguments.get("ignore_count")

    if batch is None:
        resp = ctx.gdb_client.set_breakpoint(
            location,
            condition=default_condition,
            temporary=default_temporary,
            ignore_count=default_ignore,
        )
        decoded = decode_breakpoint_insert(resp)
        payload = _enrich_breakpoint_entry(
            {
                "message": "Breakpoint set",
                "location": location,
                "condition": default_condition,
                "temporary": default_temporary,
            },
            decoded,
            id_key="breakpoint_id",
        )
        next_actions = ["run_and_wait"]
        if payload.get("breakpoint_id") is not None:
            next_actions.append(f'breakpoint(action=delete, breakpoint_id="{payload["breakpoint_id"]}")')
        return [content_success(
            payload,
            raw_response=resp,
            suggested_next_actions=next_actions,
        )]

    if not isinstance(batch, list) or not batch:
        return [content_error("'breakpoints' must be a non-empty list.", code="invalid_argument")]

    normalized: list[dict] = []
    for item in batch:
        if isinstance(item, str):
            if not item.strip():
                return [content_error("breakpoint location must be non-empty.", code="invalid_argument")]
            normalized.append({
                "location": item,
                "condition": default_condition,
                "temporary": default_temporary,
                "ignore_count": default_ignore,
            })
        elif isinstance(item, dict) and isinstance(item.get("location"), str) and item["location"].strip():
            normalized.append({
                "location": item["location"],
                "condition": item.get("condition", default_condition),
                "temporary": item.get("temporary", default_temporary),
                "ignore_count": item.get("ignore_count", default_ignore),
            })
        else:
            return [content_error(
                "each entry in 'breakpoints' must be a location string or an object with a non-empty 'location'.",
                code="invalid_argument",
            )]

    created: list[dict] = []
    breakpoint_ids: list[str] = []
    raw_records: list = []
    for spec in normalized:
        resp = ctx.gdb_client.set_breakpoint(
            spec["location"],
            condition=spec["condition"],
            temporary=spec["temporary"],
            ignore_count=spec["ignore_count"],
        )
        if isinstance(resp, list):
            raw_records.extend(resp)
        decoded = decode_breakpoint_insert(resp)
        entry = _enrich_breakpoint_entry(
            {
                "location": spec["location"],
                "condition": spec["condition"],
                "temporary": spec["temporary"],
                **({"ignore_count": spec["ignore_count"]} if spec["ignore_count"] is not None else {}),
            },
            decoded,
            id_key="id",
        )
        if entry.get("id") is not None:
            breakpoint_ids.append(entry["id"])
        created.append(entry)

    data: dict = {
        "message": f"Set {len(created)} breakpoint(s)",
        "count": len(created),
        "breakpoints": created,
    }
    next_actions = ["run_and_wait"]
    if breakpoint_ids:
        data["breakpoint_ids"] = breakpoint_ids
        next_actions.append("breakpoint(action=delete, all=true)")

    return [content_success(
        data,
        raw_response=raw_records,
        suggested_next_actions=next_actions,
    )]


@register(Tool(
    name="list_breakpoints",
    description="Lists breakpoints with their HIT COUNTS. A hit_count of 0 means the code "
                "path was never reached — so an execution(action=run_and_wait) timeout means the precondition "
                "(a flag/state) to get there was not satisfied. Use this instead of retrying.",
    inputSchema={"type": "object", "properties": {}}
))
def list_breakpoints(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    bps = ctx.gdb_client.list_breakpoints_decoded()
    never_hit = [b["number"] for b in bps if b.get("hit_count") == 0]
    summary = (f"{len(bps)} breakpoints; never reached (hit_count=0): {never_hit}"
               if never_hit else f"{len(bps)} breakpoints, all reached at least once")
    return [content_success({"breakpoints": bps, "summary": summary})]


@register(Tool(
    name="delete_breakpoint",
    description=(
        "Deletes one breakpoint ('breakpoint_id'), several ('breakpoint_ids'), or every active "
        "breakpoint/watchpoint ('all': true)."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "breakpoint_id": {"type": "string", "description": "ID of the breakpoint to delete (e.g., '1')."},
            "breakpoint_ids": {
                "type": "array",
                "items": {"type": ["string", "integer"]},
                "description": "List of breakpoint IDs to delete in one call (e.g., ['1', '2']).",
            },
            "all": {"type": "boolean", "description": "If true, delete every active breakpoint and watchpoint."},
        },
    }
))
def delete_breakpoint(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    single = arguments.get("breakpoint_id")
    many = arguments.get("breakpoint_ids")
    clear_all = arguments.get("all", False)
    if not isinstance(clear_all, bool):
        return [content_error("'all' must be a boolean (true or false).", code="invalid_argument")]

    provided = sum([single is not None, many is not None, clear_all])
    if provided == 0:
        return [content_error(
            "delete_breakpoint requires 'breakpoint_id', 'breakpoint_ids', or 'all': true.",
            code="missing_argument",
        )]
    if provided > 1:
        return [content_error(
            "pass only one of 'breakpoint_id', 'breakpoint_ids', or 'all': true.",
            code="invalid_argument",
        )]

    if clear_all:
        delete_many = getattr(ctx.gdb_client, "delete_breakpoints", None)
        if delete_many is not None:
            resp = delete_many(None)
        else:
            existing = [str(b["number"]) for b in ctx.gdb_client.list_breakpoints_decoded() if "number" in b]
            resp = []
            for bid in existing:
                resp.extend(ctx.gdb_client.delete_breakpoint(bid) or [])
        return [content_success({"message": "All breakpoints deleted", "all": True}, raw_response=resp)]

    if single is not None:
        resp = ctx.gdb_client.delete_breakpoint(str(single))
        return [content_success(
            {"message": "Breakpoint deleted", "breakpoint_id": str(single)},
            raw_response=resp,
        )]

    if not isinstance(many, list) or not many:
        return [content_error("'breakpoint_ids' must be a non-empty list.", code="invalid_argument")]
    ids = [str(item).strip() for item in many]
    if any(not item or isinstance(raw, bool) for item, raw in zip(ids, many, strict=True)):
        return [content_error("'breakpoint_ids' must contain non-empty string or integer IDs.", code="invalid_argument")]

    delete_many = getattr(ctx.gdb_client, "delete_breakpoints", None)
    if delete_many is not None:
        resp = delete_many(ids)
    else:
        resp = []
        for bid in ids:
            resp.extend(ctx.gdb_client.delete_breakpoint(bid) or [])
    return [content_success(
        {"message": f"Deleted {len(ids)} breakpoint(s)", "count": len(ids), "breakpoint_ids": ids},
        raw_response=resp,
    )]


@register(Tool(
    name="set_watchpoint",
    description="Sets a hardware watchpoint on a memory address or variable.",
    inputSchema={
        "type": "object",
        "properties": {
            "location": {"type": "string", "description": "Variable or address to watch."},
            "access_type": {"type": "string", "enum": ["r", "w", "a"], "description": "Read (r), Write (w), or Access (a)."}
        },
        "required": ["location", "access_type"]
    }
))
def set_watchpoint(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    resp = ctx.gdb_client.set_watchpoint(arguments["location"], arguments["access_type"])
    return [content_success(
        {"message": "Watchpoint set", "location": arguments["location"], "access_type": arguments["access_type"]},
        raw_response=resp,
    )]
