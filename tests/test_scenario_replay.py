"""Tests for Session-to-Scenario export, assertion replay, JUnit XML, and unattended CLI."""

from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

from mcp_server import scenario, scenario_match, server
from mcp_server.session_journal import SessionJournal


def _unwrap(res):
    content = res.content if hasattr(res, "content") else res
    return json.loads(content[0].text)


# ------------------------------------------------------------------ shared matcher module


def test_scenario_match_substitute_and_paths():
    env = {"PORT": 3333, "HOST": "127.0.0.1", "NESTED": {"k": "v"}}
    assert scenario_match.substitute("${PORT}", env) == 3333
    assert scenario_match.substitute("${HOST}:${PORT}", env) == "127.0.0.1:3333"
    assert scenario_match.substitute({"list": ["${PORT}", "${HOST}"]}, env) == {
        "list": [3333, "127.0.0.1"]
    }
    with pytest.raises(KeyError):
        scenario_match.substitute("${UNSET}", env)

    obj = {"data": {"items": [{"id": 10}, {"id": 20}]}}
    assert scenario_match.get_path(obj, "data.items[0].id") == 10
    assert scenario_match.get_path(obj, "data.items[-1].id") == 20
    assert scenario_match.get_path(obj, "data.items[5].id") is scenario_match.MISSING
    assert scenario_match.get_path(obj, "data.nope") is scenario_match.MISSING


def test_scenario_match_operators_and_expectations():
    assert scenario_match.match_value(10, {"gt": 5, "lte": 10}) is None
    assert scenario_match.match_value(10, {"in": [5, 10, 15]}) is None
    assert scenario_match.match_value("HardFault", {"contains": "Fault", "regex": r"^Hard"}) is None
    assert scenario_match.match_value([1, 2, 3], {"len_gte": 2, "len_lte": 3}) is None
    assert scenario_match.match_value(scenario_match.MISSING, {"exists": False}) is None
    assert scenario_match.match_value("abc", {"type": "int"}) is not None

    payload = {
        "ok": True,
        "core_state": "halted",
        "data": {"value": 42, "core": "Cortex-M3"},
    }
    assert scenario_match.check_expectations(
        payload,
        json.dumps(payload),
        is_error=False,
        expect={
            "ok": True,
            "core_state": "halted",
            "paths": {"data.value": {"gte": 40}, "data.core": "Cortex-M3"},
            "text_contains": ["Cortex-M3"],
            "text_not_contains": ["HardFault"],
        },
    ) == []

    failures = scenario_match.check_expectations(
        payload,
        json.dumps(payload),
        is_error=False,
        expect={"ok": True, "paths": {"data.value": 99}},
    )
    assert len(failures) == 1
    assert "data.value" in failures[0]


# ------------------------------------------------------------------ journal snapshot & export


def test_extract_stable_assertions_and_export_from_journal():
    journal = SessionJournal()

    # Noise and failed calls should be dropped.
    journal.record("get_session", {"view": "compact"}, ok=True, summary="ok")
    journal.record("mcp_info", {}, ok=True, summary="ok")
    journal.record("read_variable", {"name": "missing"}, ok=False, error={"code": "gdb_error"})

    # Legacy tool name should be canonicalized into family form.
    start_payload = {"ok": True, "data": {"server_type": "remote", "symbols_loaded": True}}
    journal.record(
        "start_debug_session",
        {"server_type": "remote", "server_args": ["localhost:3333"]},
        ok=True,
        snapshot=scenario.extract_stable_assertions("start_debug_session", {}, start_payload),
    )

    sc_payload = {"ok": True, "data": {"core": "Cortex-M3", "cpuid": "0x410fc231"}}
    journal.record(
        "self_check",
        {},
        ok=True,
        snapshot=scenario.extract_stable_assertions("self_check", {}, sc_payload),
    )

    rv_payload = {"ok": True, "data": {"name": "g_ticks", "value": "123"}}
    journal.record(
        "read_variable",
        {"name": "g_ticks"},
        ok=True,
        snapshot=scenario.extract_stable_assertions("read_variable", {"name": "g_ticks"}, rv_payload),
    )

    stop_payload = {"ok": True, "data": {"stopped": True}}
    journal.record(
        "stop_debug_session",
        {},
        ok=True,
        snapshot=scenario.extract_stable_assertions("stop_debug_session", {}, stop_payload),
    )

    exported = scenario.export_from_journal(journal.entries, name="demo_repro")
    assert exported["name"] == "demo_repro"
    steps = exported["steps"]
    assert len(steps) == 4

    assert steps[0]["tool"] == "session"
    assert steps[0]["args"]["action"] == "start"
    assert steps[0]["expect"] == {"ok": True}

    assert steps[1]["tool"] == "self_check"
    assert steps[1]["expect"]["paths"]["data.core"] == "Cortex-M3"
    assert steps[1]["expect"]["paths"]["data.cpuid"] == "0x410fc231"

    assert steps[2]["tool"] == "read_variable"
    assert steps[2]["args"] == {"name": "g_ticks"}
    assert steps[2]["expect"]["paths"]["data.value"] == "123"

    assert steps[3]["tool"] == "session"
    assert steps[3]["args"] == {"action": "stop"}
    assert steps[3]["always_run"] is True


