"""Serial / UART / RS-485 / BLE-UART (e.g. CH9141 + CP210x) communication engine.

Provides port discovery, binary & text framing, common checksums (CRC16-Modbus,
sum8, xor8, CRLF), one-shot request/response ``exchange``, and multi-channel
background TX/RX frame monitoring without requiring newline delimiters.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timezone
from typing import Any

_PARITY_MAP = {
    "N": "N",
    "E": "E",
    "O": "O",
    "M": "M",
    "S": "S",
}
_STOPBITS_MAP: dict[str, int | float] = {
    "1": 1,
    "1.5": 1.5,
    "2": 2,
}
_APPEND_MODES = frozenset({"none", "crlf", "lf", "cr", "modbus_rtu", "sum8", "xor8"})
_RX_MODES = frozenset({"idle_gap", "length", "until"})


def parse_framing(framing: str = "8N1") -> tuple[int, str, int | float]:
    """Parse a standard serial framing string like ``'8N1'``, ``'8E1'``, ``'8N2'``, ``'7E1.5'``."""
    if not isinstance(framing, str):
        raise ValueError(f"framing must be a string like '8N1', got {framing!r}")
    match = re.fullmatch(r"\s*([5678])\s*([NEOMSneoms])\s*(1\.5|1|2)\s*", framing)
    if not match:
        raise ValueError(f"invalid serial framing {framing!r}; expected e.g. '8N1', '8E1', or '8N2'")
    bytesize = int(match.group(1))
    parity = _PARITY_MAP[match.group(2).upper()]
    stopbits = _STOPBITS_MAP[match.group(3)]
    return bytesize, parity, stopbits


def parse_hex_bytes(hex_str: str) -> bytes:
    """Parse hex bytes tolerating spaces, commas, colons, hyphens, and ``0x`` prefixes."""
    if not isinstance(hex_str, str):
        raise ValueError(f"hex payload must be a string, got {type(hex_str).__name__}")
    tokens = re.split(r"[\s,:\-]+", hex_str.strip())
    parts: list[str] = []
    for tok in tokens:
        if not tok:
            continue
        cleaned = tok[2:] if tok.lower().startswith("0x") else tok
        if not cleaned:
            raise ValueError(f"empty hex token in {hex_str!r}")
        if len(cleaned) % 2 != 0:
            if len(cleaned) == 1 and re.fullmatch(r"[0-9a-fA-F]", cleaned):
                cleaned = "0" + cleaned
            else:
                raise ValueError(f"odd-length hex token {tok!r} in {hex_str!r}")
        parts.append(cleaned)
    joined = "".join(parts)
    if not joined:
        raise ValueError("hex payload must not be empty")
    try:
        return bytes.fromhex(joined)
    except ValueError as exc:
        raise ValueError(f"invalid hex payload {hex_str!r}: {exc}") from exc


def format_hex(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def format_printable_text(data: bytes) -> str:
    """Best-effort printable ASCII/UTF-8 representation without losing binary visibility."""
    if not data:
        return ""
    decoded = data.decode("utf-8", errors="replace")
    out: list[str] = []
    for ch in decoded:
        code = ord(ch)
        if ch in ("\r", "\n", "\t") or code >= 0x20:
            out.append(ch)
        else:
            out.append(f"\\x{code:02x}")
    return "".join(out)


def crc16_modbus(data: bytes) -> bytes:
    """Compute 2-byte little-endian Modbus RTU CRC-16 (poly 0xA001, init 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return bytes((crc & 0xFF, (crc >> 8) & 0xFF))


def verify_modbus_crc(data: bytes) -> bool | None:
    if len(data) < 4:
        return None
    return crc16_modbus(data[:-2]) == data[-2:]


def append_payload_suffix(payload: bytes, append: str | None) -> bytes:
    mode = (append or "none").strip().lower()
    if mode not in _APPEND_MODES:
        raise ValueError(f"unsupported append mode {append!r}; use one of {sorted(_APPEND_MODES)}")
    if mode == "none":
        return payload
    if mode == "crlf":
        return payload + b"\r\n"
    if mode == "lf":
        return payload + b"\n"
    if mode == "cr":
        return payload + b"\r"
    if mode == "modbus_rtu":
        return payload + crc16_modbus(payload)
    if mode == "sum8":
        return payload + bytes([sum(payload) & 0xFF])
    # xor8
    acc = 0
    for b in payload:
        acc ^= b
    return payload + bytes([acc])


def encode_tx_payload(
    *,
    tx_text: str | None = None,
    tx_hex: str | None = None,
    append: str | None = None,
) -> bytes:
    if tx_text is not None and tx_hex is not None:
        raise ValueError("pass either 'tx_text' or 'tx_hex', not both")
    if tx_text is None and tx_hex is None:
        raise ValueError("provide either 'tx_text' or 'tx_hex'")
    if tx_hex is not None:
        raw = parse_hex_bytes(tx_hex)
    else:
        if not isinstance(tx_text, str):
            raise ValueError(f"tx_text must be a string, got {type(tx_text).__name__}")
        raw = tx_text.encode("utf-8")
    return append_payload_suffix(raw, append)


def list_serial_ports(comports_fn=None) -> list[dict[str, Any]]:
    """Enumerate available host serial ports with USB metadata (CP210x, CH340, ST-Link VCP, ...)."""
    if comports_fn is None:
        try:
            from serial.tools import list_ports
        except ImportError as exc:
            raise RuntimeError("pyserial is required for serial tools. Install with `pip install pyserial`.") from exc
        comports_fn = list_ports.comports

    ports: list[dict[str, Any]] = []
    for info in comports_fn():
        entry: dict[str, Any] = {"port": str(getattr(info, "device", ""))}
        for attr in ("description", "hwid", "manufacturer", "product", "serial_number", "location"):
            val = getattr(info, attr, None)
            if val:
                entry[attr] = str(val)
        vid = getattr(info, "vid", None)
        pid = getattr(info, "pid", None)
        if isinstance(vid, int):
            entry["vid"] = f"0x{vid:04x}"
        if isinstance(pid, int):
            entry["pid"] = f"0x{pid:04x}"
        ports.append(entry)
    ports.sort(key=lambda item: item["port"])
    return ports


class SerialFrameBuffer:
    """Thread-safe ring buffer of timestamped TX/RX frames."""

    def __init__(self, max_frames: int = 1000, monotonic=None):
        self.max_frames = max_frames
        self._monotonic = monotonic or time.monotonic
        self._opened_at = self._monotonic()
        self._frames: list[dict[str, Any]] = []
        self._next_index = 1
        self._cond = threading.Condition()

    def append(self, direction: str, data: bytes) -> dict[str, Any]:
        t_ms = int(round((self._monotonic() - self._opened_at) * 1000))
        with self._cond:
            frame = {
                "index": self._next_index,
                "t_ms": t_ms,
                "time": datetime.now(timezone.utc).isoformat(),
                "dir": direction,
                "length": len(data),
                "hex": format_hex(data),
                "text": format_printable_text(data),
            }
            self._next_index += 1
            self._frames.append(frame)
            if len(self._frames) > self.max_frames:
                self._frames = self._frames[-self.max_frames:]
            self._cond.notify_all()
            return dict(frame)

    def read(
        self,
        *,
        limit: int | None = None,
        since_index: int | None = None,
        clear: bool = False,
        wait_ms: int = 0,
    ) -> list[dict[str, Any]]:
        deadline = self._monotonic() + max(wait_ms, 0) / 1000.0
        with self._cond:
            while wait_ms > 0:
                matched = self._slice(since_index)
                if matched:
                    break
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            frames = self._slice(since_index)
            if limit is not None and limit >= 0:
                frames = frames[-limit:] if limit > 0 else []
            result = [dict(f) for f in frames]
            if clear:
                self._frames.clear()
            return result

    def clear(self) -> None:
        with self._cond:
            self._frames.clear()

    def count(self) -> int:
        with self._cond:
            return len(self._frames)

    def _slice(self, since_index: int | None) -> list[dict[str, Any]]:
        if since_index is None:
            return list(self._frames)
        return [f for f in self._frames if f["index"] > since_index]


class SerialChannel:
    """One open serial port with background idle-gap framing and synchronous exchange."""

    def __init__(
        self,
        *,
        name: str,
        port: str,
        baudrate: int = 115200,
        framing: str = "8N1",
        idle_gap_ms: float = 20.0,
        dtr: bool | None = None,
        rts: bool | None = None,
        serial_factory=None,
        max_frames: int = 1000,
        monotonic=None,
        sleep=None,
    ):
        if not port or not isinstance(port, str):
            raise ValueError("port must be a non-empty string")
        if isinstance(baudrate, bool) or not isinstance(baudrate, int) or baudrate <= 0:
            raise ValueError(f"baudrate must be a positive integer, got {baudrate!r}")
        if isinstance(idle_gap_ms, bool) or not isinstance(idle_gap_ms, (int, float)) or idle_gap_ms < 0:
            raise ValueError(f"idle_gap_ms must be a non-negative number, got {idle_gap_ms!r}")

        bytesize, parity, stopbits = parse_framing(framing)
        self.name = name
        self.port = port
        self.baudrate = baudrate
        self.framing = f"{bytesize}{parity}{stopbits:g}"
        self.idle_gap_ms = float(idle_gap_ms)
        self.dtr = dtr
        self.rts = rts
        self._monotonic = monotonic or time.monotonic
        self._sleep = sleep or time.sleep
        self._factory = serial_factory or self._default_serial_factory()
        self.buffer = SerialFrameBuffer(max_frames=max_frames, monotonic=self._monotonic)
        self._io_lock = threading.Lock()
        self._exchange_active = threading.Event()
        self._stop_event = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self._serial: Any = None

    def open(self, *, start_reader: bool = True) -> dict[str, Any]:
        bytesize, parity, stopbits = parse_framing(self.framing)
        kwargs: dict[str, Any] = {
            "port": self.port,
            "baudrate": self.baudrate,
            "bytesize": bytesize,
            "parity": parity,
            "stopbits": stopbits,
            "timeout": 0.01,
        }
        self._serial = self._factory(**kwargs)
        if self.dtr is not None and hasattr(self._serial, "dtr"):
            self._serial.dtr = bool(self.dtr)
        if self.rts is not None and hasattr(self._serial, "rts"):
            self._serial.rts = bool(self.rts)
        self._stop_event.clear()
        if start_reader:
            self._reader_thread = threading.Thread(
                target=self._read_loop,
                name=f"serial-rx-{self.name}",
                daemon=True,
            )
            self._reader_thread.start()
        return self.status()

    def close(self) -> None:
        self._stop_event.set()
        thread = self._reader_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._reader_thread = None
        with self._io_lock:
            if self._serial is not None:
                try:
                    self._serial.close()
                finally:
                    self._serial = None

    def is_open(self) -> bool:
        return self._serial is not None and bool(getattr(self._serial, "is_open", True))

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "port": self.port,
            "baudrate": self.baudrate,
            "framing": self.framing,
            "idle_gap_ms": self.idle_gap_ms,
            "open": self.is_open(),
            "frame_count": self.buffer.count(),
        }

    def send(self, payload: bytes) -> dict[str, Any]:
        with self._io_lock:
            if not self.is_open():
                raise RuntimeError(f"serial channel '{self.name}' ({self.port}) is not open")
            self._serial.write(payload)
            flush = getattr(self._serial, "flush", None)
            if callable(flush):
                flush()
            frame = self.buffer.append("tx", payload)
        return {
            "name": self.name,
            "port": self.port,
            "tx_len": len(payload),
            "tx_hex": format_hex(payload),
            "frame": frame,
        }

    def exchange(
        self,
        payload: bytes,
        *,
        rx_mode: str = "idle_gap",
        timeout_ms: int = 1000,
        idle_gap_ms: float | None = None,
        expected_len: int | None = None,
        until: str | None = None,
        expect: str | None = None,
        expect_hex: str | None = None,
        check_crc: str | None = None,
        flush_rx: bool = True,
    ) -> dict[str, Any]:
        if rx_mode not in _RX_MODES:
            raise ValueError(f"rx_mode must be one of {sorted(_RX_MODES)}, got {rx_mode!r}")
        if rx_mode == "length" and (
            isinstance(expected_len, bool) or not isinstance(expected_len, int) or expected_len < 1
        ):
            raise ValueError("rx_mode='length' requires a positive integer 'expected_len'")
        if rx_mode == "until" and (not isinstance(until, str) or not until):
            raise ValueError("rx_mode='until' requires a non-empty 'until' delimiter string")

        gap_sec = (self.idle_gap_ms if idle_gap_ms is None else float(idle_gap_ms)) / 1000.0
        timeout_sec = max(float(timeout_ms), 0.0) / 1000.0
        until_bytes = until.encode("utf-8") if until is not None else None
        expect_bytes = parse_hex_bytes(expect_hex) if expect_hex is not None else None

        self._exchange_active.set()
        try:
            with self._io_lock:
                if not self.is_open():
                    raise RuntimeError(f"serial channel '{self.name}' ({self.port}) is not open")
                if flush_rx:
                    reset = getattr(self._serial, "reset_input_buffer", None)
                    if callable(reset):
                        reset()

                started = self._monotonic()
                self._serial.write(payload)
                flush = getattr(self._serial, "flush", None)
                if callable(flush):
                    flush()
                self.buffer.append("tx", payload)

                rx = bytearray()
                last_rx_at: float | None = None
                deadline = started + timeout_sec
                completed = False

                while True:
                    chunk = self._read_available(
                        max_bytes=(expected_len - len(rx)) if rx_mode == "length" and expected_len else None
                    )
                    now = self._monotonic()
                    if chunk:
                        rx.extend(chunk)
                        last_rx_at = now
                        if rx_mode == "length" and expected_len is not None and len(rx) >= expected_len:
                            completed = True
                            break
                        if rx_mode == "until" and until_bytes is not None and until_bytes in rx:
                            completed = True
                            break
                    else:
                        if rx_mode == "idle_gap" and rx and last_rx_at is not None and (now - last_rx_at) >= gap_sec:
                            completed = True
                            break
                        if now >= deadline:
                            if rx_mode == "idle_gap" and rx:
                                completed = True
                            break
                        self._sleep(min(0.005, max(deadline - now, 0.0)))

                elapsed_ms = int(round((self._monotonic() - started) * 1000))
                rx_bytes = bytes(rx)
                if rx_bytes:
                    self.buffer.append("rx", rx_bytes)
        finally:
            self._exchange_active.clear()

        rx_text = format_printable_text(rx_bytes)
        result: dict[str, Any] = {
            "name": self.name,
            "port": self.port,
            "tx_len": len(payload),
            "tx_hex": format_hex(payload),
            "rx_len": len(rx_bytes),
            "rx_hex": format_hex(rx_bytes),
            "rx_text": rx_text,
            "elapsed_ms": elapsed_ms,
            "timed_out": not completed,
        }
        if check_crc == "modbus_rtu":
            result["crc_ok"] = verify_modbus_crc(rx_bytes)
        if expect is not None:
            result["matched"] = expect in rx_text
        elif expect_bytes is not None:
            result["matched"] = expect_bytes in rx_bytes
        return result

    def _read_available(self, max_bytes: int | None = None) -> bytes:
        ser = self._serial
        if ser is None:
            return b""
        waiting = getattr(ser, "in_waiting", 0)
        count = waiting if isinstance(waiting, int) and waiting > 0 else 1
        if max_bytes is not None:
            count = min(count, max(max_bytes, 1))
        data = ser.read(count)
        return bytes(data) if data else b""

    def _read_loop(self) -> None:
        pending = bytearray()
        last_rx_at: float | None = None
        gap_sec = self.idle_gap_ms / 1000.0

        while not self._stop_event.is_set():
            if self._exchange_active.is_set():
                if pending:
                    self.buffer.append("rx", bytes(pending))
                    pending.clear()
                    last_rx_at = None
                self._stop_event.wait(0.005)
                continue

            chunk = b""
            with self._io_lock:
                if not self.is_open():
                    break
                try:
                    chunk = self._read_available()
                except Exception:  # noqa: BLE001 - port closed or unplugged
                    break

            now = self._monotonic()
            if chunk:
                pending.extend(chunk)
                last_rx_at = now
            elif pending and last_rx_at is not None and (now - last_rx_at) >= gap_sec:
                self.buffer.append("rx", bytes(pending))
                pending.clear()
                last_rx_at = None

        if pending:
            self.buffer.append("rx", bytes(pending))

    @staticmethod
    def _default_serial_factory():
        try:
            import serial
        except ImportError as exc:
            raise RuntimeError("pyserial is required for serial tools. Install with `pip install pyserial`.") from exc
        return serial.Serial


