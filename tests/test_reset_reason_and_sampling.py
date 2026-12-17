"""Tests for STM32 RCC reset reason, Cortex-M NVIC/SysTick decoding,
reconstruct_fault_context enrichment, and read_variable continuous sampling."""

import json

import pytest

from mcp_server import server
from mcp_server.exception_frame import build_fault_context
from mcp_server.reset_reason import (
    NVIC_IABR_BASE,
    NVIC_ICTR,
    NVIC_ISPR_BASE,
    SCB_ICSR,
    SYST_CSR,
    SYST_CVR,
    SYST_RVR,
    decode_nvic_state,
    decode_reset_reason,
    decode_systick,
    normalize_stm32_family,
    read_nvic_status,
    read_reset_reason,
    read_systick_status,
)


class TestResetReason:
    @pytest.mark.parametrize(
        "mcu,expected",
        [
            ("STM32F407VGT6", "stm32f4"),
            ("stm32h743vi", "stm32h7"),
            ("STM32L431CCT6", "stm32l4"),
            ("STM32U575RI", "stm32u5"),
            ("STM32G071RB", "stm32g0"),
            ("STM32WB55RG", "stm32wb"),
            ("STM32F103C8T6", "stm32f1"),
            ("nRF52840", None),
            (None, None),
            ("", None),
        ],
    )
    def test_normalize_family(self, mcu, expected):
        assert normalize_stm32_family(mcu) == expected

    def test_decode_f4_iwdg_takes_precedence_over_pin_reset(self):
        # PINRSTF (bit 26) + IWDGRSTF (bit 29)
        raw = (1 << 26) | (1 << 29)
        info = decode_reset_reason("STM32F407VG", raw)
        assert info["family"] == "stm32f4"
        assert info["register"] == "RCC_CSR"
        assert info["address"] == "0x40023874"
        assert info["flags"] == ["PINRSTF", "IWDGRSTF"]
        assert info["primary_cause"] == "independent_watchdog"

    def test_decode_h7_uses_rcc_rsr_and_wwdg1(self):
        raw = (1 << 24) | (1 << 30)  # PINRSTF + WWDG1RSTF
        info = decode_reset_reason("STM32H743VI", raw)
        assert info["family"] == "stm32h7"
        assert info["register"] == "RCC_RSR"
        assert info["address"] == "0x580244d0"
        assert info["primary_cause"] == "window_watchdog"

    def test_decode_l4_brownout_and_none(self):
        bor = decode_reset_reason("STM32L431CC", 1 << 27)
        assert bor["primary_cause"] == "brownout_or_power_on"
        none = decode_reset_reason("STM32L431CC", 0)
        assert none["flags"] == []
        assert none["primary_cause"] == "none_recorded"

    def test_decode_unsupported_family_raises(self):
        with pytest.raises(ValueError, match="Unsupported STM32 family"):
            decode_reset_reason("ATmega328P", 0)

    def test_read_reset_reason_returns_none_for_unknown_mcu(self):
        assert read_reset_reason(lambda addr: 0, "ESP32") is None


class TestNvicAndSystick:
    def test_decode_systick(self):
        csr = 0x1 | 0x2 | 0x4 | (1 << 16)
        info = decode_systick(csr, 167999, 84000)
        assert info["enabled"] is True
        assert info["tickint_enabled"] is True
        assert info["clock_source"] == "processor"
        assert info["countflag"] is True
        assert info["reload"] == 167999
        assert info["current"] == 84000

    def test_decode_nvic_state(self):
        # Active: HardFault (3), Pending: IRQ2 (18), SysTick pending + PendSV pending
        icsr = 3 | (18 << 12) | (1 << 26) | (1 << 28)
        info = decode_nvic_state(icsr, [0x00000001, 0x00000002], [0x00000004, 0x00000000])
        assert info["active_exception"] == "HardFault"
        assert info["pending_exception"] == "IRQ2"
        assert info["systick_pending"] is True
        assert info["pendsv_pending"] is True
        assert info["active_irqs"] == [0, 33]
        assert info["pending_irqs"] == [2]

    def test_read_nvic_and_systick_via_read_word(self):
        mem = {
            SCB_ICSR: 3,
            NVIC_ICTR: 1,  # 2 banks
            NVIC_IABR_BASE: 1 << 5,
            NVIC_IABR_BASE + 4: 0,
            NVIC_ISPR_BASE: 0,
            NVIC_ISPR_BASE + 4: 1 << 3,
            SYST_CSR: 0x7,
            SYST_RVR: 71999,
            SYST_CVR: 1234,
        }
        nvic = read_nvic_status(lambda addr: mem[addr])
        assert nvic["active_exception"] == "HardFault"
        assert nvic["active_irqs"] == [5]
        assert nvic["pending_irqs"] == [35]

        syst = read_systick_status(lambda addr: mem[addr])
        assert syst["enabled"] is True
        assert syst["reload"] == 71999


