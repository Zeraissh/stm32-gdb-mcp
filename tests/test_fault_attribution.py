"""Tests for Cortex-M fault address attribution, RCC clock-gating cross-checks,
zero-parameter ELF stack bounds, defensive frame unwinding, and root-cause engine."""

from __future__ import annotations

from pathlib import Path

from mcp_server.exception_frame import build_fault_context, reconstruct_exception_frame
from mcp_server.fault_analysis import (
    SCB_ACTLR,
    SCB_CCR,
    SCB_CCR_DIV_0_TRP,
    SCB_CCR_UNALIGN_TRP,
    SCB_CPACR,
    attribute_fault_address,
    check_peripheral_clock_gating,
    classify_memory_region,
    diagnose_fault_registers,
    diagnose_root_cause,
    lookup_builtin_peripheral,
    lookup_builtin_rcc_enable,
)
from mcp_server.stack_analysis import auto_stack_bounds, stack_report
from mcp_server.svd_parser import SVDParser

_MINI_SVD = """<?xml version="1.0" encoding="utf-8"?>
<device>
  <peripherals>
    <peripheral>
      <name>RCC</name>
      <baseAddress>0x40023800</baseAddress>
      <addressBlock><offset>0x0</offset><size>0x400</size></addressBlock>
      <registers>
        <register>
          <name>AHB1LPENR</name>
          <addressOffset>0x50</addressOffset>
          <size>32</size>
          <fields>
            <field><name>GPIOAEN</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>AHB1ENR</name>
          <addressOffset>0x30</addressOffset>
          <size>32</size>
          <fields>
            <field><name>IOPAEN</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>APB2ENR</name>
          <addressOffset>0x44</addressOffset>
          <size>32</size>
          <fields>
            <field><name>USART1EN</name><bitOffset>4</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>SPI1EN</name><bitOffset>12</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>USART1</name>
      <baseAddress>0x40011000</baseAddress>
      <addressBlock><offset>0x0</offset><size>0x400</size></addressBlock>
      <registers>
        <register><name>SR</name><addressOffset>0x00</addressOffset><size>32</size></register>
        <register><name>DR</name><addressOffset>0x04</addressOffset><size>32</size></register>
        <register><name>BRR</name><addressOffset>0x08</addressOffset><size>32</size></register>
        <register><name>CR1</name><addressOffset>0x0C</addressOffset><size>32</size></register>
      </registers>
    </peripheral>
    <peripheral derivedFrom="USART1">
      <name>USART6</name>
      <baseAddress>0x40011400</baseAddress>
    </peripheral>
  </peripherals>
</device>
"""


def _load_mini_svd(tmp_path: Path) -> SVDParser:
    svd_file = tmp_path / "mini.svd"
    svd_file.write_text(_MINI_SVD, encoding="utf-8")
    parser = SVDParser()
    parser.load(str(svd_file))
    return parser


def _make_frame_mem(base: int, *, r0=1, r1=2, r2=3, r3=4, r12=12, lr=0x08000123, pc=0x08001234, xpsr=0x61000000):
    words = [r0, r1, r2, r3, r12, lr, pc, xpsr]
    return {base + i * 4: w for i, w in enumerate(words)}


class _FakeGdbClient:
    def __init__(
        self,
        *,
        fault_regs: dict[str, int],
        mem: dict[int, int],
        lr: int = 0xFFFFFFF9,
        msp: int = 0x20001000,
        psp: int = 0x20002000,
        symbols: dict[str, str] | None = None,
        resolved: dict[str, dict] | None = None,
    ):
        self._fault_regs = fault_regs
        self._mem = mem
        self._regs = {"$lr": lr, "$msp": msp, "$psp": psp}
        self._symbols = symbols or {}
        self._resolved = resolved or {}

    def read_fault_registers(self):
        return dict(self._fault_regs)

    def read_register_value(self, expr: str) -> int:
        return self._regs[expr]

    def read_word(self, addr: int) -> int:
        if addr not in self._mem:
            raise KeyError(f"Unmapped memory read at 0x{addr:08x}")
        return self._mem[addr]

    def address_of(self, symbol: str):
        if symbol not in self._symbols:
            return [{"type": "result", "message": "error", "payload": {"msg": f"No symbol '{symbol}'"}}]
        return [{"type": "result", "message": "done", "payload": {"value": self._symbols[symbol]}}]

    def resolve_address(self, expr: str):
        if expr in self._resolved:
            return self._resolved[expr]
        return {"resolved": True, "symbol": "faulty_fn", "file": "main.c", "line": 42}


