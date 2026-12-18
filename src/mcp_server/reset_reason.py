"""STM32 RCC reset-reason decoder, Cortex-M NVIC active/pending IRQ reader,
and SysTick status inspector.

All decoders are pure-Python functions operating on 32-bit register words so
they are fast to unit-test without hardware, paired with best-effort target
readers that accept any ``read_word(address: int) -> int`` callable.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

# ---------------------------------------------------------------------------
# Cortex-M System Control Space (architectural, identical across M0..M33)
# ---------------------------------------------------------------------------

SYST_CSR = 0xE000E010
SYST_RVR = 0xE000E014
SYST_CVR = 0xE000E018

NVIC_ICTR = 0xE000E004
NVIC_ISPR_BASE = 0xE000E200
NVIC_IABR_BASE = 0xE000E300
SCB_ICSR = 0xE000ED04

_SYSTEM_EXCEPTIONS: dict[int, str] = {
    0: "Thread",
    1: "Reset",
    2: "NMI",
    3: "HardFault",
    4: "MemManage",
    5: "BusFault",
    6: "UsageFault",
    7: "SecureFault",
    11: "SVCall",
    12: "DebugMonitor",
    14: "PendSV",
    15: "SysTick",
}

# ---------------------------------------------------------------------------
# STM32 RCC reset status register table (RCC_CSR / RCC_RSR)
# ---------------------------------------------------------------------------

_STD_FLAGS_F1: dict[int, tuple[str, str]] = {
    26: ("PINRSTF", "NRST pin reset"),
    27: ("PORRSTF", "Power-on / power-down reset (POR/PDR)"),
    28: ("SFTRSTF", "Software reset (NVIC_SystemReset)"),
    29: ("IWDGRSTF", "Independent watchdog reset (IWDG)"),
    30: ("WWDGRSTF", "Window watchdog reset (WWDG)"),
    31: ("LPWRRSTF", "Low-power management reset"),
}

_STD_FLAGS_F0_F3_L1: dict[int, tuple[str, str]] = {
    25: ("OBLRSTF", "Option byte loader reset"),
    **_STD_FLAGS_F1,
}

_STD_FLAGS_F2_F4_F7: dict[int, tuple[str, str]] = {
    25: ("BORRSTF", "Brownout reset (BOR)"),
    **_STD_FLAGS_F1,
}

_STD_FLAGS_L0: dict[int, tuple[str, str]] = {
    24: ("FWRSTF", "Firewall reset"),
    **_STD_FLAGS_F0_F3_L1,
}

_STD_FLAGS_L4_G4_U5: dict[int, tuple[str, str]] = {
    24: ("FWRSTF", "Firewall reset"),
    25: ("OBLRSTF", "Option byte loader reset"),
    26: ("PINRSTF", "NRST pin reset"),
    27: ("BORRSTF", "Brownout / power-on reset (BOR)"),
    28: ("SFTRSTF", "Software reset (NVIC_SystemReset)"),
    29: ("IWDGRSTF", "Independent watchdog reset (IWDG)"),
    30: ("WWDGRSTF", "Window watchdog reset (WWDG)"),
    31: ("LPWRRSTF", "Low-power management reset"),
}

_STD_FLAGS_G0: dict[int, tuple[str, str]] = {
    25: ("OBLRSTF", "Option byte loader reset"),
    26: ("PINRSTF", "NRST pin reset"),
    27: ("PWRRSTF", "Power-on / brownout reset (BOR/POR)"),
    28: ("SFTRSTF", "Software reset (NVIC_SystemReset)"),
    29: ("IWDGRSTF", "Independent watchdog reset (IWDG)"),
    30: ("WWDGRSTF", "Window watchdog reset (WWDG)"),
    31: ("LPWRRSTF", "Low-power management reset"),
}

_H7_FLAGS: dict[int, tuple[str, str]] = {
    17: ("LPWRRSTF", "Low-power reset (D1/D2/CPU)"),
    19: ("CPURSTF", "CPU reset"),
    21: ("D1RSTF", "D1 domain power switch reset"),
    22: ("D2RSTF", "D2 domain power switch reset"),
    23: ("BORRSTF", "Brownout reset (BOR)"),
    24: ("PINRSTF", "NRST pin reset"),
    25: ("PORRSTF", "Power-on / power-down reset (POR/PDR)"),
    26: ("SFTRSTF", "Software reset (NVIC_SystemReset)"),
    28: ("IWDG1RSTF", "Independent watchdog reset (IWDG1)"),
    30: ("WWDG1RSTF", "Window watchdog reset (WWDG1)"),
}

# family key -> (register_name, address, bit_map)
_RCC_RESET_SPECS: dict[str, tuple[str, int, dict[int, tuple[str, str]]]] = {
    "stm32f0": ("RCC_CSR", 0x40021024, _STD_FLAGS_F0_F3_L1),
    "stm32f1": ("RCC_CSR", 0x40021024, _STD_FLAGS_F1),
    "stm32f2": ("RCC_CSR", 0x40023874, _STD_FLAGS_F2_F4_F7),
    "stm32f3": ("RCC_CSR", 0x40021024, _STD_FLAGS_F0_F3_L1),
    "stm32f4": ("RCC_CSR", 0x40023874, _STD_FLAGS_F2_F4_F7),
    "stm32f7": ("RCC_CSR", 0x40023874, _STD_FLAGS_F2_F4_F7),
    "stm32g0": ("RCC_CSR", 0x40021060, _STD_FLAGS_G0),
    "stm32g4": ("RCC_CSR", 0x40021094, _STD_FLAGS_L4_G4_U5),
    "stm32h7": ("RCC_RSR", 0x580244D0, _H7_FLAGS),
    "stm32l0": ("RCC_CSR", 0x40021050, _STD_FLAGS_L0),
    "stm32l1": ("RCC_CSR", 0x40023834, _STD_FLAGS_F0_F3_L1),
    "stm32l4": ("RCC_CSR", 0x40021094, _STD_FLAGS_L4_G4_U5),
    "stm32u5": ("RCC_CSR", 0x46020CE4, _STD_FLAGS_L4_G4_U5),
    "stm32wb": ("RCC_CSR", 0x58000094, _STD_FLAGS_L4_G4_U5),
    "stm32wl": ("RCC_CSR", 0x58000094, _STD_FLAGS_L4_G4_U5),
}

_FAMILY_RE = re.compile(r"(stm32(?:f[012347]|g[04]|h7|l[014]|u5|wb|wl))", re.IGNORECASE)


def normalize_stm32_family(mcu: str | None) -> str | None:
    """Extract a canonical STM32 family key (e.g. ``'stm32f4'``) from an MCU name."""
    if not mcu:
        return None
    match = _FAMILY_RE.search(mcu.strip())
    if not match:
        return None
    return match.group(1).lower()


def supported_reset_families() -> list[str]:
    return sorted(_RCC_RESET_SPECS.keys())


def decode_reset_reason(family: str, raw_value: int) -> dict[str, Any]:
    """Decode raw ``RCC_CSR`` / ``RCC_RSR`` bits for ``family`` into structured reasons."""
    fam = normalize_stm32_family(family)
    if not fam or fam not in _RCC_RESET_SPECS:
        raise ValueError(
            f"Unsupported STM32 family for RCC reset decoding: {family!r}. "
            f"Known: {supported_reset_families()}"
        )
    reg_name, address, bit_map = _RCC_RESET_SPECS[fam]
    word = int(raw_value) & 0xFFFFFFFF

    flags: list[str] = []
    reasons: list[str] = []
    for bit, (flag_name, description) in sorted(bit_map.items()):
        if word & (1 << bit):
            flags.append(flag_name)
            reasons.append(description)

    # Identify the primary root cause: watchdog / software / brownout / power-on
    # take precedence over PINRSTF, because STM32 asserts PINRSTF alongside many
    # internal resets (e.g. POR and NRST pulse).
    primary = _classify_primary_reset(flags)
    return {
        "family": fam,
        "register": reg_name,
        "address": f"0x{address:08x}",
        "raw": f"0x{word:08x}",
        "flags": flags,
        "reasons": reasons,
        "primary_cause": primary,
    }


def _classify_primary_reset(flags: list[str]) -> str:
    flag_set = set(flags)
    if "IWDGRSTF" in flag_set or "IWDG1RSTF" in flag_set:
        return "independent_watchdog"
    if "WWDGRSTF" in flag_set or "WWDG1RSTF" in flag_set:
        return "window_watchdog"
    if "SFTRSTF" in flag_set:
        return "software_reset"
    if "LPWRRSTF" in flag_set:
        return "low_power_reset"
    if "FWRSTF" in flag_set:
        return "firewall_reset"
    if "OBLRSTF" in flag_set:
        return "option_byte_loader"
    if "BORRSTF" in flag_set or "PWRRSTF" in flag_set:
        return "brownout_or_power_on"
    if "PORRSTF" in flag_set:
        return "power_on_reset"
    if "PINRSTF" in flag_set:
        return "external_pin_reset"
    if "CPURSTF" in flag_set:
        return "cpu_reset"
    return "none_recorded"


def read_reset_reason(read_word: Callable[[int], int], mcu: str | None) -> dict[str, Any] | None:
    """Best-effort read & decode of ``RCC_CSR``/``RCC_RSR`` for ``mcu``."""
    fam = normalize_stm32_family(mcu)
    if not fam or fam not in _RCC_RESET_SPECS:
        return None
    _reg_name, address, _bit_map = _RCC_RESET_SPECS[fam]
    raw = read_word(address)
    return decode_reset_reason(fam, raw)


# ---------------------------------------------------------------------------
# SysTick & NVIC decoders
# ---------------------------------------------------------------------------

def decode_systick(csr: int, rvr: int, cvr: int) -> dict[str, Any]:
    """Decode Cortex-M SysTick CSR/RVR/CVR registers."""
    csr_w = int(csr) & 0xFFFFFFFF
    rvr_w = int(rvr) & 0x00FFFFFF
    cvr_w = int(cvr) & 0x00FFFFFF
    return {
        "enabled": bool(csr_w & 0x1),
        "tickint_enabled": bool(csr_w & 0x2),
        "clock_source": "processor" if (csr_w & 0x4) else "external",
        "countflag": bool(csr_w & (1 << 16)),
        "reload": rvr_w,
        "current": cvr_w,
        "raw": {
            "SYST_CSR": f"0x{csr_w:08x}",
            "SYST_RVR": f"0x{rvr_w:08x}",
            "SYST_CVR": f"0x{cvr_w:08x}",
        },
    }


def _exception_name(exc_num: int) -> str:
    if exc_num in _SYSTEM_EXCEPTIONS:
        return _SYSTEM_EXCEPTIONS[exc_num]
    if exc_num >= 16:
        return f"IRQ{exc_num - 16}"
    return f"Exception{exc_num}"


def _set_bits(words: list[int]) -> list[int]:
    result: list[int] = []
    for bank, word in enumerate(words):
        w = int(word) & 0xFFFFFFFF
        if not w:
            continue
        base = bank * 32
        for bit in range(32):
            if w & (1 << bit):
                result.append(base + bit)
    return result


def decode_nvic_state(
    icsr: int,
    iabr_words: list[int],
    ispr_words: list[int],
) -> dict[str, Any]:
    """Decode Cortex-M SCB_ICSR plus NVIC IABR (active) and ISPR (pending) banks."""
    icsr_w = int(icsr) & 0xFFFFFFFF
    vect_active = icsr_w & 0x1FF
    vect_pending = (icsr_w >> 12) & 0x1FF
    return {
        "active_exception_number": vect_active,
        "active_exception": _exception_name(vect_active),
        "pending_exception_number": vect_pending,
        "pending_exception": _exception_name(vect_pending) if vect_pending else None,
        "systick_pending": bool(icsr_w & (1 << 26)),
        "pendsv_pending": bool(icsr_w & (1 << 28)),
        "active_irqs": _set_bits(iabr_words),
        "pending_irqs": _set_bits(ispr_words),
        "raw_icsr": f"0x{icsr_w:08x}",
    }


def read_systick_status(read_word: Callable[[int], int]) -> dict[str, Any]:
    """Read and decode Cortex-M SysTick registers via ``read_word``."""
    csr = read_word(SYST_CSR)
    rvr = read_word(SYST_RVR)
    cvr = read_word(SYST_CVR)
    return decode_systick(csr, rvr, cvr)


def read_nvic_status(read_word: Callable[[int], int], *, max_banks: int = 8) -> dict[str, Any]:
    """Read and decode Cortex-M SCB_ICSR + NVIC IABR/ISPR banks via ``read_word``."""
    icsr = read_word(SCB_ICSR)
    try:
        ictr = read_word(NVIC_ICTR)
        banks = min(max_banks, max(1, (int(ictr) & 0xF) + 1))
    except Exception:
        banks = 1
    iabr_words = [read_word(NVIC_IABR_BASE + 4 * i) for i in range(banks)]
    ispr_words = [read_word(NVIC_ISPR_BASE + 4 * i) for i in range(banks)]
    return decode_nvic_state(icsr, iabr_words, ispr_words)