class _FaultGdbMock:
    def __init__(self, extra_mem: dict[int, int] | None = None):
        self.mem = {
            0x20001000: 0x1,
            0x20001004: 0x2,
            0x20001008: 0x3,
            0x2000100C: 0x4,
            0x20001010: 0x5,
            0x20001014: 0x08000201,
            0x20001018: 0x08000300,
            0x2000101C: 0x61000000,
        }
        if extra_mem:
            self.mem.update(extra_mem)

    def read_fault_registers(self):
        return {"CFSR": 0x00008200, "HFSR": 0x40000000, "DFSR": 0, "MMFAR": 0, "BFAR": 0xDEADBEEF, "AFSR": 0}

    def read_register_value(self, reg: str) -> int:
        return {"$lr": 0xFFFFFFFD, "$msp": 0x20000000, "$psp": 0x20001000}[reg]

    def read_word(self, addr: int) -> int:
        return self.mem[addr]

    def resolve_address(self, addr: str) -> dict:
        return {"address": addr, "symbol": "boom", "file": "main.c", "line": 42}


class TestBuildFaultContextEnrichment:
    def test_enriches_with_reset_nvic_systick(self):
        mock = _FaultGdbMock({
            0x40023874: (1 << 29),  # F4 IWDGRSTF
            SCB_ICSR: 3,
            NVIC_ICTR: 0,
            NVIC_IABR_BASE: 0,
            NVIC_ISPR_BASE: 1 << 7,
            SYST_CSR: 0x7,
            SYST_RVR: 1000,
            SYST_CVR: 500,
        })
        ctx = build_fault_context(mock, mcu="STM32F407VG")
        assert ctx["reset_reason"]["primary_cause"] == "independent_watchdog"
        assert ctx["nvic"]["pending_irqs"] == [7]
        assert ctx["systick"]["enabled"] is True

    def test_gracefully_degrades_when_extra_reads_fail(self):
        mock = _FaultGdbMock()
        ctx = build_fault_context(mock, mcu="STM32F407VG")
        assert ctx["faulting_pc"] == "0x08000300"
        assert "reset_reason" not in ctx
        assert "nvic" not in ctx
        assert "systick" not in ctx


class TestReadVariableSampling:
    def test_single_sample_preserves_legacy_payload(self, monkeypatch):
        import asyncio

        monkeypatch.setattr(
            server.gdb_client,
            "read_variable",
            lambda name: [{"type": "result", "message": "done", "payload": {"value": "42"}}],
        )
        res = asyncio.run(server.handle_call_tool("read_variable", {"name": "g_count"}))
        payload = json.loads(res[0].text)
        assert payload["ok"] is True
        assert payload["data"]["message"] == "Variable read"
        assert payload["data"]["value"] == "42"
        assert "series" not in payload["data"]

    def test_multi_sample_numeric_stats(self, monkeypatch):
        import asyncio

        values = iter(["10", "20", "20", "50"])
        monkeypatch.setattr(
            server.gdb_client,
            "read_variable",
            lambda name: [{"type": "result", "message": "done", "payload": {"value": next(values)}}],
        )
        res = asyncio.run(server.handle_call_tool(
            "read_variable",
            {"name": "adc_raw", "samples": 4, "interval_ms": 0},
        ))
        payload = json.loads(res[0].text)
        assert payload["ok"] is True
        data = payload["data"]
        assert data["message"] == "Variable sampled"
        assert data["samples_collected"] == 4
        assert data["first"] == "10"
        assert data["last"] == "50"
        assert data["unique_values_count"] == 3
        assert data["changed_count"] == 2
        assert data["constant"] is False
        assert data["min"] == 10
        assert data["max"] == 50
        assert data["avg"] == 25.0
        assert data["delta"] == 40
        assert len(data["series"]) == 4

    def test_multi_sample_non_numeric_omits_numeric_stats(self, monkeypatch):
        import asyncio

        monkeypatch.setattr(
            server.gdb_client,
            "read_variable",
            lambda name: [{"type": "result", "message": "done", "payload": {"value": "{a = 1, b = 2}"}}],
        )
        res = asyncio.run(server.handle_call_tool(
            "read_variable",
            {"name": "cfg", "samples": 3, "interval_ms": 0},
        ))
        payload = json.loads(res[0].text)
        assert payload["ok"] is True
        data = payload["data"]
        assert data["constant"] is True
        assert data["changed_count"] == 0
        assert "min" not in data

    def test_invalid_samples_rejected(self):
        import asyncio

        res = asyncio.run(server.handle_call_tool("read_variable", {"name": "x", "samples": 0}))
        payload = json.loads(res[0].text)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "invalid_argument"
