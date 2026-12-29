"""Declarative, replayable debug scenarios, journal crystallization, and unattended CLI.

Phase 2 priority #1 (determinism) and design law #2 (minimal steps): a scenario
is a saved list of ``{"tool": ..., "args": {...}, "expect": {...}, "save": {...}}``
steps (YAML or JSON) that can be replayed deterministically with one call or
run unattended in CI / production lines via ``stm32-gdb-mcp-replay``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import yaml

from .scenario_match import MISSING, check_expectations, get_path, substitute

# Meta/noise tools that should not be crystallized into a regression scenario.
_EXPORT_SKIP_TOOLS = frozenset({
    "tool_help", "mcp_info", "get_result", "get_session", "clear_session_journal",
    "run_scenario", "call", "call_read", "batch", "batch_read", "export_debug_report",
})

# Conservative, stable scalar paths extracted from successful tool envelopes so
# exported scenarios carry meaningful initial assertions without being brittle
# across rebuilds (no raw addresses, timestamps, or volatile stack frames).
_STABLE_PATHS: dict[str, tuple[str, ...]] = {
    "self_check": ("data.core", "data.cpuid"),
    "read_variable": ("data.value",),
    "serial": ("data.matched",),
    "serial_exchange": ("data.matched",),
    "read_freertos": ("data.detected", "data.task_count", "data.name", "data.free_bytes"),
    "reconstruct_fault_context": ("data.fault_type", "data.fault_class"),
    "diagnose_fault": ("data.fault_type", "data.fault_class"),
    "check_session_health": ("data.gdb_alive", "data.target_responsive"),
    "session_diagnostics": ("data.gdb_alive", "data.target_responsive"),
    "debug_profile": ("data.valid",),
    "validate_debug_config": ("data.valid",),
}


def step_summary(payload: dict):
    """Extract a one-line summary from a tool's JSON envelope payload."""
    if not payload.get("ok"):
        error = payload.get("error")
        if isinstance(error, dict):
            return error.get("message")
        return error
    data = payload.get("data")
    if isinstance(data, dict):
        return data.get("summary") or data.get("message")
    return None


def extract_stable_assertions(tool: str, arguments: dict | None, payload: dict) -> dict[str, Any] | None:
    """Pull a tiny map of stable scalar fields from a successful response for scenario export."""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    paths = _STABLE_PATHS.get(tool)
    if not paths:
        return None
    found: dict[str, Any] = {}
    for path in paths:
        value = get_path(payload, path)
        if value is not MISSING and isinstance(value, (str, int, float, bool)):
            found[path] = value
    return found or None


def _canonicalize_step(tool: str, args: dict) -> tuple[str, dict]:
    """Normalize a journaled tool call to its advertised family form when applicable."""
    from .tool_surface import _CANONICAL_ACTION_MAP, _LEGACY_TOOL_REPLACEMENTS

    cleaned = {k: v for k, v in (args or {}).items() if v is not None}
    if tool in _LEGACY_TOOL_REPLACEMENTS:
        return _LEGACY_TOOL_REPLACEMENTS[tool], cleaned
    mapped = _CANONICAL_ACTION_MAP.get(tool)
    if mapped is not None:
        family, disc, choice = mapped
        return family, {disc: choice, **cleaned}
    return tool, cleaned


def export_from_journal(
    entries: list[dict],
    *,
    name: str | None = None,
    include_assertions: bool = True,
    drop_noise: bool = True,
) -> dict[str, Any]:
    """Crystallize a replayable scenario dict from SessionJournal entries.

    Filters out failed trial-and-error calls and meta/discovery noise by default,
    canonicalizes legacy tool names to their family form, and attaches conservative
    ``expect`` assertions from stable scalar snapshots.
    """
    steps: list[dict[str, Any]] = []
    for entry in entries:
        if drop_noise and not entry.get("ok"):
            continue
        raw_tool = str(entry.get("tool") or "")
        if not raw_tool or (drop_noise and raw_tool in _EXPORT_SKIP_TOOLS):
            continue
        raw_args = entry.get("arguments")
        args_dict = dict(raw_args) if isinstance(raw_args, dict) else {}
        # Drop noise actions inside session (get/list/clear_journal) when drop_noise is set.
        if drop_noise and raw_tool == "session" and args_dict.get("action") in ("get", "list", "clear_journal"):
            continue
        tool, args = _canonicalize_step(raw_tool, args_dict)
        expect: dict[str, Any] = {"ok": bool(entry.get("ok", True))}
        snapshot = entry.get("snapshot")
        if include_assertions and isinstance(snapshot, dict) and snapshot:
            expect["paths"] = dict(snapshot)
        step: dict[str, Any] = {"tool": tool, "args": args, "expect": expect}
        if tool == "session" and args.get("action") == "stop":
            step["always_run"] = True
        steps.append(step)

    return {
        "name": name or "exported_session",
        "steps": steps,
    }


