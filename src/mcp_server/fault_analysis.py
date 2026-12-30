"""Cortex-M fault register decoder, memory-topology attribution, and root-cause engine.

Pure-Python decoders paired with best-effort target/SVD helpers so every crash
analysis path can be unit-tested deterministically without hardware while giving
``reconstruct_fault_context`` and ``diagnose_fault`` one-shot root-cause clarity.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .gdb_decode import decode_symbol_resolution
from .reset_reason import normalize_stm32_family

FAULT_REGISTER_ADDRESSES = {
    "CFSR": "0xE000ED28",
    "HFSR": "0xE000ED2C",
    "DFSR": "0xE000ED30",
    "MMFAR": "0xE000ED34",
    "BFAR": "0xE000ED38",
    "AFSR": "0xE000ED3C",
}

# Auxiliary Cortex-M System Control Block registers for architectural trap analysis.
SCB_ACTLR = 0xE000E008  # Auxiliary Control Register (bit 1: DISDEFWBUF)
SCB_ACTLR_DISDEFWBUF = 1 << 1

SCB_CCR = 0xE000ED14    # Configuration and Control Register
SCB_CCR_UNALIGN_TRP = 1 << 3
SCB_CCR_DIV_0_TRP = 1 << 4

SCB_CPACR = 0xE000ED88  # Coprocessor Access Control Register (CP10/CP11 = bits 20..23)
SCB_CPACR_FPU_MASK = 0xF << 20
SCB_CPACR_FPU_FULL = 0xF << 20

CFSR_FLAGS = {
    0: ("IACCVIOL", "MemManage", "Instruction access violation."),
    1: ("DACCVIOL", "MemManage", "Data access violation."),
    3: ("MUNSTKERR", "MemManage", "MemManage fault during exception unstacking."),
    4: ("MSTKERR", "MemManage", "MemManage fault during exception stacking."),
    5: ("MLSPERR", "MemManage", "Lazy FP state preservation MemManage fault."),
    7: ("MMARVALID", "MemManage", "MMFAR contains a valid fault address."),
    8: ("IBUSERR", "BusFault", "Instruction bus error."),
    9: ("PRECISERR", "BusFault", "Precise data bus error."),
    10: ("IMPRECISERR", "BusFault", "Imprecise data bus error."),
    11: ("UNSTKERR", "BusFault", "BusFault during exception unstacking."),
    12: ("STKERR", "BusFault", "BusFault during exception stacking."),
    13: ("LSPERR", "BusFault", "Lazy FP state preservation BusFault."),
    15: ("BFARVALID", "BusFault", "BFAR contains a valid fault address."),
    16: ("UNDEFINSTR", "UsageFault", "Undefined instruction."),
    17: ("INVSTATE", "UsageFault", "Invalid EPSR state."),
    18: ("INVPC", "UsageFault", "Invalid exception return PC."),
    19: ("NOCP", "UsageFault", "Coprocessor access error."),
    24: ("UNALIGNED", "UsageFault", "Unaligned access trap."),
    25: ("DIVBYZERO", "UsageFault", "Divide by zero trap."),
}

HFSR_FLAGS = {
    1: ("VECTTBL", "Fault on vector table read."),
    30: ("FORCED", "Configurable fault escalated to HardFault."),
    31: ("DEBUGEVT", "Debug event triggered HardFault."),
}

# ---------------------------------------------------------------------------
# Built-in fallback STM32 peripheral base & RCC clock-enable tables (SVD-free)
# ---------------------------------------------------------------------------
# When an SVD is loaded, SVDParser.find_peripheral_by_address() and
# SVDParser.find_rcc_clock_enable() take precedence and cover every peripheral
# on any STM32 part. These tables keep common STM32 families working even when
# no SVD file is loaded.

_F2_F4_F7_PERIPHERALS: dict[str, tuple[int, int]] = {
    "TIM2": (0x40000000, 0x400),
    "TIM3": (0x40000400, 0x400),
    "TIM4": (0x40000800, 0x400),
    "TIM5": (0x40000C00, 0x400),
    "TIM6": (0x40001000, 0x400),
    "TIM7": (0x40001400, 0x400),
    "WWDG": (0x40002C00, 0x400),
    "SPI2": (0x40003800, 0x400),
    "SPI3": (0x40003C00, 0x400),
    "USART2": (0x40004400, 0x400),
    "USART3": (0x40004800, 0x400),
    "UART4": (0x40004C00, 0x400),
    "UART5": (0x40005000, 0x400),
    "I2C1": (0x40005400, 0x400),
    "I2C2": (0x40005800, 0x400),
    "I2C3": (0x40005C00, 0x400),
    "CAN1": (0x40006400, 0x400),
    "CAN2": (0x40006800, 0x400),
    "PWR": (0x40007000, 0x400),
    "DAC": (0x40007400, 0x400),
    "TIM1": (0x40010000, 0x400),
    "TIM8": (0x40010400, 0x400),
    "USART1": (0x40011000, 0x400),
    "USART6": (0x40011400, 0x400),
    "ADC1": (0x40012000, 0x100),
    "ADC2": (0x40012100, 0x100),
    "ADC3": (0x40012200, 0x100),
    "SDIO": (0x40012C00, 0x400),
    "SPI1": (0x40013000, 0x400),
    "SYSCFG": (0x40013800, 0x400),
    "GPIOA": (0x40020000, 0x400),
    "GPIOB": (0x40020400, 0x400),
    "GPIOC": (0x40020800, 0x400),
    "GPIOD": (0x40020C00, 0x400),
    "GPIOE": (0x40021000, 0x400),
    "GPIOF": (0x40021400, 0x400),
    "GPIOG": (0x40021800, 0x400),
    "GPIOH": (0x40021C00, 0x400),
    "GPIOI": (0x40022000, 0x400),
    "CRC": (0x40023000, 0x400),
    "RCC": (0x40023800, 0x400),
    "DMA1": (0x40026000, 0x400),
    "DMA2": (0x40026400, 0x400),
}

_F2_F4_F7_RCC_EN: dict[str, tuple[str, int, int, str]] = {
    # peripheral -> (reg_name, reg_addr, bit_offset, field_name)
    "GPIOA": ("AHB1ENR", 0x40023830, 0, "GPIOAEN"),
    "GPIOB": ("AHB1ENR", 0x40023830, 1, "GPIOBEN"),
    "GPIOC": ("AHB1ENR", 0x40023830, 2, "GPIOCEN"),
    "GPIOD": ("AHB1ENR", 0x40023830, 3, "GPIODEN"),
    "GPIOE": ("AHB1ENR", 0x40023830, 4, "GPIOEEN"),
    "GPIOF": ("AHB1ENR", 0x40023830, 5, "GPIOFEN"),
    "GPIOG": ("AHB1ENR", 0x40023830, 6, "GPIOGEN"),
    "GPIOH": ("AHB1ENR", 0x40023830, 7, "GPIOHEN"),
    "GPIOI": ("AHB1ENR", 0x40023830, 8, "GPIOIEN"),
    "CRC": ("AHB1ENR", 0x40023830, 12, "CRCEN"),
    "DMA1": ("AHB1ENR", 0x40023830, 21, "DMA1EN"),
    "DMA2": ("AHB1ENR", 0x40023830, 22, "DMA2EN"),
    "TIM2": ("APB1ENR", 0x40023840, 0, "TIM2EN"),
    "TIM3": ("APB1ENR", 0x40023840, 1, "TIM3EN"),
    "TIM4": ("APB1ENR", 0x40023840, 2, "TIM4EN"),
    "TIM5": ("APB1ENR", 0x40023840, 3, "TIM5EN"),
    "TIM6": ("APB1ENR", 0x40023840, 4, "TIM6EN"),
    "TIM7": ("APB1ENR", 0x40023840, 5, "TIM7EN"),
    "WWDG": ("APB1ENR", 0x40023840, 11, "WWDGEN"),
    "SPI2": ("APB1ENR", 0x40023840, 14, "SPI2EN"),
    "SPI3": ("APB1ENR", 0x40023840, 15, "SPI3EN"),
    "USART2": ("APB1ENR", 0x40023840, 17, "USART2EN"),
    "USART3": ("APB1ENR", 0x40023840, 18, "USART3EN"),
    "UART4": ("APB1ENR", 0x40023840, 19, "UART4EN"),
    "UART5": ("APB1ENR", 0x40023840, 20, "UART5EN"),
    "I2C1": ("APB1ENR", 0x40023840, 21, "I2C1EN"),
    "I2C2": ("APB1ENR", 0x40023840, 22, "I2C2EN"),
    "I2C3": ("APB1ENR", 0x40023840, 23, "I2C3EN"),
    "CAN1": ("APB1ENR", 0x40023840, 25, "CAN1EN"),
    "CAN2": ("APB1ENR", 0x40023840, 26, "CAN2EN"),
    "PWR": ("APB1ENR", 0x40023840, 28, "PWREN"),
    "DAC": ("APB1ENR", 0x40023840, 29, "DACEN"),
    "TIM1": ("APB2ENR", 0x40023844, 0, "TIM1EN"),
    "TIM8": ("APB2ENR", 0x40023844, 1, "TIM8EN"),
    "USART1": ("APB2ENR", 0x40023844, 4, "USART1EN"),
    "USART6": ("APB2ENR", 0x40023844, 5, "USART6EN"),
    "ADC1": ("APB2ENR", 0x40023844, 8, "ADC1EN"),
    "ADC2": ("APB2ENR", 0x40023844, 9, "ADC2EN"),
    "ADC3": ("APB2ENR", 0x40023844, 10, "ADC3EN"),
    "SDIO": ("APB2ENR", 0x40023844, 11, "SDIOEN"),
    "SPI1": ("APB2ENR", 0x40023844, 12, "SPI1EN"),
    "SYSCFG": ("APB2ENR", 0x40023844, 14, "SYSCFGEN"),
}

_F1_PERIPHERALS: dict[str, tuple[int, int]] = {
    "TIM2": (0x40000000, 0x400),
    "TIM3": (0x40000400, 0x400),
    "TIM4": (0x40000800, 0x400),
    "WWDG": (0x40002C00, 0x400),
    "SPI2": (0x40003800, 0x400),
    "USART2": (0x40004400, 0x400),
    "USART3": (0x40004800, 0x400),
    "I2C1": (0x40005400, 0x400),
    "I2C2": (0x40005800, 0x400),
    "CAN1": (0x40006400, 0x400),
    "PWR": (0x40007000, 0x400),
    "AFIO": (0x40010000, 0x400),
    "GPIOA": (0x40010800, 0x400),
    "GPIOB": (0x40010C00, 0x400),
    "GPIOC": (0x40011000, 0x400),
    "GPIOD": (0x40011400, 0x400),
    "GPIOE": (0x40011800, 0x400),
    "ADC1": (0x40012400, 0x400),
    "ADC2": (0x40012800, 0x400),
    "TIM1": (0x40012C00, 0x400),
    "SPI1": (0x40013000, 0x400),
    "USART1": (0x40013800, 0x400),
    "DMA1": (0x40020000, 0x400),
    "DMA2": (0x40020400, 0x400),
    "RCC": (0x40021000, 0x400),
    "CRC": (0x40023000, 0x400),
}

_F1_RCC_EN: dict[str, tuple[str, int, int, str]] = {
    "DMA1": ("AHBENR", 0x40021014, 0, "DMA1EN"),
    "DMA2": ("AHBENR", 0x40021014, 1, "DMA2EN"),
    "CRC": ("AHBENR", 0x40021014, 6, "CRCEN"),
    "AFIO": ("APB2ENR", 0x40021018, 0, "AFIOEN"),
    "GPIOA": ("APB2ENR", 0x40021018, 2, "IOPAEN"),
    "GPIOB": ("APB2ENR", 0x40021018, 3, "IOPBEN"),
    "GPIOC": ("APB2ENR", 0x40021018, 4, "IOPCEN"),
    "GPIOD": ("APB2ENR", 0x40021018, 5, "IOPDEN"),
    "GPIOE": ("APB2ENR", 0x40021018, 6, "IOPEEN"),
    "ADC1": ("APB2ENR", 0x40021018, 9, "ADC1EN"),
    "ADC2": ("APB2ENR", 0x40021018, 10, "ADC2EN"),
    "TIM1": ("APB2ENR", 0x40021018, 11, "TIM1EN"),
    "SPI1": ("APB2ENR", 0x40021018, 12, "SPI1EN"),
    "USART1": ("APB2ENR", 0x40021018, 14, "USART1EN"),
    "TIM2": ("APB1ENR", 0x4002101C, 0, "TIM2EN"),
    "TIM3": ("APB1ENR", 0x4002101C, 1, "TIM3EN"),
    "TIM4": ("APB1ENR", 0x4002101C, 2, "TIM4EN"),
    "WWDG": ("APB1ENR", 0x4002101C, 11, "WWDGEN"),
    "SPI2": ("APB1ENR", 0x4002101C, 14, "SPI2EN"),
    "USART2": ("APB1ENR", 0x4002101C, 17, "USART2EN"),
    "USART3": ("APB1ENR", 0x4002101C, 18, "USART3EN"),
    "I2C1": ("APB1ENR", 0x4002101C, 21, "I2C1EN"),
    "I2C2": ("APB1ENR", 0x4002101C, 22, "I2C2EN"),
    "CAN1": ("APB1ENR", 0x4002101C, 25, "CAN1EN"),
    "PWR": ("APB1ENR", 0x4002101C, 28, "PWREN"),
}

_L1_PERIPHERALS: dict[str, tuple[int, int]] = {
    "TIM2": (0x40000000, 0x400),
    "TIM3": (0x40000400, 0x400),
    "TIM4": (0x40000800, 0x400),
    "TIM6": (0x40001000, 0x400),
    "TIM7": (0x40001400, 0x400),
    "WWDG": (0x40002C00, 0x400),
    "SPI2": (0x40003800, 0x400),
    "SPI3": (0x40003C00, 0x400),
    "USART2": (0x40004400, 0x400),
    "USART3": (0x40004800, 0x400),
    "I2C1": (0x40005400, 0x400),
    "I2C2": (0x40005800, 0x400),
    "PWR": (0x40007000, 0x400),
    "DAC": (0x40007400, 0x400),
    "SYSCFG": (0x40010000, 0x400),
    "ADC1": (0x40012400, 0x400),
    "SPI1": (0x40013000, 0x400),
    "USART1": (0x40013800, 0x400),
    "GPIOA": (0x40020000, 0x400),
    "GPIOB": (0x40020400, 0x400),
    "GPIOC": (0x40020800, 0x400),
    "GPIOD": (0x40020C00, 0x400),
    "GPIOE": (0x40021000, 0x400),
    "GPIOH": (0x40021400, 0x400),
    "CRC": (0x40023000, 0x400),
    "RCC": (0x40023800, 0x400),
    "DMA1": (0x40026000, 0x400),
    "DMA2": (0x40026400, 0x400),
}

_L1_RCC_EN: dict[str, tuple[str, int, int, str]] = {
    "GPIOA": ("AHBENR", 0x4002381C, 0, "GPIOPAEN"),
    "GPIOB": ("AHBENR", 0x4002381C, 1, "GPIOPBEN"),
    "GPIOC": ("AHBENR", 0x4002381C, 2, "GPIOPCEN"),
    "GPIOD": ("AHBENR", 0x4002381C, 3, "GPIOPDEN"),
    "GPIOE": ("AHBENR", 0x4002381C, 4, "GPIOPEEN"),
    "GPIOH": ("AHBENR", 0x4002381C, 5, "GPIOPHEN"),
    "CRC": ("AHBENR", 0x4002381C, 12, "CRCEN"),
    "DMA1": ("AHBENR", 0x4002381C, 24, "DMA1EN"),
    "DMA2": ("AHBENR", 0x4002381C, 25, "DMA2EN"),
    "SYSCFG": ("APB2ENR", 0x40023820, 0, "SYSCFGEN"),
    "ADC1": ("APB2ENR", 0x40023820, 9, "ADC1EN"),
    "SPI1": ("APB2ENR", 0x40023820, 12, "SPI1EN"),
    "USART1": ("APB2ENR", 0x40023820, 14, "USART1EN"),
    "TIM2": ("APB1ENR", 0x40023824, 0, "TIM2EN"),
    "TIM3": ("APB1ENR", 0x40023824, 1, "TIM3EN"),
    "TIM4": ("APB1ENR", 0x40023824, 2, "TIM4EN"),
    "TIM6": ("APB1ENR", 0x40023824, 4, "TIM6EN"),
    "TIM7": ("APB1ENR", 0x40023824, 5, "TIM7EN"),
    "WWDG": ("APB1ENR", 0x40023824, 11, "WWDGEN"),
    "SPI2": ("APB1ENR", 0x40023824, 14, "SPI2EN"),
    "SPI3": ("APB1ENR", 0x40023824, 15, "SPI3EN"),
    "USART2": ("APB1ENR", 0x40023824, 17, "USART2EN"),
    "USART3": ("APB1ENR", 0x40023824, 18, "USART3EN"),
    "I2C1": ("APB1ENR", 0x40023824, 21, "I2C1EN"),
    "I2C2": ("APB1ENR", 0x40023824, 22, "I2C2EN"),
    "PWR": ("APB1ENR", 0x40023824, 28, "PWREN"),
    "DAC": ("APB1ENR", 0x40023824, 29, "DACEN"),
}

_L4_G4_PERIPHERALS: dict[str, tuple[int, int]] = {
    "TIM2": (0x40000000, 0x400),
    "TIM3": (0x40000400, 0x400),
    "TIM4": (0x40000800, 0x400),
    "TIM6": (0x40001000, 0x400),
    "TIM7": (0x40001400, 0x400),
    "WWDG": (0x40002C00, 0x400),
    "SPI2": (0x40003800, 0x400),
    "SPI3": (0x40003C00, 0x400),
    "USART2": (0x40004400, 0x400),
    "USART3": (0x40004800, 0x400),
    "I2C1": (0x40005400, 0x400),
    "I2C2": (0x40005800, 0x400),
    "PWR": (0x40007000, 0x400),
    "DAC1": (0x40007400, 0x400),
    "SYSCFG": (0x40010000, 0x400),
    "TIM1": (0x40012C00, 0x400),
    "SPI1": (0x40013000, 0x400),
    "USART1": (0x40013800, 0x400),
    "DMA1": (0x40020000, 0x400),
    "DMA2": (0x40020400, 0x400),
    "RCC": (0x40021000, 0x400),
    "CRC": (0x40023000, 0x400),
    "GPIOA": (0x48000000, 0x400),
    "GPIOB": (0x48000400, 0x400),
    "GPIOC": (0x48000800, 0x400),
    "GPIOD": (0x48000C00, 0x400),
    "GPIOE": (0x48001000, 0x400),
}

_L4_G4_RCC_EN: dict[str, tuple[str, int, int, str]] = {
    "DMA1": ("AHB1ENR", 0x40021048, 0, "DMA1EN"),
    "DMA2": ("AHB1ENR", 0x40021048, 1, "DMA2EN"),
    "CRC": ("AHB1ENR", 0x40021048, 12, "CRCEN"),
    "GPIOA": ("AHB2ENR", 0x4002104C, 0, "GPIOAEN"),
    "GPIOB": ("AHB2ENR", 0x4002104C, 1, "GPIOBEN"),
    "GPIOC": ("AHB2ENR", 0x4002104C, 2, "GPIOCEN"),
    "GPIOD": ("AHB2ENR", 0x4002104C, 3, "GPIODEN"),
    "GPIOE": ("AHB2ENR", 0x4002104C, 4, "GPIOEEN"),
    "TIM2": ("APB1ENR1", 0x40021058, 0, "TIM2EN"),
    "TIM3": ("APB1ENR1", 0x40021058, 1, "TIM3EN"),
    "TIM4": ("APB1ENR1", 0x40021058, 2, "TIM4EN"),
    "TIM6": ("APB1ENR1", 0x40021058, 4, "TIM6EN"),
    "TIM7": ("APB1ENR1", 0x40021058, 5, "TIM7EN"),
    "WWDG": ("APB1ENR1", 0x40021058, 11, "WWDGEN"),
    "SPI2": ("APB1ENR1", 0x40021058, 14, "SPI2EN"),
    "SPI3": ("APB1ENR1", 0x40021058, 15, "SPI3EN"),
    "USART2": ("APB1ENR1", 0x40021058, 17, "USART2EN"),
    "USART3": ("APB1ENR1", 0x40021058, 18, "USART3EN"),
    "I2C1": ("APB1ENR1", 0x40021058, 21, "I2C1EN"),
    "I2C2": ("APB1ENR1", 0x40021058, 22, "I2C2EN"),
    "PWR": ("APB1ENR1", 0x40021058, 28, "PWREN"),
    "DAC1": ("APB1ENR1", 0x40021058, 29, "DAC1EN"),
    "SYSCFG": ("APB2ENR", 0x40021060, 0, "SYSCFGEN"),
    "TIM1": ("APB2ENR", 0x40021060, 11, "TIM1EN"),
    "SPI1": ("APB2ENR", 0x40021060, 12, "SPI1EN"),
    "USART1": ("APB2ENR", 0x40021060, 14, "USART1EN"),
}

_BUILTIN_FAMILY_TABLES: dict[str, tuple[dict[str, tuple[int, int]], dict[str, tuple[str, int, int, str]]]] = {
    "stm32f1": (_F1_PERIPHERALS, _F1_RCC_EN),
    "stm32f2": (_F2_F4_F7_PERIPHERALS, _F2_F4_F7_RCC_EN),
    "stm32f4": (_F2_F4_F7_PERIPHERALS, _F2_F4_F7_RCC_EN),
    "stm32f7": (_F2_F4_F7_PERIPHERALS, _F2_F4_F7_RCC_EN),
    "stm32l1": (_L1_PERIPHERALS, _L1_RCC_EN),
    "stm32l4": (_L4_G4_PERIPHERALS, _L4_G4_RCC_EN),
    "stm32g4": (_L4_G4_PERIPHERALS, _L4_G4_RCC_EN),
}


def _as_int(value) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value, 0)
    return 0


def _hex32(value: int) -> str:
    return f"0x{value & 0xFFFFFFFF:08x}"


def classify_memory_region(address: int) -> dict[str, Any]:
    """Classify a 32-bit Cortex-M address into its architectural memory region."""
    addr = int(address) & 0xFFFFFFFF
    if addr <= 0x00000FFF:
        return {
            "address": _hex32(addr),
            "region": "null_pointer",
            "offset": addr,
            "offset_hex": hex(addr),
            "detail": (
                "NULL pointer dereference (exact 0x0)"
                if addr == 0
                else f"Likely NULL pointer dereference with struct/array offset +{hex(addr)}"
            ),
        }
    if 0x08000000 <= addr < 0x10000000:
        return {
            "address": _hex32(addr),
            "region": "flash",
            "detail": "Internal Flash memory region (write to Flash without unlock or out-of-bounds read)",
        }
    if 0x10000000 <= addr < 0x20000000:
        return {
            "address": _hex32(addr),
            "region": "ccm_or_system_mem",
            "detail": "CCM/ITCM RAM or System ROM / Option bytes region",
        }
    if addr < 0x08000000:
        return {
            "address": _hex32(addr),
            "region": "code_alias_or_low_unmapped",
            "detail": "Low code-space alias / ITCM or unmapped low address",
        }
    if 0x20000000 <= addr < 0x40000000:
        return {
            "address": _hex32(addr),
            "region": "sram",
            "detail": "On-chip SRAM / RAM region (stack, heap, .bss, or .data)",
        }
    if 0x40000000 <= addr < 0x60000000:
        return {
            "address": _hex32(addr),
            "region": "peripheral",
            "detail": "On-chip peripheral register space (APB/AHB)",
        }
    if 0x60000000 <= addr < 0xE0000000:
        return {
            "address": _hex32(addr),
            "region": "external_bus",
            "detail": "External memory bus (FSMC/FMC/QSPI/SDRAM) — check external memory init or bad pointer",
        }
    if 0xE0000000 <= addr <= 0xE00FFFFF:
        return {
            "address": _hex32(addr),
            "region": "system_control",
            "detail": "Private Peripheral Bus (SCB / NVIC / SysTick / DWT / MPU) — requires privileged access",
        }
    return {
        "address": _hex32(addr),
        "region": "vendor_or_invalid",
        "detail": "Unmapped high / vendor address (often a corrupted, uninitialized, or negative pointer)",
    }


def lookup_builtin_peripheral(mcu: str | None, address: int) -> dict[str, Any] | None:
    """Resolve an STM32 peripheral name from a built-in family map when no SVD is loaded."""
    fam = normalize_stm32_family(mcu)
    if not fam or fam not in _BUILTIN_FAMILY_TABLES:
        return None
    periph_table, _ = _BUILTIN_FAMILY_TABLES[fam]
    addr = int(address) & 0xFFFFFFFF
    for name, (base, size) in periph_table.items():
        if base <= addr < base + size:
            return {
                "peripheral": name,
                "base_address": _hex32(base),
                "offset": f"0x{addr - base:04x}",
                "source": f"builtin:{fam}",
            }
    return None


def lookup_builtin_rcc_enable(mcu: str | None, peripheral: str) -> dict[str, Any] | None:
    """Return built-in RCC clock-enable register metadata for ``peripheral`` on ``mcu``."""
    fam = normalize_stm32_family(mcu)
    if not fam or fam not in _BUILTIN_FAMILY_TABLES or not peripheral:
        return None
    _, rcc_table = _BUILTIN_FAMILY_TABLES[fam]
    entry = rcc_table.get(peripheral.strip().upper())
    if entry is None:
        return None
    reg_name, reg_addr, bit_offset, field_name = entry
    return {
        "register": reg_name,
        "address": reg_addr,
        "field": field_name,
        "bit_offset": bit_offset,
        "bit_width": 1,
        "source": f"builtin:{fam}",
    }


def check_peripheral_clock_gating(
    peripheral: str,
    *,
    mcu: str | None = None,
    svd_parser: Any = None,
    read_word: Callable[[int], int] | None = None,
) -> dict[str, Any] | None:
    """Read the RCC clock-enable bit for ``peripheral`` and report whether its clock is enabled."""
    if not peripheral or peripheral.strip().upper() == "RCC" or not callable(read_word):
        return None

    spec: dict[str, Any] | None = None
    finder = getattr(svd_parser, "find_rcc_clock_enable", None)
    if callable(finder):
        try:
            spec = finder(peripheral)
        except Exception:
            spec = None
    if spec is None:
        spec = lookup_builtin_rcc_enable(mcu, peripheral)
    if spec is None:
        return None

    try:
        raw = int(read_word(int(spec["address"]))) & 0xFFFFFFFF
    except Exception:
        return None

    bit_offset = int(spec["bit_offset"])
    bit_width = max(1, int(spec.get("bit_width", 1)))
    mask = (1 << bit_width) - 1
    field_val = (raw >> bit_offset) & mask
    enabled = field_val != 0
    return {
        "peripheral": peripheral,
        "register": f"RCC.{spec['register']}",
        "address": _hex32(int(spec["address"])),
        "field": spec["field"],
        "bit": bit_offset,
        "raw": _hex32(raw),
        "clock_enabled": enabled,
        "hal_enable_macro": f"__HAL_RCC_{peripheral.strip().upper()}_CLK_ENABLE()",
        "source": spec.get("source"),
    }


def attribute_fault_address(
    address: int,
    *,
    mcu: str | None = None,
    svd_parser: Any = None,
    read_word: Callable[[int], int] | None = None,
    stack_health: dict[str, Any] | None = None,
    stacked_registers: dict[str, int] | None = None,
    resolve_address: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Attach semantic meaning (null-offset, peripheral + RCC clock, SRAM/stack) to a BFAR/MMFAR."""
    addr = int(address) & 0xFFFFFFFF
    info = classify_memory_region(addr)
    region = info["region"]

    if region == "null_pointer" and isinstance(stacked_registers, dict):
        null_regs = [
            reg for reg in ("R0", "R1", "R2", "R3", "R12")
            if reg in stacked_registers and (int(stacked_registers[reg]) & 0xFFFFFFFF) == 0
        ]
        if null_regs:
            info["null_registers"] = null_regs

    elif region == "peripheral":
        periph_match: dict[str, Any] | None = None
        finder = getattr(svd_parser, "find_peripheral_by_address", None)
        if callable(finder):
            try:
                periph_match = finder(addr)
            except Exception:
                periph_match = None
        if periph_match is None:
            periph_match = lookup_builtin_peripheral(mcu, addr)
        if periph_match is not None:
            info["peripheral"] = periph_match["peripheral"]
            info["peripheral_base"] = periph_match["base_address"]
            info["register_offset"] = periph_match["offset"]
            if "register" in periph_match:
                info["register"] = periph_match["register"]
            info["peripheral_source"] = periph_match["source"]

            gating = check_peripheral_clock_gating(
                periph_match["peripheral"],
                mcu=mcu,
                svd_parser=svd_parser,
                read_word=read_word,
            )
            if gating is not None:
                info["clock_gating"] = gating

    elif region == "sram":
        if isinstance(stack_health, dict):
            top_raw = stack_health.get("stack_top")
            limit_raw = stack_health.get("stack_limit")
            if top_raw is not None and limit_raw is not None:
                top_i = _as_int(top_raw)
                limit_i = _as_int(limit_raw)
                if limit_i <= addr <= top_i:
                    info["sram_subregion"] = "inside_stack"
                elif limit_i - 0x1000 <= addr < limit_i:
                    info["sram_subregion"] = "below_stack_limit"
                    info["bytes_below_stack_limit"] = limit_i - addr

        if callable(resolve_address):
            try:
                raw_res = resolve_address(_hex32(addr))
                if isinstance(raw_res, dict) and raw_res.get("symbol"):
                    info["symbol"] = raw_res["symbol"]
                elif isinstance(raw_res, list):
                    decoded = decode_symbol_resolution(raw_res)
                    if decoded.get("resolved") and decoded.get("symbol"):
                        info["symbol"] = decoded["symbol"]
            except Exception:
                pass

    return info


