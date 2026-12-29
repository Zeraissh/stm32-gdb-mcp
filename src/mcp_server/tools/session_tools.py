"""Session tools: server/client lifecycle, probe selection, health checks, and session admin."""

from mcp.types import TextContent, Tool

from .. import gdb_manager as gdb_manager_module
from .. import renode_backend
from ..debug_freeze import apply_low_power_keepalive, inspect_low_power_debug
from ..debug_session import teardown_debug_session
from ..error_taxonomy import classify_error, refine_target_unreachable
from ..reliability import retry_call
from ..self_check import evaluate_self_check, read_dbgmcu_idcode
from ..server_metadata import server_info
from ..session_discovery import discover_start_config
from ..tool_response import content_error, content_success
from ._helpers import autoload_symbols, core_state, hub_binding, recover_current_session
from .context import ToolContext
from .registry import register


def _usb_location_for(ctx: ToolContext, arguments: dict, profile: dict) -> str | None:
    """The ``adapter usb location`` value for this session's board, or None.

    Three sources, most explicit first, because a wrong value here attaches to the
    wrong board:

    1. ``usb_location`` passed to this call.
    2. ``hub.map[<channel>].usb_location`` in the profile, selected by hub_channel,
       by the profile's hub.channel, or by the label that matches this session id --
       the same precedence hub channel selection already uses.
    3. Nothing. There is deliberately NO guess: the last port number happens to be
       the hub channel on this bench, but the prefix ("1-1.") is the hub's own
       position on the bus and cannot be derived from a channel number. Inventing
       one would either fail to open or, worse, open a different probe.
    """
    explicit = arguments.get("usb_location")
    if explicit:
        return str(explicit)

    hub_spec = profile.get("hub") or {}
    entries = hub_spec.get("map") or {}
    channel = arguments.get("hub_channel") or hub_spec.get("channel")
    if channel is None:
        for key, entry in entries.items():
            if isinstance(entry, dict) and entry.get("label") == ctx.session_id:
                channel = key
                break
    if channel is None:
        return None
    for key, entry in entries.items():
        try:
            same = int(key) == int(channel)
        except (TypeError, ValueError):
            same = str(key) == str(channel)
        if same and isinstance(entry, dict) and entry.get("usb_location"):
            return str(entry["usb_location"])
    return None


def _probe_selection(ctx: ToolContext, arguments: dict, profile: dict) -> tuple[str | None, str | None, dict | None, dict | None]:
    probe = arguments.get("probe")
    if probe:
        return probe, "argument", None, None
    probe = profile.get("probe")
    if probe:
        return probe, "profile", None, None

    detection = ctx.fns.detect_probe()
    probes = detection.get("probes") or []
    if len(probes) == 1:
        return probes[0].get("type"), "detected", probes[0], detection
    return None, None, None, detection


def _adapter_speed_khz(args: list[str]) -> int | None:
    for token in args:
        parts = token.split() if isinstance(token, str) else []
        if len(parts) == 3 and parts[:2] == ["adapter", "speed"] and parts[2].isdigit():
            return int(parts[2])
    return None


def _auto_discover(ctx: ToolContext, arguments: dict, profile: dict) -> dict | None:
    """Fill an empty profile from the project directory (see session_discovery).

    Runs only when the call could not otherwise proceed: no server_type anywhere,
    openocd with neither server_args nor an MCU to infer them from, or renode
    without a platform/server_args/MCU.
    """
    server_type = arguments.get("server_type") or profile.get("server_type")
    needs_type = not server_type
    needs_mcu = ((server_type or "openocd") == "openocd" and not arguments.get("server_args")
                 and not profile.get("server_args") and not profile.get("mcu"))
    needs_renode_cfg = (
        server_type == renode_backend.RENODE_SERVER_TYPE
        and not arguments.get("platform")
        and not arguments.get("server_args")
        and not profile.get("mcu")
    )
    if not (needs_type or needs_mcu or needs_renode_cfg):
        return None
    found = discover_start_config(profile)
    report: dict = {"project_root": found.get("project_root"), "root_source": found.get("root_source")}
    if found.get("config_path"):
        from .config_tools import load_debug_config

        load_debug_config(ctx, {"path": found["config_path"]})
        report["config_loaded"] = found["config_path"]
    updates = {k: v for k, v in found["profile_updates"].items() if not ctx.debug_profile.get().get(k)}
    if updates:
        ctx.debug_profile.update(updates)
        report["profile_set"] = updates
    if found.get("notes"):
        report["notes"] = found["notes"]
    return report


