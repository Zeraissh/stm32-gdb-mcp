import json
from types import SimpleNamespace

import pytest

from mcp_server.debug_config import validate_debug_config
from mcp_server.debug_freeze import (
    DBGMCU_BASE,
    DBGMCU_BASE_H7,
    DBGMCU_BASE_M0,
    DBGMCU_BASE_U5,
    apply_low_power_keepalive,
    inspect_low_power_debug,
    plan_freeze_writes,
    resolve_freeze_targets,
    supported_families,
)
from mcp_server.debug_profile import DebugProfileStore
from mcp_server.error_taxonomy import classify_error
from mcp_server.tools.execution_tools import reset_target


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


@pytest.mark.parametrize(
    "mcu,expected_cr_addr,expected_modes,expected_mask",
    [
        # F0 / G0 / U5 reserve bit 0 in DBGMCU_CR and only define DBG_STOP (1) + DBG_STANDBY (2).
        ("STM32F030C8", DBGMCU_BASE_M0 + 0x04, ["stop", "standby"], 0b110),
        ("STM32G071RB", DBGMCU_BASE_M0 + 0x04, ["stop", "standby"], 0b110),
        ("STM32U575RI", DBGMCU_BASE_U5 + 0x04, ["stop", "standby"], 0b110),
        # All other 12 mainstream families define SLEEP (0), STOP (1), STANDBY (2) at offset 0x04.
        ("STM32F103C8T6", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32F207ZG", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32F303RE", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32F407VG", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32F746NG", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32G474RE", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32H743VI", DBGMCU_BASE_H7 + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32L053R8", DBGMCU_BASE_M0 + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32L151CB", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32L476RG", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32WB55RG", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
        ("STM32WL55JC", DBGMCU_BASE + 0x04, ["sleep", "stop", "standby"], 0b111),
    ],
)
def test_all_15_families_resolve_low_power_keepalive(mcu, expected_cr_addr, expected_modes, expected_mask):
    targets = resolve_freeze_targets(mcu, ["low_power"])
    assert [t["peripheral"] for t in targets] == expected_modes
    assert all(t["address"] == expected_cr_addr for t in targets)
    plans = plan_freeze_writes(targets, lambda _addr: 0)
    assert len(plans) == 1
    assert plans[0]["address"] == expected_cr_addr
    assert plans[0]["mask"] == expected_mask
    assert plans[0]["new_value"] == expected_mask


def test_low_power_combines_with_iwdg_and_deduplicates():
    # On F4, CR and APB1_FZ are two distinct registers.
    f4_plans = plan_freeze_writes(resolve_freeze_targets("STM32F407", ["low_power", "stop", "iwdg"]), lambda _: 0)
    assert len(f4_plans) == 2
    by_addr = {p["address"]: p for p in f4_plans}
    assert by_addr[DBGMCU_BASE + 0x04]["mask"] == 0b111
    assert by_addr[DBGMCU_BASE + 0x08]["mask"] == (1 << 12)

    # On F1, both low_power and iwdg live in DBGMCU_CR (0x04) and coalesce into one write.
    f1_plans = plan_freeze_writes(resolve_freeze_targets("STM32F103", ["low_power", "iwdg"]), lambda _: 0x10)
    assert len(f1_plans) == 1
    assert f1_plans[0]["address"] == DBGMCU_BASE + 0x04
    assert f1_plans[0]["new_value"] == 0x10 | (1 << 8) | 0b111


@pytest.mark.parametrize("mcu", ["STM32F030", "STM32G071", "STM32U575"])
def test_sleep_bit_rejected_on_families_where_bit0_is_reserved(mcu):
    with pytest.raises(ValueError, match="Unknown peripheral 'sleep'"):
        resolve_freeze_targets(mcu, ["sleep"])


def test_inspect_and_apply_low_power_debug():
    cleared = inspect_low_power_debug("STM32L431", lambda _addr: 0x0)
    assert cleared is not None
    assert cleared["enabled"] is False
    assert cleared["missing_modes"] == ["sleep", "stop", "standby"]
    assert "low_power" in cleared["hint"]

    enabled = inspect_low_power_debug("STM32L431", lambda _addr: 0x7)
    assert enabled is not None
    assert enabled["enabled"] is True
    assert enabled["all_enabled"] is True
    assert "hint" not in enabled

    writes: list[tuple[str, str]] = []

    class FakeClient:
        def read_word(self, addr):
            assert addr == DBGMCU_BASE + 0x04
            return 0x0

        def write_memory(self, addr, val):
            writes.append((addr, val))

    applied = apply_low_power_keepalive("STM32L431", FakeClient())
    assert applied["applied"] is True
    assert writes == [(hex(DBGMCU_BASE + 0x04), hex(0x7))]

    missing = apply_low_power_keepalive(None, FakeClient())
    assert missing["applied"] is False


def test_profile_config_taxonomy_and_reset_target_low_power_integration():
    store = DebugProfileStore()
    profile = store.update({"mcu": "STM32L431", "low_power_debug": True})
    assert profile["low_power_debug"] is True

    assert validate_debug_config({"mcu": "STM32L431", "low_power_debug": True})["valid"] is True
    bad = validate_debug_config({"low_power_debug": "yes"})
    assert bad["valid"] is False
    assert any("low_power_debug" in e for e in bad["errors"])

    unresponsive = classify_error("did not get response from gdb")
    assert unresponsive["code"] == "target_unresponsive"
    assert "low_power" in unresponsive["hint"]

    lost = classify_error("remote connection closed")
    assert lost["code"] == "connection_lost"
    assert "low_power" in lost["hint"]

    writes: list[tuple[str, str]] = []

    class FakeGdb:
        def reset_halt(self, command=None):
            return {"ok": True}

        def read_word(self, _addr):
            return 0

        def write_memory(self, addr, val):
            writes.append((addr, val))

    ctx = SimpleNamespace(
        debug_profile=store,
        gdb_manager=SimpleNamespace(server_type="openocd"),
        gdb_client=FakeGdb(),
        session_id="default",
        last_session={},
    )
    payload = json.loads(reset_target(ctx, {"halt": True})[0].text)
    assert payload["ok"] is True
    assert payload["data"]["low_power_debug"]["applied"] is True
    assert writes == [(hex(DBGMCU_BASE + 0x04), hex(0x7))]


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
