"""Agent-facing UX: compact-mode default, mode-aware instructions, one name per
operation, and argument errors that say how to fix the call."""

import asyncio
import json
import re
from pathlib import Path

import pytest

from mcp_server import server_metadata
from mcp_server.env_flags import compact_mode_enabled, env_flag
from mcp_server.error_taxonomy import classify_error
from mcp_server.server import handle_call_tool, handle_list_tools
from mcp_server.tool_surface import (
    _LEGACY_IN_TEXT,
    MERGED,
    canonicalize_text,
    tool_ref,
)

ROOT = Path(__file__).resolve().parents[1]


def _payload(result):
    return json.loads(result[0].text)


def _call(name, arguments):
    return _payload(asyncio.run(handle_call_tool(name, arguments)))


# ------------------------------------------------------------------ env flags


@pytest.mark.parametrize("value", [None, "", "1", "true", "yes", "on", "TRUE"])
def test_compact_mode_is_on_unless_explicitly_disabled(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("STM32_GDB_MCP_COMPACT", raising=False)
    else:
        monkeypatch.setenv("STM32_GDB_MCP_COMPACT", value)
    assert compact_mode_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "False", " 0 "])
def test_compact_mode_can_be_turned_off(monkeypatch, value):
    # Any non-empty string used to turn compact mode ON -- including "0".
    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", value)
    assert compact_mode_enabled() is False


def test_env_flag_defaults_off_for_opt_in_switches(monkeypatch):
    monkeypatch.delenv("STM32_GDB_MCP_SOME_FLAG", raising=False)
    assert env_flag("STM32_GDB_MCP_SOME_FLAG") is False
    monkeypatch.setenv("STM32_GDB_MCP_SOME_FLAG", "0")
    assert env_flag("STM32_GDB_MCP_SOME_FLAG", default=True) is False


def test_default_surface_is_compact_and_mcp_info_says_so(monkeypatch):
    monkeypatch.delenv("STM32_GDB_MCP_COMPACT", raising=False)
    compact = {tool.name for tool in asyncio.run(handle_list_tools())}
    assert _call("mcp_info", {})["data"]["compact_mode"] is True

    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "0")
    full = {tool.name for tool in asyncio.run(handle_list_tools())}
    assert _call("mcp_info", {})["data"]["compact_mode"] is False

    assert compact < full
    assert {"call", "call_read", "session", "execution", "tool_help"} <= compact
    assert "snapshot" in full and "snapshot" not in compact


# ------------------------------------------------------------------ instructions


def test_compact_instructions_route_hidden_tools_through_call(monkeypatch):
    monkeypatch.delenv("STM32_GDB_MCP_COMPACT", raising=False)
    text = server_metadata.render_server_instructions()

    assert 'call_read(tool="snapshot", args={"scope": "rtos"})' in text
    assert 'call(tool="target_config", args={"action": "setup_swo"' in text
    assert 'call_read(tool="sample_pc", args={"enable": false})' in text
    # Visible tools are left as direct calls.
    assert "session(action=start)" in text
    assert "debug_profile(action=load" in text
    assert "execution(action=halt)" in text
    # No direct call to a hidden family outside the "Unlisted families" line.
    body = "\n".join(line for line in text.splitlines() if not line.startswith("Unlisted families"))
    for name in MERGED:
        if name in {t.name for t in asyncio.run(handle_list_tools())}:
            continue
        assert not re.search(rf"(?<![\w\"'.]){name}\(", body), name
    assert "Unlisted families" in text


def test_full_instructions_keep_direct_calls(monkeypatch):
    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "0")
    text = server_metadata.render_server_instructions()

    assert "snapshot(scope=rtos)" in text
    assert "debug_profile(action=load, path=...)" in text
    assert "target_config(action=setup_swo, hclk_hz=...)" in text
    assert "Unlisted families" not in text
    assert "{families}" not in text


# ------------------------------------------------------------------ one name per operation


def _legacy_hits(text: str) -> list[str]:
    return [m.group(0) for m in _LEGACY_IN_TEXT.finditer(text)]


def test_agent_facing_docs_use_family_names():
    for rel in ("skills/stm32-debug/SKILL.md", "skills/stm32-debug/reference/tool-map.md"):
        hits = _legacy_hits((ROOT / rel).read_text(encoding="utf-8"))
        assert not hits, f"{rel} still teaches legacy names: {sorted(set(hits))}"


@pytest.mark.parametrize("compact", ["1", "0"])
def test_instructions_and_descriptions_use_family_names(monkeypatch, compact):
    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", compact)
    assert not _legacy_hits(server_metadata.render_server_instructions())
    for tool in asyncio.run(handle_list_tools()):
        hits = _legacy_hits(tool.description or "")
        if tool.name in MERGED:
            # A family's own action list legitimately names its choices.
            hits = [h for h in hits if h.split("(")[0] not in MERGED[tool.name][1]]
        assert not hits, f"{tool.name} description uses legacy names: {hits}"


def test_hidden_tool_descriptions_use_family_names(monkeypatch):
    import mcp_server.server as server_module

    monkeypatch.setenv("STM32_GDB_MCP_DESIGN", "1")
    server_module._build_tool_catalogs()
    for tool in server_module._base_catalog.values():
        hits = _legacy_hits(tool.description or "")
        assert not hits, f"{tool.name} description uses legacy names: {hits}"