def diagnose_fault_registers(registers: dict) -> dict[str, Any]:
    cfsr = _as_int(registers.get("CFSR", 0))
    hfsr = _as_int(registers.get("HFSR", 0))
    bfar = _as_int(registers.get("BFAR", 0))
    mmfar = _as_int(registers.get("MMFAR", 0))

    active_flags = []
    descriptions = []
    classes = []

    for bit, (name, fault_class, description) in CFSR_FLAGS.items():
        if cfsr & (1 << bit):
            active_flags.append(name)
            descriptions.append({"flag": name, "class": fault_class, "description": description})
            if fault_class not in classes:
                classes.append(fault_class)

    hfsr_flags = []
    for bit, (name, description) in HFSR_FLAGS.items():
        if hfsr & (1 << bit):
            hfsr_flags.append(name)
            descriptions.append({"flag": name, "class": "HardFault", "description": description})

    if not classes and hfsr:
        classes.append("HardFault")

    fault_addresses = {}
    if "BFARVALID" in active_flags:
        fault_addresses["BFAR"] = hex(bfar)
    if "MMARVALID" in active_flags:
        fault_addresses["MMFAR"] = hex(mmfar)

    summary_parts = []
    if classes:
        summary_parts.append(", ".join(classes))
    else:
        summary_parts.append("No configurable fault bits are active")
    if "FORCED" in hfsr_flags:
        summary_parts.append("forced escalation to HardFault")
    if fault_addresses:
        summary_parts.append("valid fault address captured")

    result: dict[str, Any] = {
        "raw": {
            "CFSR": _hex32(cfsr),
            "HFSR": _hex32(hfsr),
            "BFAR": _hex32(bfar),
            "MMFAR": _hex32(mmfar),
        },
        "fault_classes": classes,
        "active_flags": active_flags,
        "hfsr_flags": hfsr_flags,
        "fault_addresses": fault_addresses,
        "descriptions": descriptions,
        "summary": "; ".join(summary_parts),
    }

    if "BFARVALID" in active_flags:
        result["fault_address_region"] = classify_memory_region(bfar)
    elif "MMARVALID" in active_flags:
        result["fault_address_region"] = classify_memory_region(mmfar)

    if "IMPRECISERR" in active_flags and "PRECISERR" not in active_flags:
        result["imprecise_write_buffer_error"] = True

    return result


