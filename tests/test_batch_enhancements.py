"""Tests for batch capabilities across dispatchers, SVD peripherals, breakpoints, and hub channels."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from mcp_server.gdb_client import GdbClientManager
from mcp_server.server import handle_call_tool, handle_list_tools
from mcp_server.svd_parser import SVDParser
from tests.conftest import FakeGdb

SVD_BATCH_XML = """<?xml version="1.0" encoding="UTF-8"?>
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
            <field>
              <name>HSION</name>
              <bitOffset>8</bitOffset>
              <bitWidth>1</bitWidth>
            </field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>GPIOA</name>
      <baseAddress>0x48000000</baseAddress>
      <registers>
        <register>
          <name>MODER</name>
          <addressOffset>0x00</addressOffset>
          <size>32</size>
          <fields>
            <field>
              <name>MODE0</name>
              <bitOffset>0</bitOffset>
              <bitWidth>2</bitWidth>
              <enumeratedValues>
                <enumeratedValue><name>Input</name><value>0</value></enumeratedValue>
                <enumeratedValue><name>Output</name><value>1</value></enumeratedValue>
              </enumeratedValues>
            </field>
          </fields>
        </register>
        <register>
          <name>BSRR</name>
          <addressOffset>0x18</addressOffset>
          <size>32</size>
          <access>write-only</access>
          <fields>
            <field><name>BS0</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral derivedFrom="GPIOA">
      <name>GPIOB</name>
      <baseAddress>0x48000400</baseAddress>
    </peripheral>
    <peripheral>
      <name>USART1</name>
      <baseAddress>0x40013800</baseAddress>
      <registers>
        <register>
          <name>CR1</name>
          <addressOffset>0x00</addressOffset>
          <size>32</size>
          <fields>
            <field><name>UE</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>RE</name><bitOffset>2</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>TE</name><bitOffset>3</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>ISR</name>
          <addressOffset>0x1C</addressOffset>
          <size>32</size>
          <access>read-only</access>
          <fields>
            <field><name>RXNE</name><bitOffset>5</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>TXE</name><bitOffset>7</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>RDR</name>
          <addressOffset>0x24</addressOffset>
          <size>32</size>
          <access>read-only</access>
          <fields>
            <field><name>RDR</name><bitOffset>0</bitOffset><bitWidth>9</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>TDR</name>
          <addressOffset>0x28</addressOffset>
          <size>32</size>
          <access>write-only</access>
          <fields>
            <field><name>TDR</name><bitOffset>0</bitOffset><bitWidth>9</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>SR_CLEAR_ON_READ</name>
          <addressOffset>0x2C</addressOffset>
          <size>32</size>
          <fields>
            <field>
              <name>FLAG</name>
              <bitOffset>0</bitOffset>
              <bitWidth>1</bitWidth>
              <readAction>clear</readAction>
            </field>
          </fields>
        </register>
      </registers>
    </peripheral>
  </peripherals>