# ------------------------------------------------------------------ replay engine


def test_replay_scenario_expect_save_and_always_run():
    calls: list[tuple[str, dict]] = []

    async def fake_run(tool: str, args: dict):
        calls.append((tool, args))
        if tool == "step_a":
            return {"ok": True, "data": {"addr": "0x20000100", "val": 7}}
        if tool == "step_b":
            return {"ok": True, "data": {"echo": args.get("target")}}
        if tool == "step_fail":
            return {"ok": True, "data": {"status": "bad"}}
        if tool == "cleanup":
            return {"ok": True, "data": {"cleaned": True}}
        return {"ok": False, "error": {"code": "unknown", "message": "nope"}}

    steps = [
        {
            "name": "read addr",
            "tool": "step_a",
            "args": {},
            "expect": {"ok": True, "paths": {"data.val": {"gte": 5}}},
            "save": {"ADDR": "data.addr"},
        },
        {
            "name": "use saved var",
            "tool": "step_b",
            "args": {"target": "${ADDR}", "tag": "${TAG}"},
            "expect": {"ok": True, "paths": {"data.echo": "0x20000100"}},
        },
        {
            "name": "assertion failure",
            "tool": "step_fail",
            "args": {},
            "expect": {"ok": True, "paths": {"data.status": "good"}},
        },
        {
            "name": "skipped step",
            "tool": "step_b",
            "args": {"target": "never"},
        },
        {
            "name": "always cleanup",
            "tool": "cleanup",
            "args": {},
            "always_run": True,
        },
    ]

    report = asyncio.run(
        scenario.replay_scenario(steps, fake_run, stop_on_failure=True, variables={"TAG": "ci"})
    )
    assert report["ok"] is False
    assert report["passed"] == 3  # step_a, step_b, cleanup
    assert report["completed"] == 4  # skipped step did not run
    assert [c[0] for c in calls] == ["step_a", "step_b", "step_fail", "cleanup"]
    assert report["steps"][2]["ok"] is False
    assert any("data.status" in f for f in report["steps"][2]["failures"])
    assert report["steps"][3]["tool"] == "cleanup"
    assert report["steps"][3]["ok"] is True


# ------------------------------------------------------------------ MCP integration (view=scenario + call_read guard + run_scenario)