class TestMemoryRegionClassification:
    def test_classifies_all_cortex_m_regions(self):
        assert classify_memory_region(0x00000000)["region"] == "null_pointer"
        null_off = classify_memory_region(0x00000018)
        assert null_off["region"] == "null_pointer"
        assert null_off["offset"] == 0x18
        assert null_off["offset_hex"] == "0x18"

        assert classify_memory_region(0x00008000)["region"] == "code_alias_or_low_unmapped"
        assert classify_memory_region(0x08001234)["region"] == "flash"
        assert classify_memory_region(0x10000100)["region"] == "ccm_or_system_mem"
        assert classify_memory_region(0x20004000)["region"] == "sram"
        assert classify_memory_region(0x4001100C)["region"] == "peripheral"
        assert classify_memory_region(0x60000000)["region"] == "external_bus"
        assert classify_memory_region(0xE000ED08)["region"] == "system_control"
        assert classify_memory_region(0xFFFFFFF0)["region"] == "vendor_or_invalid"


class TestSvdReverseAndRccLookup:
    def test_svd_finds_peripheral_register_and_derived_peripheral(self, tmp_path):
        svd = _load_mini_svd(tmp_path)

        hit = svd.find_peripheral_by_address(0x4001100C)
        assert hit is not None
        assert hit["peripheral"] == "USART1"
        assert hit["register"] == "CR1"
        assert hit["offset"] == "0x000c"
        assert hit["source"] == "svd"

        derived_hit = svd.find_peripheral_by_address(0x4001140C)
        assert derived_hit is not None
        assert derived_hit["peripheral"] == "USART6"
        assert derived_hit["register"] == "CR1"

        assert svd.find_peripheral_by_address(0x20000000) is None

    def test_svd_finds_rcc_clock_enable_ignoring_lpenr(self, tmp_path):
        svd = _load_mini_svd(tmp_path)

        usart1_en = svd.find_rcc_clock_enable("USART1")
        assert usart1_en is not None
        assert usart1_en["register"] == "APB2ENR"
        assert usart1_en["address"] == 0x40023844
        assert usart1_en["field"] == "USART1EN"
        assert usart1_en["bit_offset"] == 4

        gpioa_en = svd.find_rcc_clock_enable("GPIOA")
        assert gpioa_en is not None
        assert gpioa_en["register"] == "AHB1ENR"  # skips AHB1LPENR
        assert gpioa_en["field"] == "IOPAEN"


