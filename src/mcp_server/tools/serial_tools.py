"""Serial / UART / RS-485 / wireless-module (e.g. CH9141 + CP210x) MCP tools."""

from __future__ import annotations

from mcp.types import TextContent, Tool

from ..tool_response import content_error, content_success
from .context import ToolContext
from .registry import register

_NAME = {
    "type": "string",
    "description": "Logical channel name (default 'default'; e.g. 'ble', 'rs485', 'mcu' for multi-port monitoring).",
}
_PORT = {
    "type": "string",
    "description": "Serial port path (e.g. 'COM7', '/dev/ttyUSB0'). Defaults to debug_profile serial_ports[name] or uart.",
}
_BAUDRATE = {
    "type": "integer",
    "description": "Baudrate in bps (default 115200).",
}
_FRAMING = {
    "type": "string",
    "description": "Serial framing such as '8N1' (default), '8E1', '8O1', or '8N2'.",
}
_IDLE_GAP_MS = {
    "type": "number",
    "description": "Inter-frame silence gap in ms used to delimit binary/AT frames (default 20).",
}
_DTR = {
    "type": "boolean",
    "description": "Optional explicit DTR line level on open (useful to avoid auto-reset on CP210x/CH340 boards).",
}
_RTS = {
    "type": "boolean",
    "description": "Optional explicit RTS line level on open (useful for AT/RS-485 mode pins).",
}
_TX_TEXT = {
    "type": "string",
    "description": "UTF-8/ASCII text payload to transmit (e.g. 'AT+VER'). Alternative to tx_hex.",
}
_TX_HEX = {
    "type": "string",
    "description": "Hex byte payload to transmit (e.g. '01 03 00 00 00 02' or 'AA5501'). Alternative to tx_text.",
}
_APPEND = {
    "type": "string",
    "enum": ["none", "crlf", "lf", "cr", "modbus_rtu", "sum8", "xor8"],
    "description": "Optional suffix/checksum appended automatically to the TX payload (default 'none').",
}


def _profile_serial_defaults(ctx: ToolContext, name: str) -> dict:
    profile = ctx.debug_profile.get() or {}
    named_map = profile.get("serial_ports")
    if isinstance(named_map, dict) and isinstance(named_map.get(name), dict):
        return dict(named_map[name])
    if name == "default" and isinstance(profile.get("uart"), dict):
        return dict(profile["uart"])
    return {}


def _merged_config(ctx: ToolContext, arguments: dict) -> tuple[str, dict]:
    name = str(arguments.get("name") or "default")
    defaults = _profile_serial_defaults(ctx, name)
    merged = {**defaults, **{k: v for k, v in arguments.items() if v is not None}}
    return name, merged


@register(Tool(
    name="list_serial_ports",
    description=(
        "Lists available host serial ports with USB metadata (description, manufacturer, VID/PID, "
        "serial_number) so you can identify CP210x, CH340, FTDI, and ST-Link VCP ports without guessing."
    ),
    inputSchema={"type": "object", "properties": {}},
))
def list_serial_ports_tool(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    ports = ctx.serial_manager.list_ports()
    return [content_success({"count": len(ports), "ports": ports})]


@register(Tool(
    name="open_serial_port",
    description=(
        "Opens a named serial channel for continuous background TX/RX frame monitoring (e.g. CH9141 BLE "
        "passthrough, RS-485 traffic, or MCU UART). Frames binary and text bursts by idle_gap_ms without "
        "requiring newlines; supports multiple concurrent named channels."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "name": _NAME,
            "port": _PORT,
            "baudrate": _BAUDRATE,
            "framing": _FRAMING,
            "idle_gap_ms": _IDLE_GAP_MS,
            "dtr": _DTR,
            "rts": _RTS,
        },
    },
))
def open_serial_port(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    name, cfg = _merged_config(ctx, arguments)
    port = cfg.get("port")
    if not port:
        return [content_error(
            f"serial open requires 'port' (or serial_ports.{name} / uart in debug_profile).",
            code="missing_argument",
            suggested_next_actions=["serial(action=ports)"],
        )]
    try:
        status = ctx.serial_manager.open(
            name=name,
            port=port,
            baudrate=cfg.get("baudrate", 115200),
            framing=cfg.get("framing", "8N1"),
            idle_gap_ms=cfg.get("idle_gap_ms", 20.0),
            dtr=cfg.get("dtr"),
            rts=cfg.get("rts"),
        )
        return [content_success(status, suggested_next_actions=["serial(action=read)", "serial(action=exchange)"])]
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]


