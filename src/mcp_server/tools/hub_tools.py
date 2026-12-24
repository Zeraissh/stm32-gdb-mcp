"""Programmable USB hub tools: per-port power and USB2 data-line control.

These are the only tools in this server that can act on the target's power rail,
which makes them the answer to the failure this repo has documented five times
over: a wedged ST-Link USB endpoint that no software teardown can clear.

Every handler degrades cleanly when the ``[hub]`` extra is absent or no hub is
attached -- ``hub_unavailable`` with an install hint, never a traceback.
"""

import time
from contextlib import nullcontext

from mcp.types import TextContent, Tool

from ..hub import HubBusyError, HubGuardError, HubUnavailableError
from ..hub_dashboard import DEFAULT_INTERVAL_SEC, DEFAULT_PORT, hub_dashboard
from ..hub_remote import session_rows
from ..hub_topology import discover_by_toggle
from ..tool_response import content_error, content_success
from ._helpers import core_state
from .context import ToolContext
from .registry import register

_STATE = {"type": "string", "enum": ["on", "off"], "description": "Target state for the port."}
_CHANNEL = {
    "type": "integer",
    "description": "1-based hub channel. Defaults to the session's mapped hub channel.",
}
_CHANNELS = {
    "type": "array",
    "items": {"type": "integer"},
    "description": "Multiple 1-based hub channels to act on in one call (alternative to channel).",
}
_CONFIRM = {
    "type": "boolean",
    "description": "Required to cut power/data when the guard is in confirm mode or a session is live.",
}


def _parse_channels(arguments: dict) -> list[int] | None:
    raw = arguments.get("channels")
    if raw is None:
        return None
    if arguments.get("channel") is not None:
        raise ValueError("pass either 'channel' or 'channels', not both")
    if not isinstance(raw, list) or not raw:
        raise ValueError("'channels' must be a non-empty list of 1-based channel integers")
    parsed: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"hub channel must be an integer, got {item!r}")
        if item < 1:
            raise ValueError(f"hub channel must be >= 1 (channels are 1-based), got {item}")
        if item not in parsed:
            parsed.append(item)
    return parsed


def _preflight_channels(ctx: ToolContext, manager, action: str, targets: list[int], confirm: bool) -> None:
    """Validate every target channel and guard decision before mutating the first port."""
    known = manager.channels()
    for ch in targets:
        if known and ch not in known:
            raise HubUnavailableError(
                f"hub channel {ch} does not exist; this hub has channels {list(known)}"
            )
    guard = getattr(manager, "guard", None)
    if guard is not None:
        for ch in targets:
            decision = guard.evaluate(action, ch, confirm=confirm, live_session=_live_session(ctx, ch))
            if decision["action"] == "blocked":
                guard.audit(action, ch, decision)
                raise HubGuardError(decision["reason"])


def _manager(ctx: ToolContext):
    """The process-wide hub manager, configured from this session's profile.

    Read through ctx.fns so tests can monkeypatch mcp_server.server.hub_manager,
    matching how every other hardware dependency is injected here.
    """
    manager = ctx.fns.hub_manager
    profile = ctx.debug_profile.get()
    spec = profile.get("hub")
    if spec:
        manager.configure(spec)
    return manager


def _resolve(ctx: ToolContext, arguments: dict):
    manager = _manager(ctx)
    channel, source = manager.channel_for(
        explicit=arguments.get("channel"),
        profile=ctx.debug_profile.get(),
        session_id=ctx.session_id,
        probe_serial=getattr(ctx.sess, "serial", None) or ctx.debug_profile.get().get("serial"),
    )
    return manager, channel, source