def test_error_hints_use_family_names():
    classified = classify_error("GDB is not running.")
    blob = json.dumps(classified)
    assert "session(action=start)" in blob
    assert not _legacy_hits(blob)


def test_canonicalize_text_rewrites_prose_but_not_literals_or_choices():
    assert canonicalize_text("Run start_debug_session first.") == "Run session(action=start) first."
    assert canonicalize_text("then recover_session(escalate=true)") == "then session(action=recover, escalate=true)"
    # Quoted tool-name literals still dispatch and are left alone.
    assert canonicalize_text("call(tool='start_debug_session')") == "call(tool='start_debug_session')"
    # Already canonical text is not rewritten again.
    already = "execution(action=run_and_wait) or action=halt|run_and_wait"
    assert canonicalize_text(already) == already
    assert canonicalize_text("my_start_debug_session_helper") == "my_start_debug_session_helper"


def test_tool_ref_wraps_hidden_tools_only_in_compact_mode(monkeypatch):
    monkeypatch.delenv("STM32_GDB_MCP_COMPACT", raising=False)
    assert tool_ref("snapshot(scope=rtos)") == 'call_read(tool="snapshot", args={"scope": "rtos"})'
    assert tool_ref("start_debug_session") == "session(action=start)"
    assert tool_ref("halt the core") == "halt the core"

    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "0")
    assert tool_ref("snapshot(scope=rtos)") == "snapshot(scope=rtos)"


def test_error_message_and_suggestions_agree_on_names():
    payload = _call("execution", {"action": "halt"})
    assert payload["ok"] is False
    blob = json.dumps(payload)
    assert "start_debug_session" not in blob
    assert "session(action=start)" in blob


# ------------------------------------------------------------------ argument errors


def test_bad_action_lists_choices_and_closest_match():
    payload = _call("session", {"action": "strat"})
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_argument"
    message = payload["error"]["message"]
    assert "'start'" in message and "'recover'" in message
    assert "Did you mean action='start'?" in message
    assert "tool_help(name=session)" in payload["suggested_next_actions"]


def test_missing_action_is_a_missing_argument():
    payload = _call("breakpoint", {"location": "main"})
    assert payload["error"]["code"] == "missing_argument"
    assert "Usage: breakpoint(" in payload["error"]["message"]


def test_a_typo_in_an_argument_name_is_refused_with_the_intended_name():
    payload = _call("breakpoint", {"action": "set", "location": "main", "condtion": "x > 3"})
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_argument"
    assert "'condtion' -> did you mean 'condition'?" in payload["error"]["message"]
    assert "Nothing was run" in payload["error"]["message"]


def test_missing_required_arguments_name_the_selected_action():
    payload = _call("breakpoint", {"action": "watch"})
    assert payload["error"]["code"] == "missing_argument"
    message = payload["error"]["message"]
    assert "breakpoint(action=watch)" in message
    assert "location" in message and "access_type" in message


def test_a_wrong_type_names_the_argument_and_explains_string_booleans():
    payload = _call("debug_profile", {"action": "set", "mcu": "STM32L431", "merge": "false"})
    assert payload["error"]["code"] == "invalid_argument"
    message = payload["error"]["message"]
    assert "'merge'" in message
    assert 'bool("false") is True' in message


def test_enum_violation_suggests_the_closest_value():
    payload = _call("get_session", {"view": "jurnal"})
    assert payload["error"]["code"] == "invalid_argument"
    assert "Did you mean 'journal'?" in payload["error"]["message"]


def test_an_argument_another_action_uses_is_ignored_with_a_warning():
    payload = _call("session", {"action": "list", "escalate": True})
    assert payload["ok"] is True
    assert any("'escalate' was ignored" in w and "action=recover" in w for w in payload["warnings"])


def test_an_unrelated_extra_argument_is_ignored_with_a_warning():
    payload = _call("mcp_info", {"zzz_unrelated": 1})
    assert payload["ok"] is True
    assert any("'zzz_unrelated' was ignored" in w for w in payload["warnings"])


def test_hidden_tools_reached_through_call_are_checked_too():
    payload = _call("call", {"tool": "breakpoint", "args": {"action": "set", "location": "main",
                                                             "condtion": "x"}})
    assert payload["ok"] is False
    assert "did you mean 'condition'" in payload["error"]["message"]


def test_valid_calls_carry_no_warnings():
    payload = _call("mcp_info", {})
    assert payload["ok"] is True
    assert "warnings" not in payload


# ------------------------------------------------------------------ tool_help


def test_tool_help_accepts_the_tool_alias():
    payload = _call("tool_help", {"tool": "session"})
    assert payload["ok"] is True
    assert [t["name"] for t in payload["data"]["tools"]] == ["session"]


def test_tool_help_maps_a_legacy_name_to_its_family():
    payload = _call("tool_help", {"name": "start_debug_session"})
    assert [t["name"] for t in payload["data"]["tools"]] == ["session"]
    assert "session(action=start)" in payload["data"]["message"]


def test_tool_help_suggests_close_names_for_a_miss():
    payload = _call("tool_help", {"name": "sesion"})
    assert payload["data"]["count"] == 0
    assert "session" in payload["data"]["did_you_mean"]
