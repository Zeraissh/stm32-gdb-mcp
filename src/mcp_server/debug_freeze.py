"""Resolve DBGMCU debug-freeze and low-power keep-alive writes per STM32 family.

When the core halts under the debugger, peripherals keep running unless frozen
via the DBGMCU freeze registers. The classic failure mode for autonomous
debugging: you halt at a breakpoint, the independent watchdog (IWDG) is not
fed, and the target silently resets out from under the AI — which then sees an
inexplicable "connection lost". Freezing IWDG/WWDG/timers/RTC on halt removes
that whole class of mystery.

Similarly, when firmware enters Sleep / Stop / Standby via ``__WFI()`` /
``__WFE()`` (e.g. FreeRTOS Tickless Idle or ``HAL_PWR_EnterSLEEPMode()``),
STM32 gates FCLK/HCLK by default and the SWD Debug AP drops off the bus unless
the ``DBGMCU_CR`` low-power keep-alive bits (``DBG_SLEEP`` / ``DBG_STOP`` /
``DBG_STANDBY``) are set.

The register addresses and bits are family-specific. This maps the most common
peripherals (IWDG, WWDG, RTC, core timers) and ``DBGMCU_CR`` low-power bits
(always at offset ``0x04``; F0/G0/U5 omit bit 0 ``DBG_SLEEP`` as reserved)
across all 15 mainstream STM32 families
(F0/F1/F2/F3/F4/F7/G0/G4/H7/L0/L1/L4/U5/WB/WL).
"""

from __future__ import annotations

from typing import Any

from .reset_reason import normalize_stm32_family

DBGMCU_BASE = 0xE0042000
DBGMCU_BASE_M0 = 0x40015800
DBGMCU_BASE_H7 = 0x5C001000
DBGMCU_BASE_U5 = 0xE0044000

LOW_POWER_ALIAS = "low_power"
LOW_POWER_MODES = ("sleep", "stop", "standby")

_CR_ALL_LP_BITS: dict[str, tuple[str, int]] = {
    "sleep": ("cr", 0),
    "stop": ("cr", 1),
    "standby": ("cr", 2),
}

# F0 (RM0091), G0 (RM0444), and U5 (RM0456) reserve bit 0 in DBGMCU_CR/DBG_CR
# and only define DBG_STOP (bit 1) and DBG_STANDBY (bit 2).
_CR_STOP_STANDBY_BITS: dict[str, tuple[str, int]] = {
    "stop": ("cr", 1),
    "standby": ("cr", 2),
}

_F2_F4_F7_SPEC = {
    "base": DBGMCU_BASE,
    "registers": {"cr": 0x04, "apb1_fz": 0x08, "apb2_fz": 0x0C},
    "bits": {
        **_CR_ALL_LP_BITS,
        "iwdg": ("apb1_fz", 12),
        "wwdg": ("apb1_fz", 11),
        "rtc": ("apb1_fz", 10),
        "tim2": ("apb1_fz", 0),
        "tim3": ("apb1_fz", 1),
        "tim4": ("apb1_fz", 2),
        "tim1": ("apb2_fz", 0),
        "tim8": ("apb2_fz", 1),
    },
}

_L4_G4_WB_WL_SPEC = {
    "base": DBGMCU_BASE,
    "registers": {"cr": 0x04, "apb1_fzr1": 0x08, "apb1_fzr2": 0x0C, "apb2_fzr": 0x10},
    "bits": {
        **_CR_ALL_LP_BITS,
        "iwdg": ("apb1_fzr1", 12),
        "wwdg": ("apb1_fzr1", 11),
        "rtc": ("apb1_fzr1", 10),
        "tim2": ("apb1_fzr1", 0),
        "tim3": ("apb1_fzr1", 1),
        "tim1": ("apb2_fzr", 11),
    },
}

