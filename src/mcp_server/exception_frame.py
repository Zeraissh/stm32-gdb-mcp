"""Reconstruct the Cortex-M auto-stacked exception frame.

When a HardFault (or any exception) is taken, hardware stacks eight words
``R0, R1, R2, R3, R12, LR, PC, xPSR`` onto the stack that was active before the
exception. The *real* faulting instruction address is the stacked ``PC`` — not
``$pc``, which points into the fault handler. Recovering it (and resolving it to
``file:line``) is the single most valuable step in diagnosing an embedded crash,
so this turns ``EXC_RETURN`` + SP into the decoded frame.

``EXC_RETURN`` (the value left in LR on exception entry) selects the stack and
frame type:
- bit 2 == 1  -> the Process Stack (PSP) was active; else the Main Stack (MSP)
- bit 4 == 0  -> an extended (FPU) frame was stacked; else the basic 8-word frame

``xPSR`` bit 9 indicates 4 bytes of alignment padding were inserted below the
stacked frame.
"""

from __future__ import annotations

from typing import Any

STACKED_REGISTERS = ("R0", "R1", "R2", "R3", "R12", "LR", "PC", "xPSR")

EXC_RETURN_USE_PSP = 1 << 2
EXC_RETURN_BASIC_FRAME = 1 << 4
XPSR_STACK_ALIGN = 1 << 9


def _hex32(value: int) -> str:
    return f"0x{value & 0xFFFFFFFF:08x}"


def _read_relevant_scb_regs(read_word, active_flags: set[str]) -> dict[str, int]:
    """Best-effort read of auxiliary SCB control registers needed for active fault flags."""
    from .fault_analysis import SCB_ACTLR, SCB_CCR, SCB_CPACR

    wanted: list[tuple[str, int]] = []
    if "IMPRECISERR" in active_flags:
        wanted.append(("ACTLR", SCB_ACTLR))
    if "NOCP" in active_flags:
        wanted.append(("CPACR", SCB_CPACR))
    if "DIVBYZERO" in active_flags or "UNALIGNED" in active_flags:
        wanted.append(("CCR", SCB_CCR))

    regs: dict[str, int] = {}
    for name, addr in wanted:
        try:
            regs[name] = int(read_word(addr)) & 0xFFFFFFFF
        except Exception:
            pass
    return regs


