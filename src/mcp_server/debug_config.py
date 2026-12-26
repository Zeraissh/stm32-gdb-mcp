from pathlib import Path

import yaml

from .build import SUPPORTED_BUILD_KINDS

ALLOWED_SERVER_TYPES = {"openocd", "stlink", "jlink"}
ALLOWED_BUILD_KINDS = set(SUPPORTED_BUILD_KINDS) | {"auto"}
TOP_LEVEL_FIELDS = {
    "mcu",
    "board",
    "probe",
    "serial",
    "server_type",
    "server_args",
    "elf_path",
    "svd_path",
    "project_root",
    "rtt",
    "uart",
    "serial_ports",
    "swo",
    "reset",
    "hil",
    "hub",
    "build",
    "low_power_debug",
    "notes",
}


def load_debug_config(path: str) -> dict:
    config_path = Path(path).expanduser().resolve()
    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        data = {}
    else:
        data = dict(data)
        for field in ("elf_path", "svd_path", "project_root"):
            value = data.get(field)
            if isinstance(value, str) and value.strip():
                data[field] = _resolve_path(value, config_path.parent)
        if isinstance(data.get("swo"), dict):
            data["swo"] = dict(data["swo"])
            value = data["swo"].get("file")
            if isinstance(value, str) and value.strip():
                data["swo"]["file"] = _resolve_path(value, config_path.parent)
        if isinstance(data.get("build"), dict):
            data["build"] = dict(data["build"])
            for field in ("project", "build_dir", "directory", "cwd", "elf_path"):
                value = data["build"].get(field)
                if isinstance(value, str) and value.strip():
                    data["build"][field] = _resolve_path(value, config_path.parent)
    return {
        "path": str(config_path),
        "config": data,
        "validation": validate_debug_config(data),
    }


def save_debug_config(path: str, config: dict) -> dict:
    validation = validate_debug_config(config)
    config_path = Path(path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return {
        "path": str(config_path),
        "validation": validation,
    }


def validate_debug_config(config: dict) -> dict:
    errors = []
    warnings = []

    if not isinstance(config, dict):
        return {
            "valid": False,
            "errors": ["config must be an object"],
            "warnings": [],
        }

    unknown = sorted(set(config) - TOP_LEVEL_FIELDS)
    for field in unknown:
        warnings.append(f"unknown top-level field ignored by MCP: {field}")

    server_type = config.get("server_type")
    if server_type is not None and server_type not in ALLOWED_SERVER_TYPES:
        errors.append("server_type must be one of: jlink, openocd, stlink")

    _validate_non_empty_string(config, "serial", errors)
    _validate_non_empty_string(config, "elf_path", errors)
    _validate_non_empty_string(config, "svd_path", errors)
    _validate_non_empty_string(config, "project_root", errors)

    server_args = config.get("server_args")
    if server_args is not None and not _is_string_list(server_args):
        errors.append("server_args must be a list of strings")

    _validate_rtt(config.get("rtt"), errors)
    _validate_uart(config.get("uart"), errors)
    _validate_serial_ports(config.get("serial_ports"), errors)
    _validate_swo(config.get("swo"), errors)
    _validate_reset(config.get("reset"), errors)
    _validate_hil(config.get("hil"), errors)
    _validate_hub(config.get("hub"), errors)
    _validate_build(config.get("build"), errors)
    if config.get("low_power_debug") is not None and not isinstance(config.get("low_power_debug"), bool):
        errors.append("low_power_debug must be a boolean")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
    }


def _validate_non_empty_string(config: dict, field: str, errors: list[str]):
    value = config.get(field)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        errors.append(f"{field} must not be empty when provided")


def _validate_rtt(rtt, errors: list[str]):
    if rtt is None:
        return
    if not isinstance(rtt, dict):
        errors.append("rtt must be an object")
        return
    command = rtt.get("command")
    if command is not None and (not isinstance(command, str) or not command.strip()):
        errors.append("rtt.command must not be empty when provided")
    args = rtt.get("args")
    if args is not None and not _is_string_list(args):
        errors.append("rtt.args must be a list of strings")


def _validate_uart(uart, errors: list[str], prefix: str = "uart"):
    if uart is None:
        return
    if not isinstance(uart, dict):
        errors.append(f"{prefix} must be an object")
        return
    port = uart.get("port")
    if port is not None and (not isinstance(port, str) or not port.strip()):
        errors.append(f"{prefix}.port must not be empty when provided")
    baudrate = uart.get("baudrate")
    if baudrate is not None and (isinstance(baudrate, bool) or not isinstance(baudrate, int)):
        errors.append(f"{prefix}.baudrate must be an integer")
    timeout = uart.get("timeout")
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))):
        errors.append(f"{prefix}.timeout must be a number")
    framing = uart.get("framing")
    if framing is not None and (not isinstance(framing, str) or not framing.strip()):
        errors.append(f"{prefix}.framing must be a non-empty string")
    idle_gap_ms = uart.get("idle_gap_ms")
    if idle_gap_ms is not None and (isinstance(idle_gap_ms, bool) or not isinstance(idle_gap_ms, (int, float)) or idle_gap_ms < 0):
        errors.append(f"{prefix}.idle_gap_ms must be a non-negative number")
    for flag in ("dtr", "rts"):
        val = uart.get(flag)
        if val is not None and not isinstance(val, bool):
            errors.append(f"{prefix}.{flag} must be a boolean")


