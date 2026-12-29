"""Unit tests for the Renode end-to-end eval harness (and an optional live smoke test)."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_PATH = REPO_ROOT / "evals" / "renode" / "run_evals.py"


def _load_harness():
    spec = importlib.util.spec_from_file_location("renode_eval_harness", HARNESS_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


H = _load_harness()


# ------------------------------------------------------------------ scenario loading


def test_all_checked_in_scenarios_validate():
    scenarios = H.discover_scenarios()
    names = [s["name"] for s in scenarios]
    assert len(names) >= 9
    for expected in (
        "bringup_capture_state",
        "fault_triage_divbyzero",
        "breakpoint_inspect_and_patch",
        "agent_ux_guardrails",
        "uart_serial_exchange",
        "freertos_and_undef_fault",
        "multi_node_parallel_batch",
        "session_to_scenario_roundtrip",
        "stm32f4_fpu_and_stimulus",
    ):
        assert expected in names
    f4 = next(s for s in scenarios if s["name"] == "stm32f4_fpu_and_stimulus")
    assert f4["managed_by_mcp"] is True
    assert f4["firmware"] == "stm32f407_fpu_eval"


def test_validate_scenario_rejects_bad_shapes():
    with pytest.raises(H.ScenarioError):
        H.validate_scenario("not-a-dict")
    with pytest.raises(H.ScenarioError):
        H.validate_scenario({"name": "x", "simulator": "qemu", "steps": [{"sleep": 0.1}]})
    with pytest.raises(H.ScenarioError):
        H.validate_scenario({"name": "x", "simulator": "renode", "firmware": "unknown", "steps": [{"sleep": 0.1}]})
    with pytest.raises(H.ScenarioError):
        H.validate_scenario({"name": "x", "simulator": "none", "nodes": 0, "steps": [{"sleep": 0.1}]})
    with pytest.raises(H.ScenarioError):
        H.validate_scenario({"name": "x", "simulator": "none", "steps": [{"renode": "start"}]})
    with pytest.raises(H.ScenarioError):
        H.validate_scenario({"name": "x", "simulator": "none", "steps": [{"tool": "mcp_info", "expect": {"bogus": 1}}]})
    with pytest.raises(H.ScenarioError):
        H.validate_scenario({
            "name": "x",
            "simulator": "none",
            "steps": [{"tool": "mcp_info", "expect": {"paths": {"a": {"eq": 1, "field": 2}}}}],
        })


# ------------------------------------------------------------------ substitution & paths


def test_substitute_preserves_scalar_types_and_interpolates_strings():
    variables = {"PORT": 3333, "ELF": "/tmp/a.elf"}
    assert H.substitute("${PORT}", variables) == 3333
    assert H.substitute("localhost:${PORT}", variables) == "localhost:3333"
    assert H.substitute({"a": ["${ELF}", 1]}, variables) == {"a": ["/tmp/a.elf", 1]}
    with pytest.raises(KeyError):
        H.substitute("${MISSING}", variables)


def test_get_path_walks_dicts_and_lists():
    obj = {"data": {"items": [{"name": "a"}, {"name": "b"}]}}
    assert H.get_path(obj, "data.items[1].name") == "b"
    assert H.get_path(obj, "data.items[-1].name") == "b"
    assert H.get_path(obj, "data.items[9].name") is H._MISSING
    assert H.get_path(obj, "data.missing") is H._MISSING


# ------------------------------------------------------------------ matchers & expectations


def test_match_value_operators():
    assert H.match_value(5, 5) is None
    assert H.match_value(5, {"gt": 3, "lte": 5}) is None
    assert H.match_value(5, {"gt": 5}) is not None
    assert H.match_value("HardFault_Handler", {"regex": "HardFault", "icontains": "handler"}) is None
    assert H.match_value([{"name": "ok", "v": 1}], {"any": {"name": "ok", "v": {"gte": 1}}}) is None
    assert H.match_value(H._MISSING, {"exists": False}) is None
    assert H.match_value(True, {"type": "int"}) is not None


def test_check_expectations_reports_failures():
    env = {
        "ok": False,
        "error": {"code": "invalid_argument", "message": "bad"},
        "suggested_next_actions": ["session(action=start)"],
    }
    failures = H.check_expectations(
        env,
        '{"ok":false,"error":{"code":"invalid_argument"}}',
        is_error=False,
        expect={
            "ok": False,
            "error_code": "invalid_argument",
            "max_chars": 200,
            "has_suggestions": True,
            "suggestions_contain": ["session(action=start)"],
        },
    )
    assert failures == []

    bad = H.check_expectations(
        env,
        '{"ok":false}',
        is_error=False,
        expect={"ok": True, "max_chars": 5, "text_contains": ["missing"]},
    )
    assert len(bad) == 3


# ------------------------------------------------------------------ optional live Renode smoke


@pytest.mark.skipif(
    not os.environ.get("STM32_GDB_MCP_RUN_RENODE_EVALS"),
    reason="set STM32_GDB_MCP_RUN_RENODE_EVALS=1 to run live Renode end-to-end evals under pytest",
)
def test_live_renode_eval_smoke(tmp_path):
    if not shutil.which("arm-none-eabi-gcc"):
        pytest.skip("arm-none-eabi-gcc not installed")
    renode_bin = H.find_renode()
    if not renode_bin:
        pytest.skip("renode not installed")
    rc = H.main([
        "--renode", str(renode_bin),
        "--out", str(tmp_path),
        "-k", "guardrails",
    ])
    assert rc == 0
