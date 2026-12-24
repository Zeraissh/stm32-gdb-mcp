"""Argument checking that tells an agent how to fix its call.

The MCP SDK's own input validation answered a bad family call with a protocol
error -- ``Input validation error: {'action': 'bogus'} is not valid under any of
the given schemas`` -- outside the JSON envelope, naming neither the valid
actions nor the argument at fault. And it never looked at argument NAMES: the
schemas do not forbid extra properties, so ``breakpoint(action=set,
condtion="x")`` silently set an UNCONDITIONAL breakpoint, and the agent then
reasoned from a stop that its condition never gated.

This module replaces that check (server.py registers the call handler with
``validate_input=False`` and calls :func:`check_arguments` instead):

* a family is checked against the schema of the action actually selected, so
  ``breakpoint(action=watch)`` reports ``location``/``access_type`` as missing
  rather than "not valid under any of the given schemas";
* an unknown argument that is a near-miss of an accepted one is refused with
  the intended name (a typo changes behaviour silently, which is worse than
  failing);
* any other unknown argument is reported back in ``warnings`` and ignored;
* type/enum violations name the argument, the problem, and the usage line.
"""

from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field

from jsonschema import Draft202012Validator
from mcp.types import TextContent, Tool

from .tool_response import content_error
from .tool_surface import MERGED, family_spec

# Dispatchers check their own envelopes (steps/tool/args) and forward each inner
# call back through the handler, where it is checked in turn.
SKIP = frozenset({"call", "call_read", "batch", "batch_read", "run_scenario"})


@dataclass
class ArgumentCheck:
    error: list[TextContent] | None = None
    warnings: list[str] = field(default_factory=list)


def _usage(name: str, choice: str | None = None) -> str:
    """The arg_help usage for a family (or one of its actions), '' for singles."""
    family = MERGED.get(name)
    if family is None:
        return ""
    discriminator, _mapping, _summary, arg_help = family
    if choice is None:
        return f"Usage: {name}({arg_help.rstrip('.')})"
    match = re.search(rf"(?<![\w]){re.escape(choice)}(\([^)]*\))?", arg_help.split(f"{discriminator}=", 1)[-1])
    params = match.group(1) if match and match.group(1) else "()"
    return f"Usage: {name}({discriminator}={choice}{', ' + params[1:-1] if params != '()' else ''})."


def _close(word: str, candidates) -> str | None:
    found = difflib.get_close_matches(word, sorted(candidates), n=1, cutoff=0.75)
    return found[0] if found else None


def _family_target(name: str, arguments: dict, base_catalog: dict[str, Tool]):
    """(label, schema, args_to_check, usage) for a family call, or an error list."""
    spec = family_spec(name)
    assert spec is not None
    discriminator, mapping = spec
    choice = arguments.get(discriminator)
    choices = list(mapping)
    if choice is None:
        return [content_error(
            f"{name} needs '{discriminator}', one of {choices}. {_usage(name)}".rstrip(),
            code="missing_argument",
            suggested_next_actions=[f"tool_help(name={name})"],
        )]
    if not isinstance(choice, str) or choice not in mapping:
        hint = _close(str(choice), choices)
        did_you_mean = f" Did you mean {discriminator}='{hint}'?" if hint else ""
        return [content_error(
            f"{name}: {discriminator}={choice!r} is not one of {choices}.{did_you_mean} {_usage(name)}".rstrip(),
            code="invalid_argument",
            suggested_next_actions=[f"tool_help(name={name})"],
        )]
    target = base_catalog.get(mapping[choice])
    if target is None:
        return None
    rest = {k: v for k, v in arguments.items() if k != discriminator}
    return f"{name}({discriminator}={choice})", target.inputSchema, rest, _usage(name, choice)