class SerialChannelManager:
    """Per-session manager of named serial channels (e.g. ``'default'``, ``'ble'``, ``'rs485'``)."""

    def __init__(self, serial_factory=None, comports_fn=None, monotonic=None, sleep=None) -> None:
        self._serial_factory = serial_factory
        self._comports_fn = comports_fn
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = threading.Lock()
        self._channels: dict[str, SerialChannel] = {}

    def list_ports(self) -> list[dict[str, Any]]:
        return list_serial_ports(comports_fn=self._comports_fn)

    def open(
        self,
        *,
        name: str = "default",
        port: str,
        baudrate: int = 115200,
        framing: str = "8N1",
        idle_gap_ms: float = 20.0,
        dtr: bool | None = None,
        rts: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self._channels.get(name)
            if existing is not None and existing.is_open():
                raise RuntimeError(
                    f"serial channel '{name}' is already open on {existing.port}; close it first or use another name"
                )
            channel = SerialChannel(
                name=name,
                port=port,
                baudrate=baudrate,
                framing=framing,
                idle_gap_ms=idle_gap_ms,
                dtr=dtr,
                rts=rts,
                serial_factory=self._serial_factory,
                monotonic=self._monotonic,
                sleep=self._sleep,
            )
            status = channel.open(start_reader=True)
            self._channels[name] = channel
            return status

    def close(self, name: str | None = None, *, close_all: bool = False) -> dict[str, Any]:
        with self._lock:
            if close_all or name is None:
                closed = list(self._channels.keys())
                for ch in self._channels.values():
                    ch.close()
                self._channels.clear()
                return {"closed": closed, "count": len(closed)}
            target = self._channels.pop(name, None)
            if target is None:
                return {"closed": [], "count": 0, "note": f"serial channel '{name}' was not open"}
            target.close()
            return {"closed": [name], "count": 1}

    def get(self, name: str = "default") -> SerialChannel:
        with self._lock:
            ch = self._channels.get(name)
        if ch is None or not ch.is_open():
            raise RuntimeError(f"serial channel '{name}' is not open; open it first with serial(action='open', ...)")
        return ch

    def send(
        self,
        *,
        name: str = "default",
        tx_text: str | None = None,
        tx_hex: str | None = None,
        append: str | None = None,
    ) -> dict[str, Any]:
        payload = encode_tx_payload(tx_text=tx_text, tx_hex=tx_hex, append=append)
        return self.get(name).send(payload)

    def read(
        self,
        *,
        name: str = "default",
        limit: int | None = None,
        since_index: int | None = None,
        clear: bool = False,
        wait_ms: int = 0,
    ) -> dict[str, Any]:
        ch = self.get(name)
        frames = ch.buffer.read(limit=limit, since_index=since_index, clear=clear, wait_ms=wait_ms)
        return {
            "status": ch.status(),
            "count": len(frames),
            "frames": frames,
        }

    def exchange(
        self,
        *,
        name: str = "default",
        port: str | None = None,
        baudrate: int = 115200,
        framing: str = "8N1",
        idle_gap_ms: float | None = None,
        dtr: bool | None = None,
        rts: bool | None = None,
        tx_text: str | None = None,
        tx_hex: str | None = None,
        append: str | None = None,
        rx_mode: str = "idle_gap",
        timeout_ms: int = 1000,
        expected_len: int | None = None,
        until: str | None = None,
        expect: str | None = None,
        expect_hex: str | None = None,
        flush_rx: bool = True,
    ) -> dict[str, Any]:
        payload = encode_tx_payload(tx_text=tx_text, tx_hex=tx_hex, append=append)
        check_crc = "modbus_rtu" if (append or "").strip().lower() == "modbus_rtu" else None

        with self._lock:
            existing = self._channels.get(name)
        if existing is not None and existing.is_open() and (port is None or port == existing.port):
            return existing.exchange(
                payload,
                rx_mode=rx_mode,
                timeout_ms=timeout_ms,
                idle_gap_ms=idle_gap_ms,
                expected_len=expected_len,
                until=until,
                expect=expect,
                expect_hex=expect_hex,
                check_crc=check_crc,
                flush_rx=flush_rx,
            )

        if not port:
            raise ValueError(
                f"serial channel '{name}' is not open and no 'port' was supplied "
                "(pass port='COMx' or configure serial_ports/uart in debug_profile)"
            )

        temp = SerialChannel(
            name=name,
            port=port,
            baudrate=baudrate,
            framing=framing,
            idle_gap_ms=20.0 if idle_gap_ms is None else idle_gap_ms,
            dtr=dtr,
            rts=rts,
            serial_factory=self._serial_factory,
            monotonic=self._monotonic,
            sleep=self._sleep,
        )
        temp.open(start_reader=False)
        try:
            return temp.exchange(
                payload,
                rx_mode=rx_mode,
                timeout_ms=timeout_ms,
                idle_gap_ms=idle_gap_ms,
                expected_len=expected_len,
                until=until,
                expect=expect,
                expect_hex=expect_hex,
                check_crc=check_crc,
                flush_rx=flush_rx,
            )
        finally:
            temp.close()

    def stop(self) -> None:
        self.close(close_all=True)
