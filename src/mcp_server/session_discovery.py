"""Work out a debug-session configuration when the caller gave none.

``session(action=start)`` with no arguments on a fresh server used to fail
with "server_type is required and the active debug profile is EMPTY", which
cost the agent a round trip to inspect_project, another to suggest_server_args
and often a third to debug_config(action=load) -- all for facts that are sitting
in the firmware project directory.

:func:`discover_start_config` gathers them, without touching hardware:

1. the project root: the profile's ``project_root``, else
   ``STM32_GDB_MCP_PROJECT_ROOT``, else the server's working directory when it
   looks like a firmware project (an .ioc, a Keil project, CMakeLists.txt, ...);
2. a debug-config YAML in that root, loaded only when exactly ONE file there
   is recognisably a debug config (it must define ``server_type`` or ``mcu``
   and pass validation -- a docker-compose.yml is never mistaken for one);
3. the MCU from a CubeMX .ioc or a Keil ``<Device>``, and the ELF when the
   project holds exactly one;
4. ``server_type=openocd`` when nothing names one: it drives ST-Link,
   CMSIS-DAP and J-Link probes alike.

Everything found is reported back, so the agent can see (and correct) what was
assumed instead of discovering it from a later surprise.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import yaml

from .debug_config import load_debug_config, validate_debug_config

PROJECT_ROOT_ENV = "STM32_GDB_MCP_PROJECT_ROOT"
_PROJECT_MARKERS = ("*.ioc", "*.uvprojx", "*.uvproj", "CMakeLists.txt", "Makefile", "platformio.ini",
                    "CMakePresets.json", "*.cproject", ".cproject")
_CONFIG_DIRS = (".", ".vscode", "debug", "config", ".stm32-gdb-mcp")
_CONFIG_KEYS = {"server_type", "mcu"}


def looks_like_firmware_project(path: Path) -> bool:
    try:
        return any(next(path.glob(pattern), None) is not None for pattern in _PROJECT_MARKERS)
    except OSError:
        return False


def resolve_project_root(profile: dict, cwd: str | None = None) -> tuple[str | None, str | None]:
    """(root, source) -- source is profile | env | cwd; (None, None) when nothing qualifies."""
    if profile.get("project_root"):
        return str(Path(profile["project_root"]).expanduser().resolve()), "profile"
    env_root = os.environ.get(PROJECT_ROOT_ENV, "").strip()
    if env_root:
        return str(Path(env_root).expanduser().resolve()), "env"
    here = Path(cwd or os.getcwd()).resolve()
    if looks_like_firmware_project(here):
        return str(here), "cwd"
    return None, None


def find_debug_configs(root: str) -> list[str]:
    """YAML files directly under the root (or a few conventional subdirs) that are debug configs."""
    found: list[str] = []
    base = Path(root)
    for sub in _CONFIG_DIRS:
        directory = (base / sub).resolve()
        if not directory.is_dir():
            continue
        for path in sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")]):
            try:
                if path.stat().st_size > 256 * 1024:
                    continue
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict) or not (_CONFIG_KEYS & set(data)):
                continue
            if not validate_debug_config(data).get("valid"):
                continue
            if str(path) not in found:
                found.append(str(path))
    return found


def _keil_device(root: Path) -> str | None:
    for path in [*root.rglob("*.uvprojx"), *root.rglob("*.uvproj")][:5]:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(r"<Device>\s*([^<\s]+)\s*</Device>", text)
        if match:
            return match.group(1)
    return None


def discover_start_config(profile: dict, cwd: str | None = None) -> dict:
    """What a zero-argument start can use. Pure: reads files, changes nothing.

    Returns ``{"project_root", "root_source", "config_path", "config_candidates",
    "profile_updates", "notes"}``; ``profile_updates`` holds only fields the
    profile does not already define.
    """
    from .project_inspector import inspect_project

    result: dict = {"profile_updates": {}, "notes": []}
    root, source = resolve_project_root(profile, cwd)
    result["project_root"] = root
    result["root_source"] = source
    if root is None:
        result["notes"].append(
            f"no project root: set debug_profile project_root, {PROJECT_ROOT_ENV}, or start the server in the "
            "firmware directory")
        return result

    effective = dict(profile)
    if not profile.get("server_type") and not profile.get("mcu"):
        candidates = find_debug_configs(root)
        result["config_candidates"] = candidates
        if len(candidates) == 1:
            loaded = load_debug_config(candidates[0])
            result["config_path"] = loaded["path"]
            effective.update(loaded["config"])
        elif len(candidates) > 1:
            result["notes"].append(
                f"{len(candidates)} debug configs found; load one with debug_config(action=load, path=...)")

    updates: dict = {}
    if "project_root" not in effective:
        updates["project_root"] = root
    if not effective.get("mcu") or not effective.get("elf_path"):
        inspected = inspect_project(root, effective)
        mcu = effective.get("mcu") or inspected.get("mcu") or _keil_device(Path(root))
        if mcu and not effective.get("mcu"):
            updates["mcu"] = mcu
            result["notes"].append(f"mcu {mcu} from the project files")
        elves = (inspected.get("files") or {}).get("elf") or []
        if not effective.get("elf_path"):
            if len(elves) == 1:
                updates["elf_path"] = elves[0]
            elif len(elves) > 1:
                result["notes"].append(f"{len(elves)} ELF files found; set elf_path to load symbols")
    if not effective.get("server_type"):
        updates["server_type"] = "openocd"
        result["notes"].append("server_type defaulted to openocd (works with ST-Link, CMSIS-DAP and J-Link)")
    result["profile_updates"] = updates
    return result
