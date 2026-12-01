"""Program a raw BIN through the GDB server that is already running.

GDB's ``load`` only understands ELF. A Keil AXF that this server refuses
(``elf_layout_unsupported``) is flashed completely once ``fromelf --bin`` has
turned it into a flat image and that image is written at the flash base.
OpenOCD does that with ``program <file> <address> verify``; J-Link with
``loadbin`` and ``verifybin``. st-util has no equivalent.
"""

from __future__ import annotations

_ELF_MAGIC = b"\x7fELF"
_DEFAULT_FLASH_BASE = 0x08000000


def is_raw_bin(path: str) -> bool:
    """True when ``path`` should be programmed as a flat binary, not an ELF.

    The suffix decides, unless the file is readable and is actually an ELF
    (a misnamed image must not be written byte-for-byte over flash). A missing
    ``.bin`` is still a BIN: the server reports the missing file itself.
    """
    if not str(path).lower().endswith(".bin"):
        return False
    try:
        with open(path, "rb") as handle:
            magic = handle.read(4)
    except OSError:
        return True
    return magic != _ELF_MAGIC


def parse_load_address(value, default: int = _DEFAULT_FLASH_BASE) -> int:
    """A 32-bit load address. ``None`` is the STM32 flash base."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(
            f"address must be an integer or a hex string such as '0x08000000', got {value!r}"
        )
    try:
        parsed = int(value, 0) if isinstance(value, str) else value
    except ValueError as exc:
        raise ValueError(
            f"address must be an integer or a hex string such as '0x08000000', got {value!r}"
        ) from exc
    if parsed < 0 or parsed > 0xFFFFFFFF:
        raise ValueError(f"address {parsed:#x} is outside a 32-bit load address")
    return parsed


def _quoted_path(path: str) -> str:
    """Same quoting ``gdb_client.gdb_path`` uses, without importing that module."""
    normalized = str(path).replace("\\", "/").replace('"', '\\"')
    return f'"{normalized}"'


def binary_program_commands(server_type: str | None, path: str, address: int) -> list[str]:
    """Monitor commands that program ``path`` at ``address`` and verify it.

    ``exit`` is never passed: OpenOCD's ``program ... exit`` shuts the server
    down, which drops the debug session. ``reset`` is left to the caller so a
    BIN flash and an ELF flash share one reset policy.
    """
    kind = (server_type or "").lower()
    quoted = _quoted_path(path)
    addr = f"0x{address:08x}"
    if kind == "openocd":
        return [f"monitor program {quoted} {addr} verify"]
    if kind == "jlink":
        # The comma is part of the SEGGER command syntax.
        return [
            f"monitor loadbin {quoted}, {addr}",
            f"monitor verifybin {quoted}, {addr}",
        ]
    if kind == "stlink":
        raise ValueError(
            "st-util cannot program a raw BIN. Start the session with OpenOCD "
            "(server_type=openocd) and call flash_firmware on the .bin, or flash an ELF/AXF."
        )
    raise ValueError(
        f"Cannot program a BIN through server type {server_type!r}. "
        "Use an OpenOCD session, or flash an ELF/AXF."
    )