def build_fault_context(
    gdb_client: Any,
    *,
    mcu: str | None = None,
    svd_parser: Any = None,
) -> dict[str, Any]:
    """Assemble a full crash-site report from a connected GDB client.

    Combines decoded fault registers, the reconstructed stacked exception frame,
    the source location of the faulting (stacked) PC, zero-parameter stack
    health (for MSP), semantic BFAR/MMFAR memory/peripheral/RCC attribution,
    deterministic root-cause & remediation advice, plus best-effort Cortex-M
    NVIC/SysTick state and (when ``mcu`` is known) STM32 RCC reset flags.
    ``gdb_client`` must provide ``read_fault_registers``,
    ``read_register_value``, ``read_word``, and ``resolve_address``.
    """
    from .fault_analysis import (
        attribute_fault_address,
        diagnose_fault_registers,
        diagnose_root_cause,
    )
    from .reset_reason import read_nvic_status, read_reset_reason, read_systick_status
    from .stack_analysis import auto_stack_bounds, stack_report

    fault_registers = gdb_client.read_fault_registers()
    diagnosis = diagnose_fault_registers(fault_registers)

    lr = gdb_client.read_register_value("$lr")
    msp = gdb_client.read_register_value("$msp")
    psp = gdb_client.read_register_value("$psp")
    frame = reconstruct_exception_frame(lr, msp, psp, gdb_client.read_word)

    faulting_location = (
        gdb_client.resolve_address(frame["stacked_pc"])
        if frame.get("stacked_pc") is not None
        else None
    )

    result: dict[str, Any] = {
        "diagnosis": diagnosis,
        "exception_frame": frame,
        "faulting_pc": frame["stacked_pc"],
        "faulting_location": faulting_location,
    }

    if mcu:
        try:
            reset_info = read_reset_reason(gdb_client.read_word, mcu)
            if reset_info is not None:
                result["reset_reason"] = reset_info
        except Exception:
            pass

    try:
        result["nvic"] = read_nvic_status(gdb_client.read_word)
    except Exception:
        pass

    try:
        result["systick"] = read_systick_status(gdb_client.read_word)
    except Exception:
        pass

    # Zero-parameter main-stack bounds check when the fault was taken on MSP.
    # (When PSP was active under an RTOS, task stacks live in their own buffers
    # rather than the linker main stack, so avoid misleading MSP-based math.)
    if frame.get("active_stack") == "MSP":
        try:
            bounds = auto_stack_bounds(gdb_client)
            if bounds.get("stack_top") is not None:
                result["stack_health"] = stack_report(
                    frame["frame_sp"],
                    bounds["stack_top"],
                    bounds["stack_limit"],
                    bss_end=bounds.get("bss_end"),
                    top_source=bounds.get("top_source"),
                    limit_source=bounds.get("limit_source"),
                )
        except Exception:
            pass

    active_flags = set(diagnosis.get("active_flags") or [])
    scb_regs = _read_relevant_scb_regs(gdb_client.read_word, active_flags)
    if scb_regs:
        result["scb_control"] = {k: _hex32(v) for k, v in scb_regs.items()}

    fault_addr_raw: int | None = None
    if "BFARVALID" in active_flags:
        fault_addr_raw = int(fault_registers.get("BFAR", 0)) & 0xFFFFFFFF
    elif "MMARVALID" in active_flags:
        fault_addr_raw = int(fault_registers.get("MMFAR", 0)) & 0xFFFFFFFF

    if fault_addr_raw is not None:
        result["fault_address_attribution"] = attribute_fault_address(
            fault_addr_raw,
            mcu=mcu,
            svd_parser=svd_parser,
            read_word=gdb_client.read_word,
            stack_health=result.get("stack_health"),
            stacked_registers=frame.get("registers"),
            resolve_address=getattr(gdb_client, "resolve_address", None),
        )

    result["root_cause_analysis"] = diagnose_root_cause(
        diagnosis,
        exception_frame=frame,
        fault_address_attribution=result.get("fault_address_attribution"),
        stack_health=result.get("stack_health"),
        scb_regs=scb_regs,
    )

    return result


def reconstruct_exception_frame(lr, msp, psp, read_word) -> dict[str, Any]:
    """Decode the stacked exception frame.

    ``lr`` is the EXC_RETURN value, ``msp``/``psp`` the two stack pointers, and
    ``read_word`` a callable ``(address) -> int`` returning the 32-bit word.

    If reading the stacked frame fails (e.g. a severe stack overflow left SP
    pointing into unmapped memory), degrades gracefully with
    ``frame_corrupted=True`` instead of raising.
    """
    use_psp = bool(lr & EXC_RETURN_USE_PSP)
    fpu_extended = not (lr & EXC_RETURN_BASIC_FRAME)
    frame_sp = psp if use_psp else msp

    registers: dict[str, int] = {}
    frame_corrupted = False
    frame_error: str | None = None
    for index, name in enumerate(STACKED_REGISTERS):
        try:
            registers[name] = read_word(frame_sp + index * 4)
        except Exception as exc:
            frame_corrupted = True
            frame_error = str(exc)
            break

    xpsr = registers.get("xPSR", 0)
    stacked_pc = _hex32(registers["PC"]) if "PC" in registers else None
    stacked_lr = _hex32(registers["LR"]) if "LR" in registers else None

    result: dict[str, Any] = {
        "active_stack": "PSP" if use_psp else "MSP",
        "frame_sp": frame_sp,
        "fpu_extended": fpu_extended,
        "stack_alignment_padding": bool(xpsr & XPSR_STACK_ALIGN),
        "frame_corrupted": frame_corrupted,
        "registers": registers,
        "registers_hex": {name: _hex32(value) for name, value in registers.items()},
        "stacked_pc": stacked_pc,
        "stacked_lr": stacked_lr,
        "exc_return": _hex32(lr),
    }
    if frame_error is not None:
        result["frame_error"] = frame_error
    return result