async def replay_scenario(
    steps: list[dict[str, Any]],
    run_step,
    stop_on_failure: bool = True,
    variables: dict[str, Any] | None = None,
    *,
    renode_runner=None,
) -> dict[str, Any]:
    """Replay ``steps`` via ``run_step(tool, args) -> payload`` (an async callable).

    Supports optional per-step ``expect`` (shared with ``evals/renode/run_evals.py``),
    ``save`` (extract variables from responses for ``${VAR}`` substitution),
    ``continue_on_failure``, ``always_run``, plus ``sleep`` and ``renode`` steps.
    When ``expect`` is omitted, a step passes iff ``payload.get("ok")`` is truthy.
    """
    env_vars: dict[str, Any] = dict(variables or {})
    results: list[dict[str, Any]] = []
    passed = 0
    stopped = False

    for index, step in enumerate(steps):
        always_run = bool(step.get("always_run", False))
        if stopped and not always_run:
            continue
        began = time.monotonic()
        failures: list[str] = []
        payload: Any = {}
        if "sleep" in step and "tool" not in step:
            tool = "sleep"
            try:
                duration = float(step["sleep"])
                await asyncio.sleep(duration)
                payload = {"ok": True, "data": {"slept_sec": duration, "summary": f"slept {duration}s"}}
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{type(exc).__name__}: {exc}")
        elif "renode" in step and "tool" not in step:
            tool = "renode"
            try:
                cmd = str(substitute(str(step["renode"]), env_vars))
                if renode_runner is not None:
                    res = renode_runner(cmd)
                    output = await res if asyncio.iscoroutine(res) else res
                    payload = {"ok": True, "data": {"command": cmd, "output": output, "summary": cmd}}
                else:
                    payload = await run_step("session", {"action": "simulate", "command": cmd})
                text = json.dumps(payload, separators=(",", ":"), default=str) if isinstance(payload, dict) else str(payload)
                expect = step.get("expect")
                if expect:
                    resolved_expect = substitute(expect, env_vars)
                    failures = check_expectations(
                        payload, text,
                        is_error=not bool(isinstance(payload, dict) and payload.get("ok")),
                        expect=resolved_expect,
                    )
                elif not (isinstance(payload, dict) and payload.get("ok")):
                    failures = [f"ok: expected True, got {payload.get('ok') if isinstance(payload, dict) else None!r}"]
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{type(exc).__name__}: {exc}")
        else:
            tool = step["tool"]
            try:
                args = substitute(step.get("args", {}) or {}, env_vars)
                payload = await run_step(tool, args)
                text = json.dumps(payload, separators=(",", ":"), default=str) if isinstance(payload, dict) else str(payload)
                expect = step.get("expect")
                if expect:
                    resolved_expect = substitute(expect, env_vars)
                    failures = check_expectations(payload, text, is_error=not bool(isinstance(payload, dict) and payload.get("ok")),
                                                  expect=resolved_expect)
                else:
                    if not (isinstance(payload, dict) and payload.get("ok")):
                        failures = [f"ok: expected True, got {payload.get('ok') if isinstance(payload, dict) else None!r}"]
                for var_name, path_expr in (step.get("save") or {}).items():
                    value = get_path(payload, path_expr)
                    if value is MISSING:
                        failures.append(f"save {var_name}: path {path_expr!r} missing")
                    else:
                        env_vars[var_name] = value
            except Exception as exc:  # noqa: BLE001 - report step exception cleanly
                failures.append(f"{type(exc).__name__}: {exc}")

        ok = not failures
        latency_ms = round((time.monotonic() - began) * 1000.0, 1)
        entry: dict[str, Any] = {
            "step": index,
            "tool": tool,
            "ok": ok,
            "latency_ms": latency_ms,
            "summary": step_summary(payload) if isinstance(payload, dict) else None,
            "error": (payload.get("error") if isinstance(payload, dict) and not payload.get("ok") else None),
        }
        if step.get("name"):
            entry["name"] = step["name"]
        if failures:
            entry["failures"] = failures
        results.append(entry)
        if ok:
            passed += 1
        elif stop_on_failure and not step.get("continue_on_failure", False):
            stopped = True

    return {
        "steps": results,
        "passed": passed,
        "total": len(steps),
        "completed": len(results),
        "ok": passed == len(steps) and len(results) == len(steps),
    }


def load_scenario_document(path: str | Path) -> dict[str, Any]:
    """Load a scenario file (YAML or JSON) as ``{"name", "steps", ...}``."""
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    data = json.loads(text) if p.suffix.lower() == ".json" else yaml.safe_load(text)
    if isinstance(data, list):
        return {"name": p.stem, "steps": data}
    if isinstance(data, dict):
        return {"name": data.get("name") or p.stem, **data, "steps": list(data.get("steps") or [])}
    raise ValueError(f"Scenario file {p} must contain a mapping or step list")