class TestPeripheralClockGatingAttribution:
    def test_builtin_lookup_across_families(self):
        assert lookup_builtin_peripheral("STM32F407VG", 0x4001100C)["peripheral"] == "USART1"
        assert lookup_builtin_peripheral("STM32F103C8", 0x4001380C)["peripheral"] == "USART1"
        assert lookup_builtin_peripheral("STM32L151CC", 0x4001380C)["peripheral"] == "USART1"
        assert lookup_builtin_peripheral("STM32L476RG", 0x48000000)["peripheral"] == "GPIOA"
        assert lookup_builtin_rcc_enable("STM32F407VG", "USART1")["bit_offset"] == 4
        assert lookup_builtin_rcc_enable("STM32L151CC", "USART1")["address"] == 0x40023820

    def test_unclocked_peripheral_busfault_diagnosed_deterministically(self, tmp_path):
        svd = _load_mini_svd(tmp_path)
        mem = _make_frame_mem(0x20001000)
        mem[0x40023844] = 0x00000000  # RCC_APB2ENR: USART1EN (bit 4) = 0

        client = _FakeGdbClient(
            fault_regs={"CFSR": (1 << 9) | (1 << 15), "HFSR": 1 << 30, "BFAR": 0x4001100C, "MMFAR": 0},
            mem=mem,
        )
        ctx = build_fault_context(client, mcu="STM32F407VG", svd_parser=svd)

        attr = ctx["fault_address_attribution"]
        assert attr["region"] == "peripheral"
        assert attr["peripheral"] == "USART1"
        assert attr["register"] == "CR1"
        assert attr["clock_gating"]["clock_enabled"] is False
        assert attr["clock_gating"]["hal_enable_macro"] == "__HAL_RCC_USART1_CLK_ENABLE()"

        rca = ctx["root_cause_analysis"]
        assert rca["likely_cause"] == "unclocked_peripheral_access"
        assert rca["confidence"] == "high"
        assert "__HAL_RCC_USART1_CLK_ENABLE()" in rca["remediation"][0]

    def test_clocked_peripheral_does_not_falsely_blame_rcc_gating(self):
        gating = check_peripheral_clock_gating(
            "USART1",
            mcu="STM32F407VG",
            read_word=lambda addr: (1 << 4) if addr == 0x40023844 else 0,
        )
        assert gating is not None
        assert gating["clock_enabled"] is True

        diag = diagnose_fault_registers({"CFSR": (1 << 9) | (1 << 15), "HFSR": 0, "BFAR": 0x4001100C, "MMFAR": 0})
        attr = attribute_fault_address(
            0x4001100C,
            mcu="STM32F407VG",
            read_word=lambda addr: (1 << 4) if addr == 0x40023844 else 0,
        )
        rca = diagnose_root_cause(diag, fault_address_attribution=attr)
        assert rca["likely_cause"] == "bus_fault_precise"


class TestImpreciseBusFaultAndNullDereference:
    def test_imprecise_busfault_prescribes_actlr_disdefwbuf_preserving_bits(self):
        mem = _make_frame_mem(0x20001000)
        mem[SCB_ACTLR] = 0x00000004  # existing bit 2 set, DISDEFWBUF=0

        client = _FakeGdbClient(
            fault_regs={"CFSR": 1 << 10, "HFSR": 1 << 30, "BFAR": 0, "MMFAR": 0},
            mem=mem,
        )
        ctx = build_fault_context(client)

        assert ctx["diagnosis"]["imprecise_write_buffer_error"] is True
        assert ctx["scb_control"]["ACTLR"] == "0x00000004"
        rca = ctx["root_cause_analysis"]
        assert rca["likely_cause"] == "imprecise_bus_fault_write_buffer"
        assert rca["imprecise_write_buffer_error"] is True
        assert "write_memory(address='0xE000E008', value='0x00000006')" in rca["suggested_tool_actions"]

    def test_imprecise_busfault_fallback_when_actlr_unreadable(self):
        diag = diagnose_fault_registers({"CFSR": 1 << 10, "HFSR": 0, "BFAR": 0, "MMFAR": 0})
        rca = diagnose_root_cause(diag)
        assert rca["likely_cause"] == "imprecise_bus_fault_write_buffer"
        assert "write_memory(address='0xE000E008', value='0x00000002')" in rca["suggested_tool_actions"]

    def test_null_pointer_dereference_reports_offset_and_zero_registers(self):
        mem = _make_frame_mem(0x20001000, r0=0x0, r1=0x20000100, r2=0x0, r3=0x42)
        client = _FakeGdbClient(
            fault_regs={"CFSR": (1 << 9) | (1 << 15), "HFSR": 1 << 30, "BFAR": 0x00000018, "MMFAR": 0},
            mem=mem,
        )
        ctx = build_fault_context(client)

        attr = ctx["fault_address_attribution"]
        assert attr["region"] == "null_pointer"
        assert attr["offset"] == 0x18
        assert attr["null_registers"] == ["R0", "R2"]

        rca = ctx["root_cause_analysis"]
        assert rca["likely_cause"] == "null_pointer_dereference"
        assert "+0x18" in rca["summary"]