def _live_session(ctx: ToolContext, channel: int) -> str | None:
    """This session's id when its own GDB server is live on ``channel``.

    Cutting power out from under a running server is how a flash becomes a brick,
    so a hit here forces confirmation regardless of guard mode. Only the calling
    session is checked; sweeping every named session (and taking that session's
    dispatch lock) arrives with the rack work.
    """
    try:
        mapped, _source = _manager(ctx).channel_for(
            profile=ctx.debug_profile.get(),
            session_id=ctx.session_id,
            probe_serial=getattr(ctx.sess, "serial", None) or ctx.debug_profile.get().get("serial"),
        )
    except Exception:  # noqa: BLE001 - unmapped session cannot be the one at risk
        return None
    if mapped != channel:
        return None
    try:
        if ctx.gdb_manager is not None and ctx.gdb_manager.is_alive():
            return ctx.session_id
    except Exception:  # noqa: BLE001 - liveness is advisory
        return None
    return None


def _error(exc: Exception) -> list[TextContent]:
    if isinstance(exc, HubGuardError):
        return [content_error(str(exc), code="hub_guard_blocked",
                              suggested_next_actions=["hub(action=describe)"])]
    if isinstance(exc, HubBusyError):
        return [content_error(str(exc), code="hub_busy",
                              suggested_next_actions=["hub(action=describe)"])]
    # A raise site that knows WHICH cause applies ships the remedy for that cause.
    # The generic pair below is only for the failures that cannot tell -- link
    # down, no device, no ADC -- where "look at the hub" really is the next step.
    if isinstance(exc, HubUnavailableError) and exc.next_actions:
        return [content_error(str(exc), code="hub_unavailable",
                              suggested_next_actions=exc.next_actions)]
    return [content_error(str(exc), code="hub_unavailable",
                          suggested_next_actions=["hub(action=describe)",
                                                  "debug_profile(action=set, hub=...)"])]


