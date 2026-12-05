"""Tests for serial / RS-485 / BLE-UART (e.g. CH9141 + CP210x) communication tools."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server.debug_config import validate_debug_config
from mcp_server.serial_comm import (
    SerialChannelManager,
    append_payload_suffix,
    crc16_modbus,
    format_hex,
    parse_framing,
    parse_hex_bytes,
    verify_modbus_crc,
)
from mcp_server.server import handle_call_tool, handle_list_tools


class _FakeSerialPort:
    """In-memory serial port supporting scripted RX replies and async pushed bursts."""

    def __init__(self, *, port: str, baudrate: int = 115200, bytesize: int = 8,
                 parity: str = "N", stopbits: int | float = 1, timeout: float = 0.01,
                 responder=None):
        self.port = port
        self.baudrate = baudrate
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self.timeout = timeout
        self.dtr = True
        self.rts = True
        self.is_open = True
        self.writes: list[bytes] = []
        self._rx = bytearray()
        self._lock = threading.Lock()
        self._responder = responder

    @property
    def in_waiting(self) -> int:
        with self._lock:
            return len(self._rx)

    def push_rx(self, data: bytes) -> None:
        with self._lock:
            self._rx.extend(data)

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        self.writes.append(raw)
        if self._responder is not None:
            reply = self._responder(raw)
            if reply:
                self.push_rx(reply)
        return len(raw)

    def read(self, size: int = 1) -> bytes:
        with self._lock:
            if not self._rx:
                return b""
            out = bytes(self._rx[:size])
            del self._rx[:size]
            return out

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        with self._lock:
            self._rx.clear()

    def close(self) -> None:
        self.is_open = False


def _payload(result):
    content = result.content if hasattr(result, "content") else result
    return json.loads(content[0].text)


def _call(name: str, arguments: dict | None = None):
    return _payload(asyncio.run(handle_call_tool(name, arguments or {})))


# ------------------------------------------------------------------ pure helpers


def test_parse_framing_and_hex_helpers():
    assert parse_framing("8N1") == (8, "N", 1)
    assert parse_framing("8E1") == (8, "E", 1)
    assert parse_framing("7o1.5") == (7, "O", 1.5)
    assert parse_framing("8N2") == (8, "N", 2)
    with pytest.raises(ValueError):
        parse_framing("9N1")

    assert parse_hex_bytes("AA 55 0x01, 00:FF") == bytes([0xAA, 0x55, 0x01, 0x00, 0xFF])
    assert format_hex(bytes([0xAA, 0x55, 0x01])) == "AA 55 01"
    with pytest.raises(ValueError):
        parse_hex_bytes("ABC")


def test_checksums_and_modbus_rtu_crc():
    # Classic Modbus RTU frame: slave 1, FC 3, addr 0x0000, qty 2 -> CRC = C4 0B
    req = parse_hex_bytes("01 03 00 00 00 02")
    assert crc16_modbus(req) == bytes([0xC4, 0x0B])
    framed = append_payload_suffix(req, "modbus_rtu")
    assert format_hex(framed) == "01 03 00 00 00 02 C4 0B"
    assert verify_modbus_crc(framed) is True
    assert verify_modbus_crc(framed[:-1] + bytes([0x00])) is False

    assert append_payload_suffix(b"AT", "crlf") == b"AT\r\n"
    assert append_payload_suffix(bytes([0x10, 0x20, 0x30]), "sum8") == bytes([0x10, 0x20, 0x30, 0x60])
    assert append_payload_suffix(bytes([0xAA, 0x55]), "xor8") == bytes([0xAA, 0x55, 0xFF])


# ------------------------------------------------------------------ surface & read-only gate


def test_serial_family_is_advertised_in_compact_and_full_modes(monkeypatch):
    full = {t.name: t for t in asyncio.run(handle_list_tools())}
    assert "serial" in full
    assert full["serial"].annotations.readOnlyHint is False
    for merged in ("list_serial_ports", "open_serial_port", "close_serial_port",
                   "serial_exchange", "serial_send", "serial_read"):
        assert merged not in full

    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "1")
    compact = {t.name for t in asyncio.run(handle_list_tools())}
    assert "serial" in compact


def test_serial_ports_and_non_clearing_read_work_through_call_read_and_batch_read(monkeypatch):
    import mcp_server.server as server_module

    fake_ports = [
        SimpleNamespace(
            device="COM7",
            description="Silicon Labs CP210x USB to UART Bridge (COM7)",
            hwid="USB VID:PID=10C4:EA60 SER=0001",
            manufacturer="Silicon Labs",
            product="CP2102N USB to UART Bridge Controller",
            serial_number="0001",
            vid=0x10C4,
            pid=0xEA60,
            location="1-2",
        ),
        SimpleNamespace(
            device="COM3",
            description="STMicroelectronics STLink Virtual COM Port (COM3)",
            hwid="USB VID:PID=0483:374B",
            manufacturer="STMicroelectronics",
            product="ST-LINK/V2-1",
            serial_number="066BFF",
            vid=0x0483,
            pid=0x374B,
            location="1-1",
        ),
    ]
    mgr = SerialChannelManager(comports_fn=lambda: fake_ports)
    monkeypatch.setattr(server_module, "serial_manager", mgr)

    via_call_read = _call("call_read", {"tool": "serial", "args": {"action": "ports"}})
    assert via_call_read["ok"] is True
    assert via_call_read["data"]["count"] == 2
    assert via_call_read["data"]["ports"][1]["port"] == "COM7"
    assert via_call_read["data"]["ports"][1]["vid"] == "0x10c4"

    # clear=True on serial_read mutates buffer state -> refused by call_read / batch_read
    refused_clear = _call("call_read", {"tool": "serial_read", "args": {"clear": True}})
    assert refused_clear["ok"] is False
    assert refused_clear["error"]["code"] == "not_read_only"
    assert "clear=false" in refused_clear["error"]["message"]

    refused_exchange = _call("batch_read", {
        "steps": [{"tool": "serial", "args": {"action": "exchange", "port": "COM7", "tx_text": "AT"}}]
    })
    assert refused_exchange["ok"] is False
    assert refused_exchange["error"]["code"] == "not_read_only"


# ------------------------------------------------------------------ exchange (AT + binary + RS-485)


def test_serial_exchange_at_command_and_modbus_rtu_and_fixed_length(monkeypatch):
    import mcp_server.server as server_module

    created_ports: list[_FakeSerialPort] = []

    def responder(tx: bytes) -> bytes:
        if tx == b"AT+VER\r\n":
            return b"CH9141 V1.2\r\nOK\r\n"
        if tx == parse_hex_bytes("01 03 00 00 00 02 C4 0B"):
            body = parse_hex_bytes("01 03 04 00 0A 00 14")
            return append_payload_suffix(body, "modbus_rtu")
        if tx == bytes([0xAA, 0x55, 0x01]):
            return bytes([0xAA, 0x55, 0x81, 0x00, 0x42, 0x99])
        return b""

    def factory(**kwargs):
        p = _FakeSerialPort(**kwargs, responder=responder)
        created_ports.append(p)
        return p

    mgr = SerialChannelManager(serial_factory=factory)
    monkeypatch.setattr(server_module, "serial_manager", mgr)

    # 1. AT command with CRLF + until="OK" + explicit dtr=False (no auto-reset on CP210x)
    at_res = _call("serial", {
        "action": "exchange",
        "port": "COM7",
        "baudrate": 115200,
        "dtr": False,
        "rts": False,
        "tx_text": "AT+VER",
        "append": "crlf",
        "rx_mode": "until",
        "until": "OK",
        "expect": "CH9141",
        "timeout_ms": 500,
    })
    assert at_res["ok"] is True
    assert at_res["data"]["matched"] is True
    assert at_res["data"]["timed_out"] is False
    assert "CH9141 V1.2" in at_res["data"]["rx_text"]
    assert created_ports[-1].dtr is False
    assert created_ports[-1].rts is False
    assert created_ports[-1].is_open is False  # one-shot auto-closed

    # 2. RS-485 Modbus RTU with 8E1 framing + auto CRC16 + CRC verification on RX
    mb_res = _call("serial", {
        "action": "exchange",
        "port": "COM8",
        "baudrate": 9600,
        "framing": "8E1",
        "tx_hex": "01 03 00 00 00 02",
        "append": "modbus_rtu",
        "rx_mode": "idle_gap",
        "idle_gap_ms": 15,
        "timeout_ms": 500,
    })
    assert mb_res["ok"] is True
    assert mb_res["data"]["crc_ok"] is True
    assert mb_res["data"]["rx_len"] == 9
    assert created_ports[-1].parity == "E"

    # 3. Fixed-length custom binary frame
    bin_res = _call("serial", {
        "action": "exchange",
        "port": "COM7",
        "tx_hex": "AA 55 01",
        "rx_mode": "length",
        "expected_len": 6,
        "expect_hex": "AA 55 81",
        "timeout_ms": 500,
    })
    assert bin_res["ok"] is True
    assert bin_res["data"]["rx_len"] == 6
    assert bin_res["data"]["matched"] is True
    assert bin_res["data"]["timed_out"] is False


# ------------------------------------------------------------------ continuous multi-port monitor


def test_serial_continuous_monitoring_captures_binary_passthrough_and_tx_rx_timeline(monkeypatch):
    import mcp_server.server as server_module

    ports_by_name: dict[str, _FakeSerialPort] = {}

    def factory(**kwargs):
        p = _FakeSerialPort(**kwargs)
        ports_by_name[kwargs["port"]] = p
        return p

    mgr = SerialChannelManager(serial_factory=factory)
    monkeypatch.setattr(server_module, "serial_manager", mgr)

    # Configure defaults in debug_profile.serial_ports
    _call("debug_profile", {
        "action": "set",
        "serial_ports": {
            "ble": {"port": "COM7", "baudrate": 115200, "framing": "8N1", "idle_gap_ms": 15, "dtr": False},
            "mcu": {"port": "COM3", "baudrate": 115200, "idle_gap_ms": 15},
        },
    })

    # Open both channels simultaneously using profile defaults (no port needed in call!)
    opened_ble = _call("serial", {"action": "open", "name": "ble"})
    opened_mcu = _call("serial", {"action": "open", "name": "mcu"})
    assert opened_ble["ok"] is True and opened_ble["data"]["port"] == "COM7"
    assert opened_mcu["ok"] is True and opened_mcu["data"]["port"] == "COM3"

    try:
        # Inject raw binary BLE passthrough packet with NO newline
        sent = _call("serial", {"action": "send", "name": "ble", "tx_hex": "AA 01 02 55"})
        assert sent["ok"] is True and sent["data"]["tx_len"] == 4
        ports_by_name["COM7"].push_rx(bytes([0xBB, 0x00, 0xFF, 0x10]))

        # Read via call_read (prompt-free!) with wait_ms until RX frame arrives
        deadline = time.monotonic() + 1.0
        frames = []
        while time.monotonic() < deadline:
            res = _call("call_read", {"tool": "serial", "args": {"action": "read", "name": "ble", "wait_ms": 50}})
            assert res["ok"] is True
            frames = res["data"]["frames"]
            if any(f["dir"] == "rx" for f in frames):
                break
        assert [f["dir"] for f in frames] == ["tx", "rx"]
        assert frames[0]["hex"] == "AA 01 02 55"
        assert frames[1]["hex"] == "BB 00 FF 10"
        assert frames[1]["length"] == 4

        # since_index filtering
        after_first = _call("serial", {"action": "read", "name": "ble", "since_index": frames[0]["index"]})
        assert len(after_first["data"]["frames"]) == 1
        assert after_first["data"]["frames"][0]["dir"] == "rx"
    finally:
        closed = _call("serial", {"action": "close", "all": True})
        assert closed["ok"] is True
        assert set(closed["data"]["closed"]) == {"ble", "mcu"}
        assert ports_by_name["COM7"].is_open is False
        assert ports_by_name["COM3"].is_open is False


# ------------------------------------------------------------------ config validation & scenario templates


def test_debug_config_validates_serial_ports_and_scenario_templates_are_valid_json():
    good = validate_debug_config({
        "mcu": "STM32L431",
        "serial": "066BFF1234",  # probe serial still works as a string!
        "serial_ports": {
            "ble": {"port": "COM7", "baudrate": 115200, "framing": "8N1", "idle_gap_ms": 20, "dtr": False},
            "rs485": {"port": "COM8", "baudrate": 9600, "framing": "8E1"},
        },
    })
    assert good["valid"] is True

    bad = validate_debug_config({
        "serial_ports": {"ble": {"port": "", "baudrate": True, "dtr": "no"}},
    })
    assert bad["valid"] is False
    assert len(bad["errors"]) == 3

    scenarios_dir = Path(__file__).resolve().parents[1] / "skills" / "stm32-debug" / "scenarios"
    for name in ("uart_at_check.json", "binary_frame_check.json", "wireless_monitor.json"):
        data = json.loads((scenarios_dir / name).read_text(encoding="utf-8"))
        assert isinstance(data.get("steps"), list) and len(data["steps"]) >= 3
        assert any(step["tool"] == "serial" for step in data["steps"])