def test_session_get_scenario_view_and_call_read_guard(tmp_path: Path):
    server.session_journal.clear()
    server.session_journal.record(
        "set_debug_profile",
        {"mcu": "STM32L151C8"},
        ok=True,
        snapshot={"data.mcu": "STM32L151C8"},
    )

    # In-memory view via call_read succeeds (read-only).
    preview = _unwrap(asyncio.run(server.handle_call_tool(
        "call_read",
        {"tool": "session", "args": {"action": "get", "view": "scenario", "name": "preview_test"}},
    )))
    assert preview["ok"] is True
    assert preview["data"]["step_count"] == 1
    assert preview["data"]["scenario"]["name"] == "preview_test"
    assert preview["data"]["scenario"]["steps"][0]["tool"] == "debug_profile"

    # Writing to disk via call_read is blocked by READ_ONLY_ARG_GUARDS.
    out_yaml = tmp_path / "exported.yaml"
    blocked = _unwrap(asyncio.run(server.handle_call_tool(
        "call_read",
        {"tool": "session", "args": {"action": "get", "view": "scenario", "output_path": str(out_yaml)}},
    )))
    assert blocked["ok"] is False
    assert blocked["error"]["code"] == "not_read_only"
    assert not out_yaml.exists()

    # Writing to disk via normal session(action=get, view=scenario, output_path=...) succeeds.
    saved = _unwrap(asyncio.run(server.handle_call_tool(
        "session",
        {"action": "get", "view": "scenario", "name": "saved_test", "output_path": str(out_yaml)},
    )))
    assert saved["ok"] is True
    assert Path(saved["data"]["path"]).exists()
    loaded = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))
    assert loaded["name"] == "saved_test"
    assert len(loaded["steps"]) == 1


def test_run_scenario_mcp_tool_loads_yaml_and_unwraps_result(tmp_path: Path):
    scen_file = tmp_path / "info.yaml"
    scenario.save_scenario(scen_file, {
        "name": "mcp_info_yaml",
        "variables": {"EXPECTED_SERVER": "stm32-gdb-mcp"},
        "steps": [
            {
                "name": "query mcp_info",
                "tool": "mcp_info",
                "args": {},
                "expect": {
                    "ok": True,
                    "paths": {"data.name": "${EXPECTED_SERVER}"},
                },
            }
        ],
    })

    res = _unwrap(asyncio.run(server.handle_call_tool("run_scenario", {"path": str(scen_file)})))
    assert res["ok"] is True
    assert res["data"]["ok"] is True
    assert res["data"]["passed"] == 1


# ------------------------------------------------------------------ JUnit XML & CLI runner


def test_write_junit_xml_and_cli_main(tmp_path: Path):
    scen_dir = tmp_path / "scenarios"
    scen_dir.mkdir()
    pass_file = scen_dir / "01_pass.yaml"
    fail_file = scen_dir / "02_fail.yaml"

    scenario.save_scenario(pass_file, {
        "name": "cli_pass",
        "steps": [
            {
                "tool": "mcp_info",
                "args": {},
                "expect": {"ok": True, "paths": {"data.name": "${SRV}"}},
            }
        ],
    })
    scenario.save_scenario(fail_file, {
        "name": "cli_fail",
        "steps": [
            {
                "tool": "mcp_info",
                "args": {},
                "expect": {"ok": True, "paths": {"data.name": "wrong-name"}},
            }
        ],
    })

    junit_pass = tmp_path / "pass.xml"
    json_pass = tmp_path / "pass.json"
    rc_pass = scenario.cli_main([
        str(pass_file),
        "--var", "SRV=stm32-gdb-mcp",
        "--junit", str(junit_pass),
        "--json", str(json_pass),
    ])
    assert rc_pass == 0
    out = json.loads(json_pass.read_text(encoding="utf-8"))
    assert out["ok"] is True
    assert out["results"][0]["passed"] == 1
    tree = ET.parse(junit_pass)
    root = tree.getroot()
    assert root.attrib["tests"] == "1"
    assert root.attrib["failures"] == "0"

    junit_all = tmp_path / "all.xml"
    rc_all = scenario.cli_main([
        str(scen_dir),
        "--var", "SRV=stm32-gdb-mcp",
        "--junit", str(junit_all),
    ])
    assert rc_all == 1
    tree_all = ET.parse(junit_all)
    root_all = tree_all.getroot()
    assert root_all.attrib["tests"] == "2"
    assert root_all.attrib["failures"] == "1"
    failures = root_all.findall(".//failure")
    assert len(failures) == 1
    assert "data.name" in (failures[0].text or "")
