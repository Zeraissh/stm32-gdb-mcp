"""Firmware tools: build, symbol load, flash, verify, and the flash_and_run composite."""

import os
import tempfile
import time

from mcp.types import TextContent, Tool

from .. import build as build_mod
from ..bin_image import is_raw_bin, parse_load_address
from ..gdb_decode import decode_console_text, decode_memory_bytes
from ..mi_guard import find_mi_error
from ..openocd_config import erased_byte_for
from ..progress import report_progress
from ..reset_strategy import resolve_reset_command
from ..tool_response import content_error, content_success
from .context import ToolContext
from .registry import register


def _uniform_byte(hex_contents: str | None) -> int | None:
    """The single byte value ``hex_contents`` consists of, or None if it varies."""
    if not hex_contents or len(hex_contents) % 2:
        return None
    values = {hex_contents[i:i + 2].lower() for i in range(0, len(hex_contents), 2)}
    return int(values.pop(), 16) if len(values) == 1 else None


_BUILD_CONFIG_KEYS = (
    "kind",
    "project",
    "source_dir",
    "build_dir",
    "directory",
    "preset",
    "target",
    "config",
    "uv4_path",
    "command",
    "cwd",
)


def _merge_build_args(base: dict, overrides: dict) -> dict:
    merged = {k: base[k] for k in _BUILD_CONFIG_KEYS if k in base and base[k] is not None}
    for key in _BUILD_CONFIG_KEYS:
        if key in overrides and overrides[key] is not None:
            merged[key] = overrides[key]
    return merged