@register(Tool(
    name="start_debug_session",
    description="Starts the specified GDB Server (openocd, stlink, jlink, renode) and connects the GDB Client to it. "
                "openocd REQUIRES server_args naming the probe and target, e.g. "
                "['-f','interface/stlink.cfg','-f','target/stm32l4x.cfg'] — without them OpenOCD cannot "
                "find a config or adapter. Omitted values come from the active debug profile.",
    inputSchema={
        "type": "object",
        "properties": {
            "server_type": {"type": "string", "enum": ["openocd", "stlink", "jlink", "remote", "renode"], "description": "Type of debug server backend. 'remote' starts nothing and attaches to a GDB server already listening (Renode, QEMU, a hand-started OpenOCD): server_args=['host:port'] or ['port'], default localhost:3333. 'renode' spawns a managed headless Renode simulator using 'platform' (.resc/.repl) or the profile MCU and tears it down on stop."},
            "server_args": {"type": "array", "items": {"type": "string"}, "description": "Optional args for the server e.g. ['-f', 'interface/stlink.cfg', '-f', 'target/stm32f4x.cfg']"},
            "probe": {"type": "string", "description": "Optional OpenOCD probe type: stlink, jlink, or cmsis-dap. Falls back to the profile, then a unique detected probe."},
            "serial": {"type": "string", "description": "Probe/ST-Link serial to select a specific board (for concurrent multi-target). Auto-added as 'adapter serial <serial>'."},
            "speed_khz": {"type": "integer", "description": "OpenOCD adapter clock used when server_args are inferred (default 4000)."},
            "usb_location": {"type": "string", "description":
                "Select the probe by physical USB position, e.g. '1-1.4'. This is how to "
                "pick one of several probes that report NO serial number (most clone "
                "ST-Links), and unlike hub isolation it disconnects nobody -- two sessions "
                "can debug two boards at once. Added as 'adapter usb location <value>'. "
                "Usually you want hub_channel instead, which looks this up."},
            "hub_channel": {"type": "integer", "description":
                "Take the probe on this hub channel, using the usb_location recorded for it "
                "in the profile's hub.map. Falls back to hub.channel, then to the map entry "
                "whose label matches this session's name."},
            "platform": {"type": "string", "description":
                "Renode .resc script or .repl platform description (server_type='renode'); "
                "omit to infer a stock STM32 .repl from the debug profile MCU."},
            "firmware": {"type": "string", "description":
                "Firmware ELF path to preload into Renode (server_type='renode'); "
                "defaults to debug_profile elf_path."}
        }
    }
))
def start_debug_session(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    profile = ctx.debug_profile.get()
    discovered = _auto_discover(ctx, arguments, profile)
    if discovered is not None:
        profile = ctx.debug_profile.get()
    server_type = arguments.get("server_type") or profile.get("server_type")
    if not server_type:
        # "the profile does not define it" reads as "you set the wrong field" when
        # the truth is usually "there is no profile". A restart reloads only the
        # last YAML this session loaded; unsaved set() edits are gone (issue #39).
        detail = (
            "the active debug profile is EMPTY — when this MCP server restarts it reloads only "
            "the last YAML successfully loaded into this session, so re-apply it with "
            "debug_config(action=load) or debug_profile(action=set)"
            if not profile else
            f"the active debug profile does not define it (it holds: {sorted(profile)})"
        )
        return [content_error(
            f"server_type is required and {detail}.",
            code="missing_argument",
            suggested_next_actions=["load_debug_config", "set_debug_profile"],
            data={"auto_discovered": discovered} if discovered else None,
        )]
    server_args_source: str | None
    if "server_args" in arguments:
        configured_args = arguments["server_args"]
        server_args_source = "arguments"
    else:
        configured_args = profile.get("server_args", [])
        server_args_source = "profile" if configured_args else "arguments"
    args = list(configured_args or [])
    detected_probe = None
    inferred_args = False
    if server_type == "openocd" and not args:
        mcu = profile.get("mcu")
        probe, probe_source, detected_probe, detection = _probe_selection(ctx, arguments, profile)
        if mcu and probe:
            try:
                inferred = ctx.fns.suggest_server_args(
                    mcu,
                    probe,
                    scripts_dir=ctx.fns.find_openocd_scripts(),
                    speed_khz=arguments.get("speed_khz", 4000),
                )
            except ValueError as exc:
                return [content_error(
                    f"Could not infer openocd server_args from debug profile: {exc}",
                    code="invalid_target_config",
                    suggested_next_actions=["set_debug_profile", "load_debug_config", "suggest_server_args"],
                )]
            args = list(inferred["server_args"])
            server_args_source = probe_source
            inferred_args = True
        else:
            if detection and detection.get("count", 0) > 1:
                # Naming only "select one" sent agents off to read the skill docs to
                # work out HOW -- and on a hub bench the practical answer is to
                # isolate, which this message never mentioned. Spell out both routes
                # so the next step is a tool call, not a documentation round trip.
                count = detection.get("count", 0)
                serials = [p.get("serial") for p in detection.get("probes", []) if p.get("serial")]
                by_serial = (f' Serials seen: {serials}; set one with '
                             f'debug_profile(action=set, serial="...").' if serials else
                             " None of them reports a serial number, so they can only be told apart "
                             "by USB port -- isolation is the practical route here.")
                return [content_error(
                    f"{count} debug probes are connected and none was chosen automatically."
                    f"{by_serial} Best route: pin the one you want by USB position, which needs "
                    "no serial and disconnects nobody -- pass server_args containing "
                    '-c "adapter usb location <bus>-<port>", e.g. 1-1.4 for hub channel 4 '
                    "(the last port number is the hub channel). Two sessions can then debug two "
                    "boards at once. Failing that, isolate: "
                    'hub(action=data, state="on", channel=N, exclusive=true, confirm=true) leaves '
                    "one probe enumerated -- but it takes every OTHER board off the USB bus, and "
                    'putting them back needs hub(action=data, state="on", channel=M, confirm=true) '
                    "(confirm is required: data_on is a mutating action under the default guard).",
                    code="multiple_probes",
                    raw_response=detection,
                    suggested_next_actions=[
                        'start_debug_session(server_args=[..., "-c", "adapter usb location 1-1.N"])',
                        'hub(action=data, state="on", channel=N, exclusive=true, confirm=true)',
                        "debug_profile(action=set, serial=...)",
                    ],
                )]
            missing = [field for field, value in (("mcu", mcu), ("probe", probe)) if not value]
            return [content_error(
                "openocd requires server_args naming the probe interface and target, e.g. "
                "['-f','interface/stlink.cfg','-f','target/stm32l4x.cfg']. Pass server_args, "
                f"or set debug profile fields first (missing: {', '.join(missing)}).",
                code="invalid_target_config",
                suggested_next_actions=["set_debug_profile", "load_debug_config", "suggest_server_args"],
                data={"auto_discovered": discovered} if discovered else None,
            )]
    if server_type == "openocd":
        # Concurrency: a named session gets a distinct gdb_port, and a per-board
        # probe is selected by 'serial', so multiple OpenOCD instances coexist.
        _argstr = " ".join(a for a in args if isinstance(a, str))
        if ctx.sess.id != "default" and "gdb_port" not in _argstr:
            args += ["-c", f"gdb_port {ctx.sess.gdb_port}"]
            # We never use OpenOCD's telnet/tcl ports; disable them so a second
            # instance doesn't collide on the default 4444/6666.
            if "telnet_port" not in _argstr:
                args += ["-c", "telnet_port disabled"]
            if "tcl_port" not in _argstr:
                args += ["-c", "tcl_port disabled"]
        serial = (
            arguments.get("serial")
            or profile.get("serial")
            or (detected_probe or {}).get("serial")
            or getattr(ctx.sess, "serial", None)
        )
        if serial and "adapter serial" not in _argstr:
            args += ["-c", f"adapter serial {serial}"]
            ctx.sess.serial = serial
        # The serial-less case, which is most clone ST-Links: OpenOCD can select a
        # probe by physical USB position instead, and that needs nobody
        # disconnected. Verified on this bench -- two instances pinned to different
        # locations coexist, and the last port number is the hub channel
        # (CH1->1-1.1, CH3->1-1.3, CH4->1-1.4, correlated by cutting each channel's
        # data line and seeing which location vanished).
        #
        # Isolation (hub exclusive=true) was only ever a workaround for this server
        # not telling OpenOCD which probe to take: it drops every OTHER board off
        # the USB bus, bypasses the hub guard and the audit trail, and has to be
        # undone afterwards.
        location = _usb_location_for(ctx, arguments, profile)
        if location and "adapter usb location" not in _argstr:
            args += ["-c", f"adapter usb location {location}"]
    elif server_type == "jlink" and ctx.sess.id != "default" and getattr(ctx.sess, "gdb_port", None):
        lower_tokens = [a.lower() for a in args if isinstance(a, str)]
        if "-port" not in lower_tokens:
            args += ["-port", str(ctx.sess.gdb_port)]
        if "-swoport" not in lower_tokens:
            args += ["-swoport", str(ctx.sess.gdb_port + 1)]
        if "-telnetport" not in lower_tokens:
            args += ["-telnetport", str(ctx.sess.gdb_port + 2)]
    elif server_type == "stlink" and ctx.sess.id != "default" and getattr(ctx.sess, "gdb_port", None):
        if not any(a in ("-p", "--port", "--port-number") for a in args if isinstance(a, str)):
            args += ["-p", str(ctx.sess.gdb_port)]
    elif server_type == gdb_manager_module.REMOTE_SERVER_TYPE:
        # Nothing is spawned, so the only things to get wrong are the endpoint's
        # spelling and its host. Say so here rather than as a connect failure.
        try:
            remote_host, _remote_port = gdb_manager_module.parse_remote_endpoint(args)
        except ValueError as exc:
            return [content_error(
                str(exc), code="invalid_argument",
                suggested_next_actions=['session(action=start, server_type="remote", server_args=["localhost:3333"])'],
            )]
        if not gdb_manager_module.is_local_host(remote_host):
            return [content_error(
                f"server_type='remote' currently attaches to localhost only, got host {remote_host!r}. "
                "Forward the remote GDB port to this machine (e.g. ssh -L 3333:<host>:3333) and pass "
                "server_args=['localhost:3333'].",
                code="invalid_argument",
                suggested_next_actions=['session(action=start, server_type="remote", server_args=["localhost:3333"])'],
            )]
    elif server_type == renode_backend.RENODE_SERVER_TYPE:
        try:
            renode_spec = renode_backend.parse_renode_args(
                args,
                platform=arguments.get("platform"),
                firmware=arguments.get("firmware") or profile.get("elf_path"),
                mcu=profile.get("mcu"),
            )
            renode_backend.resolve_platform_for_mcu(renode_spec["mcu"], platform=renode_spec["platform"])
        except ValueError as exc:
            return [content_error(
                str(exc),
                code="invalid_argument",
                suggested_next_actions=[
                    'debug_profile(action=set, mcu="STM32F407VG", elf_path="...")',
                    'session(action=start, server_type="renode", platform="@platforms/cpus/stm32f4.repl")',
                ],
                data={"auto_discovered": discovered} if discovered else None,
            )]
        if not renode_backend.find_renode(renode_spec["renode_bin"]):
            return [content_error(
                renode_backend.renode_missing_message(),
                code="tool_missing",
                suggested_next_actions=[
                    "run stm32-gdb-mcp-check-env",
                    f"install Renode from {renode_backend.RENODE_DOWNLOAD_URL}",
                ],
            )]
        # Materialize explicit platform/firmware/mcu into args so gdb_manager.start()
        # and session(action=recover) receive a self-contained argument list.
        normalized_args = list(args)
        if renode_spec["platform"] and not any(t in ("--platform", "-p") for t in normalized_args):
            if not any(
                isinstance(t, str) and (t.startswith("@") or t.lower().endswith((".resc", ".repl")))
                for t in normalized_args
            ):
                normalized_args += ["--platform", str(renode_spec["platform"])]
        if renode_spec["firmware"] and not any(t in ("--firmware", "--elf") for t in normalized_args):
            if not any(isinstance(t, str) and t.lower().endswith(".elf") for t in normalized_args):
                normalized_args += ["--firmware", str(renode_spec["firmware"])]
        if renode_spec["mcu"] and "--mcu" not in normalized_args:
            normalized_args += ["--mcu", str(renode_spec["mcu"])]
        args = normalized_args

    explicit_port = _explicit_port_from_args(server_type, args)
    if explicit_port is not None:
        conflict = _conflicting_session_on_port(ctx, explicit_port)
        if conflict is not None:
            return [content_error(
                f"Port {explicit_port} is already allocated to session '{conflict}'; "
                f"refusing to start session '{ctx.sess.id}' on another session's GDB port. "
                "Omit gdb_port/-port to use this session's own port, or choose a free port.",
                code="port_in_use",
                suggested_next_actions=["list_sessions", "close_session"],
            )]
    # A previous session may not have fully released the probe/port yet, so the
    # restart can transiently fail with "open failed". retry_call backs off and
    # retries those, so stop -> start (and CI loops) work without a manual restart.
    if ctx.gdb_manager.is_alive():
        try:
            ctx.gdb_client.stop_gdb()
        except Exception:
            pass
        # An adopted server is not ours to tear down here. stop() without
        # stop_adopted would forget it, and the start below may then refuse the
        # port — leaving no handle for stop_adopted. A spawned server is stopped
        # so the restart can bind.
        if not getattr(ctx.gdb_manager, "adopted", False):
            ctx.gdb_manager.stop()
    # A concrete configuration must actually be started. Adopting a server that
    # is already listening would drop it: explicit server_args (issue #47), and
    # likewise args from the debug profile or inferred from the MCU and probe
    # (issue #77). The wording is carried on the manager rather than as a
    # start() argument so test doubles that only accept (server_type, args,
    # adopt) keep working.
    refuse_reason = _adopt_refuse_reason(arguments, server_args_source, inferred_args)
    adopt = refuse_reason is None
    _arm_start_attempts(ctx.gdb_manager, refuse_reason)
    try:
        port = retry_call(
            lambda: ctx.gdb_manager.start(server_type, args, adopt=adopt),
            attempts=3, backoff_base=0.8,
        )
        ctx.gdb_client.start_gdb()
        resp = ctx.gdb_client.connect("localhost", port)
    except Exception as exc:
        server_log = ctx.gdb_manager.get_logs() if hasattr(ctx.gdb_manager, "get_logs") else ""
        classification = classify_error(f"{exc}\n{server_log}")
        # The probe's measured VTREF is right there in the log — use it instead of
        # advising a power check the same payload disproves (issue #35).
        classification = refine_target_unreachable(classification, str(server_log))
        try:
            ctx.gdb_client.stop_gdb()
        except Exception:
            pass
        # Same as the pre-start stop: a failed attempt must not forget an
        # adopted server it refused to replace. A server this attempt spawned
        # was already stopped inside start(), and stop() here is idempotent.
        if not getattr(ctx.gdb_manager, "adopted", False):
            try:
                ctx.gdb_manager.stop()
            except Exception:
                pass
        message = str(exc)[-1000:]
        if classification.get("hint"):
            message = f"{message} — {classification['hint']}"
        # Confirm the teardown instead of assuming it: a server that outlives a
        # failed start is what the next retry would otherwise run into (issue #47).
        # start() tears down its own failed spawn, so the port comes from the
        # manager's record of what it last stopped, never from an adopted server.
        spawned_port = getattr(ctx.gdb_manager, "last_stopped_port", None)
        server_still_listening = bool(spawned_port) and gdb_manager_module._port_accepts(spawned_port)
        if server_still_listening:
            message = (
                f"{message} — The GDB server this attempt started is still listening on port "
                f"{spawned_port} after teardown; a retry on this port will be refused until it exits."
            )
        return [content_error(
            message,
            code=classification["code"],
            raw_response={
                "attempted": {
                    "backend": server_type,
                    "server_args": args,
                    "speed_khz": _adapter_speed_khz(args),
                },
                "server_log": server_log[-4000:],
                "retryable": classification["retryable"],
                "server_still_listening": server_still_listening,
            },
            suggested_next_actions=classification["suggested_next_actions"],
        )]
    finally:
        _disarm_start_attempts(ctx.gdb_manager)
    ctx.last_session["server_type"] = server_type
    ctx.last_session["server_args"] = args
    symbols = autoload_symbols(ctx.sess)
    adopted = bool(getattr(ctx.gdb_manager, "adopted", False))
    data = {
        "message": "Debug session started",
        "server_type": server_type,
        "port": port,
        "symbols_loaded": symbols,
        "server_args_source": server_args_source,
        "detected_probe": detected_probe,
        "adopted_server": adopted,
    }
    if server_type == renode_backend.RENODE_SERVER_TYPE and getattr(ctx.gdb_manager, "monitor_port", None):
        data["monitor_port"] = ctx.gdb_manager.monitor_port
    if discovered:
        data["auto_discovered"] = discovered
    if ctx.debug_profile.get().get("low_power_debug"):
        data["low_power_debug"] = apply_low_power_keepalive(
            ctx.debug_profile.get().get("mcu"), ctx.gdb_client,
        )
    if adopted:
        # Never let this pass silently: the server we attached to was configured by
        # someone else and may be pointed at a different board, so the requested
        # server_args had no effect. self_check is what proves which device is
        # actually on the other end.
        data["message"] = (
            f"Attached to a GDB server already listening on port {port}; it was not started "
            "by this session, so the requested server_args did not apply. stop_debug_session "
            "leaves it running unless stop_adopted=true, which sends OpenOCD shutdown on its "
            "telnet/tcl port. Run self_check to confirm which device it serves."
        )
    return [content_success(
        data,
        raw_response=resp,
        suggested_next_actions=["self_check"] if adopted else None,
    )]


@register(Tool(
    name="simulate_renode",
    description="Sends a Monitor command to the active managed Renode simulator (server_type='renode') "
                "for hardware stimulus, clock control, or fault injection, e.g. 'start', 'pause', "
                "'sysbus.gpioPortA OnGPIO 0 true', or 'sysbus WriteDoubleWord 0x40023800 0x0'.",
    inputSchema={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Renode Monitor command to execute, e.g. 'start', 'sysbus.gpioPortA OnGPIO 0 true', or 'sysbus WriteDoubleWord 0x20000000 0x1'.",
            },
            "timeout_sec": {
                "type": "number",
                "description": "Monitor command timeout in seconds (default 10).",
            },
        },
        "required": ["command"],
    },
))
def simulate_renode(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    command = arguments.get("command")
    if not isinstance(command, str) or not command.strip():
        return [content_error(
            "'command' must be a non-empty Renode Monitor command string.",
            code="invalid_argument",
            suggested_next_actions=['session(action=simulate, command="start")'],
        )]
    if (
        getattr(ctx.gdb_manager, "server_type", None) != renode_backend.RENODE_SERVER_TYPE
        or not ctx.gdb_manager.is_alive()
        or not hasattr(ctx.gdb_manager, "monitor")
    ):
        return [content_error(
            "session(action=simulate) requires an active managed Renode session (server_type='renode').",
            code="invalid_session_state",
            suggested_next_actions=['session(action=start, server_type="renode")'],
        )]
    timeout_raw = arguments.get("timeout_sec", 10.0)
    try:
        timeout_sec = float(timeout_raw)
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
    except (TypeError, ValueError):
        return [content_error(
            f"'timeout_sec' must be a positive number, got {timeout_raw!r}.",
            code="invalid_argument",
        )]
    try:
        output = ctx.gdb_manager.monitor(command.strip(), timeout=timeout_sec)
    except Exception as exc:
        return [content_error(
            f"Renode monitor command failed: {exc}",
            code="simulator_error",
            suggested_next_actions=["session_diagnostics(what=server_logs)", "session(action=recover)"],
        )]
    return [content_success({
        "command": command.strip(),
        "output": output,
        "monitor_port": getattr(ctx.gdb_manager, "monitor_port", None),
    })]


@register(Tool(
    name="stop_debug_session",
    description="Stops the GDB client/server, variable tracking, and all active RTT/SWO/UART readers. "
                "An adopted server (one this session attached to but did not spawn) is left running "
                "unless stop_adopted=true, which asks OpenOCD to exit via its telnet/tcl port and "
                "checks that the gdb port closed. Never hard-kills the process.",
    inputSchema={
        "type": "object",
        "properties": {
            "stop_adopted": {
                "type": "boolean",
                "description": "Also shut down a GDB server this session adopted rather than spawned. "
                               "Sends OpenOCD 'shutdown' on that server's TCL or telnet port, then "
                               "checks the gdb port is free. Default false: the adopted server is left running.",
            },
        },
    }
))
def stop_debug_session(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    stop_adopted = _optional_bool(arguments, "stop_adopted")
    if stop_adopted is None:
        return [_bad_bool("stop_adopted", arguments.get("stop_adopted"))]
    teardown_debug_session(ctx.sess, stop_adopted=stop_adopted)
    return [_stop_result_content(
        getattr(ctx.gdb_manager, "last_stop_result", None),
        stop_adopted,
        {"message": "Debug session stopped"},
    )]


@register(Tool(
    name="self_check",
    description="Validates the SWD/GDB link right after session(action=start): reads CPUID and "
                "DBGMCU IDCODE and checks byte order, that a real Cortex-M is present, and that "
                "the device matches the expected family (from the profile MCU or 'expected_family'). "
                "Run this first to catch endianness/config faults before trusting capture_state or "
                "memory reads. Halts the core first (identity reads are unreliable while running); "
                "pass halt=false to skip.",
    inputSchema={
        "type": "object",
        "properties": {
            "expected_family": {"type": "string", "description": "Expected MCU/family, e.g. 'STM32L431'. Defaults to the profile MCU."},
            "halt": {"type": "boolean", "description": "Halt the core before reading (default true)."}
        }
    }
))
def self_check(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    # Identity registers can't be read reliably while the core is running, so halt
    # first (a self_check is a deliberate diagnostic). Pass halt=false to skip.
    halted = False
    if arguments.get("halt", True):
        try:
            ctx.gdb_client.halt_execution()
            halted = True
        except Exception:
            pass
    expected = arguments.get("expected_family") or ctx.debug_profile.get().get("mcu")
    cpuid = ctx.gdb_client.read_word(0xE000ED00)
    # Family (argument, else profile MCU) picks the DBGMCU base. CPUID is the
    # fallback when that string is missing or not a known STM32 series — H7 is
    # not at the F4-era 0xE0042000, and neither are F0/G0/L0 or L5/U5.
    dbgmcu_idcode, idcode_address = read_dbgmcu_idcode(
        ctx.gdb_client.read_word, expected_family=expected, cpuid=cpuid,
    )
    result = evaluate_self_check(
        cpuid, dbgmcu_idcode, expected_family=expected, idcode_address=idcode_address,
    )
    if dbgmcu_idcode != 0:
        # Advisory DBGMCU_CR low-power keep-alive probe on real hardware (skip
        # when IDCODE is 0, e.g. Renode or DBGMCU-gated chips). Never fails ok.
        try:
            lp = inspect_low_power_debug(
                expected or result.get("device"), ctx.gdb_client.read_word,
            )
            if lp is not None:
                result["low_power_debug"] = lp
        except Exception:  # noqa: BLE001 - advisory probe must never break self_check
            pass
    result["halted_for_check"] = halted
    # self_check is the mandated first call after connecting, so this is the one
    # place the running build's identity reaches the transcript unprompted --
    # before anyone thinks to ask which server they are actually talking to.
    result["server"] = server_info()
    next_actions = [] if result["ok"] else ["check_session_health", "start_debug_session"]
    return [content_success(result, suggested_next_actions=next_actions)]


@register(Tool(
    name="detect_probe",
    description="Lists physical ST-Link, J-Link, and CMSIS-DAP probes currently connected over USB. "
                "Preserves serial numbers so multiple identical probes are never silently collapsed. "
                "Call this before session(action=start); use serial(action=ports) for UART/COM ports.",
    inputSchema={"type": "object", "properties": {}}
))
def detect_probe(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    detected = ctx.fns.detect_probe()
    if detected.get("error"):
        return [content_error(
            f"Could not enumerate host USB debug probes: {detected['error']}",
            code="probe_detection_failed",
            raw_response=detected,
            suggested_next_actions=["set_debug_profile", "suggest_server_args"],
        )]
    actions = ["suggest_server_args", "start_debug_session"] if detected.get("count") == 1 else []
    return [content_success(detected, suggested_next_actions=actions)]


@register(Tool(
    name="suggest_server_args",
    description="Returns the correct OpenOCD server_args for an MCU family + probe (e.g. "
                "STM32L431 + stlink -> ['-f','interface/stlink.cfg','-f','target/stm32l4x.cfg']) "
                "and validates the config files exist in OpenOCD's bundled scripts dir. Call "
                "this to get session(action=start) args — do NOT search the disk for .cfg files.",
    inputSchema={
        "type": "object",
        "properties": {
            "mcu": {"type": "string", "description": "MCU or family, e.g. 'STM32L431' or 'STM32F4'."},
            "probe": {"type": "string", "description": "Optional. Debug probe: stlink, jlink, or cmsis-dap. If omitted, uses debug profile probe."},
            "speed_khz": {"type": "integer", "description": "Adapter clock in kHz (default 4000; 0 keeps the config default)."}
        },
        "required": ["mcu"]
    }
))
def suggest_server_args(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    scripts_dir = ctx.fns.find_openocd_scripts()
    profile = ctx.debug_profile.get()
    probe, probe_source, detected_probe, detection = _probe_selection(ctx, arguments, profile)
    if not probe:
        if detection and detection.get("count", 0) > 1:
            return [content_error(
                "Multiple debug probes are connected. Pass probe explicitly or select one in the debug profile.",
                code="multiple_probes",
                raw_response=detection,
                suggested_next_actions=["detect_probe", "set_debug_profile", "suggest_server_args"],
            )]
        return [content_error(
            "Missing required argument: 'probe'. Provide it directly, or set debug profile probe "
            "first, or connect exactly one supported probe. Known probes: stlink, jlink, cmsis-dap.",
            code="missing_argument",
            raw_response=detection,
            suggested_next_actions=["set_debug_profile", "load_debug_config", "suggest_server_args"],
        )]
    result = ctx.fns.suggest_server_args(
        arguments["mcu"],
        probe,
        scripts_dir=scripts_dir,
        speed_khz=arguments.get("speed_khz", 4000),
    )
    result["probe"] = probe
    result["probe_source"] = probe_source
    if detected_probe:
        result["detected_probe"] = detected_probe
    return [content_success(result, suggested_next_actions=["start_debug_session", "self_check"])]


@register(Tool(
    name="set_adapter_speed",
    description="Sets the SWD/JTAG adapter clock (kHz) at runtime. The default ST-Link "
                "speed is only ~480 kHz; raising it (e.g. 4000) speeds up flashing and "
                "memory reads ~8x. Lower it if reads/flash become unreliable.",
    inputSchema={
        "type": "object",
        "properties": {
            "khz": {"type": "integer", "description": "Adapter clock in kHz, e.g. 4000."}
        },
        "required": ["khz"]
    }
))
def set_adapter_speed(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    resp = ctx.gdb_client.set_adapter_speed(arguments["khz"])
    return [content_success({"message": "Adapter speed set", "khz": arguments["khz"]}, raw_response=resp)]


@register(Tool(
    name="recover_session",
    description="Recovers a dropped or wedged session: cleanly tears down the GDB client and "
                "server, then restarts the server (with retry/backoff for a busy probe) using "
                "the last session(action=start) arguments and reconnects. Use after a "
                "probe_unavailable or connection_lost error. When a programmable USB hub is "
                "configured (debug_profile hub.channel), a retry that cannot fix the probe "
                "escalates to toggling its USB data lines and then power-cycling the port -- "
                "the only in-band cure for a wedged endpoint. Any hub action taken is reported "
                "in recovery_steps.",
    inputSchema={
        "type": "object",
        "properties": {
            "escalate": {
                "type": "boolean",
                "description": "Allow hub data-line/power escalation when a plain retry fails (default true).",
            },
            "deep": {
                "type": "boolean",
                "description": "Add a long (2 s) power-off rung to drain bulk capacitance.",
            },
        },
    }
))
def recover_session(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    if not ctx.last_session.get("server_type"):
        return [content_error(
            "No prior session to recover; call start_debug_session first.",
            code="no_session",
            suggested_next_actions=["start_debug_session"],
        )]
    binding = hub_binding(ctx) if arguments.get("escalate", True) else None
    hub, channel = binding if binding else (None, None)
    recovered = recover_current_session(
        ctx.gdb_client, ctx.gdb_manager, ctx.last_session, ctx.sess,
        hub=hub, channel=channel,
        escalate=arguments.get("escalate", True),
        deep=bool(arguments.get("deep")),
    )
    data = {
        "message": recovered["message"],
        "server_type": recovered["server_type"],
        "port": recovered["port"],
        "symbols_loaded": recovered["symbols_loaded"],
    }
    if "recovery_steps" in recovered:
        data["recovery_steps"] = recovered["recovery_steps"]
    return [content_success(
        data,
        raw_response=recovered["raw_response"],
        suggested_next_actions=["self_check", "check_session_health"],
    )]


@register(Tool(
    name="check_session_health",
    description="Reports whether the GDB client, GDB server process, and target are still "
                "alive and responsive. With reconnect=true, attempts to restart the GDB "
                "client and reconnect to the running server. Use this on long autonomous "
                "runs to detect a dropped session before it derails debugging.",
    inputSchema={
        "type": "object",
        "properties": {
            "reconnect": {"type": "boolean", "description": "If true, try to reconnect the GDB client to the running server."}
        }
    }
))
def check_session_health(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    liveness = gdb_manager_module.server_liveness(ctx.gdb_manager)
    reconnected = False
    if arguments.get("reconnect") and liveness["server_alive"] and ctx.gdb_manager.port:
        ctx.gdb_client.start_gdb()
        ctx.gdb_client.connect("localhost", ctx.gdb_manager.port)
        reconnected = True
    state = core_state(ctx.gdb_client)
    responsive, identity = _target_evidence(ctx.gdb_client, state)
    health = {
        "gdb_alive": ctx.gdb_client.is_alive(),
        "server_alive": liveness["server_alive"],
        "server_port_listening": liveness["server_port_listening"],
        "server_liveness_mismatch": liveness["server_liveness_mismatch"],
        "target_responsive": responsive,
        "server_type": ctx.gdb_manager.server_type,
        "port": ctx.gdb_manager.port,
        "reconnected": reconnected,
    }
    if identity:
        health["identity"] = identity
    hub_state = _hub_health(ctx)
    if hub_state:
        health["hub"] = hub_state

    if responsive:
        next_actions = []
    elif state == "running":
        # A running core is not a broken link. Sending an agent to recover_session
        # here would tear down a perfectly good session.
        next_actions = ["halt_execution", "self_check"]
    else:
        # recover_session first: with a live server, a re-enumerated probe is the
        # usual cause and restarting the whole session is the heavier remedy.
        next_actions = ["self_check", "recover_session", "start_debug_session",
                        "get_gdb_server_logs"]
    return [content_success(health, suggested_next_actions=next_actions, core_state=state)]


def _target_evidence(gdb_client, state: str | None) -> tuple[bool, dict | None]:
    """Is the target really answering? Judge by evidence, not by "no exception".

    ``probe_target`` only asked whether GDB answered at all, which it does from
    its own state even when the link underneath is dead. Measured on hardware
    after a hub power cycle dropped the probe: it reported responsive=true while
    every memory read returned 0x00000000 and self_check reported
    cpuid=0x00000000. A health check that says "healthy" about a dead link is
    worse than one that says nothing.

    So read CPUID and apply the same signature test self_check uses: a real
    Cortex-M has implementer 0x41 and the architecture constant 0xF. All-zero,
    all-ones, or byte-swapped reads all fail it.

    A RUNNING core also reads back zeros here (measured), which is not evidence
    of a dead link -- but it is not evidence of a live one either. That case is
    reported as unverified with the fix being ``halt_execution``, not
    ``recover_session``: two very different failures should not look the same.
    """
    try:
        cpuid = gdb_client.read_word(0xE000ED00)
    except Exception as exc:  # noqa: BLE001 - an unanswered read IS the answer
        return False, {"cpuid": None, "verified": False,
                       "reason": f"CPUID read failed: {exc}"[:200]}

    implementer = (cpuid >> 24) & 0xFF
    constant = (cpuid >> 16) & 0xF
    ok = implementer == 0x41 and constant == 0xF
    evidence: dict = {"cpuid": f"0x{cpuid:08x}", "verified": ok}
    if ok:
        return True, evidence

    if state == "running":
        evidence["reason"] = (
            f"Identity could not be verified because the core is RUNNING: reads returned "
            f"0x{cpuid:08x}. This is expected while running and is NOT evidence of a dead link. "
            f"Halt the core to check the link for real."
        )
    else:
        evidence["reason"] = (
            f"CPUID 0x{cpuid:08x} is not a Cortex-M signature (implementer 0x{implementer:02x}, "
            f"expected 0x41). The link answered but the answer is not the target -- the probe "
            f"has most likely re-enumerated, and every read is returning meaningless data."
        )
    return False, evidence


def _hub_health(ctx: ToolContext) -> dict | None:
    """One ~13 ms hub snapshot for this session's port. Costs no target traffic.

    An unresponsive target and a port reading 0 mV are the same story told twice;
    seeing both at once is what turns "the link died" into "the board lost power".
    """
    binding = hub_binding(ctx)
    if binding is None:
        return None
    manager, channel = binding
    try:
        described = manager.describe()
    except Exception:  # noqa: BLE001 - health must never fail because of the hub
        return None
    for port in described.get("ports", []):
        if port.get("channel") == channel:
            return dict(port)
    return {"channel": channel}


@register(Tool(
    name="get_gdb_events",
    description="Polls GDB for any asynchronous events (like hitting a breakpoint) or stdout messages.",
    inputSchema={"type": "object", "properties": {}}
))
def get_gdb_events(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    resp = ctx.gdb_client.get_responses()
    return [content_success({"events": resp, "message": "GDB events read" if resp else "No new events"})]


@register(Tool(
    name="get_gdb_server_logs",
    description="Returns recent logs captured from the active GDB server process.",
    inputSchema={"type": "object", "properties": {}}
))
def get_gdb_server_logs(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    logs = ctx.gdb_manager.get_logs()
    return [content_success({"logs": logs, "message": "GDB server logs captured" if logs else "No GDB server logs captured"})]


@register(Tool(
    name="list_sessions",
    description="Lists all debug target sessions (the 'default' one plus any named) with "
                "their liveness and port. To debug MULTIPLE boards at once, pass a 'session' "
                "argument (any string) to any tool — e.g. session(action=start, session='rackA', "
                "...) — and each gets fully isolated state.",
    inputSchema={"type": "object", "properties": {}}
))
def list_sessions(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    default = ctx.default_session()
    default_row = {
        "session": "default",
        **gdb_manager_module.server_liveness(default.gdb_manager),
        "gdb_alive": default.gdb_client.is_alive(),
        "server_type": default.gdb_manager.server_type,
        "port": default.gdb_manager.port,
    }
    return [content_success({"sessions": [default_row] + ctx.session_manager.list()})]


@register(Tool(
    name="close_session",
    description="Closes a named debug session, tearing down its GDB client and server. "
                "An adopted server is left running unless stop_adopted=true, which shuts it "
                "down over its telnet/tcl port. The session stays open if that shutdown "
                "does not free the port, so it can be retried.",
    inputSchema={
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "description": "Name of the session to close, e.g. 'rackA'."},
            "stop_adopted": {
                "type": "boolean",
                "description": "Also shut down a GDB server this session adopted rather than spawned. "
                               "Default false: the adopted server is left running.",
            },
        },
        "required": ["session_id"]
    }
))
def close_session(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    stop_adopted = _optional_bool(arguments, "stop_adopted")
    if stop_adopted is None:
        return [_bad_bool("stop_adopted", arguments.get("stop_adopted"))]
    sid = arguments["session_id"]
    if sid == "default":
        default = ctx.default_session()
        try:
            default.gdb_client.stop_gdb()
        except Exception:
            pass
        _stop_server(default.gdb_manager, stop_adopted)
        return [_stop_result_content(
            getattr(default.gdb_manager, "last_stop_result", None),
            stop_adopted,
            {"message": "Default session stopped", "session_id": "default"},
        )]
    session = ctx.session_manager.sessions.get(sid)
    if session is None:
        return [content_success({
            "message": "No such session", "closed": False, "session_id": sid,
        })]
    # Captured before close(): teardown stops the manager again and would
    # overwrite last_stop_result with the second, empty stop.
    stop_result = None
    if stop_adopted:
        # Shut the server down before dropping the session. A failed shutdown
        # leaves the session in place so the caller can retry; closing it first
        # would forget the only handle we have on that server.
        try:
            session.gdb_client.stop_gdb()
        except Exception:
            pass
        _stop_server(session.gdb_manager, True)
        stop_result = getattr(session.gdb_manager, "last_stop_result", None) or {}
        if stop_result.get("was_adopted") and stop_result.get("port_free") is False:
            return [_stop_result_content(stop_result, True, {
                "message": "Session not closed; the adopted server is still listening",
                "closed": False,
                "session_id": sid,
            })]
    closed = ctx.session_manager.close(sid)
    data = {
        "message": "Session closed" if closed else "No such session",
        "closed": closed,
        "session_id": sid,
    }
    if stop_adopted:
        return [_stop_result_content(stop_result, True, data)]
    return [content_success(data)]


def _optional_bool(arguments: dict, name: str) -> bool | None:
    """The flag, or None when the caller passed a non-boolean.

    Missing means False. Strings are not coerced: bool(\"false\") is True, and
    this flag shuts a server down.
    """
    if name not in arguments:
        return False
    value = arguments[name]
    if isinstance(value, bool):
        return value
    return None


def _bad_bool(name: str, value) -> TextContent:
    return content_error(
        f"{name} must be a boolean, got {type(value).__name__} {value!r}. It is not "
        "coerced: bool(\"false\") is True, which would shut down a server the caller "
        "asked to leave running.",
        code="invalid_argument",
    )


def _adopt_refuse_reason(arguments: dict, server_args_source: str | None,
                         inferred: bool = False) -> str | None:
    """Why adopting must be refused, or None when there is nothing concrete to drop.

    ``"explicit"`` keeps the historical port_in_use wording. Profile and inferred
    args are the same kind of configuration and get their own wording (issue #77).
    """
    if "server_args" in arguments:
        return "explicit"
    if inferred:
        return "server_args inferred from the MCU and probe"
    if server_args_source == "profile":
        return "debug-profile server_args"
    return None


def _explicit_port_from_args(server_type: str, args: list[str]) -> int | None:
    """Return the GDB port explicitly named in ``args``, or None if absent."""
    stype = (server_type or "").lower()
    if stype == "openocd":
        for token in args or []:
            if isinstance(token, str) and "gdb_port" in token:
                parts = token.split()
                if len(parts) >= 2 and parts[-1].isdigit():
                    return int(parts[-1])
        return None
    if stype == "jlink":
        for i, token in enumerate(args or []):
            if isinstance(token, str) and token.lower() == "-port" and i + 1 < len(args):
                try:
                    return int(args[i + 1])
                except (TypeError, ValueError):
                    return None
        return None
    if stype == "stlink":
        for i, token in enumerate(args or []):
            if token in ("-p", "--port", "--port-number") and i + 1 < len(args):
                try:
                    return int(args[i + 1])
                except (TypeError, ValueError):
                    return None
        return None
    if stype == renode_backend.RENODE_SERVER_TYPE:
        for i, token in enumerate(args or []):
            if token in ("--port", "--gdb-port") and i + 1 < len(args):
                try:
                    return int(args[i + 1])
                except (TypeError, ValueError):
                    return None
        return None
    return None


def _conflicting_session_on_port(ctx: ToolContext, port: int) -> str | None:
    """Another session in this process that already owns or runs on ``port`` (issue #77 item 5)."""
    my_id = ctx.sess.id
    for sid, sess in list(ctx.session_manager.sessions.items()):
        if sid == my_id:
            continue
        if getattr(sess, "gdb_port", None) == port:
            return sid
        mgr = getattr(sess, "gdb_manager", None)
        if mgr is not None and getattr(mgr, "port", None) == port and mgr.is_alive():
            return sid
    if my_id != "default":
        default_sess = ctx.default_session()
        mgr = getattr(default_sess, "gdb_manager", None)
        if mgr is not None and getattr(mgr, "port", None) == port and mgr.is_alive():
            return "default"
    return None


def _arm_start_attempts(manager, refuse_reason: str | None) -> None:
    """Remember, across this call's retries, the port the call itself spawned.

    Test doubles are left alone: they pin ``last_stopped_port`` themselves and
    do not implement the leftover check.
    """
    if not isinstance(manager, gdb_manager_module.GdbServerManager):
        return
    # Keep a port this session just failed to release; drop one that is already
    # free so a later refusal is not blamed on a stale port.
    remembered = manager.last_stopped_port
    if not (remembered and gdb_manager_module._port_accepts(remembered)):
        manager.last_stopped_port = None
    manager.preserve_stopped_port = True
    manager.refuse_own_leftover = True
    manager.adopt_refuse_reason = refuse_reason


def _disarm_start_attempts(manager) -> None:
    if not isinstance(manager, gdb_manager_module.GdbServerManager):
        return
    manager.preserve_stopped_port = False
    manager.refuse_own_leftover = False


def _stop_server(manager, stop_adopted: bool) -> None:
    try:
        if stop_adopted:
            manager.stop(stop_adopted=True)
        else:
            manager.stop()
    except Exception:
        pass


def _stop_result_content(result: dict | None, stop_adopted: bool, data: dict) -> TextContent:
    """Success, unless the caller asked to stop an adopted server and it is still up."""
    if not stop_adopted:
        return content_success(data)
    result = result or {}
    reported = {
        "stop_adopted": True,
        "adopted_server": bool(result.get("was_adopted")),
        "shutdown_via": result.get("shutdown_via"),
        "port": result.get("port"),
        "port_free": result.get("port_free"),
    }
    if result.get("detail"):
        reported["detail"] = result["detail"]
    merged = {**data, **reported}
    if result.get("was_adopted") and result.get("port_free") is False:
        return content_error(
            result.get("detail") or "The adopted GDB server is still listening.",
            code="server_still_listening",
            data=merged,
            suggested_next_actions=["stop_debug_session(stop_adopted=true)"],
        )
    return content_success(merged)
