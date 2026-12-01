"""Profile reload and the design-tool listing switch."""

import asyncio
import json

from mcp_server.server import handle_call_tool, handle_list_tools


def _payload(result):
    content = result.content if hasattr(result, "content") else result
    return json.loads(content[0].text)


def test_a_loaded_config_returns_after_the_session_is_dropped(tmp_path):
    import mcp_server.server as server_module

    path = tmp_path / "board.yaml"
    path.write_text("mcu: STM32L431CCUx\nprobe: stlink\n", encoding="utf-8")
    sid = "restore-board"
    loaded = _payload(asyncio.run(handle_call_tool(
        "debug_config", {"action": "load", "path": str(path), "session": sid})))
    assert loaded["ok"] is True
    assert loaded["data"]["validation"]["valid"] is True

    server_module.session_manager.sessions.pop(sid)
    restored = _payload(asyncio.run(handle_call_tool(
        "debug_profile", {"action": "get", "session": sid})))

    assert restored["data"]["mcu"] == "STM32L431CCUx"
    assert restored["data"]["probe"] == "stlink"


def test_one_session_does_not_inherit_anothers_config(tmp_path):
    path = tmp_path / "board.yaml"
    path.write_text("mcu: STM32F407VGTx\n", encoding="utf-8")
    asyncio.run(handle_call_tool(
        "debug_config", {"action": "load", "path": str(path), "session": "restore-owner"}))

    other = _payload(asyncio.run(handle_call_tool(
        "debug_profile", {"action": "get", "session": "restore-other"})))

    assert "mcu" not in other["data"]


def test_restore_can_be_disabled(tmp_path, monkeypatch):
    import mcp_server.server as server_module

    path = tmp_path / "board.yaml"
    path.write_text("mcu: STM32L151RCTx\n", encoding="utf-8")
    sid = "restore-off"
    asyncio.run(handle_call_tool(
        "debug_config", {"action": "load", "path": str(path), "session": sid}))
    server_module.session_manager.sessions.pop(sid)
    monkeypatch.setenv("STM32_GDB_MCP_RESTORE_PROFILE", "0")

    restored = _payload(asyncio.run(handle_call_tool(
        "debug_profile", {"action": "get", "session": sid})))

    assert "mcu" not in restored["data"]


def test_design_tools_stay_unlisted_until_requested_and_remain_callable(monkeypatch):
    monkeypatch.delenv("STM32_GDB_MCP_DESIGN", raising=False)
    monkeypatch.delenv("STM32_GDB_MCP_COMPACT", raising=False)
    names = {tool.name for tool in asyncio.run(handle_list_tools())}

    assert "start_debug_session" in names
    assert "run_pipeline" not in names
    assert "import_netlist" not in names

    payload = _payload(asyncio.run(handle_call_tool("describe_acceptance", {})))
    if not payload["ok"]:
        assert payload["error"]["code"] != "unknown_tool"


def test_plugin_launcher_writes_an_import_failure(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    log = tmp_path / "startup.log"
    env = os.environ.copy()
    env["STM32_GDB_MCP_STARTUP_LOG"] = str(log)
    env["PYTHONPATH"] = ""
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    script = Path(__file__).resolve().parents[1] / "scripts" / "run_mcp_server.py"
    result = subprocess.run(
        [sys.executable, "-S", str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 1
    text = log.read_text(encoding="utf-8")
    assert "failed to import" in text
    assert "python:" in text