# family -> {"base": int, "registers": {reg: offset}, "bits": {periph: (reg, bit)}}
_FAMILIES: dict[str, dict[str, Any]] = {
    "stm32f0": {
        "base": DBGMCU_BASE_M0,
        "registers": {"cr": 0x04, "apb1_fz": 0x08, "apb2_fz": 0x0C},
        "bits": {
            **_CR_STOP_STANDBY_BITS,
            "iwdg": ("apb1_fz", 12),
            "wwdg": ("apb1_fz", 11),
            "rtc": ("apb1_fz", 10),
            "tim2": ("apb1_fz", 0),
            "tim3": ("apb1_fz", 1),
            "tim1": ("apb2_fz", 11),
        },
    },
    "stm32f1": {
        "base": DBGMCU_BASE,
        "registers": {"cr": 0x04},
        "bits": {
            **_CR_ALL_LP_BITS,
            "iwdg": ("cr", 8),
            "wwdg": ("cr", 9),
            "tim1": ("cr", 10),
            "tim2": ("cr", 11),
            "tim3": ("cr", 12),
            "tim4": ("cr", 13),
        },
    },
    "stm32f2": _F2_F4_F7_SPEC,
    "stm32f3": {
        "base": DBGMCU_BASE,
        "registers": {"cr": 0x04, "apb1_fz": 0x08, "apb2_fz": 0x0C},
        "bits": {
            **_CR_ALL_LP_BITS,
            "iwdg": ("apb1_fz", 12),
            "wwdg": ("apb1_fz", 11),
            "rtc": ("apb1_fz", 10),
            "tim2": ("apb1_fz", 0),
            "tim3": ("apb1_fz", 1),
            "tim4": ("apb1_fz", 2),
            "tim1": ("apb2_fz", 0),
        },
    },
    "stm32f4": _F2_F4_F7_SPEC,
    "stm32f7": _F2_F4_F7_SPEC,
    "stm32g0": {
        "base": DBGMCU_BASE_M0,
        "registers": {"cr": 0x04, "apb_fz1": 0x08, "apb_fz2": 0x0C},
        "bits": {
            **_CR_STOP_STANDBY_BITS,
            "iwdg": ("apb_fz1", 12),
            "wwdg": ("apb_fz1", 11),
            "rtc": ("apb_fz1", 10),
            "tim2": ("apb_fz1", 0),
            "tim3": ("apb_fz1", 1),
            "tim1": ("apb_fz2", 11),
        },
    },
    "stm32g4": _L4_G4_WB_WL_SPEC,
    "stm32h7": {
        "base": DBGMCU_BASE_H7,
        "registers": {
            "cr": 0x04,
            "apb3_fz1": 0x34,
            "apb1l_fz1": 0x3C,
            "apb2_fz1": 0x4C,
            "apb4_fz1": 0x54,
        },
        "bits": {
            **_CR_ALL_LP_BITS,  # DBGSLEEP_D1 (0), DBGSTOP_D1 (1), DBGSTBY_D1 (2)
            "wwdg": ("apb3_fz1", 6),
            "tim2": ("apb1l_fz1", 0),
            "tim3": ("apb1l_fz1", 1),
            "tim4": ("apb1l_fz1", 2),
            "tim1": ("apb2_fz1", 0),
            "tim8": ("apb2_fz1", 1),
            "rtc": ("apb4_fz1", 16),
            "iwdg": ("apb4_fz1", 18),
        },
    },
    "stm32l0": {
        "base": DBGMCU_BASE_M0,
        "registers": {"cr": 0x04, "apb1_fz": 0x08, "apb2_fz": 0x0C},
        "bits": {
            **_CR_ALL_LP_BITS,
            "iwdg": ("apb1_fz", 12),
            "wwdg": ("apb1_fz", 11),
            "rtc": ("apb1_fz", 10),
            "tim2": ("apb1_fz", 0),
        },
    },
    "stm32l1": {
        "base": DBGMCU_BASE,
        "registers": {"cr": 0x04, "apb1_fz": 0x08, "apb2_fz": 0x0C},
        "bits": {
            **_CR_ALL_LP_BITS,
            "iwdg": ("apb1_fz", 12),
            "wwdg": ("apb1_fz", 11),
            "rtc": ("apb1_fz", 10),
            "tim2": ("apb1_fz", 0),
            "tim3": ("apb1_fz", 1),
            "tim4": ("apb1_fz", 2),
        },
    },
    "stm32l4": _L4_G4_WB_WL_SPEC,
    "stm32u5": {
        "base": DBGMCU_BASE_U5,
        "registers": {"cr": 0x04, "apb1_fzr1": 0x08, "apb2_fzr": 0x10, "apb3_fzr": 0x14},
        "bits": {
            **_CR_STOP_STANDBY_BITS,
            "tim2": ("apb1_fzr1", 0),
            "tim3": ("apb1_fzr1", 1),
            "tim4": ("apb1_fzr1", 2),
            "wwdg": ("apb1_fzr1", 11),
            "iwdg": ("apb1_fzr1", 12),
            "tim1": ("apb2_fzr", 11),
            "tim8": ("apb2_fzr", 13),
            "rtc": ("apb3_fzr", 30),
        },
    },
    "stm32wb": _L4_G4_WB_WL_SPEC,
    "stm32wl": _L4_G4_WB_WL_SPEC,
}


def supported_families():
    return sorted(_FAMILIES.keys())


def _normalize_family(family: str) -> str:
    key = normalize_stm32_family(family)
    if key and key in _FAMILIES:
        return key
    raise ValueError(f"Unsupported DBGMCU freeze family: {family!r}. Known: {supported_families()}")