def diagnose_root_cause(
    diagnosis: dict[str, Any],
    *,
    exception_frame: dict[str, Any] | None = None,
    fault_address_attribution: dict[str, Any] | None = None,
    stack_health: dict[str, Any] | None = None,
    scb_regs: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Synthesize a deterministic Cortex-M root cause and actionable remediation."""
    active_flags = set(diagnosis.get("active_flags") or [])
    hfsr_flags = set(diagnosis.get("hfsr_flags") or [])
    attr = fault_address_attribution or {}
    stack = stack_health or {}
    frame = exception_frame or {}
    scb = scb_regs or {}

    evidence: list[str] = []
    remediation: list[str] = []
    suggested_tool_actions: list[str] = []
    extra: dict[str, Any] = {}

    clock_gating = attr.get("clock_gating") if isinstance(attr.get("clock_gating"), dict) else None

    # 1. Unclocked peripheral access (highest-confidence STM32 BusFault pattern)
    if (
        clock_gating is not None
        and clock_gating.get("clock_enabled") is False
        and ({"PRECISERR", "IBUSERR", "IMPRECISERR"} & active_flags)
    ):
        periph = clock_gating["peripheral"]
        reg_label = f"{periph}.{attr['register']}" if attr.get("register") else periph
        evidence.append(f"Fault address {attr.get('address')} maps to {reg_label}")
        evidence.append(
            f"{clock_gating['register']} bit {clock_gating['bit']} ({clock_gating['field']}) == 0 "
            f"(raw {clock_gating['raw']})"
        )
        remediation.append(
            f"Enable the peripheral clock before accessing {periph}: {clock_gating['hal_enable_macro']};"
        )
        remediation.append(
            "Verify the peripheral is not held in reset (RCC AHBxRSTR / APBxRSTR) before register access."
        )
        suggested_tool_actions.append('read_peripheral_register(peripheral="RCC")')
        return {
            "likely_cause": "unclocked_peripheral_access",
            "confidence": "high",
            "summary": (
                f"BusFault caused by accessing {reg_label} while its RCC clock "
                f"({clock_gating['register']}.{clock_gating['field']}) is disabled."
            ),
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": suggested_tool_actions,
        }

    # 2. Stack overflow (SP below limit/bss, STKERR/MSTKERR, corrupted frame SP, or BFAR just below stack limit)
    stack_fault_flags = sorted({"STKERR", "MSTKERR"} & active_flags)
    stack_overflow_detected = (
        bool(stack.get("overflow"))
        or bool(stack_fault_flags)
        or bool(frame.get("frame_corrupted"))
        or attr.get("sram_subregion") == "below_stack_limit"
    )
    if stack_overflow_detected:
        if stack.get("overflow"):
            evidence.append(stack.get("summary", "SP is below stack limit"))
        if stack_fault_flags:
            evidence.append(f"CFSR stacking fault flag(s): {', '.join(stack_fault_flags)}")
        if frame.get("frame_corrupted"):
            evidence.append(
                f"Exception frame unreadable at {frame.get('active_stack', 'SP')}="
                f"{_hex32(int(frame['frame_sp'])) if isinstance(frame.get('frame_sp'), int) else frame.get('frame_sp')}"
            )
        if attr.get("sram_subregion") == "below_stack_limit":
            evidence.append(
                f"Fault address {attr.get('address')} is {attr.get('bytes_below_stack_limit')} B below stack_limit"
            )
        remediation.append(
            "Increase stack allocation (linker _Min_Stack_Size for MSP, or xTaskCreate stack depth for FreeRTOS PSP)."
        )
        remediation.append(
            "Inspect large local arrays/buffers or deep/unbounded recursion in the call stack."
        )
        suggested_tool_actions.append("read_call_stack")
        if frame.get("active_stack") == "PSP":
            suggested_tool_actions.append('read_freertos(what="current_task")')
        extra["stack_overflow"] = True
        return {
            "likely_cause": "stack_overflow",
            "confidence": "high",
            "summary": "Stack overflow detected: active stack pointer crossed stack bounds or failed hardware exception stacking.",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": suggested_tool_actions,
            **extra,
        }

    # 3. NULL pointer dereference (BFAR/MMFAR in 0x0000_0000..0x0000_0FFF)
    if attr.get("region") == "null_pointer":
        offset_hex = attr.get("offset_hex", "0x0")
        evidence.append(f"Fault address {attr.get('address')} is in the NULL-pointer guard range (offset +{offset_hex})")
        if attr.get("null_registers"):
            evidence.append(f"Zero-valued stacked registers at crash site: {', '.join(attr['null_registers'])}")
        remediation.append(
            f"Check for a NULL pointer dereference (struct field at offset +{offset_hex}) at stacked PC "
            f"{frame.get('stacked_pc', 'unknown')}."
        )
        remediation.append("Inspect pointer arguments and return values of allocators/lookup helpers before dereferencing.")
        suggested_tool_actions.extend(["list_source", "read_frame_variables"])
        return {
            "likely_cause": "null_pointer_dereference",
            "confidence": "high",
            "summary": f"Faulting memory access at {attr.get('address')} indicates a NULL pointer dereference (offset +{offset_hex}).",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": suggested_tool_actions,
        }

    # 4. Imprecise BusFault (write buffer deferred error)
    if "IMPRECISERR" in active_flags and "PRECISERR" not in active_flags:
        actlr_val = scb.get("ACTLR")
        new_actlr = (actlr_val | SCB_ACTLR_DISDEFWBUF) if actlr_val is not None else SCB_ACTLR_DISDEFWBUF
        new_actlr_hex = _hex32(new_actlr)
        evidence.append("CFSR.IMPRECISERR is set with BFARVALID=0 (asynchronous write-buffer BusFault)")
        if actlr_val is not None:
            evidence.append(
                f"SCB->ACTLR={_hex32(actlr_val)} (DISDEFWBUF={'1' if actlr_val & SCB_ACTLR_DISDEFWBUF else '0'})"
            )
        remediation.append(
            "stacked_pc likely advanced several instructions past the real faulting store due to Cortex-M write buffering."
        )
        remediation.append(
            f"Disable write buffering via SCB->ACTLR.DISDEFWBUF (write {new_actlr_hex} to 0xE000E008) "
            "and reproduce to convert IMPRECISERR into a synchronous PRECISERR with exact BFAR and stacked_pc."
        )
        suggested_tool_actions.append(f"write_memory(address='0xE000E008', value='{new_actlr_hex}')")
        return {
            "likely_cause": "imprecise_bus_fault_write_buffer",
            "confidence": "high",
            "imprecise_write_buffer_error": True,
            "summary": (
                "Asynchronous (imprecise) BusFault from the Cortex-M write buffer; stacked_pc may be inaccurate. "
                "Set SCB->ACTLR.DISDEFWBUF=1 and re-run to capture the exact faulting store and BFAR."
            ),
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": suggested_tool_actions,
        }

    # 5. Coprocessor access fault (NOCP — FPU disabled in SCB->CPACR)
    if "NOCP" in active_flags:
        cpacr_val = scb.get("CPACR")
        evidence.append("CFSR.NOCP (UsageFault: coprocessor access error) is set")
        if cpacr_val is not None:
            fpu_bits = (cpacr_val & SCB_CPACR_FPU_MASK) >> 20
            fpu_enabled = fpu_bits == 0xF
            extra["fpu_cpacr_enabled"] = fpu_enabled
            evidence.append(f"SCB->CPACR={_hex32(cpacr_val)} (CP10/CP11=0x{fpu_bits:x}, enabled={fpu_enabled})")
        remediation.append(
            "Enable CP10/CP11 FPU access in SystemInit() before any floating-point instruction: "
            "SCB->CPACR |= (0xFU << 20); __DSB(); __ISB();"
        )
        remediation.append(
            "Ensure compiler FPU flags (-mfpu/-mfloat-abi) match the target MCU's hardware FPU availability."
        )
        return {
            "likely_cause": "fpu_disabled_nocp",
            "confidence": "high",
            "summary": "UsageFault (NOCP): executed a floating-point/coprocessor instruction while CP10/CP11 is disabled or absent.",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": ["list_source"],
            **extra,
        }

    # 6. Invalid EPSR / Thumb state (INVSTATE)
    if "INVSTATE" in active_flags:
        evidence.append("CFSR.INVSTATE (invalid EPSR / Thumb state) is set")
        raw_regs = frame.get("registers")
        regs: dict[str, Any] = raw_regs if isinstance(raw_regs, dict) else {}
        xpsr = regs.get("xPSR")
        stacked_lr = regs.get("LR")
        stacked_pc = regs.get("PC")
        if isinstance(xpsr, int) and not (xpsr & (1 << 24)):
            evidence.append(f"Stacked xPSR={_hex32(xpsr)} has Thumb bit (T, bit 24) cleared")
            extra["thumb_bit_cleared"] = True
        if isinstance(stacked_lr, int) and stacked_lr != 0 and (stacked_lr & 1) == 0:
            evidence.append(f"Stacked LR={_hex32(stacked_lr)} is even (missing Thumb LSB=1)")
            extra["even_target_address"] = _hex32(stacked_lr)
        elif isinstance(stacked_pc, int) and stacked_pc != 0 and (stacked_pc & 1) == 0:
            # Note: hardware clears bit 0 of stacked PC on exception entry; xPSR.T==0 is the
            # architectural indicator, while an even function pointer in a register/vector table is the usual source.
            pass
        remediation.append(
            "Check for a branch via an even function pointer (missing Thumb bit LSB=1), "
            "an uninitialized callback, or a vector-table entry built without .thumb_func."
        )
        return {
            "likely_cause": "invalid_thumb_state",
            "confidence": "high",
            "summary": "UsageFault (INVSTATE): attempted execution with EPSR.T=0 (non-Thumb state), typically from a bad function pointer or vector entry.",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": ["list_source", "read_call_stack"],
            **extra,
        }

    # 7. Divide by zero (DIVBYZERO)
    if "DIVBYZERO" in active_flags:
        ccr_val = scb.get("CCR")
        evidence.append("CFSR.DIVBYZERO (UsageFault: integer divide by zero) is set")
        if ccr_val is not None:
            trp = bool(ccr_val & SCB_CCR_DIV_0_TRP)
            extra["ccr_div_0_trp"] = trp
            evidence.append(f"SCB->CCR={_hex32(ccr_val)} (DIV_0_TRP={int(trp)})")
        remediation.append(
            f"Guard the divisor against 0 before SDIV/UDIV at stacked PC {frame.get('stacked_pc', 'unknown')}."
        )
        return {
            "likely_cause": "divide_by_zero",
            "confidence": "high",
            "summary": "UsageFault (DIVBYZERO): integer division by zero trapped with SCB->CCR.DIV_0_TRP enabled.",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": ["list_source", "read_frame_variables"],
            **extra,
        }

    # 8. Unaligned memory access (UNALIGNED)
    if "UNALIGNED" in active_flags:
        ccr_val = scb.get("CCR")
        evidence.append("CFSR.UNALIGNED (UsageFault: unaligned memory access) is set")
        if ccr_val is not None:
            trp = bool(ccr_val & SCB_CCR_UNALIGN_TRP)
            extra["ccr_unalign_trp"] = trp
            evidence.append(f"SCB->CCR={_hex32(ccr_val)} (UNALIGN_TRP={int(trp)})")
        remediation.append(
            "Avoid casting unaligned byte buffers directly to uint16_t*/uint32_t* or using LDM/STM/LDRD/STRD on unaligned pointers; use memcpy()."
        )
        return {
            "likely_cause": "unaligned_memory_access",
            "confidence": "high",
            "summary": "UsageFault (UNALIGNED): unaligned load/store instruction trapped.",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": ["list_source", "read_frame_variables"],
            **extra,
        }

    # 9. Undefined instruction (UNDEFINSTR)
    if "UNDEFINSTR" in active_flags:
        evidence.append(f"CFSR.UNDEFINSTR at stacked PC {frame.get('stacked_pc', 'unknown')}")
        remediation.append(
            "Check for a wild function pointer, corrupted flash/RAM code, or executing an explicit UDF/invalid opcode."
        )
        return {
            "likely_cause": "undefined_instruction",
            "confidence": "high",
            "summary": "UsageFault (UNDEFINSTR): core attempted to execute an undefined or corrupted instruction.",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": ["list_source", "read_call_stack"],
        }

    # 10. Invalid exception return (INVPC)
    if "INVPC" in active_flags:
        evidence.append("CFSR.INVPC (invalid EXC_RETURN / exception return integrity check failure)")
        remediation.append(
            "Check for stack corruption overwriting saved LR/EXC_RETURN or calling an ISR return sequence improperly."
        )
        return {
            "likely_cause": "invalid_exception_return",
            "confidence": "high",
            "summary": "UsageFault (INVPC): invalid EXC_RETURN value on exception return (usually stack/LR corruption).",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": ["read_call_stack"],
        }

    # 11. Precise BusFault (peripheral or other region)
    if "PRECISERR" in active_flags or "IBUSERR" in active_flags:
        region = attr.get("region", "unknown")
        addr_s = attr.get("address") or diagnosis.get("fault_addresses", {}).get("BFAR")
        if region == "peripheral":
            periph = attr.get("peripheral")
            label = f"{periph}.{attr['register']}" if periph and attr.get("register") else (periph or addr_s)
            evidence.append(f"Precise BusFault accessing peripheral address {addr_s} ({label})")
            remediation.append(
                "Verify the peripheral's RCC clock enable bit (AHBxENR/APBxENR), bus access width, and TrustZone/MPU permissions."
            )
            suggested_tool_actions.append('read_peripheral_register(peripheral="RCC")')
            summary = f"Precise BusFault accessing peripheral space at {addr_s} ({label})."
        else:
            evidence.append(f"Precise BusFault at {addr_s} (region={region})")
            remediation.append(f"Verify pointer validity and memory mapping for {addr_s} ({attr.get('detail', region)}).")
            suggested_tool_actions.extend(["list_source", "read_frame_variables"])
            summary = f"Precise BusFault accessing {region} address {addr_s}."
        return {
            "likely_cause": "bus_fault_precise",
            "confidence": "medium",
            "summary": summary,
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": suggested_tool_actions,
        }

    # 12. MemManage fault (MPU / XN violation)
    if {"IACCVIOL", "DACCVIOL"} & active_flags:
        addr_s = attr.get("address") or diagnosis.get("fault_addresses", {}).get("MMFAR")
        region = attr.get("region", "unknown")
        evidence.append(f"MemManage violation ({', '.join(sorted({'IACCVIOL', 'DACCVIOL'} & active_flags))}) at {addr_s or 'unknown'}")
        remediation.append("Inspect MPU region permissions, execute-never (XN) attributes, and pointer bounds.")
        return {
            "likely_cause": "memmanage_violation",
            "confidence": "medium",
            "summary": f"MemManage fault accessing {region} address {addr_s or 'unknown'} (MPU or XN violation).",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": ["list_source", "read_frame_variables"],
        }

    # 13. Vector table read fault
    if "VECTTBL" in hfsr_flags:
        evidence.append("HFSR.VECTTBL is set (bus fault while reading vector table during exception entry)")
        remediation.append("Verify SCB->VTOR alignment and that the vector table resides in readable Flash/SRAM.")
        return {
            "likely_cause": "vector_table_read_fault",
            "confidence": "high",
            "summary": "HardFault (VECTTBL): bus error fetching an exception vector from SCB->VTOR.",
            "evidence": evidence,
            "remediation": remediation,
            "suggested_tool_actions": ["read_memory(address='0xE000ED08', length=4)"],
        }

    if not active_flags and not hfsr_flags:
        return {
            "likely_cause": "no_fault_active",
            "confidence": "high",
            "summary": "No Cortex-M fault status bits are currently set in CFSR or HFSR.",
            "evidence": ["CFSR=0x00000000", "HFSR=0x00000000"],
            "remediation": ["Core may be halted at a normal breakpoint rather than a fault handler."],
            "suggested_tool_actions": ["capture_state"],
        }

    return {
        "likely_cause": "unclassified_fault",
        "confidence": "low",
        "summary": diagnosis.get("summary", "Unclassified Cortex-M fault."),
        "evidence": [f"Active flags: {', '.join(sorted(active_flags | hfsr_flags))}"],
        "remediation": ["Inspect stacked_pc, call stack, and raw CFSR/HFSR bits."],
        "suggested_tool_actions": ["list_source", "read_call_stack"],
    }