@register(Tool(
    name="close_serial_port",
    description="Closes one named serial channel (default 'default') or all open serial channels (all=true).",
    inputSchema={
        "type": "object",
        "properties": {
            "name": _NAME,
            "all": {"type": "boolean", "description": "If true, close every open serial channel in this session."},
        },
    },
))
def close_serial_port(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    close_all = arguments.get("all", False)
    if not isinstance(close_all, bool):
        return [content_error("'all' must be a boolean (true or false).", code="invalid_argument")]
    name = None if close_all else str(arguments.get("name") or "default")
    result = ctx.serial_manager.close(name=name, close_all=close_all)
    return [content_success(result)]


@register(Tool(
    name="serial_exchange",
    description=(
        "Sends one AT text command or binary hex frame and waits for the response in a single call. "
        "Reuses an already-open named channel (recording both TX and RX into its monitor buffer), or "
        "opens and closes 'port' automatically for one-shot verification. Supports CRC16-Modbus/sum8/xor8/CRLF "
        "appending and idle_gap, fixed-length, or delimiter ('until') framing."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "name": _NAME,
            "port": _PORT,
            "baudrate": _BAUDRATE,
            "framing": _FRAMING,
            "idle_gap_ms": _IDLE_GAP_MS,
            "dtr": _DTR,
            "rts": _RTS,
            "tx_text": _TX_TEXT,
            "tx_hex": _TX_HEX,
            "append": _APPEND,
            "rx_mode": {
                "type": "string",
                "enum": ["idle_gap", "length", "until"],
                "description": "How to detect end of RX frame: 'idle_gap' (default), fixed 'length', or text 'until'.",
            },
            "timeout_ms": {"type": "integer", "description": "Max milliseconds to wait for response (default 1000)."},
            "expected_len": {"type": "integer", "description": "Required with rx_mode='length': byte count to read."},
            "until": {"type": "string", "description": "Required with rx_mode='until': stop when this text arrives (e.g. 'OK')."},
            "expect": {"type": "string", "description": "Optional text substring to verify in rx_text (sets data.matched)."},
            "expect_hex": {"type": "string", "description": "Optional hex sequence to verify in rx bytes (sets data.matched)."},
            "flush_rx": {"type": "boolean", "description": "Flush stale RX bytes before sending (default true)."},
        },
    },
))
def serial_exchange(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    name, cfg = _merged_config(ctx, arguments)
    try:
        result = ctx.serial_manager.exchange(
            name=name,
            port=cfg.get("port"),
            baudrate=cfg.get("baudrate", 115200),
            framing=cfg.get("framing", "8N1"),
            idle_gap_ms=arguments.get("idle_gap_ms", cfg.get("idle_gap_ms")),
            dtr=cfg.get("dtr"),
            rts=cfg.get("rts"),
            tx_text=arguments.get("tx_text"),
            tx_hex=arguments.get("tx_hex"),
            append=arguments.get("append"),
            rx_mode=arguments.get("rx_mode", "idle_gap"),
            timeout_ms=int(arguments.get("timeout_ms", 1000)),
            expected_len=arguments.get("expected_len"),
            until=arguments.get("until"),
            expect=arguments.get("expect"),
            expect_hex=arguments.get("expect_hex"),
            flush_rx=bool(arguments.get("flush_rx", True)),
        )
        return [content_success(result)]
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]


@register(Tool(
    name="serial_send",
    description="Sends text or hex bytes on an already-open serial channel without blocking for a response.",
    inputSchema={
        "type": "object",
        "properties": {
            "name": _NAME,
            "tx_text": _TX_TEXT,
            "tx_hex": _TX_HEX,
            "append": _APPEND,
        },
    },
))
def serial_send(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    name = str(arguments.get("name") or "default")
    try:
        result = ctx.serial_manager.send(
            name=name,
            tx_text=arguments.get("tx_text"),
            tx_hex=arguments.get("tx_hex"),
            append=arguments.get("append"),
        )
        return [content_success(result)]
    except ValueError as exc:
        return [content_error(str(exc), code="invalid_argument")]


@register(Tool(
    name="serial_read",
    description=(
        "Reads timestamped TX/RX frames captured on an open serial channel. Read-only unless clear=true, "
        "so serial(action='read') without clear=true is reachable through call_read/batch_read."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "name": _NAME,
            "limit": {"type": "integer", "description": "Return only the most recent N frames."},
            "since_index": {"type": "integer", "description": "Only return frames with index greater than this."},
            "clear": {"type": "boolean", "description": "Clear the frame buffer after reading (default false)."},
            "wait_ms": {"type": "integer", "description": "Optional ms to wait for at least one new frame (default 0)."},
        },
    },
))
def serial_read(ctx: ToolContext, arguments: dict) -> list[TextContent]:
    clear = arguments.get("clear", False)
    if not isinstance(clear, bool):
        return [content_error("'clear' must be a boolean (true or false).", code="invalid_argument")]
    name = str(arguments.get("name") or "default")
    result = ctx.serial_manager.read(
        name=name,
        limit=arguments.get("limit"),
        since_index=arguments.get("since_index"),
        clear=clear,
        wait_ms=int(arguments.get("wait_ms", 0)),
    )
    return [content_success(result)]
