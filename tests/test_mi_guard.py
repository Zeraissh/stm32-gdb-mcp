"""Regression tests for issue #21: ok:true despite raw GDB errors.

The agent-facing contract is that ok:true means the operation actually
happened. GDB reports many hard failures outside the ``^error`` result record,
so the verdict has to come from the raw records, not from "the command returned".
"""

import pytest

from mcp_server.mi_guard import GdbCommandError, ensure_ok, find_mi_error, has_terminal_result

DONE = {"type": "result", "message": "done", "payload": None}


def test_mi_error_result_record_is_reported():
    records = [{"type": "result", "message": "error", "payload": {"msg": "No symbol table is loaded"}}]

    assert find_mi_error(records) == "No symbol table is loaded"


def test_flash_errors_hiding_in_stream_text_are_reported():
    # The real shape from issue #21: the MI command "completes" while the actual
    # failure is only visible in the log/console stream.
    records = [
        {"type": "log", "payload": "Error erasing flash with vFlashErase packet\n"},
        DONE,
    ]

    assert "Error erasing flash" in find_mi_error(records)


def test_missing_file_in_stream_text_is_reported():
    records = [{"type": "console", "payload": "fw.axf: No such file or directory."}, DONE]

    assert "No such file or directory" in find_mi_error(records)


def test_clean_records_produce_no_error():
    assert find_mi_error([{"type": "console", "payload": "Loading section .text\n"}, DONE]) is None
    assert find_mi_error([]) is None


def test_ensure_ok_raises_with_the_operation_name():
    records = [{"type": "log", "payload": "Error erasing flash\n"}, DONE]

    with pytest.raises(GdbCommandError, match=r"flash download\(fw\.elf\) failed"):
        ensure_ok(records, "flash download(fw.elf)")


def test_ensure_ok_requires_terminal_completion_for_transfers():
    # A download that returned before GDB reported completion must not read as
    # success — issue #21 saw flash_firmware return before the download finished.
    with pytest.raises(GdbCommandError, match="did not report completion"):
        ensure_ok([{"type": "console", "payload": "Loading section .text\n"}], "flash", require_result=True)

    assert ensure_ok([DONE], "flash", require_result=True) == [DONE]


def test_has_terminal_result_only_counts_result_records():
    assert has_terminal_result([DONE]) is True
    assert has_terminal_result([{"type": "console", "payload": "..."}]) is False


def test_record_token_parses_int_and_numeric_strings():
    from mcp_server.mi_guard import record_token

    assert record_token({"type": "result", "token": 42}) == 42
    assert record_token({"type": "result", "token": "7"}) == 7
    assert record_token({"type": "result", "token": None}) is None
    assert record_token({"type": "result", "token": True}) is None
    assert record_token({"type": "result"}) is None
    assert record_token("not-a-dict") is None


def test_expected_token_ignores_stale_orphan_errors_and_results():
    orphan_err = {"type": "result", "message": "error", "payload": {"msg": "stale failure"}, "token": 1}
    orphan_done = {"type": "result", "message": "done", "payload": None, "token": 1}
    current_done = {"type": "result", "message": "done", "payload": {"value": "99"}, "token": 2}
    current_err = {"type": "result", "message": "error", "payload": {"msg": "real failure"}, "token": 2}

    assert find_mi_error([orphan_err, current_done], expected_token=2) is None
    assert find_mi_error([orphan_err, current_err], expected_token=2) == "real failure"
    assert has_terminal_result([orphan_done], expected_token=2) is False
    assert has_terminal_result([orphan_done, current_done], expected_token=2) is True
    # Untokenized result stays backward-compatible with minimal test fakes.
    assert has_terminal_result([DONE], expected_token=2) is True

    with pytest.raises(GdbCommandError, match="did not report completion"):
        ensure_ok([orphan_done], "read", require_result=True, expected_token=2)
    assert ensure_ok([orphan_err, current_done], "read", require_result=True, expected_token=2) == [
        orphan_err,
        current_done,
    ]