def _execute_build(ctx: ToolContext, arguments: dict) -> tuple[bool, dict, list[TextContent] | None]:
    """Resolve and execute a firmware build. Returns (ok, payload, error_response)."""
    profile = ctx.debug_profile.get()
    stored_build = profile.get("build") if isinstance(profile.get("build"), dict) else {}
    requested_kind = (arguments.get("kind") or "auto").lower()
    configure = bool(arguments.get("configure", False))

    resolution_source = "explicit"
    if requested_kind == "auto":
        stored_kind = (stored_build.get("kind") or "").lower()
        if stored_kind and stored_kind != "auto":
            resolved = _merge_build_args(stored_build, {k: v for k, v in arguments.items() if k != "kind"})
            resolved["kind"] = stored_kind
            resolution_source = "profile"
        else:
            scan_root = arguments.get("project_root") or profile.get("project_root")
            if not scan_root:
                err = [content_error(
                    "No build configuration is saved in debug_profile and no project_root was provided for auto-detection. "
                    "Pass project_root, pass an explicit kind, or save a build config via debug_profile(action='set').",
                    code="build_not_available",
                    suggested_next_actions=["inspect_project", "debug_profile"],
                )]
                return False, {}, err
            discovery = build_mod.discover_build_candidates(scan_root)
            status = discovery["selection_status"]
            if status == "ready" and discovery["recommended"]:
                resolved = _merge_build_args(
                    discovery["recommended"]["build_args"],
                    {k: v for k, v in arguments.items() if k != "kind"},
                )
                resolution_source = "auto"
            elif status == "unavailable" and configure:
                unconfigured_cmake = [
                    c for c in discovery["candidates"]
                    if c["kind"] == "cmake" and not c.get("configured", True) and not c.get("missing_tools")
                ]
                if len(unconfigured_cmake) == 1:
                    resolved = _merge_build_args(
                        unconfigured_cmake[0]["build_args"],
                        {k: v for k, v in arguments.items() if k != "kind"},
                    )
                    resolution_source = "auto"
                else:
                    err = [content_error(
                        "No runnable firmware build configuration is available on this host. "
                        "Install the missing toolchain or call build_firmware with kind='custom' and an explicit command.",
                        code="build_not_available",
                        raw_response=discovery,
                        suggested_next_actions=["inspect_project", "build_firmware"],
                    )]
                    return False, {}, err
            elif status == "ambiguous":
                err = [content_error(
                    "Multiple runnable firmware build configurations were detected. Ask the user which one to use, "
                    "then call build_firmware with the chosen build_args (pass remember=true to save it for future builds).",
                    code="build_choice_required",
                    raw_response=discovery,
                    suggested_next_actions=["build_firmware", "debug_profile"],
                )]
                return False, {}, err
            else:
                err = [content_error(
                    "No runnable firmware build configuration is available on this host. "
                    "Install the missing toolchain or call build_firmware with kind='custom' and an explicit command.",
                    code="build_not_available",
                    raw_response=discovery,
                    suggested_next_actions=["inspect_project", "build_firmware"],
                )]
                return False, {}, err
    else:
        base = stored_build if (stored_build.get("kind") or "").lower() == requested_kind else {}
        resolved = _merge_build_args(base, arguments)
        resolved["kind"] = requested_kind

    kind = resolved["kind"]
    log_path = None
    uv4_path = resolved.get("uv4_path")
    if kind == "keil":
        uv4_path = uv4_path or build_mod.find_uv4()
        log_path = os.path.join(tempfile.gettempdir(), f"uv4_build_{ctx.session_journal.run_id}.log")

    rebuild = arguments.get("rebuild")
    if rebuild is None:
        rebuild = bool(stored_build.get("rebuild", False)) if resolution_source == "profile" else False

    timeout_sec = arguments.get("timeout_sec")
    if timeout_sec is None:
        timeout_sec = stored_build.get("timeout_sec", 600) if resolution_source == "profile" else 600

    configure_command = None
    if kind == "cmake" and configure:
        build_dir = resolved.get("build_dir")
        preset = resolved.get("preset")
        needs_configure = bool(preset) or (
            isinstance(build_dir, str)
            and bool(build_dir)
            and not os.path.isfile(os.path.join(build_dir, "CMakeCache.txt"))
        )
        if needs_configure:
            source_dir = resolved.get("source_dir") or arguments.get("project_root") or profile.get("project_root")
            configure_command = build_mod.resolve_cmake_configure_command(
                source_dir=source_dir,
                build_dir=build_dir,
                preset=preset,
            )
            cfg_result = build_mod.run_build(
                configure_command, timeout=timeout_sec, cwd=resolved.get("cwd")
            )
            if cfg_result["returncode"] != 0:
                diag = build_mod.parse_build_diagnostics(cfg_result["output"])
                payload = {
                    "kind": kind,
                    "resolution_source": resolution_source,
                    "configure_command": configure_command,
                    "command": configure_command,
                    "returncode": cfg_result["returncode"],
                    "success": False,
                    "log_tail": cfg_result["output"][-4000:],
                    **diag,
                }
                err = [content_error(
                    f"CMake configure failed (exit {cfg_result['returncode']})",
                    code="build_failed",
                    raw_response=payload,
                    suggested_next_actions=["inspect_project", "build_firmware"],
                )]
                return False, payload, err

    cmd = build_mod.resolve_build_command(
        kind,
        project=resolved.get("project"),
        build_dir=resolved.get("build_dir"),
        directory=resolved.get("directory"),
        target=resolved.get("target"),
        config=resolved.get("config"),
        rebuild=rebuild,
        uv4_path=uv4_path,
        log_path=log_path,
        command=resolved.get("command"),
        preset=resolved.get("preset"),
    )
    started_at = time.time()
    result = build_mod.run_build(
        cmd, timeout=timeout_sec, cwd=resolved.get("cwd"), log_path=log_path
    )
    success = build_mod.is_build_success(kind, result["returncode"])
    built_target = build_mod.parse_keil_built_target(result["output"]) if kind == "keil" else None
    requested_target = resolved.get("target")
    target_mismatch = bool(requested_target and built_target and requested_target != built_target)
    diag_base_dirs = [
        d for d in (
            resolved.get("cwd"),
            resolved.get("source_dir"),
            resolved.get("directory"),
            resolved.get("project"),
            resolved.get("build_dir"),
            arguments.get("project_root"),
            profile.get("project_root"),
        )
        if isinstance(d, str) and d
    ]
    diag = build_mod.parse_build_diagnostics(result["output"], base_dirs=diag_base_dirs)

    artifact_path = None
    if success and not target_mismatch:
        search_roots = [
            resolved.get("build_dir"),
            resolved.get("directory"),
            resolved.get("project"),
            resolved.get("cwd"),
            arguments.get("project_root") or profile.get("project_root"),
        ]
        artifact_path = build_mod.find_latest_artifact(
            [r for r in search_roots if r],
            modified_after=started_at,
        ) or stored_build.get("elf_path") or profile.get("elf_path")

    remembered = False
    if success and not target_mismatch and arguments.get("remember"):
        to_store = {k: v for k, v in resolved.items() if v is not None}
        if artifact_path and "elf_path" not in to_store:
            to_store["elf_path"] = artifact_path
        ctx.debug_profile.update({"build": to_store})
        remembered = True

    payload = {
        "kind": kind,
        "resolution_source": resolution_source,
        "command": cmd,
        "returncode": result["returncode"],
        "success": success,
        "log_tail": result["output"][-4000:],
        "requested_target": requested_target,
        "built_target": built_target,
        "target_mismatch": target_mismatch,
        **diag,
    }
    if configure_command:
        payload["configure_command"] = configure_command
    if artifact_path:
        payload["artifact_path"] = artifact_path
    if remembered:
        payload["remembered"] = True

    if not success:
        err = [content_error(
            f"Build failed (exit {result['returncode']})",
            code="build_failed",
            raw_response=payload,
            suggested_next_actions=["get_session"],
        )]
        return False, payload, err
    if target_mismatch:
        payload["success"] = False
        err = [content_error(
            f"Keil built target '{built_target}', not requested target '{requested_target}'.",
            code="build_target_mismatch",
            raw_response=payload,
            suggested_next_actions=["inspect_project", "build_firmware"],
        )]
        return False, payload, err
    return True, payload, None


