"""Resolve DBGMCU debug-freeze register writes per STM32 family.

When the core halts under the debugger, peripherals keep running unless frozen
via the DBGMCU freeze registers. The classic failure mode for autonomous
debugging: you halt at a breakpoint, the independent watchdog (IWDG) is not
fed, and the target silently resets out from under the AI — which then sees an
inexplicable "connection lost". Freezing IWDG/WWDG/timers/RTC on halt removes
that whole class of mystery.

The freeze bits and register addresses are family-specific. This maps the most
common peripherals (IWDG, WWDG, RTC, core timers) across mainstream STM32
families (F0/F1/F2/F3/F4/F7/G0/G4/H7/L0/L1/L4/U5/WB/WL).
"""

from .reset_reason import normalize_stm32_family

DBGMCU_BASE = 0xE0042000
DBGMCU_BASE_M0 = 0x40015800
DBGMCU_BASE_H7 = 0x5C001000
DBGMCU_BASE_U5 = 0xE0044000

_F2_F4_F7_SPEC = {
    "base": DBGMCU_BASE,
    "registers": {"apb1_fz": 0x08, "apb2_fz": 0x0C},
    "bits": {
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
    "registers": {"apb1_fzr1": 0x08, "apb1_fzr2": 0x0C, "apb2_fzr": 0x10},
    "bits": {
        "iwdg": ("apb1_fzr1", 12),
        "wwdg": ("apb1_fzr1", 11),
        "rtc": ("apb1_fzr1", 10),
        "tim2": ("apb1_fzr1", 0),
        "tim3": ("apb1_fzr1", 1),
        "tim1": ("apb2_fzr", 11),
    },
}

# family -> {"base": int, "registers": {reg: offset}, "bits": {periph: (reg, bit)}}
_FAMILIES: dict[str, dict] = {
    "stm32f0": {
        "base": DBGMCU_BASE_M0,
        "registers": {"apb1_fz": 0x08, "apb2_fz": 0x0C},
        "bits": {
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
        "registers": {"apb1_fz": 0x08, "apb2_fz": 0x0C},
        "bits": {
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
        "registers": {"apb_fz1": 0x08, "apb_fz2": 0x0C},
        "bits": {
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
            "apb3_fz1": 0x34,
            "apb1l_fz1": 0x3C,
            "apb2_fz1": 0x4C,
            "apb4_fz1": 0x54,
        },
        "bits": {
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
        "registers": {"apb1_fz": 0x08, "apb2_fz": 0x0C},
        "bits": {
            "iwdg": ("apb1_fz", 12),
            "wwdg": ("apb1_fz", 11),
            "rtc": ("apb1_fz", 10),
            "tim2": ("apb1_fz", 0),
        },
    },
    "stm32l1": {
        "base": DBGMCU_BASE,
        "registers": {"apb1_fz": 0x08, "apb2_fz": 0x0C},
        "bits": {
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
        "registers": {"apb1_fzr1": 0x08, "apb2_fzr": 0x10, "apb3_fzr": 0x14},
        "bits": {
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


def resolve_freeze_targets(family: str, peripherals) -> list:
    """Resolve peripherals to ``{peripheral, register, address, bit, mask}`` entries."""
    fam = _normalize_family(family)
    spec = _FAMILIES[fam]
    base = spec["base"]
    targets = []
    for peripheral in peripherals:
        key = peripheral.lower()
        if key not in spec["bits"]:
            raise ValueError(f"Unknown peripheral '{peripheral}' for {fam}. Known: {sorted(spec['bits'])}")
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