@register(Tool(
    name="describe_hub",
    description=(
        "Reports the attached programmable USB hub: identity, channel list, per-port power and "
        "USB2 data-line state, and per-port voltage/current on models with an ADC. Read-only. "
        "Returns hub_unavailable when the [hub] extra is not installed or no hub is attached."
    ),
    inputSchema={"type": "object", "properties": {}}
))
def describe_hub(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    try:
        return [content_success(_manager(ctx).describe())]
    except (HubUnavailableError, HubBusyError, HubGuardError) as exc:
        return _error(exc)


@register(Tool(
    name="set_hub_power",
    description=(
        "Switches one or more hub ports' power on or off. Powering off removes VBUS from whatever is on "
        "that port, so it cold-boots the board and un-enumerates its probe. Pass 'channel' (or omit for "
        "the session's mapped channel) or 'channels' for several ports at once. Requires confirm=true "
        "while the guard is in confirm mode (the default) or a session has a live GDB server on the port."
    ),
    inputSchema={
        "type": "object",
        "properties": {"state": _STATE, "channel": _CHANNEL, "channels": _CHANNELS, "confirm": _CONFIRM},
        "required": ["state"],
    }
))
def set_hub_power(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    try:
        targets = _parse_channels(arguments)
        state = arguments["state"]
        confirm = bool(arguments.get("confirm"))
        if targets is None:
            manager, channel, source = _resolve(ctx, arguments)
            result = manager.power(channel, state,
                                   confirm=confirm,
                                   live_session=_live_session(ctx, channel))
            result["channel_source"] = source
            return [content_success(result)]

        if state not in ("on", "off"):
            raise ValueError(f"state must be 'on' or 'off', got {state!r}")
        manager = _manager(ctx)
        _preflight_channels(ctx, manager, f"power_{state}", targets, confirm)
        results = []
        for ch in targets:
            res = manager.power(ch, state, confirm=confirm, live_session=_live_session(ctx, ch))
            res["channel_source"] = "argument"
            results.append(res)
        return [content_success({
            "action": f"power_{state}",
            "state": state,
            "channels": targets,
            "count": len(results),
            "results": results,
            "channel_source": "argument",
        })]
    except (HubUnavailableError, HubBusyError, HubGuardError) as exc:
        return _error(exc)
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]


@register(Tool(
    name="set_hub_data",
    description=(
        "Connects or disconnects one or more hub ports' USB2 data lines, leaving power untouched. This "
        "un-enumerates a probe without rebooting the board it is attached to. With exclusive=true on a "
        "single channel, every other port's data line is disconnected so exactly one probe stays visible "
        "-- which keeps session(action=start)'s single-probe auto-select valid on a multi-board rack."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "state": _STATE,
            "channel": _CHANNEL,
            "channels": _CHANNELS,
            "exclusive": {
                "type": "boolean",
                "description": "With state=on on a single channel, disconnect every other port's data line.",
            },
            "confirm": _CONFIRM,
        },
        "required": ["state"],
    }
))
def set_hub_data(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    try:
        targets = _parse_channels(arguments)
        state = arguments["state"]
        confirm = bool(arguments.get("confirm"))
        exclusive = bool(arguments.get("exclusive"))
        if targets is None:
            manager, channel, source = _resolve(ctx, arguments)
            result = manager.data(channel, state,
                                  confirm=confirm,
                                  live_session=_live_session(ctx, channel),
                                  exclusive=exclusive)
            result["channel_source"] = source
            # A half-done isolation must not read as success. The caller's next move is
            # start_debug_session, whose single-probe auto-select is only safe when
            # exactly one probe is left enumerated -- with two it picks whichever, and
            # not touching the wrong board was the entire point of isolating.
            if result.get("exclusive_incomplete"):
                still_up = [entry["channel"] for entry in result["exclusive_incomplete"]]
                return [content_error(
                    f"isolation is INCOMPLETE: channel {result['channel']} is on, but "
                    f"{still_up} could not be disconnected, so more than one probe is still "
                    "enumerated and session(action=start) may attach to the wrong board. "
                    "Per-channel reasons are in raw_response.",
                    code="hub_isolation_incomplete",
                    raw_response=result,
                    suggested_next_actions=["hub(action=describe)", "detect_probe"],
                )]
            return [content_success(result)]

        if exclusive and len(targets) != 1:
            return [content_error(
                "exclusive=true isolates a single probe; pass one channel, not multiple channels.",
                code="invalid_argument",
            )]
        if state not in ("on", "off"):
            raise ValueError(f"state must be 'on' or 'off', got {state!r}")
        manager = _manager(ctx)
        _preflight_channels(ctx, manager, f"data_{state}", targets, confirm)
        results = []
        for ch in targets:
            res = manager.data(ch, state, confirm=confirm,
                               live_session=_live_session(ctx, ch),
                               exclusive=exclusive)
            res["channel_source"] = "argument"
            results.append(res)
        return [content_success({
            "action": f"data_{state}",
            "state": state,
            "channels": targets,
            "count": len(results),
            "results": results,
            "channel_source": "argument",
        })]
    except (HubUnavailableError, HubBusyError, HubGuardError) as exc:
        return _error(exc)
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]


