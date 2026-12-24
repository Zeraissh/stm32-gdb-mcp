"""Unit and integration tests for FlightRecorder, local issue notebook, and usage digest CLI."""

import asyncio
import json

from mcp_server import flight_recorder, server


def test_sanitize_text_and_arguments_redacts_paths_and_payloads():
    text = r"Failed reading C:\Users\alice\work\fw\app.elf and /home/alice/proj/main.c"
    sanitized = flight_recorder.sanitize_text(text)
    assert "alice" not in sanitized
    assert "<path>/app.elf" in sanitized
    assert "<path>/main.c" in sanitized

    args = flight_recorder.sanitize_arguments({
        "action": "exchange",
        "serial": "066BFF1234",
        "tx_hex": "010300000002",
        "rx_mode": "idle_gap",
        "file_path": "/home/alice/secret/app.elf",
    })
    assert args["action"] == "exchange"
    assert args["rx_mode"] == "idle_gap"
    assert args["serial"] == "<str:10>"
    assert args["tx_hex"] == "<str:12>"
    assert "alice" not in str(args)


def test_flight_recorder_tags_friction_and_rotates(tmp_path):
    rec = flight_recorder.FlightRecorder(log_dir=tmp_path, max_bytes=350)

    e1 = rec.record(
        run_id="run-1",
        tool="read_memory",
        arguments={"address": "0x20000000"},
        ok=False,
        error={"code": "invalid_argument", "message": "bad address /home/bob/fw/a.elf"},
        duration_ms=6200.0,
    )
    assert e1 is not None
    assert {"error", "schema_miss", "slow"} <= set(e1["friction"])
    assert "bob" not in e1["error_message"]

    # Second consecutive failure on same tool triggers retry_loop
    e2 = rec.record(
        run_id="run-1",
        tool="read_memory",
        arguments={"address": "0x20000000"},
        ok=False,
        error={"code": "target_unresponsive", "message": "halted needed"},
        duration_ms=50.0,
    )
    assert e2 is not None
    assert "retry_loop" in e2["friction"]

    # Compact-mode escape via call_read
    e3 = rec.record(
        run_id="run-1",
        tool="call_read",
        arguments={"tool": "sample_pc", "args": {}},
        ok=True,
        duration_ms=120.0,
    )
    assert e3 is not None
    assert e3["escaped_tool"] == "sample_pc"
    assert "compact_escape" in e3["friction"]

    # Rotation happened once max_bytes was exceeded
    assert (tmp_path / "flight.jsonl").is_file()
    assert (tmp_path / "flight.1.jsonl").is_file()


def test_digest_cli_summarizes_flight_logs(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(flight_recorder.LOG_DIR_ENV, str(tmp_path))

    # Record a real tool call through handle_call_tool (writes to flight.jsonl via STM32_GDB_MCP_LOG_DIR)
    resp = asyncio.run(server.handle_call_tool("mcp_info", {}))
    content = resp.content if hasattr(resp, "content") else resp
    payload = json.loads(content[0].text)
    assert payload["ok"] is True

    # Digest CLI JSON and text output summarize flight logs
    assert flight_recorder.main(["--log-dir", str(tmp_path), "--json"]) == 0
    digest = json.loads(capsys.readouterr().out)
    assert digest["totals"]["calls"] >= 1

    assert flight_recorder.main(["--log-dir", str(tmp_path)]) == 0
    text_out = capsys.readouterr().out
    assert "STM32 GDB MCP Usage Digest" in text_out

