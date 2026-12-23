"""Agent-UX round two: output budget, progress, zero-arg start, next_calls, lean schemas."""

import asyncio
import dataclasses
import inspect
import json
import time

import pytest

import mcp_server.server as server_module
from mcp_server import output_budget, progress, session_discovery
from mcp_server.server import handle_call_tool, handle_list_tools
from mcp_server.tool_response import success_response
from mcp_server.tool_surface import branch_for, structured_call
from mcp_server.tools.registry import REGISTRY


def _payload(result):
    content = result.content if hasattr(result, "content") else result
    return json.loads(content[0].text)


def _call(name, args=None):
    return _payload(asyncio.run(handle_call_tool(name, args or {})))


# ------------------------------------------------------------------ output budget


def test_small_payload_is_returned_untouched():
    payload = {"ok": True, "data": {"value": 1}}
    assert output_budget.fit_to_budget(payload, 2000) is payload


def test_large_list_is_trimmed_under_the_limit_and_keeps_the_envelope():
    payload = {
        "ok": False,
        "error": {"code": "x", "message": "kept"},
        "suggested_next_actions": ["snapshot(scope=full)"],
        "data": {"events": [{"i": i, "text": "y" * 50} for i in range(500)]},
    }
    out = output_budget.fit_to_budget(payload, 4000)

    assert len(json.dumps(out, separators=(",", ":"))) <= 4000
    assert out["ok"] is False and out["error"] == payload["error"]
    assert "snapshot(scope=full)" in out["suggested_next_actions"]
    info = out["truncated"]
    assert info["chars"] > 4000 and info["limit"] == 4000
    assert any(cut["path"] == "data.events" and cut["total"] == 500 for cut in info["cuts"])
    # The first suggestion pages the biggest cut back.
    assert out["suggested_next_actions"][0].startswith(f"get_result(result_id={info['result_id']}")
    assert out["next_calls"][0]["args"]["result_id"] == info["result_id"]


def test_long_string_is_cut_with_a_marker():
    out = output_budget.fit_to_budget({"ok": True, "data": {"log": "z" * 50000}}, 3000)
    assert "...[+" in out["data"]["log"]
    assert out["truncated"]["cuts"][0]["total_chars"] == 50000


def test_many_keys_fall_back_to_an_outline():
    data = {f"k{i}": i for i in range(3000)}
    out = output_budget.fit_to_budget({"ok": True, "data": data}, 2000)
    assert "_outline" in out["data"]
    assert "outline" in out["truncated"]["note"]


def test_budget_env(monkeypatch):
    monkeypatch.setenv("STM32_GDB_MCP_MAX_OUTPUT_CHARS", "0")
    assert output_budget.max_output_chars() == 0
    big = {"ok": True, "data": "x" * 100000}
    assert output_budget.fit_to_budget(big) is big
    monkeypatch.setenv("STM32_GDB_MCP_MAX_OUTPUT_CHARS", "10")
    assert output_budget.max_output_chars() == output_budget.MIN_OUTPUT_CHARS
    monkeypatch.setenv("STM32_GDB_MCP_MAX_OUTPUT_CHARS", "junk")
    assert output_budget.max_output_chars() == output_budget.DEFAULT_MAX_OUTPUT_CHARS


def test_resolve_path():
    payload = {"data": {"results": [{"x": 1}, {"x": 2}]}}
    assert output_budget.resolve_path(payload, "data.results[1].x") == 2
    assert output_budget.resolve_path(payload, "") is payload
    with pytest.raises(KeyError):
        output_budget.resolve_path(payload, "data.nope")
    with pytest.raises(IndexError):
        output_budget.resolve_path(payload, "data.results[9]")


def test_store_evicts_oldest():
    store = output_budget.ResultStore(size=2)
    first = store.put({"a": 1})
    store.put({"b": 2})
    store.put({"c": 3})
    assert store.get(first) is None