def _validate_serial_ports(serial_ports, errors: list[str]):
    if serial_ports is None:
        return
    if not isinstance(serial_ports, dict):
        errors.append("serial_ports must be an object keyed by channel name")
        return
    for name, entry in serial_ports.items():
        if not isinstance(name, str) or not name.strip():
            errors.append("serial_ports keys must be non-empty strings")
            continue
        _validate_uart(entry, errors, prefix=f"serial_ports.{name}")


def _validate_swo(swo, errors: list[str]):
    if swo is None:
        return
    if not isinstance(swo, dict):
        errors.append("swo must be an object")
        return
    command = swo.get("command")
    if command is not None and (not isinstance(command, str) or not command.strip()):
        errors.append("swo.command must not be empty when provided")
    file = swo.get("file")
    if file is not None and not isinstance(file, str):
        errors.append("swo.file must be a string")
    args = swo.get("args")
    if args is not None and not _is_string_list(args):
        errors.append("swo.args must be a list of strings")


def _validate_reset(reset, errors: list[str]):
    if reset is None:
        return
    if not isinstance(reset, dict):
        errors.append("reset must be an object")
        return
    strategy = reset.get("strategy")
    if strategy is not None and not isinstance(strategy, str):
        errors.append("reset.strategy must be a string")
    command = reset.get("command")
    if command is not None and (not isinstance(command, str) or not command.strip()):
        errors.append("reset.command must not be empty when provided")
    halt = reset.get("halt")
    if halt is not None and not isinstance(halt, bool):
        errors.append("reset.halt must be a boolean")


def _validate_hil(hil, errors: list[str]):
    if hil is None:
        return
    if not isinstance(hil, dict):
        errors.append("hil must be an object")
        return
    for field in ("flash", "halt", "read_cpuid", "read_dbgmcu_idcode"):
        value = hil.get(field)
        if value is not None and not isinstance(value, bool):
            errors.append(f"hil.{field} must be a boolean")
    for field in ("expected_core", "expected_device"):
        value = hil.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            errors.append(f"hil.{field} must be a non-empty string")


def _validate_hub(hub, errors: list[str]):
    if hub is None:
        return
    if not isinstance(hub, dict):
        errors.append("hub must be an object")
        return
    for field in ("port", "serial"):
        value = hub.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            errors.append(f"hub.{field} must not be empty when provided")

    channel = hub.get("channel")
    if channel is not None and (not isinstance(channel, int) or isinstance(channel, bool) or channel < 1):
        errors.append("hub.channel must be an integer >= 1 (channels are 1-based)")

    guard = hub.get("guard")
    if guard is not None and guard not in ("allow", "confirm", "dry_run"):
        errors.append("hub.guard must be one of: allow, confirm, dry_run")

    channel_map = hub.get("map")
    if channel_map is not None:
        if not isinstance(channel_map, dict):
            errors.append("hub.map must be an object keyed by channel number")
        else:
            for key, entry in channel_map.items():
                try:
                    number = int(key)
                except (TypeError, ValueError):
                    errors.append(f"hub.map key {key!r} must be a channel number")
                    continue
                if number < 1:
                    errors.append(f"hub.map key {key!r} must be >= 1 (channels are 1-based)")
                if not isinstance(entry, dict):
                    errors.append(f"hub.map[{number}] must be an object with serial and/or label")
                    continue
                # `key` is what hub(action=discover) writes for a probe with no
                # serial number: a USB-port-derived identity, stable while the
                # probe stays in that port. `usb_location` is the libusb bus-port
                # path OpenOCD takes for `adapter usb location`, which is how a
                # serial-less probe gets selected without disconnecting anyone.
                for field in ("serial", "label", "key", "usb_location"):
                    value = entry.get(field)
                    if value is not None and (not isinstance(value, str) or not value.strip()):
                        errors.append(f"hub.map[{number}].{field} must be a non-empty string")

    power_cycle = hub.get("power_cycle")
    if power_cycle is not None:
        if not isinstance(power_cycle, dict):
            errors.append("hub.power_cycle must be an object")
        else:
            for field in ("off_ms", "settle_ms"):
                value = power_cycle.get(field)
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                    errors.append(f"hub.power_cycle.{field} must be a non-negative number")


def _validate_build(build, errors: list[str]):
    if build is None:
        return
    if not isinstance(build, dict):
        errors.append("build must be an object")
        return
    kind = build.get("kind")
    if kind is not None and (not isinstance(kind, str) or kind.lower() not in ALLOWED_BUILD_KINDS):
        allowed = ", ".join(sorted(ALLOWED_BUILD_KINDS))
        errors.append(f"build.kind must be one of: {allowed}")
    for field in ("project", "build_dir", "directory", "preset", "target", "config", "uv4_path", "cwd", "elf_path"):
        value = build.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            errors.append(f"build.{field} must not be empty when provided")
    command = build.get("command")
    if command is not None and not _is_string_list(command):
        errors.append("build.command must be a list of strings")
    rebuild = build.get("rebuild")
    if rebuild is not None and not isinstance(rebuild, bool):
        errors.append("build.rebuild must be a boolean")
    timeout_sec = build.get("timeout_sec")
    if timeout_sec is not None and (
        isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or timeout_sec <= 0
    ):
        errors.append("build.timeout_sec must be a positive number")


def _is_string_list(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _resolve_path(value: str, base: Path) -> str:
    path = Path(value).expanduser()
    return str((path if path.is_absolute() else base / path).resolve())