def low_power_debug_info(family: str | None) -> dict[str, Any] | None:
    """Return ``DBGMCU_CR`` address and supported low-power bits for ``family``, or ``None``."""
    if not family:
        return None
    key = normalize_stm32_family(family)
    if not key or key not in _FAMILIES:
        return None
    spec = _FAMILIES[key]
    lp_bits = {mode: spec["bits"][mode][1] for mode in LOW_POWER_MODES if mode in spec["bits"]}
    if not lp_bits or "cr" not in spec["registers"]:
        return None
    mask = 0
    for bit in lp_bits.values():
        mask |= 1 << bit
    return {
        "family": key,
        "address": spec["base"] + spec["registers"]["cr"],
        "bits": lp_bits,
        "mask": mask,
    }


def resolve_freeze_targets(family: str, peripherals) -> list:
    """Resolve peripherals (and ``'low_power'`` alias) to register-write entries."""
    fam = _normalize_family(family)
    spec = _FAMILIES[fam]
    base = spec["base"]
    expanded: list[str] = []
    seen: set[str] = set()
    for peripheral in peripherals:
        key = peripheral.lower()
        if key == LOW_POWER_ALIAS:
            keys = [mode for mode in LOW_POWER_MODES if mode in spec["bits"]]
        else:
            keys = [key]
        for item in keys:
            if item not in seen:
                seen.add(item)
                expanded.append(item)

    targets = []
    for key in expanded:
        if key not in spec["bits"]:
            raise ValueError(
                f"Unknown peripheral '{key}' for {fam}. "
                f"Known: {sorted([*spec['bits'], LOW_POWER_ALIAS])}"
            )
        register, bit = spec["bits"][key]
        targets.append({
            "peripheral": key,
            "register": register,
            "address": base + spec["registers"][register],
            "bit": bit,
            "mask": 1 << bit,
        })
    return targets


def plan_freeze_writes(targets, read_word) -> list:
    """Group targets by register and compute read-modify-write plans.

    ``read_word(address) -> int`` reads the current register value; the plan
    sets every requested freeze bit without disturbing the others.
    """
    by_address: dict[int, dict] = {}
    for target in targets:
        entry = by_address.setdefault(target["address"], {"address": target["address"], "mask": 0, "peripherals": []})
        entry["mask"] |= target["mask"]
        entry["peripherals"].append(target["peripheral"])

    plans = []
    for entry in by_address.values():
        old = read_word(entry["address"])
        new = old | entry["mask"]
        plans.append({
            "address": entry["address"],
            "peripherals": entry["peripherals"],
            "old_value": old,
            "new_value": new,
            "mask": entry["mask"],
        })
    return plans


def inspect_low_power_debug(family: str | None, read_word) -> dict[str, Any] | None:
    """Read ``DBGMCU_CR`` and report which low-power SWD keep-alive bits are active."""
    info = low_power_debug_info(family)
    if info is None:
        return None
    cr_val = int(read_word(info["address"])) & 0xFFFFFFFF
    enabled_modes = [mode for mode, bit in info["bits"].items() if cr_val & (1 << bit)]
    missing_modes = [mode for mode, bit in info["bits"].items() if not (cr_val & (1 << bit))]
    report: dict[str, Any] = {
        "family": info["family"],
        "address": f"0x{info['address']:08x}",
        "cr_value": f"0x{cr_val:08x}",
        "enabled": bool(enabled_modes),
        "all_enabled": not missing_modes,
        "enabled_modes": enabled_modes,
        "missing_modes": missing_modes,
    }
    if not enabled_modes:
        report["hint"] = (
            "DBGMCU_CR low-power keep-alive bits are cleared; if firmware executes WFI/Sleep/Stop/Standby, "
            "SWD may drop. Run target_config(action='freeze', peripherals=['low_power']) or set "
            "debug_profile(action='set', low_power_debug=true)."
        )
    return report


def apply_low_power_keepalive(family: str | None, gdb_client) -> dict[str, Any]:
    """Best-effort write of ``DBGMCU_CR`` low-power keep-alive bits for ``debug_profile.low_power_debug``."""
    if not family:
        return {"applied": False, "reason": "no MCU family in debug_profile"}
    try:
        targets = resolve_freeze_targets(family, [LOW_POWER_ALIAS])
        plans = plan_freeze_writes(targets, gdb_client.read_word)
        for plan in plans:
            gdb_client.write_memory(hex(plan["address"]), hex(plan["new_value"]))
        return {"applied": True, "family": _normalize_family(family), "plans": plans}
    except Exception as exc:  # noqa: BLE001 - best-effort hook; never fail session start/reset
        return {"applied": False, "family": family, "error": str(exc)}