@register(Tool(
    name="discover_hub_map",
    description=(
        "Works out which hub channel each debug probe is plugged into, by disconnecting one "
        "channel's USB data lines at a time and seeing which probe disappears from detect_probe. "
        "Data lines, not power, so a neighbouring board mid-experiment is not rebooted. SLOW and "
        "opt-in: it runs detect_probe once per channel plus a baseline, and on Windows each of "
        "those walks the whole USB device tree (~8.5 s). Refuses while any GDB server is alive "
        "unless force=true. With apply=true the result is written into the active debug profile."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "apply": {"type": "boolean", "description": "Write the discovered map into the debug profile."},
            "force": {"type": "boolean", "description": "Run even though a GDB server is alive on this session."},
            "settle_sec": {"type": "number", "description": "Seconds to wait for USB re-enumeration per toggle (default 1.0)."},
        },
    }
))
def discover_hub_map(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    try:
        manager = _manager(ctx)
        if not arguments.get("force") and _any_session_live(ctx):
            return [content_error(
                "a GDB server is alive on this session; discovery un-enumerates probes one at a "
                "time and would drop it. Stop the session, or pass force=true.",
                code="hub_busy_sessions",
                suggested_next_actions=["stop_debug_session", "hub(action=discover, force=true)"],
            )]

        # Discovery un-enumerates every probe on the rack in turn, so a live GDB
        # server on ANY connected MCP server would lose its probe -- not only ours.
        remote_live = getattr(manager, "live_sessions", None)
        if remote_live is not None and not arguments.get("force"):
            others = remote_live()
            if others:
                names = ", ".join(f"{row['session']} @ {row['client']} (channel {row.get('channel')})"
                                  for row in others)
                return [content_error(
                    f"live GDB servers on the rack: {names}. Discovery disconnects every channel's "
                    "data line in turn and would drop them. Stop those sessions, or pass force=true.",
                    code="hub_busy_sessions",
                    raw_response={"live_sessions": others},
                    suggested_next_actions=["hub(action=dashboard)", "hub(action=discover, force=true)"],
                )]

        channels = manager.channels()
        settle_sec = float(arguments.get("settle_sec", 1.0))
        # With the shared daemon, hold the whole rack for the run: a switch from
        # another server between "disconnect channel N" and "see which probe went"
        # would pin that probe on the wrong channel. Generous TTL -- each step is a
        # full detect_probe (~8.5 s on Windows) -- and released as soon as we finish.
        hold = getattr(manager, "hold", None)
        guard = hold("discover", ttl_sec=60 + len(channels) * (30 + 2 * settle_sec)) if hold else nullcontext()
        with guard:
            result = discover_by_toggle(
                _GuardBypass(manager), ctx.fns.detect_probe, channels,
                sleep=time.sleep, settle_sec=settle_sec,
            )

        # Probes with no serial number are common (ST-Link/V2 clones all share
        # VID:PID 0483:3748 and report none), and for those `key` -- derived from
        # the Windows instance id, i.e. the physical port -- is the ONLY identity
        # there is. Persisting only serial/label would write an empty entry and
        # silently throw it away.
        unserialised = sorted(ch for ch, entry in result["map"].items() if not entry.get("serial"))
        if unserialised:
            result["note"] = (
                f"channels {unserialised} hold probes with no serial number, so their map entries "
                f"are keyed by USB port instead. A port key identifies the channel but cannot "
                f"select it: give those channels a `label` (and select with it), or set "
                f"hub.channel per board."
            )

        if arguments.get("apply") and result["map"]:
            spec = dict(ctx.debug_profile.get().get("hub") or {})
            merged = {str(k): dict(v) for k, v in (spec.get("map") or {}).items()}
            for channel, entry in result["map"].items():
                existing = merged.get(str(channel), {})
                persisted = {k: v for k, v in entry.items() if k in ("serial", "key")}
                # Never drop a label a human chose; discovery only fills in identity.
                if existing.get("label"):
                    persisted["label"] = existing["label"]
                merged[str(channel)] = persisted
            spec["map"] = merged
            ctx.debug_profile.update({"hub": spec})
            manager.configure(spec)
            result["applied"] = True

        # JSON has no integer keys, so stringify explicitly rather than leave it to
        # the serializer -- callers should see the same shape they can write back.
        result["map"] = {str(channel): entry for channel, entry in result["map"].items()}

        next_actions = ["debug_profile(action=get)"] if result.get("applied") else \
            ["hub(action=discover, apply=true)"]
        if result["ambiguous"]:
            next_actions.insert(0, "hub(action=describe)")
        return [content_success(result, suggested_next_actions=next_actions)]
    except (HubUnavailableError, HubBusyError, HubGuardError) as exc:
        return _error(exc)
    except (TypeError, ValueError) as exc:
        return [content_error(str(exc), code="invalid_argument")]


def _any_session_live(ctx: ToolContext) -> bool:
    try:
        return bool(ctx.gdb_manager is not None and ctx.gdb_manager.is_alive())
    except Exception:  # noqa: BLE001 - liveness is advisory
        return False


class _GuardBypass:
    """Data-line toggles issued by discovery, which is itself the explicit request.

    Discovery only ever restores what it disconnected, and it already refused to
    run while a session is live, so re-asking for confirmation per channel would
    make the tool unusable without adding safety.
    """

    def __init__(self, manager):
        self._manager = manager

    def data(self, channel, state, confirm=False):
        return self._manager.data(channel, state, confirm=True)


@register(Tool(
    name="measure_hub_channel",
    description=(
        "Samples a hub port's voltage and current over a window and returns the series plus "
        "min/max/mean per channel. Read-only, and costs no target traffic -- so it works while "
        "the core is running, which is the point: it is the only instrument here that sees "
        "actual power draw, and an MCU that entered Stop and one that only thinks it did look "
        "identical over SWD. Requires a model with an ADC."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "channel": _CHANNEL,
            "duration_sec": {"type": "number", "description": "Sampling window; 0 (default) takes one snapshot."},
            "interval_sec": {"type": "number", "description": "Delay between samples (default 0.05)."},
            "all_channels": {"type": "boolean", "description": "Sample every channel instead of just one."},
        },
    }
))
def measure_hub_channel(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    try:
        manager = _manager(ctx)
        channels = None
        source = "all_channels"
        if not arguments.get("all_channels"):
            _manager_unused, channel, source = _resolve(ctx, arguments)
            channels = (channel,)
        result = manager.measure(
            channels,
            duration_sec=float(arguments.get("duration_sec", 0.0)),
            interval_sec=float(arguments.get("interval_sec", 0.05)),
        )
        result["channel_source"] = source
        return [content_success(result, core_state=core_state(ctx.gdb_client))]
    except (HubUnavailableError, HubBusyError, HubGuardError) as exc:
        return _error(exc)
    except (TypeError, ValueError) as exc:
        return [content_error(str(exc), code="invalid_argument")]


@register(Tool(
    name="power_cycle_target",
    description=(
        "Removes power from one or more hub ports and restores it: a true cold boot of whatever is on "
        "each port, and the only in-band way to clear a wedged probe USB endpoint. Pass 'channel' (or "
        "omit for the session's mapped channel) or 'channels' for several ports. On models with an ADC "
        "the voltage during the off window is measured and reported, so a rail that never actually "
        "collapsed (bulk capacitance, a second supply, a coin cell) is flagged instead of being reported "
        "as a cold boot that did not happen. Requires confirm=true while the guard is in confirm mode "
        "or a session has a live GDB server on the port."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "channel": _CHANNEL,
            "channels": _CHANNELS,
            "off_ms": {"type": "integer", "description": "Milliseconds to hold power off (default 400)."},
            "settle_ms": {"type": "integer", "description": "Milliseconds to wait after restoring power (default 1500)."},
            "confirm": _CONFIRM,
        },
    }
))
def power_cycle_target(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    try:
        targets = _parse_channels(arguments)
        profile_cycle = (ctx.debug_profile.get().get("hub") or {}).get("power_cycle") or {}
        off_ms = int(arguments.get("off_ms", profile_cycle.get("off_ms", 400)))
        settle_ms = int(arguments.get("settle_ms", profile_cycle.get("settle_ms", 1500)))
        confirm = bool(arguments.get("confirm"))
        if targets is None:
            manager, channel, source = _resolve(ctx, arguments)
            result = manager.power_cycle(
                channel,
                off_ms=off_ms,
                settle_ms=settle_ms,
                confirm=confirm,
                live_session=_live_session(ctx, channel),
            )
            result["channel_source"] = source
            next_actions = ["recover_session", "self_check"]
            if result.get("browned_out") is False:
                next_actions = ["hub(action=cycle, off_ms=2000)", "hub(action=describe)"]
            return [content_success(result, suggested_next_actions=next_actions)]

        manager = _manager(ctx)
        _preflight_channels(ctx, manager, "power_off", targets, confirm)
        results = []
        for ch in targets:
            res = manager.power_cycle(
                ch,
                off_ms=off_ms,
                settle_ms=settle_ms,
                confirm=confirm,
                live_session=_live_session(ctx, ch),
            )
            res["channel_source"] = "argument"
            results.append(res)
        next_actions = ["recover_session", "self_check"]
        if any(r.get("browned_out") is False for r in results):
            next_actions = ["hub(action=cycle, off_ms=2000)", "hub(action=describe)"]
        return [content_success(
            {
                "action": "power_cycle",
                "channels": targets,
                "count": len(results),
                "off_ms": off_ms,
                "settle_ms": settle_ms,
                "results": results,
                "channel_source": "argument",
            },
            suggested_next_actions=next_actions,
        )]
    except (HubUnavailableError, HubBusyError, HubGuardError) as exc:
        return _error(exc)
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]