@register(Tool(
    name="build_firmware",
    description="Builds firmware with Keil uVision (UV4), CMake, make, CMSIS-Toolbox (cbuild), "
                "PlatformIO, Cargo, or a custom command, so the AI can rebuild after a fix. "
                "When kind is omitted or 'auto', reuses debug_profile.build if saved, or "
                "auto-detects the project's build system against tools installed on this host "
                "(returning build_choice_required with candidates when multiple runnable options "
                "exist). Returns structured compiler diagnostics alongside the build log tail. "
                "Keil emits a .axf (ELF/DWARF) that the debug tools load like any .elf. "
                "Prefer flash_and_run(build=true) when you want to build, flash, and run to main in one call.",
    inputSchema={
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "enum": ["auto", "keil", "cmake", "make", "cbuild", "platformio", "cargo", "custom"],
                "description": "Toolchain to build with (defaults to 'auto': uses saved profile build or auto-detects).",
            },
            "project_root": {
                "type": "string",
                "description": "auto: project directory to scan for build files (defaults to debug_profile.project_root).",
            },
            "project": {"type": "string", "description": "keil/cbuild: path to .uvprojx/.uvproj or .csolution.yml."},
            "source_dir": {"type": "string", "description": "cmake: source directory containing CMakeLists.txt when configure=true."},
            "rebuild": {"type": "boolean", "description": "Clean/full rebuild (keil -r, cmake --clean-first, cbuild --rebuild)."},
            "configure": {
                "type": "boolean",
                "description": "cmake: run cmake configure (-S/-B or --preset) before building when CMakeCache.txt is missing.",
            },
            "uv4_path": {"type": "string", "description": "keil: path to UV4.exe (auto-detected if omitted)."},
            "build_dir": {"type": "string", "description": "cmake: the configured build directory."},
            "preset": {"type": "string", "description": "cmake: build preset name from CMakePresets.json."},
            "directory": {"type": "string", "description": "make/platformio: directory containing Makefile or platformio.ini."},
            "target": {"type": "string", "description": "Keil/CMake/make target, cbuild context, PlatformIO env, or Cargo bin."},
            "config": {"type": "string", "description": "cmake/cargo: build config, e.g. Debug/Release."},
            "command": {"type": "array", "items": {"type": "string"}, "description": "custom: full argv to run."},
            "cwd": {"type": "string", "description": "Working directory for the build."},
            "timeout_sec": {"type": "number", "description": "Max build seconds (default 600)."},
            "remember": {
                "type": "boolean",
                "description": "When true and the build succeeds, save the resolved build settings to debug_profile.build for future auto builds.",
            },
        },
    }
))
def build_firmware(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    ok, payload, err = _execute_build(ctx, arguments)
    if not ok and err is not None:
        return err
    return [content_success(payload, suggested_next_actions=["flash_firmware", "flash_and_run"])]


@register(Tool(
    name="load_symbols",
    description="Loads symbols from an ELF/AXF into the current GDB session WITHOUT flashing. "
                "Symbols are per-session, so after a fresh connect or session(action=recover) "
                "you need this (or flash(action=program)) before symbol breakpoints resolve. Falls back "
                "to the debug profile's elf_path if elf_path is omitted; use flash(action=program) or "
                "flash_and_run when you want to program target flash too.",
    inputSchema={
        "type": "object",
        "properties": {
            "elf_path": {"type": "string", "description": "Path to the ELF/AXF. Defaults to the profile elf_path."}
        }
    }
))
def load_symbols(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    elf_path = arguments.get("elf_path") or ctx.debug_profile.get().get("elf_path")
    if not elf_path:
        return [content_error(
            "No elf_path given and none in the debug profile.",
            code="missing_elf",
            suggested_next_actions=["set_debug_profile"],
        )]
    resp = ctx.gdb_client.load_symbols(elf_path)
    # Non-throwing consistency check: flag when the ELF doesn't match target flash.
    # Read-only sections only -- a writable section holds the ELF's INITIAL values
    # and always differs once the firmware has run, so including it would call
    # perfectly good symbols meaningless and advise re-flashing a healthy board.
    report = ctx.gdb_client.compare_sections_report(read_only=True)
    symbols_match = None  # None = could not check
    mismatched_sections: list[str] = []
    mismatch_reason: str | None = None
    warning_text = ""
    next_actions = ["set_breakpoint", "list_functions", "analyze_stack"]
    if report["checked"]:
        if report["mismatched"]:
            symbols_match = False
            mismatched_sections = report["mismatched"]
            warning_text = (
                "WARNING: Loaded symbols do NOT match target flash — "
                f"{len(mismatched_sections)} read-only section(s) mismatched. "
                "Values read through these symbols WILL BE MEANINGLESS. "
                "Re-flash the matching firmware (flash_firmware) or load a different ELF."
            )
            next_actions = ["flash_firmware", "verify_flash"] + next_actions
        else:
            symbols_match = True
    else:
        mismatch_reason = report.get("reason")
    message = "Symbols loaded" if symbols_match is not False else f"Symbols loaded — {warning_text}"
    data = {
        "message": message,
        "elf_path": elf_path,
        "symbols_match": symbols_match,
        "mismatched_sections": mismatched_sections,
        # Say which question was answered. Writable/RAM sections are deliberately
        # not compared -- see compare_sections_report.
        "compared_sections": report.get("scope", "read_only"),
    }
    if mismatch_reason:
        data["symbols_mismatch_reason"] = mismatch_reason
        if message == "Symbols loaded":
            message = f"Symbols loaded (unable to verify flash match: {mismatch_reason})"
            data["message"] = message
    return [content_success(
        data,
        raw_response=resp,
        suggested_next_actions=next_actions,
    )]


@register(Tool(
    name="flash_firmware",
    description="Flashes firmware to the target, then by default resets and RUNS it "
                "(Keil-style 'Load + Run'). Pass reset_run=false to flash only. "
                "ELF and Keil AXF go through GDB load and bring their own symbols. "
                "A .bin is programmed by the running server at address (default "
                "0x08000000): OpenOCD 'program <file> <address> verify', or J-Link "
                "loadbin plus verifybin. st-util cannot program a raw BIN. After a "
                "BIN program, symbols load from the symbols argument, or from the "
                "profile elf_path when that is a different file. Refuses "
                "(elf_layout_unsupported) an AXF GDB would flash incompletely; "
                "convert it with fromelf --bin and flash that .bin. Prefer flash_and_run "
                "to stop at main with decoded context, or flash(action=load_symbols) to attach without flashing.",
    inputSchema={
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Firmware to flash: .elf, .axf, or a raw .bin."},
            "address": {"type": "string", "description": "Load address for a .bin, e.g. '0x08000000' (the default). Ignored for ELF/AXF."},
            "symbols": {"type": "string", "description": "ELF/AXF to load symbols from after a BIN program. Defaults to the profile elf_path when that is a different file. Ignored for ELF/AXF."},
            "reset_run": {"type": "boolean", "description": "Reset and run after flashing (default true). False = flash only, leave halted."}
        },
        "required": ["file_path"]
    }
))
def flash_firmware(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    file_path = arguments["file_path"]
    if is_raw_bin(file_path):
        return _flash_bin(ctx, arguments, file_path)
    resp = ctx.gdb_client.load_firmware(file_path)
    data = {"message": "Firmware flashed", "file_path": file_path, "reset_run": False}
    if arguments.get("reset_run", True):
        profile = ctx.debug_profile.get()
        reset_config = profile.get("reset", {})
        resolved = resolve_reset_command(
            ctx.gdb_manager.server_type or profile.get("server_type"),
            halt=False,
            strategy=reset_config.get("strategy"),
            command=reset_config.get("command"),
        )
        resp = (resp or []) + ctx.gdb_client.reset_run(command=resolved["command"])
        data["reset_run"] = True
        data["message"] = "Firmware flashed; target reset and running"
    return [content_success(data, raw_response=resp)]


@register(Tool(
    name="flash_erase",
    description="Erases a flash range on the target (OpenOCD 'flash erase_address pad'), "
                "rounding out to the driver's erase-sector boundaries. The recovery tool for "
                "a board that will not boot: clearing a corrupt OTA journal, a stale boot "
                "descriptor, or a half-written image. Requires an explicit address AND length "
                "— there is deliberately no mass-erase default.",
    inputSchema={
        "type": "object",
        "properties": {
            "address": {"type": "string", "description": "Start address, e.g. '0x08016000'. Rounded DOWN to the erase-sector boundary."},
            "length": {"type": "integer", "description": "Bytes to erase. Rounded UP to the erase-sector boundary."},
            "sector_size_bytes": {"type": "integer", "description": "Erase-sector size of this part (e.g. 4096 on STM32L1, up to 131072 on F4). Give it and the write guard checks the padded range that is really erased; omit it and the guard can only check the range you asked for."},
            "verify": {"type": "boolean", "description": "Read back the first 64 bytes and confirm they hold this part's erased value — 0x00 on STM32L0/L1, 0xFF elsewhere, taken from the profile MCU (default true)."}
        },
        "required": ["address", "length"]
    }
))
def flash_erase(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    address = arguments["address"]
    length = int(arguments["length"])
    if length < 1:
        return [content_error("flash_erase needs a positive 'length'.", code="invalid_argument")]

    start = int(str(address), 0)
    # OpenOCD pads out to its own sector boundaries, so the range it erases can
    # be strictly larger than the one asked for — on an F4 a 256-byte request can
    # take a 128 KiB sector with it. Guarding the unpadded range would check a
    # different operation than the one that runs, so when the caller knows the
    # sector size, guard what will really be erased.
    sector = int(arguments.get("sector_size_bytes") or 0)
    if sector > 0:
        guard_start = start - (start % sector)
        guard_end = start + length - 1
        guard_end += (sector - 1) - (guard_end % sector)
        guard_length = guard_end - guard_start + 1
    else:
        guard_start, guard_length = start, length

    decision = ctx.memory_guard.evaluate_range(guard_start, guard_length)
    ctx.memory_guard.audit("flash_erase", hex(guard_start), f"{guard_length} bytes", decision)
    if decision["action"] == "blocked":
        return [content_error(
            f"Erase of {guard_length} bytes at {hex(guard_start)} blocked: {decision['reason']}",
            code="memory_write_blocked",
            raw_response=decision,
            suggested_next_actions=["set_write_policy", "get_write_audit_log"],
        )]
    if decision["action"] == "simulated":
        return [content_success(
            {"message": "Flash erase simulated (dry_run)", "address": address,
             "length": length, "guard": decision},
        )]

    resp = ctx.gdb_client.flash_erase(start, length)
    data = {
        "message": "Flash erased",
        "address": address,
        "length": length,
        "guard": decision,
        "guard_scope": (
            {"address": hex(guard_start), "length": guard_length, "sector_size_bytes": sector}
            if sector > 0 else
            "requested range only — OpenOCD pads to its own erase sectors, which may be larger; "
            "pass sector_size_bytes for a guard check of what is actually erased"
        ),
        # OpenOCD reports the range it actually erased after padding; keep its
        # own words rather than reimplementing per-family sector arithmetic.
        # A monitor command is answered by the GDB server, so its reply lands on
        # the target stream, not the console one.
        "server_output": decode_console_text(resp, types=("console", "target")) or None,
    }
    if arguments.get("verify", True):
        # An erase that "succeeded" without erasing is the same false ok this
        # server has been bitten by before, and it is cheap to check.
        checked = min(length, 64)
        readback = ctx.gdb_client.read_memory(hex(start), checked)
        contents = decode_memory_bytes(readback)
        # Erased flash is NOT 0xFF everywhere: STM32L0/L1 erase to 0x00. Assuming
        # 0xFF called every successful erase on those parts a failure — measured on
        # an L151, where OpenOCD confirmed the erase and the range read back 0x00.
        expected = erased_byte_for(ctx.debug_profile.get().get("mcu"))
        observed = _uniform_byte(contents)
        if expected is None:
            # No MCU in the profile, so accept either erased convention rather than
            # guess — and say that is what happened.
            erased = observed in (0x00, 0xFF)
            data["verify_note"] = ("no mcu in the debug profile, so either erase convention "
                                   "(0x00 on STM32L0/L1, 0xFF elsewhere) was accepted")
        else:
            erased = observed == expected
        data["verify"] = {
            "checked_bytes": checked,
            "bytes": contents,
            "expected_erased_byte": None if expected is None else f"0x{expected:02x}",
            "observed_byte": None if observed is None else f"0x{observed:02x}",
            "erased": erased,
        }
        if not contents:
            # A verification that could not run is not a verification that passed.
            # Falling through to ok:true here would be the same false ok the erase
            # check exists to prevent, with the evidence of its own failure buried
            # in the payload.
            gdb_error = find_mi_error(readback)
            return [content_error(
                f"Erase of {address} could not be verified: the read-back returned no bytes"
                + (f" ({gdb_error})" if gdb_error else "")
                + ". The erase command itself reported completion — re-read the range before "
                  "trusting it either way.",
                code="flash_erase_unverified",
                raw_response=data,
                suggested_next_actions=["read_memory", "self_check", "check_session_health"],
            )]
        if not erased:
            return [content_error(
                f"Flash at {address} still holds data after erase "
                f"(expected every byte {data['verify']['expected_erased_byte']}, "
                f"first bytes: {contents[:32]}).",
                code="flash_erase_failed",
                raw_response=data,
                suggested_next_actions=["read_memory", "self_check", "reset_target"],
            )]
    return [content_success(data, raw_response=resp)]


def _flash_bin(ctx: ToolContext, arguments: dict, file_path: str) -> list[TextContent]:
    """Program a raw BIN through the running server, then optionally load symbols."""
    try:
        address = parse_load_address(arguments.get("address"))
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]
    server_type = getattr(ctx.gdb_manager, "server_type", None)
    try:
        resp = ctx.gdb_client.load_binary(file_path, address, server_type=server_type)
    except ValueError as exc:
        return [content_error(
            str(exc),
            code="invalid_argument",
            suggested_next_actions=["start_debug_session(server_type=openocd)", "flash_firmware"],
        )]
    symbols = _bin_symbol_path(file_path, arguments, ctx.debug_profile.get())
    symbols_loaded = False
    symbols_error = None
    if symbols:
        try:
            extra = ctx.gdb_client.load_symbols(symbols)
            resp = list(resp or []) + list(extra or [])
            symbols_loaded = True
        except Exception as exc:  # noqa: BLE001 - the flash already happened; report both
            symbols_error = str(exc)[:500]
    data = {
        "message": "Firmware flashed",
        "file_path": file_path,
        "image": "bin",
        "address": f"{address:#010x}",
        "reset_run": False,
        "symbols_loaded": symbols_loaded,
    }
    if symbols:
        data["symbols_path"] = symbols
    if symbols_error:
        data["symbols_error"] = symbols_error
    if arguments.get("reset_run", True):
        profile = ctx.debug_profile.get()
        reset_config = profile.get("reset", {})
        resolved = resolve_reset_command(
            ctx.gdb_manager.server_type or profile.get("server_type"),
            halt=False,
            strategy=reset_config.get("strategy"),
            command=reset_config.get("command"),
        )
        resp = list(resp or []) + list(ctx.gdb_client.reset_run(command=resolved["command"]) or [])
        data["reset_run"] = True
        data["message"] = "Firmware flashed; target reset and running"
    if symbols_error:
        data["message"] = f"{data['message']}, but symbols did not load"
        return [content_success(
            data,
            raw_response=resp,
            suggested_next_actions=["load_symbols"],
        )]
    return [content_success(data, raw_response=resp)]


def _bin_symbol_path(file_path: str, arguments: dict, profile: dict) -> str | None:
    """ELF/AXF whose symbols should follow a BIN program, if any.

    An explicit ``symbols`` argument wins. Otherwise the profile elf is used
    when it names a different file, which is the AXF the BIN was converted from.
    """
    explicit = arguments.get("symbols")
    if explicit:
        return str(explicit)
    elf = (profile or {}).get("elf_path")
    if not elf:
        return None
    if os.path.normcase(os.path.abspath(str(elf))) == os.path.normcase(os.path.abspath(file_path)):
        return None
    return str(elf)


@register(Tool(
    name="flash_and_run",
    description="One-call bring-up: optionally build firmware first (build=true), then flash an "
                "ELF (loads symbols) or a .bin (programs it at address, default 0x08000000, "
                "then loads symbols from symbols or the profile elf_path), reset-halt, set a "
                "temporary breakpoint at an entry point (default 'main'), run to it, and return "
                "the decoded stop context. With hub_channel (or usb_location) and no session "
                "running, it starts one pinned to that probe first -- so 'flash the firmware on "
                "channel 4' is this single call, on a bench with several probes, without "
                "disconnecting any of the others.",
    inputSchema={
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to the ELF/AXF, or a raw .bin. Optional when build=true (uses built artifact_path) or debug_profile.elf_path is set.",
            },
            "build": {
                "type": "boolean",
                "description": "When true, run build_firmware first and flash the resulting artifact (aborts without flashing if build fails).",
            },
            "build_args": {
                "type": "object",
                "description": "Optional overrides forwarded to build_firmware when build=true (e.g. kind, rebuild, target, configure).",
            },
            "address": {"type": "string", "description": "Load address for a .bin (default 0x08000000). Ignored for ELF/AXF."},
            "symbols": {"type": "string", "description": "ELF/AXF whose symbols to load after a BIN program. Defaults to the profile elf_path."},
            "run_to": {"type": "string", "description": "Entry point to stop at (default 'main')."},
            "timeout_sec": {"type": "number", "description": "Max seconds to wait (default 10)."},
            "hub_channel": {"type": "integer", "description":
                "Start a session on the probe at this hub channel first, if none is running. "
                "Uses the usb_location recorded for it in the profile's hub.map. Ignored when "
                "a session is already live -- it flashes through that one."},
            "usb_location": {"type": "string", "description":
                "Same, but naming the USB position directly, e.g. '1-1.4'."},
            "mcu": {"type": "string", "description":
                "Passed through when this call starts the session; falls back to the profile."}
        }
    }
))
def flash_and_run(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    profile = ctx.debug_profile.get()
    build_payload = None
    if arguments.get("build"):
        raw_build_args = arguments.get("build_args")
        build_args = dict(raw_build_args) if isinstance(raw_build_args, dict) else {}
        report_progress("building firmware")
        ok, build_payload, build_err = _execute_build(ctx, build_args)
        if not ok and build_err is not None:
            return build_err
        profile = ctx.debug_profile.get()

    file_path = (
        arguments.get("file_path")
        or (build_payload.get("artifact_path") if isinstance(build_payload, dict) else None)
        or profile.get("elf_path")
    )
    if not file_path:
        return [content_error(
            "flash_and_run requires file_path (or set debug_profile.elf_path / build=true with a discoverable ELF/AXF artifact).",
            code="invalid_argument",
            suggested_next_actions=["inspect_project", "build_firmware"],
        )]

    # "Flash the new firmware on CH4" should be ONE call. Without this it is two --
    # start_debug_session, then flash -- and on a multi-probe bench it used to be
    # four, because the session could not say which probe it wanted and the bench
    # had to be isolated first. hub_channel pins the probe by USB position instead,
    # so nothing is disconnected and other boards keep working.
    started = None
    if (arguments.get("hub_channel") or arguments.get("usb_location")) and not _session_is_live(ctx):
        report_progress("starting debug session")
        started = _start_session_for_flash(ctx, arguments, profile)
        if started.get("error"):
            return [content_error(
                f"could not start a session on the requested probe: {started['error']}",
                code=started.get("code", "session_start_failed"),
                suggested_next_actions=["detect_probe", "start_debug_session", "hub(action=describe)"],
            )]
        profile = ctx.debug_profile.get()
    reset_config = profile.get("reset", {})
    reset = resolve_reset_command(
        ctx.gdb_manager.server_type or profile.get("server_type"),
        halt=True,
        strategy=reset_config.get("strategy"),
        command=reset_config.get("command"),
    )
    try:
        address = parse_load_address(arguments.get("address")) if is_raw_bin(file_path) else None
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]
    try:
        result = ctx.fns.flash_and_run(
            ctx.gdb_client,
            file_path=file_path,
            run_to=arguments.get("run_to", "main"),
            timeout_sec=arguments.get("timeout_sec", 10.0),
            reset_command=reset["command"],
            address=address,
            symbols=_bin_symbol_path(file_path, arguments, profile) if is_raw_bin(file_path) else None,
            server_type=ctx.gdb_manager.server_type or profile.get("server_type"),
        )
    except ValueError as exc:
        return [content_error(
            str(exc),
            code="invalid_argument",
            suggested_next_actions=["start_debug_session(server_type=openocd)", "flash_firmware"],
        )]
    if started:
        result["session"] = started
    if build_payload is not None:
        result["build"] = build_payload
    return [content_success(result, suggested_next_actions=["capture_state", "debug_until"])]


