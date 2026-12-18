import pytest

from mcp_server.debug_freeze import (
    DBGMCU_BASE,
    DBGMCU_BASE_H7,
    DBGMCU_BASE_M0,
    DBGMCU_BASE_U5,
    resolve_freeze_targets,
    supported_families,
)


def test_f4_iwdg_and_wwdg_resolve_to_apb1_freeze_bits():
    targets = resolve_freeze_targets("stm32f4", ["iwdg", "wwdg"])

    by_name = {t["peripheral"]: t for t in targets}
    assert by_name["iwdg"]["address"] == DBGMCU_BASE + 0x08
    assert by_name["iwdg"]["bit"] == 12
    assert by_name["iwdg"]["mask"] == (1 << 12)
    assert by_name["wwdg"]["bit"] == 11


def test_l4_uses_its_own_register_layout():
    targets = resolve_freeze_targets("stm32l4", ["iwdg"])

    assert targets[0]["address"] == DBGMCU_BASE + 0x08  # APB1FZR1
    assert targets[0]["bit"] == 12


@pytest.mark.parametrize(
    "mcu,expected_addr,expected_bit",
    [
        ("STM32F030C8", DBGMCU_BASE_M0 + 0x08, 12),
        ("STM32F103C8T6", DBGMCU_BASE + 0x04, 8),
        ("STM32F207ZG", DBGMCU_BASE + 0x08, 12),
        ("STM32F303RE", DBGMCU_BASE + 0x08, 12),
        ("STM32F746NG", DBGMCU_BASE + 0x08, 12),
        ("STM32G071RB", DBGMCU_BASE_M0 + 0x08, 12),
        ("STM32G474RE", DBGMCU_BASE + 0x08, 12),
        ("STM32H743VI", DBGMCU_BASE_H7 + 0x54, 18),
        ("STM32L053R8", DBGMCU_BASE_M0 + 0x08, 12),
        ("STM32L151CB", DBGMCU_BASE + 0x08, 12),
        ("STM32U575RI", DBGMCU_BASE_U5 + 0x08, 12),
        ("STM32WB55RG", DBGMCU_BASE + 0x08, 12),
        ("STM32WL55JC", DBGMCU_BASE + 0x08, 12),
    ],
)
def test_all_15_families_resolve_iwdg_freeze(mcu, expected_addr, expected_bit):
    targets = resolve_freeze_targets(mcu, ["iwdg"])
    assert len(targets) == 1
    assert targets[0]["address"] == expected_addr
    assert targets[0]["bit"] == expected_bit


def test_h7_wwdg_and_rtc_resolve_to_separate_apb_domains():
    targets = resolve_freeze_targets("STM32H743VI", ["wwdg", "rtc"])
    by_name = {t["peripheral"]: t for t in targets}
    assert by_name["wwdg"]["address"] == DBGMCU_BASE_H7 + 0x34
    assert by_name["wwdg"]["bit"] == 6
    assert by_name["rtc"]["address"] == DBGMCU_BASE_H7 + 0x54
    assert by_name["rtc"]["bit"] == 16


def test_unknown_family_raises():
    with pytest.raises(ValueError, match="Unsupported"):
        resolve_freeze_targets("stm32zz", ["iwdg"])


def test_unknown_peripheral_raises():
    with pytest.raises(ValueError, match="Unknown peripheral"):
        resolve_freeze_targets("stm32f4", ["not_a_peripheral"])


def test_supported_families_lists_all_15_families():
    families = supported_families()
    assert len(families) == 15
    for fam in ("stm32f0", "stm32f1", "stm32f4", "stm32g0", "stm32g4", "stm32h7", "stm32l4", "stm32u5"):
        assert fam in families