def _session_rows(ctx: ToolContext, manager):
    """A callable listing every debug session and the hub channel it resolves to.

    The dashboard calls it from its sampler thread, long after this dispatch has
    returned, so it re-reads the session registry each time instead of closing
    over this call's session bundle.
    """
    default_session = ctx.default_session
    session_manager = ctx.session_manager

    def rows() -> list[dict]:
        bundles = [default_session()]
        bundles += [sess for sid, sess in list(session_manager.sessions.items()) if sid != "default"]
        return session_rows(bundles, manager, only_hub=False)

    return rows


@register(Tool(
    name="hub_dashboard",
    description=(
        "Starts (or stops) a local, read-only web dashboard for the hub: every port's power and "
        "data-line state, live voltage/current with a few minutes of history, which debug session "
        "sits on which channel (and whether its GDB server is live), and a timeline of hub actions. "
        "Serves on 127.0.0.1 only and returns the URL. When the shared hub daemon owns the hub "
        "(the default with several MCP servers on a rack) this returns the daemon's always-on "
        "page, which also lists every connected server. In local mode the page runs inside this "
        "server and, while it runs, no OTHER process can open the hub; state=off stops it."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "state": {"type": "string", "enum": ["on", "off"],
                      "description": "on (default) starts or re-points the dashboard; off stops it."},
            "port": {"type": "integer", "description": f"HTTP port on 127.0.0.1 (default {DEFAULT_PORT})."},
            "interval_sec": {"type": "number",
                             "description": f"Seconds between hub samples (default {DEFAULT_INTERVAL_SEC}, min 0.2)."},
            "open_browser": {"type": "boolean", "description": "Also open the page in the default browser."},
        },
    }
))
def hub_dashboard_tool(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    state = arguments.get("state", "on")
    if state not in ("on", "off"):
        return [content_error("state must be 'on' or 'off'", code="invalid_argument")]
    try:
        manager = _manager(ctx)
        # With the shared daemon the dashboard already runs there, showing every
        # server's view; starting a second, per-server page would only show ours.
        shared = getattr(manager, "dashboard_info", None)
        if shared is not None:
            info = shared()
            if state == "off":
                info["message"] = ("The shared daemon's dashboard stays up while the daemon runs; "
                                   "stop the daemon with: python -m mcp_server.hub_daemon stop")
                return [content_success(info)]
            if arguments.get("open_browser"):
                info["browser_opened"] = _open_browser(info["url"])
            info["message"] = f"Hub dashboard (shared daemon) at {info['url']}"
            return [content_success(info)]
        if state == "off":
            return [content_success(hub_dashboard.stop())]
        info = hub_dashboard.start(
            manager, sessions=_session_rows(ctx, manager),
            port=int(arguments.get("port", DEFAULT_PORT)),
            interval_sec=float(arguments.get("interval_sec", DEFAULT_INTERVAL_SEC)),
        )
    except (HubUnavailableError, HubBusyError, HubGuardError) as exc:
        return _error(exc)
    except OSError as exc:
        return [content_error(f"could not open the dashboard port: {exc}", code="dashboard_port_unavailable",
                              suggested_next_actions=["hub(action=dashboard, port=0)"])]
    except (TypeError, ValueError) as exc:
        return [content_error(str(exc), code="invalid_argument")]
    if arguments.get("open_browser"):
        info["browser_opened"] = _open_browser(info["url"])
    info["message"] = f"Hub dashboard running at {info['url']}"
    return [content_success(info, suggested_next_actions=["hub(action=dashboard, state=off)"])]


def _open_browser(url: str) -> bool:
    import webbrowser
    try:
        return bool(webbrowser.open(url))
    except Exception:  # noqa: BLE001 - a headless host simply has no browser
        return False