</device>
"""


def _payload(result):
    content = result.content if hasattr(result, "content") else result
    return json.loads(content[0].text)


def _call(name: str, arguments: dict | None = None):
    return _payload(asyncio.run(handle_call_tool(name, arguments or {})))


# ------------------------------------------------------------------ 1. batch_read & parallel batch


def test_batch_read_is_advertised_in_full_and_compact_modes_with_readonly_hint(monkeypatch):
    full = {t.name: t for t in asyncio.run(handle_list_tools())}
    assert "batch_read" in full
    assert full["batch_read"].annotations.readOnlyHint is True
    assert full["batch_read"].annotations.destructiveHint is False
    assert full["batch_read"].annotations.openWorldHint is False

    monkeypatch.setenv("STM32_GDB_MCP_COMPACT", "1")
    compact = {t.name for t in asyncio.run(handle_list_tools())}
    assert "batch_read" in compact


def test_batch_read_executes_multiple_read_only_steps_including_mixed_family_reads():
    _call("debug_profile", {"action": "set", "session": "br1", "mcu": "STM32L431"})
    payload = _call(
        "batch_read",
        {
            "session": "br1",
            "steps": [
                {"tool": "debug_profile", "args": {"action": "get"}},
                {"tool": "suggest_server_args", "args": {"mcu": "STM32L431", "probe": "stlink"}},
                {"tool": "debug_config", "args": {"action": "validate", "config": {"mcu": "STM32L431"}}},
            ],
        },
    )

    assert payload["ok"] is True
    assert payload["data"]["count"] == 3
    assert payload["data"]["succeeded"] == 3
    assert payload["data"]["results"][0]["data"]["mcu"] == "STM32L431"
    assert payload["data"]["results"][1]["data"]["server_args"][0] == "-f"
    assert payload["data"]["results"][2]["data"]["valid"] is True


def test_batch_read_preflights_every_step_before_executing_step_zero(monkeypatch):
    import mcp_server.server as server_module

    calls = []

    class SpyClient:
        def read_variable(self, name):
            calls.append(name)
            return [{"type": "result", "payload": {"value": "1"}}]

    monkeypatch.setattr(server_module, "gdb_client", SpyClient())

    # Step 0 is read-only, step 1 writes: step 0 must NOT execute at all.
    payload = _call(
        "batch_read",
        {
            "steps": [
                {"tool": "read_variable", "args": {"name": "rx_count"}},
                {"tool": "debug_profile", "args": {"action": "set", "mcu": "STM32F407"}},
            ]
        },
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "not_read_only"
    assert "step 1" in payload["error"]["message"]
    assert "action=get" in payload["error"]["message"]
    assert "batch" in payload["suggested_next_actions"]
    assert calls == [], "batch_read must fail closed before running earlier steps"


def test_batch_read_surfaces_arg_guard_hint_and_rejects_dispatchers():
    refused_arg = _call(
        "batch_read",
        {"steps": [{"tool": "sample_pc", "args": {"count": 32}}]},
    )
    assert refused_arg["ok"] is False
    assert refused_arg["error"]["code"] == "not_read_only"
    assert "enable=false" in refused_arg["error"]["message"]

    for meta in ("call", "call_read", "batch", "batch_read", "run_scenario"):
        res = _call("batch_read", {"steps": [{"tool": meta, "args": {}}]})
        assert res["ok"] is False
        assert res["error"]["code"] == "not_read_only"

    assert _call("call", {"tool": "batch_read", "args": {"steps": []}})["error"]["code"] == "invalid_call"
    assert _call("call_read", {"tool": "batch_read", "args": {"steps": []}})["error"]["code"] == "not_read_only"


@pytest.mark.parametrize("dispatcher", ["batch", "batch_read"])
def test_batch_validates_malformed_inputs_without_raising(dispatcher):
    assert _call(dispatcher, {"steps": "not-a-list"})["error"]["code"] == "invalid_arguments"
    assert _call(dispatcher, {"steps": ["not-an-object"]})["error"]["code"] == "invalid_arguments"
    assert _call(dispatcher, {"steps": [{"tool": "mcp_info", "args": "bad"}]})["error"]["code"] == "invalid_arguments"
    assert _call(dispatcher, {"steps": [{"tool": ""}]})["error"]["code"] == "invalid_arguments"
    assert _call(dispatcher, {"steps": [], "parallel": "false"})["error"]["code"] == "invalid_argument"
    assert _call(dispatcher, {"steps": [], "stop_on_error": "true"})["error"]["code"] == "invalid_argument"


def test_batch_parallel_runs_distinct_sessions_concurrently_and_keeps_per_session_order(monkeypatch):
    import mcp_server.server as server_module

    barrier = threading.Barrier(2, timeout=3.0)
    order_a: list[str] = []

    class BarrierClientA:
        def read_variable(self, name):
            order_a.append(f"start:{name}")
            if name == "sync":
                barrier.wait()
            order_a.append(f"end:{name}")
            return [{"type": "result", "payload": {"value": "10"}}]

    class BarrierClientB:
        def read_variable(self, name):
            if name == "sync":
                barrier.wait()
            return [{"type": "result", "payload": {"value": "20"}}]

    sess_a = server_module.session_manager.get("rack_parallel_A")
    sess_b = server_module.session_manager.get("rack_parallel_B")
    monkeypatch.setattr(sess_a, "gdb_client", BarrierClientA())
    monkeypatch.setattr(sess_b, "gdb_client", BarrierClientB())

    # If execution were sequential, Barrier(2) on step 0 would deadlock and time out!
    payload = _call(
        "batch_read",
        {
            "parallel": True,
            "steps": [
                {"tool": "read_variable", "args": {"session": "rack_parallel_A", "name": "sync"}},
                {"tool": "read_variable", "args": {"session": "rack_parallel_B", "name": "sync"}},
                {"tool": "read_variable", "args": {"session": "rack_parallel_A", "name": "after"}},
            ],
        },
    )

    assert payload["ok"] is True
    assert payload["data"]["parallel"] is True
    assert [r["data"]["value"] for r in payload["data"]["results"]] == ["10", "20", "10"]
    # Intra-session steps on rack_parallel_A stayed strictly sequential.
    assert order_a == ["start:sync", "end:sync", "start:after", "end:after"]


# ------------------------------------------------------------------ 2. peripheral register batch


class _MemoryMapClient:
    """Deterministic little-endian 32-bit register map for peripheral tool tests."""

    def __init__(self, words: dict[int, int]):
        self.words = words
        self.reads: list[tuple[int, int]] = []

    def is_running(self):
        return False

    def _le_hex(self, addr: int, byte_len: int) -> str:
        val = self.words.get(addr, 0)
        return val.to_bytes(byte_len, "little").hex()

    def read_memory(self, address: str, length: int):
        addr = int(address, 0)
        self.reads.append((addr, length))
        return [{"type": "result", "payload": {"memory": [{"contents": self._le_hex(addr, length)}]}}]

    def read_typed_memory(self, address: str, width_bits: int = 32, count: int = 1):
        return self.read_memory(address, (width_bits // 8) * count)


def _setup_svd_session(tmp_path, monkeypatch, words: dict[int, int]):
    import mcp_server.server as server_module

    svd_file = tmp_path / "test_batch.svd"
    svd_file.write_text(SVD_BATCH_XML, encoding="utf-8")
    parser = SVDParser()
    parser.load(str(svd_file))
    client = _MemoryMapClient(words)
    monkeypatch.setattr(server_module, "svd_parser", parser)
    monkeypatch.setattr(server_module, "gdb_client", client)
    return client


def test_peripheral_tools_support_derived_peripherals_and_cross_peripheral_batches(tmp_path, monkeypatch):
    client = _setup_svd_session(
        tmp_path,
        monkeypatch,
        {
            0x40021000: 0x00000100,  # RCC.CR: HSION=1
            0x48000400: 0x00000001,  # GPIOB.MODER (derivedFrom GPIOA): MODE0=1 (Output)
            0x40013800: 0x0000000D,  # USART1.CR1: UE=1, RE=1, TE=1
        },
    )

    decoded = _call(
        "decode_peripheral_register",
        {"registers": ["RCC.CR", "GPIOB.MODER", "USART1.CR1"]},
    )

    assert decoded["ok"] is True
    assert decoded["data"]["count"] == 3
    regs = {f"{r['peripheral']}.{r['register']}": r for r in decoded["data"]["registers"]}
    assert regs["RCC.CR"]["value"] == "0x00000100"
    assert regs["GPIOB.MODER"]["address"] == "0x48000400"
    assert regs["GPIOB.MODER"]["fields"][0]["meaning"] == "Output"
    assert {f["name"]: f["raw"] for f in regs["USART1.CR1"]["fields"]} == {"UE": 1, "RE": 1, "TE": 1}
    assert len(client.reads) == 3


def test_whole_peripheral_dump_skips_write_only_and_read_side_effect_registers(tmp_path, monkeypatch):
    client = _setup_svd_session(
        tmp_path,
        monkeypatch,
        {
            0x40013800: 0x0000000D,  # CR1
            0x4001381C: 0x000000A0,  # ISR (RXNE=1, TXE=1)
            0x40013824: 0x00000055,  # RDR — MUST NOT be read!
            0x40013828: 0x00000000,  # TDR — write-only, MUST NOT be read!
            0x4001382C: 0x00000001,  # SR_CLEAR_ON_READ — <readAction>clear</readAction>, MUST NOT be read!
        },
    )

    decoded = _call("decode_peripheral_register", {"peripheral": "USART1"})

    assert decoded["ok"] is True
    assert [r["register"] for r in decoded["data"]["registers"]] == ["CR1", "ISR"]
    skipped = {s["register"]: s["reason"] for s in decoded["data"]["skipped"]}
    assert skipped == {
        "RDR": "read_side_effect",
        "TDR": "write_only",
        "SR_CLEAR_ON_READ": "read_side_effect",
    }
    # Hardware proof: neither RDR, TDR, nor SR_CLEAR_ON_READ was touched over SWD.
    read_addrs = [addr for addr, _ in client.reads]
    assert read_addrs == [0x40013800, 0x4001381C]


def test_read_peripheral_register_keeps_single_shape_and_supports_list(tmp_path, monkeypatch):
    _setup_svd_session(tmp_path, monkeypatch, {0x48000000: 0x00000001, 0x4001381C: 0x00000080})

    single = _call("read_peripheral_register", {"peripheral": "GPIOA", "register": "MODER"})
    assert single["ok"] is True
    assert single["data"]["peripheral"] == "GPIOA"
    assert single["data"]["register"] == "MODER"
    assert single["data"]["address"] == "0x48000000"
    assert single["data"]["value"] == "0x00000001"

    multi = _call("read_peripheral_register", {"registers": ["GPIOA.MODER", "USART1.ISR"]})
    assert multi["ok"] is True
    assert multi["data"]["count"] == 2
    assert [r["value"] for r in multi["data"]["registers"]] == ["0x00000001", "0x00000080"]

    both = _call("decode_peripheral_register", {"peripheral": "GPIOA", "register": "MODER", "registers": ["MODER"]})
    assert both["ok"] is False and both["error"]["code"] == "invalid_argument"


# ------------------------------------------------------------------ 3. breakpoint batch set & delete


def test_breakpoint_set_batch_and_delete_batch_or_all(monkeypatch):
    import mcp_server.server as server_module

    client = GdbClientManager()
    fake_gdb = FakeGdb()
    client.gdb = fake_gdb
    monkeypatch.setattr(server_module, "gdb_client", client)

    set_res = _call(
        "breakpoint",
        {
            "action": "set",
            "temporary": True,
            "breakpoints": [
                "Error_Handler",
                {"location": "uart.c:88", "condition": "len > 64", "temporary": False, "ignore_count": 3},
            ],
        },
    )
    assert set_res["ok"] is True
    assert set_res["data"]["count"] == 2
    cmds = [c for c, _ in fake_gdb.commands]
    assert cmds == [
        "-break-insert -t Error_Handler",
        '-break-insert -c "len > 64" -i 3 uart.c:88',
    ]

    fake_gdb.commands.clear()
    del_many = _call("breakpoint", {"action": "delete", "breakpoint_ids": [1, "3"]})
    assert del_many["ok"] is True
    assert del_many["data"]["breakpoint_ids"] == ["1", "3"]
    assert [c for c, _ in fake_gdb.commands] == ["-break-delete 1 3"]

    fake_gdb.commands.clear()
    del_all = _call("breakpoint", {"action": "delete", "all": True})
    assert del_all["ok"] is True
    assert del_all["data"]["all"] is True
    assert [c for c, _ in fake_gdb.commands] == ["-break-delete"]


def test_breakpoint_rejects_ambiguous_or_non_boolean_arguments():
    assert _call("breakpoint", {"action": "set", "location": "main", "breakpoints": ["main"]})["error"]["code"] == "invalid_argument"
    assert _call("breakpoint", {"action": "set"})["error"]["code"] == "missing_argument"
    assert _call("breakpoint", {"action": "delete"})["error"]["code"] == "missing_argument"
    assert _call("breakpoint", {"action": "delete", "breakpoint_id": "1", "all": True})["error"]["code"] == "invalid_argument"
    assert _call("breakpoint", {"action": "delete", "all": "false"})["error"]["code"] == "invalid_argument"


# ------------------------------------------------------------------ 4. hub multi-channel operations


def test_hub_power_data_and_cycle_accept_channels_list(hub_session):
    _call("debug_profile", {"action": "set", "hub": {"guard": "allow"}})

    pwr = _call("hub", {"action": "power", "state": "off", "channels": [1, 3]})
    assert pwr["ok"] is True
    assert pwr["data"]["channels"] == [1, 3]
    assert pwr["data"]["count"] == 2
    assert hub_session.hub.power == {1: 0, 2: 1, 3: 0, 4: 1}

    dat = _call("hub", {"action": "data", "state": "off", "channels": [2, 4]})
    assert dat["ok"] is True
    assert hub_session.hub.data == {1: 1, 2: 0, 3: 1, 4: 0}

    cyc = _call("hub", {"action": "cycle", "channels": [1, 3], "off_ms": 10, "settle_ms": 10})
    assert cyc["ok"] is True
    assert cyc["data"]["count"] == 2
    assert hub_session.hub.power == {1: 1, 2: 1, 3: 1, 4: 1}


def test_hub_multi_channel_preflights_atomically_before_cutting_any_port(hub_session):
    # Channel 3 has a live GDB server: cutting [1, 3] without confirm must NOT cut channel 1!
    _call("debug_profile", {"action": "set", "hub": {"channel": 3, "guard": "allow"}})
    hub_session.session.manager.alive = True

    blocked = _call("hub", {"action": "power", "state": "off", "channels": [1, 3]})
    assert blocked["ok"] is False
    assert blocked["error"]["code"] == "hub_guard_blocked"
    assert hub_session.hub.power == {1: 1, 2: 1, 3: 1, 4: 1}, "channel 1 must stay powered when channel 3 blocks"

    # Nonexistent channel in list also blocks before mutating channel 1.
    bad_ch = _call("hub", {"action": "power", "state": "off", "channels": [1, 9], "confirm": True})
    assert bad_ch["ok"] is False
    assert bad_ch["error"]["code"] == "hub_unavailable"
    assert hub_session.hub.power[1] == 1

    # Conflicting channel + channels or multi-channel exclusive=true are rejected cleanly.
    both = _call("hub", {"action": "power", "state": "off", "channel": 1, "channels": [1, 2], "confirm": True})
    assert both["ok"] is False and both["error"]["code"] == "invalid_argument"

    excl = _call("hub", {"action": "data", "state": "on", "channels": [1, 2], "exclusive": True, "confirm": True})
    assert excl["ok"] is False and excl["error"]["code"] == "invalid_argument"