def load_scenario(path: str | Path) -> list:
    """Load a scenario step list from a YAML or JSON file (``{"steps": [...]}`` or a bare list)."""
    return list(load_scenario_document(path).get("steps") or [])


def save_scenario(path: str | Path, scenario: dict[str, Any]) -> str:
    """Write a scenario dict to YAML (default) or JSON (when suffix is ``.json``)."""
    p = Path(path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.suffix.lower() == ".json":
        p.write_text(json.dumps(scenario, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        p.write_text(yaml.safe_dump(scenario, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return str(p)


def write_junit_xml(path: str | Path, suite_results: list[dict[str, Any]], suite_name: str = "stm32-gdb-mcp") -> str:
    """Write standard JUnit XML so CI / production-line runners can ingest replay results."""
    total = len(suite_results)
    failures = sum(1 for r in suite_results if not r.get("ok"))
    total_time = round(sum(float(r.get("duration_s", 0.0)) for r in suite_results), 3)
    suite = ET.Element("testsuite", {
        "name": suite_name,
        "tests": str(total),
        "failures": str(failures),
        "time": f"{total_time:.3f}",
    })
    for res in suite_results:
        tc = ET.SubElement(suite, "testcase", {
            "classname": suite_name,
            "name": str(res.get("name") or "scenario"),
            "time": f"{float(res.get('duration_s', 0.0)):.3f}",
        })
        if not res.get("ok"):
            failed_steps = [s for s in res.get("steps", []) if not s.get("ok")]
            messages = []
            for s in failed_steps:
                detail = "; ".join(s.get("failures") or []) or str(s.get("error") or "failed")
                messages.append(f"step {s.get('step')} ({s.get('tool')}): {detail}")
            fail_el = ET.SubElement(tc, "failure", {"message": messages[0] if messages else "scenario failed"})
            fail_el.text = "\n".join(messages)
    p = Path(path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(suite).write(p, encoding="utf-8", xml_declaration=True)
    return str(p)


def _discover_scenario_files(paths: list[str]) -> list[Path]:
    found: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            found.extend(sorted(f for f in p.iterdir() if f.suffix.lower() in (".yaml", ".yml", ".json")))
        elif p.is_file():
            found.append(p)
        else:
            raise FileNotFoundError(f"Scenario path not found: {raw}")
    return found


def _parse_vars(items: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"--var expects KEY=VALUE, got {item!r}")
        k, v = item.split("=", 1)
        out[k.strip()] = v
    return out


async def _replay_one_document(
    doc: dict[str, Any],
    args: argparse.Namespace,
    base_variables: dict[str, Any],
    call_fn,
    profile_data: dict[str, Any],
) -> dict[str, Any]:
    """Replay a single scenario document, optionally wrapped in a managed Renode simulator."""
    from . import renode_backend

    sim_mode = getattr(args, "simulator", "none") or "none"
    doc_vars = dict(doc.get("variables") or {})
    merged_vars: dict[str, Any] = {**doc_vars, **base_variables}
    if getattr(args, "elf", None):
        merged_vars.setdefault("ELF", str(Path(args.elf).expanduser().resolve()))
    if getattr(args, "mcu", None):
        merged_vars.setdefault("MCU", str(args.mcu))
    if getattr(args, "uart_pty", None):
        merged_vars.setdefault("UART_PTY", str(args.uart_pty))

    if sim_mode != renode_backend.RENODE_SERVER_TYPE or doc.get("simulator") == "none":
        return await replay_scenario(
            doc["steps"],
            call_fn,
            stop_on_failure=not args.keep_going,
            variables=merged_vars,
        )

    platform = getattr(args, "platform", None) or doc.get("platform")
    elf = getattr(args, "elf", None) or merged_vars.get("ELF") or profile_data.get("elf_path")
    mcu = getattr(args, "mcu", None) or merged_vars.get("MCU") or doc.get("mcu") or profile_data.get("mcu")
    uart_pty = getattr(args, "uart_pty", None) or merged_vars.get("UART_PTY")
    renode_bin = getattr(args, "renode", None)

    with renode_backend.managed_renode(
        platform=str(platform) if platform else None,
        mcu=str(mcu) if mcu else None,
        firmware=str(elf) if elf else None,
        renode_bin=str(renode_bin) if renode_bin else None,
        uart_pty=str(uart_pty) if uart_pty else None,
        autostart=not bool(platform and str(platform).lower().endswith(".resc")),
    ) as sim:
        run_vars = dict(merged_vars)
        run_vars.setdefault("GDB_PORT", sim.gdb_port)
        run_vars.setdefault("MONITOR_PORT", sim.monitor_port)
        if elf:
            run_vars.setdefault("ELF", str(elf))
        if mcu:
            run_vars.setdefault("MCU", str(mcu))
        if sim.uart_pty is not None:
            run_vars.setdefault("UART_PTY", str(sim.uart_pty))
        return await replay_scenario(
            doc["steps"],
            call_fn,
            stop_on_failure=not args.keep_going,
            variables=run_vars,
            renode_runner=lambda cmd: asyncio.to_thread(sim.monitor, cmd),
        )


async def _run_cli_async(args: argparse.Namespace) -> int:
    from . import server as server_module

    files = _discover_scenario_files(args.paths)
    if not files:
        print("No scenario files found.", file=sys.stderr)
        return 2
    variables = _parse_vars(args.var)
    profile_data: dict[str, Any] = {}
    if args.profile:
        await server_module.handle_call_tool("debug_profile", {"action": "load", "path": args.profile})
        if hasattr(server_module, "debug_profile"):
            profile_data = dict(server_module.debug_profile.get() or {})

    async def _call(tool: str, tool_args: dict) -> dict:
        res = await server_module.handle_call_tool(tool, tool_args)
        content = res.content if hasattr(res, "content") else res
        return json.loads(content[0].text)

    suite_results: list[dict[str, Any]] = []
    for file_path in files:
        doc = load_scenario_document(file_path)
        t0 = time.monotonic()
        try:
            report = await _replay_one_document(doc, args, variables, _call, profile_data)
        except Exception as exc:  # noqa: BLE001 - still emit CI JUnit/JSON on simulator setup error
            report = {
                "steps": [{
                    "step": 0,
                    "tool": "simulator",
                    "ok": False,
                    "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    "summary": str(exc),
                    "error": {"code": "simulator_error", "message": str(exc)},
                    "failures": [f"{type(exc).__name__}: {exc}"],
                }],
                "passed": 0,
                "total": len(doc["steps"]),
                "completed": 0,
                "ok": False,
            }
        report["name"] = doc["name"]
        report["source"] = str(file_path)
        report["duration_s"] = round(time.monotonic() - t0, 3)
        suite_results.append(report)
        status = "PASS" if report["ok"] else "FAIL"
        print(f"[{status}] {doc['name']} ({report['passed']}/{report['total']} steps, {report['duration_s']:.2f}s)")
        if not report["ok"]:
            for step in report["steps"]:
                if not step["ok"]:
                    print(f"  step {step['step']} ({step['tool']}): {'; '.join(step.get('failures') or [])}")

    if args.junit:
        write_junit_xml(args.junit, suite_results)
    if args.json_out:
        out_p = Path(args.json_out).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps({"ok": all(r["ok"] for r in suite_results), "results": suite_results},
                                    indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0 if all(r["ok"] for r in suite_results) else 1


def cli_main(argv: list[str] | None = None) -> int:
    """Unattended CLI runner: ``stm32-gdb-mcp-replay <scenario.yaml|dir> [--simulator renode] [--junit out.xml]``."""
    parser = argparse.ArgumentParser(
        prog="stm32-gdb-mcp-replay",
        description="Replay declarative stm32-gdb-mcp scenarios unattended (CI / production-line).",
    )
    parser.add_argument("paths", nargs="+", help="Scenario YAML/JSON file(s) or directory.")
    parser.add_argument("--profile", default=None, help="Optional YAML debug profile to load before replaying.")
    parser.add_argument(
        "--simulator",
        choices=("none", "renode"),
        default="none",
        help="Optional managed simulator lifecycle ('renode' launches and tears down headless Renode per scenario).",
    )
    parser.add_argument(
        "--platform",
        default=None,
        help="Renode .resc script or .repl platform description (used with --simulator renode).",
    )
    parser.add_argument("--elf", default=None, help="Firmware ELF path to load into Renode and expose as ${ELF}.")
    parser.add_argument("--mcu", default=None, help="STM32 MCU name (e.g. STM32F407VG) to infer Renode platform and expose as ${MCU}.")
    parser.add_argument("--renode", default=None, help="Explicit path to the Renode executable.")
    parser.add_argument("--uart-pty", dest="uart_pty", default=None, help="Optional PTY path for Renode UART bridging (${UART_PTY}).")
    parser.add_argument("--var", action="append", default=[], help="Variable substitution KEY=VALUE (repeatable).")
    parser.add_argument("--junit", default=None, help="Write a JUnit XML report to this path.")
    parser.add_argument("--json", dest="json_out", default=None, help="Write a JSON report to this path.")
    parser.add_argument("--keep-going", action="store_true", help="Continue remaining steps after a step fails.")
    parsed = parser.parse_args(argv)
    return asyncio.run(_run_cli_async(parsed))
