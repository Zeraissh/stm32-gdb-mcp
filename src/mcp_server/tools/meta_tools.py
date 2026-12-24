"""Meta tools: tool discovery, session journal views, timeouts, and issue reporting."""

import difflib

from mcp.types import TextContent, Tool

from ..issue_reporter import DEFAULT_REPO, build_issue_body, issue_fingerprint
from ..metrics import compute_metrics
from ..server_metadata import mcp_version, server_info
from ..tool_response import content_error, content_success
from ..tool_surface import _CANONICAL_ACTION_MAP, client_visible
from .context import ToolContext
from .registry import register


@register(Tool(
    name="mcp_info",
    description="Identifies THIS running stm32-gdb-mcp server: version, git commit, import "
                "path and install root, compact mode, and advertised vs total tool counts. Needs "
                "NO session, probe or target — call it the moment an expected tool is missing or "
                "behaves like an older build, instead of guessing which checkout was launched.",
    inputSchema={"type": "object", "properties": {}}
))
def mcp_info(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    from ..flight_recorder import default_log_dir, is_enabled
    from ..resources_prompts import PROMPTS, RESOURCES

    info = server_info()
    log_dir = default_log_dir()
    flight_path = log_dir / "flight.jsonl"
    info["flight_recorder"] = {
        "enabled": is_enabled(),
        "log_dir": str(log_dir),
        "flight_log_path": str(flight_path),
        "flight_log_exists": flight_path.exists(),
        "disable_env": "STM32_GDB_MCP_FLIGHT_LOG=0",
    }
    info["resources_count"] = len(RESOURCES)
    info["prompts_count"] = len(PROMPTS)
    catalog = ctx.tool_catalog()
    if catalog:
        # Populated only once the client has listed tools; an empty catalog would
        # read as "this build advertises nothing", which is worse than silence.
        #
        # Two numbers, because in compact mode they differ and only one of them
        # answers "why can't I see my tool?". The catalog always holds the full
        # surface -- tool_help needs it to describe hidden tools -- so reporting
        # its size as "advertised" would tell an agent the catalog is on offer while
        # the client is being shown the compact or design-filtered list. That is the
        # exact kind of true-sounding wrong number this tool exists to eliminate.
        info["tools_in_catalog"] = len(catalog)
        # What list_tools will actually return, not the catalog size. Compact mode
        # and the design-tool switch both hide names that tool_help can still describe.
        info["tools_advertised"] = sum(1 for name in catalog if client_visible(name))
    return [content_success(info, suggested_next_actions=["tool_help"])]


@register(Tool(
    name="tool_help",
    description="Returns descriptions and complete schemas for full-surface tools, including "
                "tools hidden in compact mode. Use this before invoking a hidden tool via "
                "call/call_read; use mcp_info to check server version, paths, or compact mode.",
    inputSchema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Exact tool name."},
            "tool": {"type": "string", "description": "Alias of name (the argument call/call_read use)."},
            "query": {"type": "string", "description": "Case-insensitive name/description search."},
        },
    },
))
def tool_help(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    catalog = ctx.tool_catalog()
    # call/call_read name their target `tool`, so that is the name agents reach for.
    requested_name = arguments.get("name") or arguments.get("tool")
    query = (arguments.get("query") or "").strip().lower()
    note = None
    if requested_name:
        family = _CANONICAL_ACTION_MAP.get(requested_name)
        if requested_name not in catalog and family and family[0] in catalog:
            # A legacy single merged into a family: describe the family it lives in.
            note = (f"'{requested_name}' is {family[0]}({family[1]}={family[2]}); "
                    f"showing the {family[0]} schema.")
            requested_name = family[0]
        matches = [catalog[requested_name]] if requested_name in catalog else []
    elif query:
        matches = [
            tool
            for tool in catalog.values()
            if query in tool.name.lower() or query in (tool.description or "").lower()
        ]
    else:
        return [content_error(
            "tool_help requires name (or tool) or query.",
            code="missing_argument",
        )]
    data = {
        "count": len(matches),
        # count=0 for a tool the agent is sure exists means one of two things, and
        # only the build identity separates them: wrong build, or right build with
        # the tool renamed. Answering both in one call is what stops the
        # restart-the-client-and-look-again loop.
        "server": server_info(),
        "tools": [tool.model_dump(by_alias=True, exclude_none=True) for tool in matches],
    }
    if note:
        data["message"] = note
    if not matches and requested_name:
        close = difflib.get_close_matches(requested_name, sorted(catalog), n=3, cutoff=0.6)
        if close:
            data["did_you_mean"] = close
    return [content_success(data)]


_DEFAULT_PAGE_ITEMS = 50
_DEFAULT_PAGE_CHARS = 8000


@register(Tool(
    name="get_result",
    description="Pages back a result that was trimmed to fit the output budget (its envelope "
                "carries truncated.result_id and the cut paths). Lists page by item, strings by "
                "character. Only the last 16 trimmed results are kept.",
    inputSchema={
        "type": "object",
        "properties": {
            "result_id": {"type": "string", "description": "truncated.result_id from the trimmed result."},
            "path": {"type": "string", "description": "Field to read, e.g. data.events or data.results[3]. "
                                                      "Default: the whole payload."},
            "offset": {"type": "integer", "minimum": 0, "description": "First list item / character (default 0)."},
            "limit": {"type": "integer", "minimum": 1, "description": "Items (default 50) or characters "
                                                                     "(default 8000) to return."},
        },
        "required": ["result_id"],
    },
))
def get_result(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    from ..output_budget import STORE, STORE_SIZE, resolve_path

    result_id = arguments["result_id"]
    path = arguments.get("path") or ""
    payload = STORE.get(result_id)
    if payload is None:
        return [content_error(
            f"No stored result '{result_id}': only the last {STORE_SIZE} trimmed results are kept. "
            "Re-run the original call.",
            code="result_expired",
        )]
    try:
        node = resolve_path(payload, path)
    except (KeyError, IndexError) as exc:
        return [content_error(f"Path {path!r} not found in {result_id}: {exc}", code="invalid_argument")]

    offset = arguments.get("offset", 0)
    data: dict = {"result_id": result_id, "path": path or "(all)", "type": type(node).__name__}
    if isinstance(node, list):
        limit = arguments.get("limit", _DEFAULT_PAGE_ITEMS)
        page = node[offset:offset + limit]
        data.update(total=len(node), offset=offset, returned=len(page), items=page)
        end = offset + len(page)
    elif isinstance(node, str):
        limit = arguments.get("limit", _DEFAULT_PAGE_CHARS)
        page_text = node[offset:offset + limit]
        data.update(total_chars=len(node), offset=offset, returned_chars=len(page_text), text=page_text)
        end = offset + len(page_text)
    else:
        data["value"] = node
        return [content_success(data)]
    total = data.get("total", data.get("total_chars", 0))
    actions = None
    if end < total:
        data["next_offset"] = end
        where = f", path={path}" if path else ""
        actions = [f"get_result(result_id={result_id}{where}, offset={end})"]
    return [content_success(data, suggested_next_actions=actions)]


@register(Tool(
    name="get_session",
    description="Returns this session's record by view: 'journal' (every tool call with "
                "args/ok/summary/duration; supports limit), 'timeline' (compact human-readable "
                "replay), or 'metrics' (per-tool call counts, success/failure, durations).",
    inputSchema={
        "type": "object",
        "properties": {
            "view": {"type": "string", "enum": ["journal", "timeline", "metrics"], "description": "Which view (default journal)."},
            "limit": {"type": "integer", "description": "journal: return only the most recent N entries."}
        }
    }
))
def get_session(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    view = arguments.get("view", "journal")
    if view == "timeline":
        return [content_success({"run_id": ctx.session_journal.run_id, "timeline": ctx.session_journal.timeline()})]
    if view == "metrics":
        return [content_success({"run_id": ctx.session_journal.run_id, **compute_metrics(ctx.session_journal.get())})]
    if view == "journal":
        entries = ctx.session_journal.get(limit=arguments.get("limit"))
        return [content_success({"run_id": ctx.session_journal.run_id, "count": len(entries), "entries": entries})]
    raise ValueError(f"Unknown session view '{view}'. Use journal, timeline, or metrics.")


@register(Tool(
    name="clear_session_journal",
    description="Clears the session journal (keeps the run-id).",
    inputSchema={"type": "object", "properties": {}}
))
def clear_session_journal(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    ctx.session_journal.clear()
    return [content_success({"message": "Session journal cleared", "run_id": ctx.session_journal.run_id})]


@register(Tool(
    name="get_timeouts",
    description="Returns the current named GDB operation timeouts (connect, reset, memory, "
                "registers, source, run, download).",
    inputSchema={"type": "object", "properties": {}}
))
def get_timeouts(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    return [content_success({"timeouts": ctx.gdb_client.timeouts.as_dict()})]


@register(Tool(
    name="set_timeouts",
    description="Overrides one or more named timeouts (positive seconds). Useful for a slow "
                "or flaky probe. Recorded in the journal so replays are deterministic.",
    inputSchema={
        "type": "object",
        "properties": {
            "overrides": {
                "type": "object",
                "description": "Map of timeout name -> seconds, e.g. {\"memory\": 4.0, \"connect\": 8.0}."
            }
        },
        "required": ["overrides"]
    }
))
def set_timeouts(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    updated = ctx.gdb_client.timeouts.set(arguments["overrides"])
    return [content_success({"message": "Timeouts updated", "timeouts": updated})]


@register(Tool(
    name="report_issue",
    description="Records an MCP problem from THIS session — auto-bundling the session journal, "
                "metrics, and MCP version. Use mode='local' to save a sanitized Markdown note "
                "offline under ~/.stm32-gdb-mcp/issues/ (no gh CLI or network needed), or "
                "mode='github' (default) to file a GitHub issue via the gh CLI. Deduplicated per session.",
    inputSchema={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Short issue title, e.g. '[agent] session(action=start) ignores server_args'."},
            "description": {"type": "string", "description": "What you were doing and what went wrong."},
            "mode": {
                "type": "string",
                "enum": ["github", "local"],
                "description": "Where to record the issue: 'github' (default, via gh CLI) or 'local' (sanitized local Markdown note).",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional tags for local issue categorization (e.g. ['build', 'keil', 'ux']).",
            },
            "env": {"type": "string", "description": "Agent/IDE + model, e.g. 'Cursor / deepseek-v4-pro'."},
            "repo": {"type": "string", "description": "owner/repo to file under when mode='github' (default the MCP repo)."}
        },
        "required": ["title", "description"]
    }
))
def report_issue(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    from ..issue_reporter import save_local_issue

    title = arguments["title"]
    mode = (arguments.get("mode") or "github").lower()
    if mode not in ("github", "local"):
        return [content_error(
            f"Unsupported report_issue mode: {mode!r}. Use 'github' or 'local'.",
            code="invalid_argument",
        )]
    fp = f"{mode}:{issue_fingerprint(title)}"
    if fp in ctx.reported_issues:
        stored = ctx.reported_issues[fp]
        payload = {"message": "Already reported this session (deduplicated)", "mode": mode}
        if mode == "local":
            payload["path"] = stored
        else:
            payload["url"] = stored
        return [content_success(payload)]
    body = build_issue_body(
        description=arguments.get("description"),
        env=arguments.get("env"),
        version=mcp_version(),
        journal=ctx.session_journal.get(limit=25),
        metrics=compute_metrics(ctx.session_journal.get()),
    )
    if mode == "local":
        saved = save_local_issue(title, body, tags=arguments.get("tags"))
        ctx.reported_issues[fp] = saved["path"]
        return [content_success({
            "message": "Issue saved locally",
            "mode": "local",
            "path": saved["path"],
            "fingerprint": saved["fingerprint"],
        })]
    repo = arguments.get("repo") or DEFAULT_REPO
    result = ctx.fns.file_issue(repo, title, body)
    if result["ok"]:
        ctx.reported_issues[fp] = result["url"]
        return [content_success({"message": "Issue filed", "mode": "github", "url": result["url"], "repo": repo})]
    return [content_error(
        f"Could not file the issue automatically: {result['error']}",
        code="issue_filing_failed",
        raw_response={"repo": repo, "title": title, "prepared_body": result.get("body")},
        suggested_next_actions=["get_session"],
    )]
