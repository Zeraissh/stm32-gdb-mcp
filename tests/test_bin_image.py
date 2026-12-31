"""Raw BIN programming: command shape, and that it actually reaches GDB."""

import pytest

from mcp_server.bin_image import binary_program_commands, is_raw_bin, parse_load_address
from mcp_server.gdb_client import GdbClientManager, gdb_path
from mcp_server.mi_guard import find_mi_error


def test_quoting_matches_gdb_path():
    path = r"C:\Program Files\fw.bin"
    quoted = binary_program_commands("openocd", path, 0x08000000)[0]
    assert gdb_path(path) in quoted


def test_openocd_program_verifies_and_does_not_exit_the_server():
    commands = binary_program_commands("openocd", r"C:\images\fw.bin", 0x08000000)

    assert commands == ['monitor program "C:/images/fw.bin" 0x08000000 verify']
    assert " exit" not in commands[0]
    assert " reset" not in commands[0]


def test_jlink_loads_and_verifies():
    assert binary_program_commands("JLink", "fw.bin", 0x08004000) == [
        'monitor loadbin "fw.bin", 0x08004000',
        'monitor verifybin "fw.bin", 0x08004000',
    ]


def test_stlink_and_unknown_servers_refuse_before_a_command():
    with pytest.raises(ValueError, match="st-util"):
        binary_program_commands("stlink", "fw.bin", 0x08000000)
    with pytest.raises(ValueError, match="server type"):
        binary_program_commands(None, "fw.bin", 0x08000000)


def test_address_defaults_to_the_stm32_flash_base_and_rejects_garbage():
    assert parse_load_address(None) == 0x08000000
    assert parse_load_address("0x08010000") == 0x08010000
    assert parse_load_address(0x20000000) == 0x20000000
    with pytest.raises(ValueError):
        parse_load_address("not-an-address")
    with pytest.raises(ValueError):
        parse_load_address(True)
    with pytest.raises(ValueError):
        parse_load_address(-1)


def test_suffix_selects_a_bin_unless_the_bytes_are_an_elf(tmp_path):
    missing = tmp_path / "fw.bin"
    assert is_raw_bin(str(missing)) is True
    assert is_raw_bin(str(tmp_path / "fw.elf")) is False
    assert is_raw_bin(str(tmp_path / "FW.BIN")) is True

    real = tmp_path / "image.bin"
    real.write_bytes(b"\x00" * 16)
    assert is_raw_bin(str(real)) is True

    disguised = tmp_path / "actually-elf.bin"
    disguised.write_bytes(b"\x7fELF" + b"\x00" * 8)
    assert is_raw_bin(str(disguised)) is False


def test_openocd_program_failure_is_not_a_successful_monitor_result():
    records = [
        {"type": "console", "payload": "** Programming Failed **\n"},
        {"type": "result", "message": "done", "payload": None},
    ]
    assert "Programming Failed" in find_mi_error(records)


class _RecordingGdb:
    def __init__(self, batches=None):
        self.commands = []
        self._batches = list(batches or [])

    def write(self, command, timeout_sec=1.0):
        from mcp_server.gdb_client import strip_mi_token

        _, body = strip_mi_token(command)
        self.commands.append(body)
        if self._batches:
            return self._batches.pop(0)
        return [{"type": "result", "message": "done", "payload": None}]

    def get_gdb_response(self, timeout_sec=0.1, raise_error_on_timeout=False):
        return None


def test_load_binary_sends_the_openocd_program_command():
    client = GdbClientManager()
    client.gdb = _RecordingGdb()

    records = client.load_binary(r"C:\fw.bin", server_type="openocd")

    assert client.gdb.commands == ['monitor program "C:/fw.bin" 0x08000000 verify']
    assert records[-1]["message"] == "done"


def test_load_binary_stops_before_gdb_when_the_server_cannot_program():
    client = GdbClientManager()
    client.gdb = _RecordingGdb()

    with pytest.raises(ValueError, match="st-util"):
        client.load_binary("fw.bin", server_type="stlink")

    assert client.gdb.commands == []


def test_load_binary_raises_when_openocd_reports_the_program_failed():
    client = GdbClientManager()
    client.gdb = _RecordingGdb(batches=[[
        {"type": "console", "payload": "** Programming Failed **\n"},
        {"type": "result", "message": "done", "payload": None},
    ]])

    with pytest.raises(Exception, match="Programming Failed"):
        client.load_binary("fw.bin", 0x08000000, server_type="openocd")