def test_get_result_pages_lists_and_strings():
    payload = {"ok": True, "data": {"items": list(range(120)), "log": "abcdef" * 3000}}
    out = output_budget.fit_to_budget(payload, 2500)
    rid = out["truncated"]["result_id"]

    page = _call("get_result", {"result_id": rid, "path": "data.items", "offset": 100})
    assert page["ok"] is True
    assert page["data"]["items"] == list(range(100, 120))
    assert "next_offset" not in page["data"]

    page = _call("get_result", {"result_id": rid, "path": "data.items", "limit": 10})
    assert page["data"]["next_offset"] == 10
    assert page["next_calls"][0]["args"] == {"result_id": rid, "path": "data.items", "offset": 10}

    text = _call("get_result", {"result_id": rid, "path": "data.log", "offset": 6, "limit": 6})
    assert text["data"]["text"] == "abcdef"

    scalar = _call("get_result", {"result_id": rid, "path": "data.items[3]"})
    assert scalar["data"]["value"] == 3


def test_get_result_errors():
    assert _call("get_result", {"result_id": "r999999"})["error"]["code"] == "result_expired"
    rid = output_budget.STORE.put({"data": {}})
    assert _call("get_result", {"result_id": rid, "path": "data.missing"})["error"]["code"] == "invalid_argument"


def test_handle_call_tool_applies_the_budget(monkeypatch):
    monkeypatch.setenv("STM32_GDB_MCP_MAX_OUTPUT_CHARS", "2000")
    full = _call("tool_help", {"name": "session"})
    assert full["ok"] is True
    assert "truncated" in full
    assert len(json.dumps(full, separators=(",", ":"))) <= 2000 + 200  # pretty-print slack only


def test_compact_surface_routes_the_page_call_through_call_read(monkeypatch):
    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "1")
    out = output_budget.fit_to_budget({"ok": True, "data": {"items": list(range(5000))}}, 2000)
    assert out["suggested_next_actions"][0].startswith('call_read(tool="get_result"')
    assert out["next_calls"][0]["tool"] == "call_read"
    assert out["next_calls"][0]["args"]["tool"] == "get_result"


# ------------------------------------------------------------------ progress


class _FakeSession:
    def __init__(self, with_message):
        self.calls = []
        self._with_message = with_message

    async def send_progress_notification(self, token, progress, total=None, **kwargs):
        self.calls.append((token, progress, total, kwargs.get("message")))


class _FakeSessionWithMessage(_FakeSession):
    async def send_progress_notification(self, token, progress, total=None, message=None):
        self.calls.append((token, progress, total, message))


def test_reporter_is_monotonic_and_only_sends_message_when_supported():
    async def scenario(session):
        reporter = progress.ProgressReporter(session, "tok", asyncio.get_running_loop())
        reporter.report("one")
        reporter.report("two", progress=0.5)  # going backwards is clamped
        reporter.report(heartbeat=True)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return reporter

    old = _FakeSession(False)
    asyncio.run(scenario(old))
    values = [call[1] for call in old.calls]
    assert values == sorted(values) and len(set(values)) == 3
    assert all(call[3] is None for call in old.calls)

    new = _FakeSessionWithMessage(True)
    reporter = asyncio.run(scenario(new))
    assert new.calls[0][3] == "one"
    assert reporter.last_message == "two"


def test_reporter_works_from_a_worker_thread():
    async def scenario():
        session = _FakeSessionWithMessage(True)
        reporter = progress.ProgressReporter(session, 7, asyncio.get_running_loop())
        await asyncio.to_thread(reporter.report, "from thread")
        await asyncio.sleep(0.05)
        return session

    session = asyncio.run(scenario())
    assert session.calls and session.calls[0][3] == "from thread"


def test_report_progress_is_a_noop_without_a_client():
    progress.report_progress("nobody listening")  # must not raise
    assert progress.install_for_request(server_module.server) is None


def test_heartbeat_reports_while_a_call_runs(monkeypatch):
    monkeypatch.setattr(progress, "HEARTBEAT_FIRST_SEC", 0.01)
    monkeypatch.setattr(progress, "HEARTBEAT_EVERY_SEC", 0.01)

    async def scenario():
        session = _FakeSessionWithMessage(True)
        reporter = progress.ProgressReporter(session, 1, asyncio.get_running_loop())
        reporter.last_message = "flashing"
        async with progress.heartbeat_while(reporter, "flash_and_run"):
            await asyncio.sleep(0.08)
        sent = len(session.calls)
        await asyncio.sleep(0.05)
        return session, sent

    session, sent = asyncio.run(scenario())
    assert sent >= 2
    assert len(session.calls) == sent  # stopped with the call
    assert "flash_and_run:" in session.calls[0][3] and "last: flashing" in session.calls[0][3]


