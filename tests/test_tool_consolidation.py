"""Tests for hidden-tool consolidation (60 -> 48 full catalog) and backwards compatibility."""

import asyncio
import json

import mcp_server.server as server_module
from mcp_server.server import handle_call_tool, handle_list_tools
from mcp_server.tool_surface import canonicalize_suggested_action, read_only_dispatch_target


def _payload(result):
    content = result.content if hasattr(result, "content") else result
    return json.loads(content[0].text)


def _call(name, args=None):
    return _payload(asyncio.run(handle_call_tool(name, args or {})))


def test_full_non_design_catalog_shrank_and_keeps_compact_at_27(monkeypatch):
    monkeypatch.setenv("STM32_GDB_MCP_DESIGN", "0")
    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "0")
    full = {t.name for t in asyncio.run(handle_list_tools())}
    # 60 before consolidation -> 48 after grouping flash, svd, target_config,
    # debug_profile (+debug_config), frame (+read_call_stack), execution (+run_to_line/wait_for_stop),
    # session (+clear_journal), and absorbing typed_memory into read_memory/write_memory.
    assert len(full) == 48
    assert {"flash", "svd", "target_config", "debug_profile", "frame", "session", "execution"} <= full
    for retired in (
        "debug_config", "typed_memory",
        "flash_firmware", "flash_erase", "verify_flash", "load_symbols",
        "load_svd", "decode_peripheral_register",
        "read_call_stack", "clear_session_journal",
        "set_adapter_speed", "configure_debug_freeze", "setup_swo",
        "run_to_line", "wait_for_stop",
    ):
        assert retired not in full

    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "1")
    compact = {t.name for t in asyncio.run(handle_list_tools())}
    assert len(compact) == 27


def test_read_only_gate_allows_read_actions_of_consolidated_families():
    assert read_only_dispatch_target("flash", {"action": "verify"}) == "verify_flash"
    assert read_only_dispatch_target("flash", {"action": "program"}) is None
    assert read_only_dispatch_target("svd", {"action": "decode"}) == "decode_peripheral_register"
    assert read_only_dispatch_target("svd", {"action": "load"}) is None
    assert read_only_dispatch_target("debug_profile", {"action": "validate"}) == "validate_debug_config"
    assert read_only_dispatch_target("debug_profile", {"action": "load"}) is None
    assert read_only_dispatch_target("frame", {"action": "backtrace"}) == "read_call_stack"
    assert read_only_dispatch_target("execution", {"action": "wait_for_stop"}) == "wait_for_stop"
    assert read_only_dispatch_target("execution", {"action": "run_to_line"}) is None
    # Retired family names still pass the read-only gate for their read actions.
    assert read_only_dispatch_target("debug_config", {"action": "validate"}) == "validate_debug_config"
    assert read_only_dispatch_target("typed_memory", {"action": "read"}) == "read_typed_memory"
    assert read_only_dispatch_target("typed_memory", {"action": "write"}) is None


def test_retired_debug_config_and_debug_profile_validate_both_work():
    cfg = {"server_type": "openocd", "mcu": "STM32L431RC"}
    p_new = _call("debug_profile", {"action": "validate", "config": cfg})
    p_old = _call("debug_config", {"action": "validate", "config": cfg})
    assert p_new["ok"] is True and p_new["data"]["valid"] is True
    assert p_old["ok"] is True and p_old["data"]["valid"] is True


def test_tool_help_redirects_retired_families():
    res = _call("tool_help", {"name": "debug_config"})
    assert res["ok"] is True
    assert res["data"]["tools"][0]["name"] == "debug_profile"
    assert "merged into 'debug_profile'" in res["data"]["message"]


def test_read_memory_and_write_memory_typed_delegation(monkeypatch):
    class FakeGdb:
        def read_typed_memory(self, address, width_bits, count):
            return [{"type": "result", "message": "done", "payload": {"value": "0x0000002a"}}]

        def read_variable(self, expr):
            return [{"type": "result", "message": "done", "payload": {"value": "536870912"}}]

        def write_typed_memory(self, address, value, width_bits):
            return [{"type": "result", "message": "done", "payload": {"value": value}}]

    monkeypatch.setattr(server_module, "gdb_client", FakeGdb())

    # Typed read through read_memory
    r = _call("read_memory", {"address": "0x20000000", "width_bits": 32, "count": 1})
    assert r["ok"] is True
    assert r["data"]["width_bits"] == 32

    # Missing both length and width_bits gives clear error
    bad = _call("read_memory", {"address": "0x20000000"})
    assert bad["ok"] is False and bad["error"]["code"] == "missing_argument"

    # Typed write through write_memory (supports symbol expression too)
    w = _call("write_memory", {"address": "&g_val", "value": "4", "width_bits": 32})
    assert w["ok"] is True
    assert w["data"]["width_bits"] == 32

    # Legacy typed_memory family still dispatches
    w_old = _call("typed_memory", {"action": "write", "address": "0x20000000", "value": "4", "width_bits": 32})
    assert w_old["ok"] is True


def test_canonicalize_suggested_action_uses_new_families():
    assert canonicalize_suggested_action("load_debug_config") == "debug_profile(action=load)"
    assert canonicalize_suggested_action("flash_firmware") == "flash(action=program)"
    assert canonicalize_suggested_action("read_call_stack") == "frame(action=backtrace)"
    assert canonicalize_suggested_action("setup_swo") == "target_config(action=setup_swo)"
    assert canonicalize_suggested_action("debug_config(action=load)") == "debug_profile(action=load)"
    assert canonicalize_suggested_action("write_typed_memory") == "write_memory"