def _session_is_live(ctx: ToolContext) -> bool:
    try:
        return bool(ctx.gdb_manager is not None and ctx.gdb_manager.is_alive())
    except Exception:  # noqa: BLE001 - liveness is advisory; treat unknown as not live
        return False


def _start_session_for_flash(ctx: ToolContext, arguments: dict, profile: dict) -> dict:
    """Bring up a session pinned to the requested probe, reusing start_debug_session.

    Reusing it rather than reimplementing matters: probe selection, server_args
    inference, the probe lock, symbol autoload and the teardown-on-failure all live
    there, and a second copy would drift.

    Deliberately does NOT tear the session down if the FLASH later fails. A running
    OpenOCD is not stranded bench state the way a disconnected data line is -- it is
    the thing an agent needs in order to find out why the flash failed, and killing
    it would destroy the evidence to make the call look tidy.
    """
    import json  # noqa: PLC0415 - only needed on this path

    from .registry import REGISTRY  # noqa: PLC0415 - avoids an import cycle at module load

    payload: dict = {}
    for key in ("mcu", "server_type", "server_args", "speed_khz", "probe", "serial",
                "hub_channel", "usb_location", "session"):
        if arguments.get(key) is not None:
            payload[key] = arguments[key]
    spec = REGISTRY.get("start_debug_session")
    if spec is None:
        return {"error": "start_debug_session is not registered"}
    try:
        result = spec.handler(ctx, payload)
    except Exception as exc:  # noqa: BLE001 - reported, not swallowed
        return {"error": f"{type(exc).__name__}: {exc}"}
    decoded = json.loads(result[0].text)
    if not decoded.get("ok"):
        return {"error": (decoded.get("error") or {}).get("message", "unknown"),
                "code": (decoded.get("error") or {}).get("code", "session_start_failed")}
    data = decoded.get("data") or {}
    return {"started": True, "port": data.get("port"),
            "server_type": data.get("server_type"),
            "pinned_to": arguments.get("usb_location") or f"hub channel {arguments.get('hub_channel')}"}


@register(Tool(
    name="verify_flash",
    description="Verifies that target flash matches an ELF (GDB compare-sections). Compares "
                "read-only sections, which is what lives in flash; writable sections hold the "
                "ELF's initial RAM values and always differ once the firmware has run, so "
                "including them would fail every healthy target. Pass include_writable=true "
                "only right after a load, before the target has executed.",
    inputSchema={
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Path to the ELF to verify against."},
            "include_writable": {
                "type": "boolean",
                "description": "Also compare writable (RAM) sections. Only meaningful immediately after a load.",
            },
        },
        "required": ["file_path"]
    }
))
def verify_flash(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    include_writable = bool(arguments.get("include_writable"))
    resp = ctx.gdb_client.verify_flash(arguments["file_path"], include_writable=include_writable)
    return [content_success(
        {
            "message": "Flash verified",
            "file_path": arguments["file_path"],
            "compared_sections": "all" if include_writable else "read_only",
        },
        raw_response=resp,
    )]
