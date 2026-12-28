"""Tests for peripheral register span coalescing, fault isolation, and clock-gating diagnostics."""

from __future__ import annotations

import asyncio
import json

import pytest

from mcp_server.peripheral_read import (
    clock_gating_hint,
    coalesce_register_spans,
    is_bus_access_error,
    read_registers_coalesced,
    slice_span_values,
)
from mcp_server.svd_parser import SVDParser

# Realistic STM32-style SVD with:
# - GPIOA: 10 contiguous 32-bit safe registers (0x48000000..0x48000028)
# - USART1: contiguous CR1/CR2/CR3, then a gap to ISR, then side-effecting RDR and write-only TDR
# - TIM2: 4 contiguous registers for bus-fault / clock-gating tests
# - RCC: 2 contiguous registers to verify RCC never blames itself for clock gating
_COALESCE_SVD = """<?xml version="1.0" encoding="UTF-8"?>
<device>
  <peripherals>
    <peripheral>
      <name>RCC</name>
      <baseAddress>0x40021000</baseAddress>
      <registers>
        <register>
          <name>CR</name>
          <addressOffset>0x00</addressOffset>
          <size>32</size>
          <fields>
            <field><name>HSION</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>CFGR</name>
          <addressOffset>0x04</addressOffset>
          <size>32</size>
          <fields>
            <field><name>SW</name><bitOffset>0</bitOffset><bitWidth>2</bitWidth></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>GPIOA</name>
      <baseAddress>0x48000000</baseAddress>
      <registers>
        <register>
          <name>MODER</name><addressOffset>0x00</addressOffset><size>32</size>
          <fields><field><name>MODE0</name><bitOffset>0</bitOffset><bitWidth>2</bitWidth></field></fields>
        </register>
        <register><name>OTYPER</name><addressOffset>0x04</addressOffset><size>32</size></register>
        <register><name>OSPEEDR</name><addressOffset>0x08</addressOffset><size>32</size></register>
        <register><name>PUPDR</name><addressOffset>0x0C</addressOffset><size>32</size></register>
        <register><name>IDR</name><addressOffset>0x10</addressOffset><size>32</size></register>
        <register><name>ODR</name><addressOffset>0x14</addressOffset><size>32</size></register>
        <register><name>LCKR</name><addressOffset>0x18</addressOffset><size>32</size></register>
        <register><name>AFRL</name><addressOffset>0x1C</addressOffset><size>32</size></register>
        <register><name>AFRH</name><addressOffset>0x20</addressOffset><size>32</size></register>
        <register><name>BRR</name><addressOffset>0x24</addressOffset><size>32</size></register>
      </registers>
    </peripheral>
    <peripheral>
      <name>USART1</name>
      <baseAddress>0x40013800</baseAddress>
      <registers>
        <register>
          <name>CR1</name><addressOffset>0x00</addressOffset><size>32</size>
          <fields><field><name>UE</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field></fields>
        </register>
        <register><name>CR2</name><addressOffset>0x04</addressOffset><size>32</size></register>
        <register><name>CR3</name><addressOffset>0x08</addressOffset><size>32</size></register>
        <register><name>ISR</name><addressOffset>0x1C</addressOffset><size>32</size></register>
        <register>
          <name>ICR</name><addressOffset>0x20</addressOffset><size>32</size>
          <access>write-only</access>
        </register>
        <register>
          <name>RDR</name><addressOffset>0x24</addressOffset><size>32</size>
          <access>read-only</access>
        </register>
        <register>
          <name>TDR</name><addressOffset>0x28</addressOffset><size>32</size>
          <access>write-only</access>
        </register>
        <register>
          <name>SR_CLR</name><addressOffset>0x2C</addressOffset><size>32</size>
          <readAction>clear</readAction>
        </register>
        <register><name>PRESC</name><addressOffset>0x30</addressOffset><size>32</size></register>
      </registers>
    </peripheral>
    <peripheral>
      <name>TIM2</name>
      <baseAddress>0x40000000</baseAddress>
      <registers>
        <register><name>CR1</name><addressOffset>0x00</addressOffset><size>32</size></register>
        <register><name>CR2</name><addressOffset>0x04</addressOffset><size>32</size></register>
        <register><name>SMCR</name><addressOffset>0x08</addressOffset><size>32</size></register>
        <register><name>DIER</name><addressOffset>0x0C</addressOffset><size>32</size></register>
      </registers>
    </peripheral>
  </peripherals>
</device>
"""