class TestAutoStackBoundsAndOverflow:
    def test_auto_stack_bounds_from_cubeide_linker_symbols(self):
        client = _FakeGdbClient(
            fault_regs={},
            mem={},
            symbols={
                "_estack": "(void *) 0x20020000 <_estack>",
                "_Min_Stack_Size": "0x800 <_Min_Stack_Size>",
                "_ebss": "0x20004000 <_ebss>",
            },
        )
        bounds = auto_stack_bounds(client)
        assert bounds["stack_top"] == 0x20020000
        assert bounds["stack_limit"] == 0x2001F800
        assert bounds["stack_size"] == 0x800
        assert bounds["bss_end"] == 0x20004000
        assert bounds["top_source"] == "symbol:_estack"
        assert bounds["limit_source"] == "symbol:_Min_Stack_Size"

    def test_auto_stack_bounds_direct_sstack_and_vector_table_fallback(self):
        client = _FakeGdbClient(
            fault_regs={},
            mem={0x08000000: 0x2000A000},
            symbols={"__StackLimit": "0x20008000"},
        )
        bounds = auto_stack_bounds(client)
        assert bounds["stack_top"] == 0x2000A000
        assert bounds["top_source"] == "vector_table:0x08000000"
        assert bounds["stack_limit"] == 0x20008000
        assert bounds["limit_source"] == "symbol:__StackLimit"

    def test_stack_report_detects_bss_collision_without_stack_limit(self):
        rep = stack_report(sp=0x20003F00, stack_top=0x20020000, stack_limit=None, bss_end=0x20004000)
        assert rep["overflow"] is True
        assert rep["bss_collision"] is True
        assert "collided" in rep["summary"].lower()

    def test_build_fault_context_auto_detects_msp_stack_overflow(self):
        # SP=0x2001F600 is below _estack (0x20020000) - _Min_Stack_Size (0x800) = 0x2001F800
        mem = _make_frame_mem(0x2001F600)
        client = _FakeGdbClient(
            fault_regs={"CFSR": (1 << 9) | (1 << 15), "HFSR": 1 << 30, "BFAR": 0x2001F5FC, "MMFAR": 0},
            mem=mem,
            msp=0x2001F600,
            symbols={
                "_estack": "0x20020000",
                "_Min_Stack_Size": "0x800",
            },
        )
        ctx = build_fault_context(client)
        assert ctx["stack_health"]["overflow"] is True
        assert ctx["fault_address_attribution"]["sram_subregion"] == "below_stack_limit"
        assert ctx["root_cause_analysis"]["likely_cause"] == "stack_overflow"
        assert ctx["root_cause_analysis"]["stack_overflow"] is True

    def test_corrupted_unreadable_exception_frame_degrades_gracefully(self):
        def boom(_addr: int) -> int:
            raise RuntimeError("Cannot access memory at 0x1ffffff0")

        frame = reconstruct_exception_frame(lr=0xFFFFFFF9, msp=0x1FFFFFF0, psp=0x20002000, read_word=boom)
        assert frame["frame_corrupted"] is True
        assert frame["stacked_pc"] is None
        assert "Cannot access memory" in frame["frame_error"]

        client = _FakeGdbClient(
            fault_regs={"CFSR": 1 << 12, "HFSR": 1 << 30, "BFAR": 0, "MMFAR": 0},  # STKERR
            mem={},
            msp=0x1FFFFFF0,
        )
        ctx = build_fault_context(client)
        assert ctx["faulting_pc"] is None
        assert ctx["faulting_location"] is None
        assert ctx["root_cause_analysis"]["likely_cause"] == "stack_overflow"

    def test_psp_stacking_fault_suggests_freertos_task_inspection(self):
        mem = _make_frame_mem(0x20002000)
        client = _FakeGdbClient(
            fault_regs={"CFSR": 1 << 12, "HFSR": 1 << 30, "BFAR": 0, "MMFAR": 0},  # STKERR
            mem=mem,
            lr=0xFFFFFFFD,  # PSP active
            msp=0x20001000,
            psp=0x20002000,
            symbols={"_estack": "0x20020000", "_Min_Stack_Size": "0x800"},
        )
        ctx = build_fault_context(client)
        # MSP linker bounds must not be misapplied to an RTOS PSP frame
        assert "stack_health" not in ctx
        rca = ctx["root_cause_analysis"]
        assert rca["likely_cause"] == "stack_overflow"
        assert 'read_freertos(what="current_task")' in rca["suggested_tool_actions"]