def test_progress_reaches_a_real_client(monkeypatch):
    from mcp import ClientSession

    if "progress_callback" not in inspect.signature(ClientSession.call_tool).parameters:
        pytest.skip("this mcp SDK's client cannot request progress")
    from mcp.shared.memory import create_connected_server_and_client_session

    monkeypatch.setattr(progress, "HEARTBEAT_FIRST_SEC", 0.02)
    monkeypatch.setattr(progress, "HEARTBEAT_EVERY_SEC", 0.02)
    spec = REGISTRY["mcp_info"]

    def slow(ctx, arguments):
        progress.report_progress("stage one")
        time.sleep(0.15)
        return spec.handler(ctx, arguments)

    monkeypatch.setitem(REGISTRY, "mcp_info", dataclasses.replace(spec, handler=slow))
    seen = []

    async def on_progress(value, total, message=None):
        seen.append((value, message))

    async def scenario():
        async with create_connected_server_and_client_session(server_module.server) as client:
            return await client.call_tool("mcp_info", {}, progress_callback=on_progress)

    result = asyncio.run(scenario())
    assert result.isError is not True
    assert len(seen) >= 2
    assert [value for value, _ in seen] == sorted(value for value, _ in seen)


# ------------------------------------------------------------------ zero-arg start


def test_discovery_reads_mcu_from_an_ioc(tmp_path):
    (tmp_path / "board.ioc").write_text("Mcu.Name=STM32L431RCTx\nMcu.Package=LQFP64\n", encoding="utf-8")
    found = session_discovery.discover_start_config({}, cwd=str(tmp_path))

    assert found["root_source"] == "cwd"
    assert found["profile_updates"]["mcu"] == "STM32L431RCTx"
    assert found["profile_updates"]["server_type"] == "openocd"
    assert found["profile_updates"]["project_root"] == str(tmp_path.resolve())


def test_discovery_reads_a_keil_device(tmp_path):
    (tmp_path / "app.uvprojx").write_text("<Project><Device>STM32F407VGTx</Device></Project>", encoding="utf-8")
    found = session_discovery.discover_start_config({}, cwd=str(tmp_path))
    assert found["profile_updates"]["mcu"] == "STM32F407VGTx"


