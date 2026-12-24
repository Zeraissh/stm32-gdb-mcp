import json
from collections.abc import Sequence

from mcp.types import CallToolResult, TextContent

# Reference schema for the response envelope. It is intentionally NOT advertised
# per-tool (that repeated ~460 chars on every tool); tool_help and the server
# instructions describe it once. Fields other than "ok" are omitted when empty.
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "data": {},
        "error": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "code": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            },
            "required": ["message", "code"],
            "additionalProperties": False,
        },
        "raw_response": {},
        "suggested_next_actions": {
            "type": "array",
            "items": {"type": "string"},
        },
        # The fully-specified suggestions again, as tool calls ready to send:
        # {"tool": name, "args": {...}}. Guidance that still needs a value from
        # the agent ("read_memory(address=...)") appears only in the string form.
        "next_calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"tool": {"type": "string"}, "args": {"type": "object"}},
                "required": ["tool", "args"],
            },
        },
        # Present on tools that read target state. The server already tracks this
        # from GDB's own async records but never told the caller, so an agent had
        # no way to notice the core was stopped until some unrelated instrument
        # (a serial capture, a frozen tick counter) went quiet (issue #33).
        "core_state": {"enum": ["running", "halted"]},
        # Arguments the call carried that the tool ignored (see arg_validation).
        "warnings": {"type": "array", "items": {"type": "string"}},
        # Set when data/raw_response were trimmed to the output budget (see
        # output_budget); get_result(result_id=...) pages the full payload back.
        "truncated": {
            "type": "object",
            "properties": {
                "result_id": {"type": "string"},
                "chars": {"type": "integer"},
                "limit": {"type": "integer"},
                "cuts": {"type": "array", "items": {"type": "object"}},
                "more_cuts": {"type": "integer"},
                "note": {"type": "string"},
            },
        },
    },
    "required": ["ok"],
    "additionalProperties": False,
}


def verbose_raw_responses() -> bool:
    """Raw GDB/MI records ride along on successful results only when opted in."""
    from .env_flags import verbose_mode_enabled

    return verbose_mode_enabled()


def _canonical_message(container):
    """Copy of an error/data dict whose ``message`` uses current tool names."""
    if not isinstance(container, dict) or not isinstance(container.get("message"), str):
        return container
    from .tool_surface import canonicalize_text

    rewritten = canonicalize_text(container["message"])
    if rewritten == container["message"]:
        return container
    return {**container, "message": rewritten}


def _envelope(ok: bool, data=None, error=None, raw_response=None, suggested_next_actions=None,
              core_state=None) -> dict:
    response: dict = {"ok": ok}
    if data is not None:
        response["data"] = _canonical_message(data)
    if error is not None:
        response["error"] = _canonical_message(error)
    if raw_response is not None:
        response["raw_response"] = raw_response
    if suggested_next_actions:
        from .tool_surface import structured_call, tool_ref

        seen: set[str] = set()
        normalized: list[str] = []
        calls: list[dict] = []
        for item in suggested_next_actions:
            # Family form for legacy names, and call/call_read form for tools the
            # client cannot see -- a suggestion the agent cannot send is noise.
            canon = tool_ref(item)
            if canon not in seen:
                seen.add(canon)
                normalized.append(canon)
                call = structured_call(item)
                if call is not None and call not in calls:
                    calls.append(call)
        response["suggested_next_actions"] = normalized
        if calls:
            response["next_calls"] = calls
    if core_state is not None:
        response["core_state"] = core_state
    return response


def _dump(response: dict) -> str:
    return json.dumps(response, separators=(",", ":"))


def success_response(data=None, raw_response=None, suggested_next_actions=None, core_state=None):
    if not verbose_raw_responses():
        raw_response = None
    return _envelope(True, data=data, raw_response=raw_response,
                     suggested_next_actions=suggested_next_actions, core_state=core_state)


def content_success(data=None, raw_response=None, suggested_next_actions=None,
                    core_state=None) -> TextContent:
    return TextContent(
        type="text",
        text=_dump(success_response(data, raw_response, suggested_next_actions, core_state)),
    )


def content_error(message: str, code: str | None = None, raw_response=None,
                  suggested_next_actions=None, data=None, core_state=None) -> TextContent:
    return TextContent(
        type="text",
        text=_dump(error_response(message, code, raw_response, suggested_next_actions,
                                  data, core_state)),
    )


class _CompatibleCallToolResult(CallToolResult):
    def __getitem__(self, index):
        return self.content[index]


def call_tool_result(content: Sequence[TextContent]) -> CallToolResult:
    payload = parse_content_text(content[0])
    return _CompatibleCallToolResult(
        content=list(content),
        structuredContent=payload,
        isError=not bool(payload.get("ok")),
    )


def parse_content_text(content: TextContent) -> dict:
    return json.loads(content.text)


def with_warnings(content: Sequence[TextContent], warnings: Sequence[str]) -> list[TextContent]:
    """Attach ``warnings`` to the envelope in ``content[0]`` (no-op when empty or unparsable)."""
    if not warnings or not content:
        return list(content)
    try:
        payload = parse_content_text(content[0])
    except (ValueError, AttributeError):
        return list(content)
    payload["warnings"] = [*payload.get("warnings", []), *warnings]
    return [TextContent(type="text", text=_dump(payload)), *content[1:]]


def fit_content(content: Sequence[TextContent]) -> list[TextContent]:
    """Trim the envelope in ``content[0]`` to the output budget (see output_budget)."""
    from .output_budget import fit_to_budget, max_output_chars

    limit = max_output_chars()
    if not limit or not content or len(content[0].text) <= limit:
        return list(content)
    try:
        payload = parse_content_text(content[0])
    except (ValueError, AttributeError):
        return list(content)
    return [TextContent(type="text", text=_dump(fit_to_budget(payload, limit))), *content[1:]]


def error_response(message: str, code: str | None = None, raw_response=None,
                   suggested_next_actions=None, data=None, core_state=None):
    # Errors always keep raw_response: it is the evidence needed to diagnose them.
    # ``data`` lets a partial failure (a batch where some steps worked) report
    # ok:false without throwing away the per-step results. ``core_state`` matters
    # most here: the failure messages are the ones that GUESS at the run state.
    return _envelope(
        False,
        data=data,
        error={"message": message, "code": code},
        raw_response=raw_response,
        suggested_next_actions=suggested_next_actions,
        core_state=core_state,
    )