class _BlockMemoryClient:
    """Simulated byte-addressable target memory with injectable per-address bus faults."""

    def __init__(
        self,
        words: dict[int, int] | None = None,
        *,
        fault_addrs: dict[int, str] | None = None,
        raise_addrs: set[int] | None = None,
    ):
        self.mem = bytearray()
        self.words = dict(words or {})
        self.fault_addrs = dict(fault_addrs or {})
        self.raise_addrs = set(raise_addrs or set())
        self.reads: list[tuple[int, int]] = []

    def is_running(self):
        return False

    def _range_fault(self, start: int, length: int) -> str | None:
        for addr, msg in self.fault_addrs.items():
            if start <= addr < start + length:
                return msg
        return None

    def _range_raises(self, start: int, length: int) -> bool:
        return any(start <= addr < start + length for addr in self.raise_addrs)

    def read_memory(self, address: str, length: int):
        start = int(address, 0)
        self.reads.append((start, length))
        if self._range_raises(start, length):
            raise RuntimeError(f"Cannot access memory at address {hex(start)}")
        fault = self._range_fault(start, length)
        if fault is not None:
            return [{"type": "result", "message": "error", "payload": {"msg": fault}}]
        buf = bytearray()
        cursor = start
        end = start + length
        while cursor < end:
            aligned = cursor & ~0x3
            word = self.words.get(aligned, 0)
            word_bytes = word.to_bytes(4, "little")
            offset = cursor - aligned
            take = min(4 - offset, end - cursor)
            buf.extend(word_bytes[offset : offset + take])
            cursor += take
        return [{"type": "result", "message": "done", "payload": {"memory": [{"contents": buf.hex()}]}}]

    def read_typed_memory(self, address: str, width_bits: int = 32, count: int = 1):
        return self.read_memory(address, (width_bits // 8) * count)


def _load_parser(tmp_path) -> SVDParser:
    svd_file = tmp_path / "coalesce.svd"
    svd_file.write_text(_COALESCE_SVD, encoding="utf-8")
    parser = SVDParser()
    parser.load(str(svd_file))
    return parser


def test_coalesce_10_contiguous_gpio_registers_into_single_bus_read(tmp_path):
    parser = _load_parser(tmp_path)
    words = {0x48000000 + i * 4: 0xA0000000 + i for i in range(10)}
    client = _BlockMemoryClient(words)
    names = ["MODER", "OTYPER", "OSPEEDR", "PUPDR", "IDR", "ODR", "LCKR", "AFRL", "AFRH", "BRR"]
    # Request out of address order to verify output preserves caller order.
    targets = [("GPIOA", name) for name in reversed(names)]

    result = read_registers_coalesced(client, parser, targets, decode_fields=False)

    assert client.reads == [(0x48000000, 40)]
    assert result["count"] == 10
    assert result["readable_count"] == 10
    assert result["unreadable_count"] == 0
    assert result["all_unreadable"] is False
    assert result["partial"] is False
    assert result["read_stats"] == {
        "bus_reads": 1,
        "coalesced_spans": 1,
        "fallback_spans": 0,
        "saved_reads": 9,
    }
    assert [r["register"] for r in result["registers"]] == list(reversed(names))
    by_name = {r["register"]: r["value"] for r in result["registers"]}
    assert by_name["MODER"] == "0xa0000000"
    assert by_name["ODR"] == "0xa0000005"
    assert by_name["BRR"] == "0xa0000009"


def test_coalesce_never_bridges_gaps_or_merges_side_effect_registers(tmp_path):
    parser = _load_parser(tmp_path)
    words = {
        0x40013800: 0x00000001,  # CR1
        0x40013804: 0x00000002,  # CR2
        0x40013808: 0x00000003,  # CR3
        0x4001381C: 0x00000080,  # ISR (gap after CR3)
        0x40013824: 0x000000AA,  # RDR (side-effecting)
        0x4001382C: 0x000000BB,  # SR_CLR (readAction=clear)
        0x40013830: 0x00000004,  # PRESC (adjacent to SR_CLR)
    }
    client = _BlockMemoryClient(words)
    # Explicit list including RDR and SR_CLR alongside safe registers.
    targets = [
        ("USART1", "CR1"),
        ("USART1", "CR2"),
        ("USART1", "CR3"),
        ("USART1", "ISR"),
        ("USART1", "RDR"),
        ("USART1", "SR_CLR"),
        ("USART1", "PRESC"),
    ]

    result = read_registers_coalesced(client, parser, targets, decode_fields=True)

    # CR1..CR3 coalesce into one 12-byte read; ISR, RDR, SR_CLR, PRESC stay separate.
    assert client.reads == [
        (0x40013800, 12),
        (0x4001381C, 4),
        (0x40013824, 4),
        (0x4001382C, 4),
        (0x40013830, 4),
    ]
    assert result["read_stats"]["coalesced_spans"] == 1
    assert result["read_stats"]["saved_reads"] == 2
    by_name = {r["register"]: r["value"] for r in result["registers"]}
    assert by_name["CR1"] == "0x00000001"
    assert by_name["CR3"] == "0x00000003"
    assert by_name["ISR"] == "0x00000080"
    assert by_name["RDR"] == "0x000000aa"
    assert by_name["PRESC"] == "0x00000004"


def test_coalesce_respects_max_span_bytes_and_overlapping_aliases():
    items = [
        {"index": 0, "peripheral": "P", "register": "R0", "address_int": 0x1000, "byte_len": 4, "access": "", "read_side_effect": False},
        {"index": 1, "peripheral": "P", "register": "R0_ALIAS", "address_int": 0x1000, "byte_len": 4, "access": "", "read_side_effect": False},
        {"index": 2, "peripheral": "P", "register": "R1", "address_int": 0x1004, "byte_len": 4, "access": "", "read_side_effect": False},
        {"index": 3, "peripheral": "P", "register": "R2", "address_int": 0x1008, "byte_len": 4, "access": "", "read_side_effect": False},
    ]
    spans = coalesce_register_spans(items, max_span_bytes=8)
    # R0 + R1 coalesce? Wait: sorted by (addr, index): R0(0x1000), R0_ALIAS(0x1000), R1(0x1004), R2(0x1008).
    # R0_ALIAS overlaps R0 so starts a new span; R1 merges with R0_ALIAS (8 bytes); R2 exceeds max_span_bytes=8 so new span.
    assert [sp["length"] for sp in spans] == [4, 8, 4]
    assert sum(len(sp["items"]) for sp in spans) == 4


def test_slice_span_values_rejects_short_or_invalid_hex():
    span = {
        "address_int": 0x48000000,
        "length": 8,
        "items": [
            {"index": 0, "address_int": 0x48000000, "byte_len": 4},
            {"index": 1, "address_int": 0x48000004, "byte_len": 4},
        ],
    }
    assert slice_span_values("01000000", span) is None
    assert slice_span_values("not-hex!", span) is None
    assert slice_span_values(None, span) is None
    assert slice_span_values("0100000002000000", span) == {0: 1, 1: 2}


def test_span_fault_falls_back_to_per_register_and_isolates_bad_register(tmp_path):
    parser = _load_parser(tmp_path)
    client = _BlockMemoryClient(
        words={
            0x40000000: 0x00000001,  # TIM2.CR1
            0x40000004: 0x00000002,  # TIM2.CR2
            0x4000000C: 0x00000004,  # TIM2.DIER
        },
        fault_addrs={0x40000008: "Cannot access memory at address 0x40000008"},  # TIM2.SMCR fails
    )
    targets = [("TIM2", "CR1"), ("TIM2", "CR2"), ("TIM2", "SMCR"), ("TIM2", "DIER")]

    result = read_registers_coalesced(client, parser, targets, decode_fields=False)

    # First read was the 16-byte coalesced span, then 4 per-register fallback reads.
    assert client.reads == [
        (0x40000000, 16),
        (0x40000000, 4),
        (0x40000004, 4),
        (0x40000008, 4),
        (0x4000000C, 4),
    ]
    assert result["partial"] is True
    assert result["all_unreadable"] is False
    assert result["readable_count"] == 3
    assert result["unreadable_count"] == 1
    assert result["read_stats"]["fallback_spans"] == 1
    by_name = {r["register"]: r for r in result["registers"]}
    assert by_name["CR1"]["value"] == "0x00000001"
    assert by_name["CR2"]["value"] == "0x00000002"
    assert by_name["DIER"]["value"] == "0x00000004"
    assert by_name["SMCR"]["status"] == "unreadable"
    assert "Cannot access memory" in by_name["SMCR"]["error"]
    # Because 3 of 4 TIM2 registers succeeded, TIM2 is NOT clock-gated.
    assert result["clock_gating_hint"] is None


def test_all_unreadable_non_rcc_peripheral_emits_clock_gating_hint(tmp_path):
    parser = _load_parser(tmp_path)
    faults = {0x40000000 + i * 4: f"Cannot access memory at address 0x{0x40000000 + i * 4:08x}" for i in range(4)}
    client = _BlockMemoryClient(fault_addrs=faults)
    targets = [("TIM2", "CR1"), ("TIM2", "CR2"), ("TIM2", "SMCR"), ("TIM2", "DIER")]

    result = read_registers_coalesced(client, parser, targets, decode_fields=False)

    assert result["all_unreadable"] is True
    assert result["readable_count"] == 0
    assert result["unreadable_count"] == 4
    hint = result["clock_gating_hint"]
    assert hint is not None
    assert hint["likely_cause"] == "peripheral_clock_gated_or_in_reset"
    assert hint["peripherals"] == ["TIM2"]
    assert 'read_peripheral_register(peripheral="RCC")' in hint["suggested_next_actions"]


def test_cross_peripheral_batch_detects_single_clock_gated_peripheral(tmp_path):
    parser = _load_parser(tmp_path)
    client = _BlockMemoryClient(
        words={0x48000000: 0x00000005},
        raise_addrs={0x40000000, 0x40000004},
    )
    targets = [("GPIOA", "MODER"), ("TIM2", "CR1"), ("TIM2", "CR2")]

    result = read_registers_coalesced(client, parser, targets, decode_fields=False)

    assert result["partial"] is True
    assert result["readable_count"] == 1
    assert result["unreadable_count"] == 2
    assert result["registers"][0]["value"] == "0x00000005"
    assert result["registers"][1]["status"] == "unreadable"
    assert result["registers"][2]["status"] == "unreadable"
    hint = result["clock_gating_hint"]
    assert hint is not None
    assert hint["peripherals"] == ["TIM2"]


def test_rcc_itself_never_emits_clock_gating_hint(tmp_path):
    parser = _load_parser(tmp_path)
    client = _BlockMemoryClient(
        fault_addrs={
            0x40021000: "Cannot access memory at address 0x40021000",
            0x40021004: "Cannot access memory at address 0x40021004",
        },
    )
    result = read_registers_coalesced(client, parser, [("RCC", "CR"), ("RCC", "CFGR")])
    assert result["all_unreadable"] is True
    assert result["clock_gating_hint"] is None
    assert is_bus_access_error("Cannot access memory at address 0x40021000") is True
    assert clock_gating_hint(["RCC"], ["Cannot access memory"]) is None


# ------------------------------------------------------------------ End-to-end MCP tool tests


def _call_mcp_tool(name: str, args: dict) -> dict:
    pytest.importorskip("mcp")
    pytest.importorskip("pygdbmi")
    from mcp_server.server import handle_call_tool

    resp = asyncio.run(handle_call_tool(name, args))
    return json.loads(resp[0].text)


def test_mcp_read_peripheral_register_coalesces_whole_peripheral(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    pytest.importorskip("pygdbmi")
    import mcp_server.server as server_module

    parser = _load_parser(tmp_path)
    client = _BlockMemoryClient({0x48000000 + i * 4: i + 1 for i in range(10)})
    monkeypatch.setattr(server_module, "svd_parser", parser)
    monkeypatch.setattr(server_module, "gdb_client", client)

    payload = _call_mcp_tool("read_peripheral_register", {"peripheral": "GPIOA"})

    assert payload["ok"] is True
    assert payload["data"]["count"] == 10
    assert payload["data"]["read_stats"]["bus_reads"] == 1
    assert payload["data"]["read_stats"]["saved_reads"] == 9
    assert client.reads == [(0x48000000, 40)]


def test_mcp_decode_peripheral_register_partial_and_clock_gated_errors(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    pytest.importorskip("pygdbmi")
    import mcp_server.server as server_module

    parser = _load_parser(tmp_path)

    # 1. Partial failure: 3 of 4 TIM2 registers succeed; 1 isolated as unreadable.
    partial_client = _BlockMemoryClient(
        words={0x40000000: 1, 0x40000004: 2, 0x4000000C: 4},
        fault_addrs={0x40000008: "Cannot access memory at address 0x40000008"},
    )
    monkeypatch.setattr(server_module, "svd_parser", parser)
    monkeypatch.setattr(server_module, "gdb_client", partial_client)
    partial_res = _call_mcp_tool("decode_peripheral_register", {"peripheral": "TIM2"})
    assert partial_res["ok"] is True
    assert partial_res["data"]["partial"] is True
    assert partial_res["data"]["readable_count"] == 3
    assert partial_res["data"]["unreadable_count"] == 1

    # 2. All-unreadable peripheral: returns error with RCC clock-gating diagnosis.
    gated_client = _BlockMemoryClient(
        fault_addrs={0x40000000 + i * 4: "Cannot access memory" for i in range(4)},
    )
    monkeypatch.setattr(server_module, "gdb_client", gated_client)
    gated_res = _call_mcp_tool("decode_peripheral_register", {"peripheral": "TIM2"})
    assert gated_res["ok"] is False
    assert gated_res["error"]["code"] == "gdb_error"
    assert gated_res["data"]["diagnosis"]["likely_cause"] == "peripheral_clock_gated_or_in_reset"
    assert any("RCC" in act for act in gated_res["suggested_next_actions"])

    # 3. Single-register bus error also carries RCC clock-gating diagnosis.
    single_res = _call_mcp_tool("read_peripheral_register", {"peripheral": "TIM2", "register": "CR1"})
    assert single_res["ok"] is False
    assert single_res["data"]["diagnosis"]["likely_cause"] == "peripheral_clock_gated_or_in_reset"
