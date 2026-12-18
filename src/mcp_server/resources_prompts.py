"""Read-only MCP Resources and reusable workflow Prompts for stm32-gdb-mcp.

Kept in its own module so ``server.py`` stays focused on lifecycle and tool
dispatch while clients that support MCP Resources/Prompts (Claude Desktop,
Cursor, Antigravity, etc.) can reference session state, debug profiles,
flight-recorder digests, and guided debugging workflows directly.
"""

from __future__ import annotations

import json
from typing import Any

from mcp.types import (
    GetPromptResult,
    Prompt,
    PromptArgument,
    PromptMessage,
    Resource,
    TextContent,
)
from pydantic import AnyUrl

from .flight_recorder import compute_digest
from .metrics import compute_metrics

RESOURCES: list[Resource] = [
    Resource(
        name="session-state",
        title="Current STM32 Debug Session State",
        uri=AnyUrl("stm32://session/state"),
        description="Read-only JSON snapshot of the active debug session, GDB/probe connection state, and session metrics.",
        mimeType="application/json",
    ),
    Resource(
        name="project-profile",
        title="Loaded STM32 Debug Profile",
        uri=AnyUrl("stm32://project/profile"),
        description="Read-only JSON view of the currently loaded debug profile (MCU, ELF, SVD, probe, build, hub).",
        mimeType="application/json",
    ),
    Resource(
        name="flight-digest",
        title="Local Flight Recorder Digest (Last 7 Days)",
        uri=AnyUrl("stm32://flight/digest"),
        description="Sanitized local telemetry summary from ~/.stm32-gdb-mcp/flight.jsonl and local issue notes.",
        mimeType="application/json",
    ),
]

PROMPTS: list[Prompt] = [
    Prompt(
        name="diagnose-hardfault",
        title="Diagnose STM32 HardFault / Crash",
        description="Guided workflow to reconstruct a Cortex-M HardFault, inspect RCC reset flags, NVIC/SysTick state, and pinpoint the faulting source line.",
        arguments=[
            PromptArgument(
                name="mcu",
                description="Optional STM32 part/family (e.g. STM32F407VG) for RCC reset-flag decoding.",
                required=False,
            ),
        ],
    ),
    Prompt(
        name="bringup-board",
        title="Bring Up STM32 Board & Run Smoke Test",
        description="End-to-end checklist: environment check, project/toolchain discovery, probe detection, auto-build, and flash-and-run.",
        arguments=[
            PromptArgument(
                name="project_root",
                description="Optional firmware project root directory.",
                required=False,
            ),
        ],
    ),
    Prompt(
        name="review-friction",
        title="Review Local Debug Friction & Issues",
        description="Analyze recent local flight-recorder friction tags and offline issue notes to identify recurring tool or workflow problems.",
        arguments=[
            PromptArgument(
                name="days",
                description="Number of days to review (default 7).",
                required=False,
            ),
        ],
    ),
]


def list_resources() -> list[Resource]:
    return list(RESOURCES)


def read_resource(uri: str | AnyUrl, *, ctx: Any) -> str:
    uri_str = str(uri)
    if uri_str == "stm32://session/state":
        entries = ctx.session_journal.get()
        payload = {
            "run_id": ctx.session_journal.run_id,
            "active_session": getattr(ctx.session_registry, "active_session_id", None)
            if hasattr(ctx, "session_registry") else "default",
            "gdb_connected": bool(getattr(ctx.gdb_client, "is_connected", lambda: False)()),
            "gdb_server_running": bool(getattr(ctx.gdb_manager, "is_running", lambda: False)()),
            "journal_entries": len(entries),
            "metrics": compute_metrics(entries),
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)

    if uri_str == "stm32://project/profile":
        profile = ctx.debug_profile.get()
        return json.dumps(profile, indent=2, ensure_ascii=False)

    if uri_str == "stm32://flight/digest":
        digest = compute_digest(days=7)
        return json.dumps(digest, indent=2, ensure_ascii=False)

    raise ValueError(f"Unknown resource URI: {uri_str}")


def list_prompts() -> list[Prompt]:
    return list(PROMPTS)


def get_prompt(name: str, arguments: dict[str, str] | None = None) -> GetPromptResult:
    args = arguments or {}
    if name == "diagnose-hardfault":
        mcu = args.get("mcu")
        mcu_clause = f" with mcu={mcu!r}" if mcu else ""
        text = (
            "Diagnose the current STM32 crash systematically:\n"
            "1. Call `capture_state` to confirm the core is halted and inspect PC/LR/SP.\n"
            f"2. Call `reconstruct_fault_context`{mcu_clause} to decode CFSR/HFSR/BFAR/MMFAR, "
            "unwind the stacked exception frame, check NVIC active/pending IRQs, SysTick status, "
            "and STM32 RCC reset flags.\n"
            "3. Call `read_call_stack` and `call_read(tool='list_source', args={'address': <faulting_pc>})` "
            "to inspect the faulting instruction and surrounding C source.\n"
            "4. If FreeRTOS is present, call `read_freertos(what='tasks')` to check for stack overflows.\n"
            "5. Summarize the root cause with exact file:line, register evidence, and a concrete fix."
        )
        return GetPromptResult(
            description="Guided Cortex-M HardFault diagnosis workflow",
            messages=[PromptMessage(role="user", content=TextContent(type="text", text=text))],
        )

    if name == "bringup-board":
        project_root = args.get("project_root")
        root_clause = f" for project_root={project_root!r}" if project_root else ""
        text = (
            f"Bring up the STM32 target{root_clause}:\n"
            "1. Call `self_check` to verify GDB, gdbserver, and build tools.\n"
            f"2. Call `inspect_project`{root_clause} to discover ELF, build systems, and SVD files.\n"
            "3. Call `detect_probe` and connect via `session(action='connect')`.\n"
            "4. Call `build_firmware(kind='auto', remember=true)` if firmware needs building, "
            "then `flash_and_run` to program and verify the target reaches main or runs cleanly.\n"
            "5. Report probe status, build result, flash status, and initial target state."
        )
        return GetPromptResult(
            description="End-to-end STM32 board bring-up workflow",
            messages=[PromptMessage(role="user", content=TextContent(type="text", text=text))],
        )

    if name == "review-friction":
        days = args.get("days", "7")
        text = (
            f"Review local stm32-gdb-mcp friction from the last {days} days:\n"
            "1. Read resource `stm32://flight/digest` (or run `stm32-gdb-mcp-digest --days "
            f"{days}`) to inspect top errors, friction tags (retry loops, schema errors, "
            "connection lost, slow calls), and locally saved issue notes.\n"
            "2. Group recurring issues by root cause (probe/environment vs MCP tool UX vs firmware).\n"
            "3. Propose the top 3 highest-leverage improvements."
        )
        return GetPromptResult(
            description="Local flight-recorder friction review workflow",
            messages=[PromptMessage(role="user", content=TextContent(type="text", text=text))],
        )

    raise ValueError(f"Unknown prompt: {name}")
