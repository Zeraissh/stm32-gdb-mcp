"""Unit tests for MCP Resources/Prompts, mcp_info enrichment, profile_memory, and startup_log."""

import asyncio
import json

import pytest

from mcp_server import profile_memory, server, startup_log
from mcp_server.resources_prompts import PROMPTS, RESOURCES


class TestResourcesAndPrompts:
    def test_list_resources_exposes_three_readonly_uris(self):
        resources = asyncio.run(server.handle_list_resources())
        uris = {str(r.uri) for r in resources}
        assert uris == {
            "stm32://session/state",
            "stm32://project/profile",
            "stm32://flight/digest",
        }

    def test_read_session_state_resource(self):
        raw = asyncio.run(server.handle_read_resource("stm32://session/state"))
        data = json.loads(raw)
        assert "run_id" in data
        assert "gdb_connected" in data
        assert "metrics" in data

    def test_read_project_profile_resource(self):
        raw = asyncio.run(server.handle_read_resource("stm32://project/profile"))
        data = json.loads(raw)
        assert isinstance(data, dict)

    def test_read_flight_digest_resource(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STM32_GDB_MCP_LOG_DIR", str(tmp_path))
        raw = asyncio.run(server.handle_read_resource("stm32://flight/digest"))
        data = json.loads(raw)
        assert data["totals"]["calls"] == 0

    def test_read_unknown_resource_raises(self):
        with pytest.raises(ValueError, match="Unknown resource URI"):
            asyncio.run(server.handle_read_resource("stm32://unknown/thing"))

    def test_list_and_get_prompts(self):
        prompts = asyncio.run(server.handle_list_prompts())
        names = {p.name for p in prompts}
        assert names == {"diagnose-hardfault", "bringup-board", "review-friction"}

        hf = asyncio.run(server.handle_get_prompt("diagnose-hardfault", {"mcu": "STM32F407VG"}))
        assert "STM32F407VG" in hf.messages[0].content.text
        assert "reconstruct_fault_context" in hf.messages[0].content.text

        bu = asyncio.run(server.handle_get_prompt("bringup-board", {"project_root": "/fw"}))
        assert "/fw" in bu.messages[0].content.text

        rf = asyncio.run(server.handle_get_prompt("review-friction", {"days": "14"}))
        assert "14" in rf.messages[0].content.text

    def test_get_unknown_prompt_raises(self):
        with pytest.raises(ValueError, match="Unknown prompt"):
            asyncio.run(server.handle_get_prompt("no-such-prompt"))


class TestMcpInfoEnrichment:
    def test_mcp_info_reports_flight_recorder_and_protocol_counts(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STM32_GDB_MCP_LOG_DIR", str(tmp_path))
        monkeypatch.delenv("STM32_GDB_MCP_FLIGHT_LOG", raising=False)
        res = asyncio.run(server.handle_call_tool("mcp_info", {}))
        payload = json.loads(res[0].text)
        assert payload["ok"] is True
        data = payload["data"]
        assert data["resources_count"] == len(RESOURCES)
        assert data["prompts_count"] == len(PROMPTS)
        assert data["flight_recorder"]["enabled"] is True
        assert data["flight_recorder"]["disable_env"] == "STM32_GDB_MCP_FLIGHT_LOG=0"
        assert data["flight_recorder"]["log_dir"] == str(tmp_path)


class TestProfileMemory:
    def test_remember_and_restore_roundtrip(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STM32_GDB_MCP_STATE_DIR", str(tmp_path))
        assert profile_memory.state_dir() == str(tmp_path)
        assert profile_memory.remembered_config("board_a") is None

        profile_memory.remember_loaded_config("board_a", "/proj/board_a.yaml")
        profile_memory.remember_loaded_config("", "/proj/default.yaml")
        assert profile_memory.remembered_config("board_a") == "/proj/board_a.yaml"
        assert profile_memory.remembered_config("default") == "/proj/default.yaml"

    def test_restore_enabled_env_toggle(self, monkeypatch):
        monkeypatch.delenv("STM32_GDB_MCP_RESTORE_PROFILE", raising=False)
        assert profile_memory.restore_enabled() is True
        monkeypatch.setenv("STM32_GDB_MCP_RESTORE_PROFILE", "0")
        assert profile_memory.restore_enabled() is False

    def test_corrupt_json_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STM32_GDB_MCP_STATE_DIR", str(tmp_path))
        (tmp_path / "loaded-configs.json").write_text("{not-valid-json", encoding="utf-8")
        assert profile_memory.remembered_config("default") is None


class TestStartupLog:
    def test_write_and_read_startup_log_override(self, tmp_path, monkeypatch):
        target = tmp_path / "nested" / "startup.log"
        monkeypatch.setenv("STM32_GDB_MCP_STARTUP_LOG", str(target))
        assert startup_log.startup_log_path() == str(target)
        startup_log.write_startup_log("boom traceback\n")
        assert target.read_text(encoding="utf-8") == "boom traceback\n"

    def test_default_startup_log_path_ends_with_startup_log(self, monkeypatch):
        monkeypatch.delenv("STM32_GDB_MCP_STARTUP_LOG", raising=False)
        assert startup_log.startup_log_path().endswith("startup.log")