def test_discovery_loads_a_single_debug_config_and_ignores_other_yaml(tmp_path):
    (tmp_path / "CMakeLists.txt").write_text("project(x)\n", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (tmp_path / "board.yaml").write_text("server_type: openocd\nmcu: STM32G431RB\n", encoding="utf-8")
    found = session_discovery.discover_start_config({}, cwd=str(tmp_path))

    assert found["config_candidates"] == [str(tmp_path / "board.yaml")]
    assert found["config_path"].endswith("board.yaml")
    assert "server_type" not in found["profile_updates"]  # the config names it


def test_discovery_reports_ambiguous_configs(tmp_path):
    (tmp_path / "Makefile").write_text("all:\n", encoding="utf-8")
    for name in ("a.yaml", "b.yaml"):
        (tmp_path / name).write_text("mcu: STM32L431RC\n", encoding="utf-8")
    found = session_discovery.discover_start_config({}, cwd=str(tmp_path))
    assert "config_path" not in found
    assert any("2 debug configs" in note for note in found["notes"])


def test_discovery_root_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv(session_discovery.PROJECT_ROOT_ENV, str(tmp_path))
    assert session_discovery.resolve_project_root({}, cwd="/")[1] == "env"
    assert session_discovery.resolve_project_root({"project_root": str(tmp_path)})[1] == "profile"
    monkeypatch.delenv(session_discovery.PROJECT_ROOT_ENV)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert session_discovery.resolve_project_root({}, cwd=str(empty)) == (None, None)
    assert session_discovery.discover_start_config({}, cwd=str(empty))["notes"]


def test_zero_arg_start_fills_the_profile_and_says_so(tmp_path, monkeypatch):
    (tmp_path / "board.ioc").write_text("Mcu.Name=STM32L431RCTx\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    started = []

    class FakeManager:
        def start(self, server_type, args, adopt=True):
            started.append((server_type, args))
            return 3333

    from mcp_server.debug_profile import DebugProfileStore

    monkeypatch.setattr(server_module, "gdb_manager", FakeManager())
    monkeypatch.setattr(server_module, "debug_profile", DebugProfileStore())
    monkeypatch.setattr(server_module, "detect_probe", lambda: {"count": 0, "method": "test", "probes": []})

    payload = _call("start_debug_session")

    # No probe on this host, so it still cannot start -- but it got past
    # "server_type is required" and the error now names only what is missing.
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_target_config"
    assert "missing: probe" in payload["error"]["message"]
    found = payload["data"]["auto_discovered"]
    assert found["root_source"] == "cwd"
    assert found["profile_set"]["mcu"] == "STM32L431RCTx"
    assert server_module.debug_profile.get()["mcu"] == "STM32L431RCTx"
    assert started == []


def test_explicit_server_args_skip_discovery(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(session_discovery, "discover_start_config", lambda *a, **k: called.append(1) or {})
    from mcp_server.tools import session_tools

    monkeypatch.setattr(session_tools, "discover_start_config", lambda *a, **k: called.append(1) or {})
    assert session_tools._auto_discover(None, {"server_type": "openocd", "server_args": ["-f", "x"]}, {}) is None
    assert session_tools._auto_discover(None, {}, {"server_type": "jlink"}) is None
    assert called == []


# ------------------------------------------------------------------ next_calls


def test_structured_call_cases():
    assert structured_call("session(action=start)") == {"tool": "session", "args": {"action": "start"}}
    assert structured_call("capture_state") == {"tool": "capture_state", "args": {}}
    # Placeholders and prose are guidance, not calls.
    assert structured_call("read_memory(address=..., length=4)") is None
    assert structured_call("Check the wiring") is None
    assert structured_call("not_a_tool(x=1)") is None
    # A required argument missing -> not executable.
    assert structured_call("read_memory(length=4)") is None


def test_structured_call_wraps_hidden_tools(monkeypatch):
    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "1")
    assert structured_call("snapshot(scope=rtos)") == {
        "tool": "call_read", "args": {"tool": "snapshot", "args": {"scope": "rtos"}},
    }


def test_envelope_lists_only_executable_suggestions():
    response = success_response({}, suggested_next_actions=["session(action=start)", "inspect the board"])
    assert response["next_calls"] == [{"tool": "session", "args": {"action": "start"}}]
    assert "next_calls" not in success_response({}, suggested_next_actions=["inspect the board"])


# ------------------------------------------------------------------ lean schemas


def test_family_branches_carry_only_information():
    tools = {tool.name: tool for tool in asyncio.run(handle_list_tools())}
    for tool in tools.values():
        for branch in tool.inputSchema.get("oneOf", []):
            assert "title" not in branch
    hub = tools["hub"].inputSchema
    # describe/cycle/measure/discover need nothing extra: folded into one enum branch.
    folded = branch_for(hub, "action", "describe")
    assert folded is branch_for(hub, "action", "cycle")
    assert set(folded["properties"]["action"]["enum"]) >= {"describe", "cycle", "measure", "discover"}
    assert branch_for(hub, "action", "power")["required"] == ["action", "state"]
    # Every action stays admitted by exactly one branch.
    for name in ("hub", "breakpoint", "logging", "session"):
        schema = tools[name].inputSchema
        for choice in schema["properties"]["action"]["enum"]:
            if "oneOf" in schema:
                hits = [b for b in schema["oneOf"] if branch_for({"oneOf": [b]}, "action", choice)]
                assert len(hits) == 1, (name, choice)


def test_optional_prefix_is_dropped_from_advertised_descriptions():
    tools = {tool.name: tool for tool in asyncio.run(handle_list_tools())}
    for tool in tools.values():
        for prop, spec in tool.inputSchema.get("properties", {}).items():
            assert not str(spec.get("description", "")).startswith("Optional "), (tool.name, prop)


def test_compact_surface_stays_within_its_token_budget(monkeypatch):
    monkeypatch.delenv("STM32_GDB_MCP_COMPACT", raising=False)
    tools = asyncio.run(handle_list_tools())
    size = sum(len(json.dumps(t.model_dump(exclude_none=True))) for t in tools)
    assert len(tools) == 27
    # Was 44.2k before branch folding and description trimming; keep it from creeping back.
    assert size < 43000, size