class TestCortexMArchitecturalTraps:
    def test_nocp_reads_cpacr_and_reports_fpu_disabled(self):
        mem = _make_frame_mem(0x20001000)
        mem[SCB_CPACR] = 0x00000000  # CP10/CP11 disabled
        client = _FakeGdbClient(
            fault_regs={"CFSR": 1 << 19, "HFSR": 1 << 30, "BFAR": 0, "MMFAR": 0},
            mem=mem,
        )
        ctx = build_fault_context(client)
        rca = ctx["root_cause_analysis"]
        assert rca["likely_cause"] == "fpu_disabled_nocp"
        assert rca["fpu_cpacr_enabled"] is False
        assert "CPACR" in rca["remediation"][0]

    def test_invstate_detects_cleared_thumb_bit_and_even_lr(self):
        mem = _make_frame_mem(0x20001000, lr=0x08001200, xpsr=0x60000000)  # bit 24 T=0, even LR
        client = _FakeGdbClient(
            fault_regs={"CFSR": 1 << 17, "HFSR": 1 << 30, "BFAR": 0, "MMFAR": 0},
            mem=mem,
        )
        ctx = build_fault_context(client)
        rca = ctx["root_cause_analysis"]
        assert rca["likely_cause"] == "invalid_thumb_state"
        assert rca["thumb_bit_cleared"] is True
        assert rca["even_target_address"] == "0x08001200"

    def test_divbyzero_and_unaligned_read_scb_ccr(self):
        mem_div = _make_frame_mem(0x20001000)
        mem_div[SCB_CCR] = SCB_CCR_DIV_0_TRP
        ctx_div = build_fault_context(
            _FakeGdbClient(fault_regs={"CFSR": 1 << 25, "HFSR": 1 << 30, "BFAR": 0, "MMFAR": 0}, mem=mem_div)
        )
        assert ctx_div["root_cause_analysis"]["likely_cause"] == "divide_by_zero"
        assert ctx_div["root_cause_analysis"]["ccr_div_0_trp"] is True

        mem_una = _make_frame_mem(0x20001000)
        mem_una[SCB_CCR] = SCB_CCR_UNALIGN_TRP
        ctx_una = build_fault_context(
            _FakeGdbClient(fault_regs={"CFSR": 1 << 24, "HFSR": 1 << 30, "BFAR": 0, "MMFAR": 0}, mem=mem_una)
        )
        assert ctx_una["root_cause_analysis"]["likely_cause"] == "unaligned_memory_access"
        assert ctx_una["root_cause_analysis"]["ccr_unalign_trp"] is True

    def test_undefinstr_invpc_memmanage_vecttbl_and_clean_core(self):
        assert diagnose_root_cause(diagnose_fault_registers({"CFSR": 1 << 16}))["likely_cause"] == "undefined_instruction"
        assert diagnose_root_cause(diagnose_fault_registers({"CFSR": 1 << 18}))["likely_cause"] == "invalid_exception_return"
        assert diagnose_root_cause(
            diagnose_fault_registers({"CFSR": (1 << 1) | (1 << 7), "MMFAR": 0x08000000})
        )["likely_cause"] == "memmanage_violation"
        assert diagnose_root_cause(diagnose_fault_registers({"HFSR": 1 << 1}))["likely_cause"] == "vector_table_read_fault"
        assert diagnose_root_cause(diagnose_fault_registers({}))["likely_cause"] == "no_fault_active"