def _other_actions_using(name: str, arg: str, chosen: str, base_catalog: dict[str, Tool]) -> list[str]:
    spec = family_spec(name)
    if spec is None:
        return []
    _discriminator, mapping = spec
    users = []
    for choice, tool_name in mapping.items():
        tool = base_catalog.get(tool_name)
        if choice != chosen and tool and arg in (tool.inputSchema.get("properties") or {}):
            users.append(choice)
    return users


def check_arguments(name: str, arguments: dict, *, catalog: dict[str, Tool],
                    base_catalog: dict[str, Tool]) -> ArgumentCheck:
    """Validate one tool call. Unknown tool names pass through to the dispatcher."""
    if name in SKIP or not isinstance(arguments, dict):
        return ArgumentCheck()

    spec = family_spec(name)
    if spec is not None:
        resolved = _family_target(name, arguments, base_catalog)
        if resolved is None:
            return ArgumentCheck()
        if isinstance(resolved, list):
            return ArgumentCheck(error=resolved)
        label, schema, args, usage = resolved
        chosen = arguments.get(spec[0])
    else:
        tool = catalog.get(name) or base_catalog.get(name)
        if tool is None:
            return ArgumentCheck()
        label, schema, args, usage, chosen = name, tool.inputSchema, arguments, "", None

    properties = schema.get("properties") or {}
    accepted = set(properties) | {"session"}
    provided = set(args)

    unknown = [key for key in args if key not in accepted]
    typos = {key: _close(key, accepted - provided) for key in unknown}
    typos = {key: fix for key, fix in typos.items() if fix}
    accepted_list = ", ".join(sorted(set(properties))) or "(none)"
    if typos:
        fixes = "; ".join(f"'{key}' -> did you mean '{fix}'?" for key, fix in typos.items())
        return ArgumentCheck(error=[content_error(
            f"Unknown argument for {label}: {fixes} Nothing was run, because an ignored "
            f"argument silently changes what the call does. Accepted: {accepted_list}. {usage}".rstrip(),
            code="invalid_argument",
            suggested_next_actions=[f"tool_help(name={name})"],
        )])

    missing = [key for key in schema.get("required") or [] if key not in args]
    if missing:
        return ArgumentCheck(error=[content_error(
            f"Missing required argument(s) for {label}: {', '.join(missing)}. {usage}".rstrip(),
            code="missing_argument",
            suggested_next_actions=[f"tool_help(name={name})"],
        )])

    known_args = {k: v for k, v in args.items() if k in properties}
    type_schema = {k: v for k, v in schema.items() if k not in ("required", "oneOf", "anyOf", "allOf")}
    errors = sorted(Draft202012Validator(type_schema).iter_errors(known_args), key=lambda e: list(e.path))
    if errors:
        problems = []
        for err in errors[:3]:
            where = ".".join(str(p) for p in err.path) or "(arguments)"
            detail = err.message
            if err.validator == "enum" and isinstance(err.instance, str) and isinstance(err.validator_value, (list, tuple)):
                hint = _close(err.instance, [str(v) for v in err.validator_value])
                if hint:
                    detail += f" Did you mean '{hint}'?"
            if err.validator == "type" and err.validator_value == "boolean" and isinstance(err.instance, str):
                detail += (f" Send a JSON true/false, not a string: bool({json.dumps(err.instance)}) is True, "
                           "so coercing it could mean the opposite of what was asked.")
            problems.append(f"'{where}': {detail}")
        return ArgumentCheck(error=[content_error(
            f"Invalid argument(s) for {label}: {'; '.join(problems)}. {usage}".rstrip(),
            code="invalid_argument",
            suggested_next_actions=[f"tool_help(name={name})"],
        )])

    warnings = []
    for key in unknown:
        users = _other_actions_using(name, key, chosen, base_catalog) if chosen else []
        if users:
            warnings.append(f"'{key}' was ignored: {label} does not use it "
                            f"(only {MERGED[name][0]}={'|'.join(users)} does).")
        else:
            warnings.append(f"'{key}' was ignored: {label} has no such argument. Accepted: {accepted_list}.")
    return ArgumentCheck(warnings=warnings)
