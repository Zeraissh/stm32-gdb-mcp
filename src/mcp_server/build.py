"""Build firmware via Keil µVision, CMake, make, CMSIS-Toolbox, PlatformIO, Cargo, or custom commands.

Closes the loop from "fix the code" to "rebuild → flash → debug" without leaving
the agent. Also detects host build tools and discovers project build candidates
so callers can auto-build when unambiguous or present clear choices when multiple
toolchains exist. Keil output (`.axf`) is ELF/DWARF, so it debugs through the
existing GDB tools exactly like a GCC `.elf`.
"""

import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Common Keil µVision install locations for the UV4 command-line builder.
KEIL_DEFAULT_PATHS = [
    r"C:\Keil_v5\UV4\UV4.exe",
    r"C:\Keil\UV4\UV4.exe",
    r"C:\Keil_v5\ARM\UV4\UV4.exe",
]

SUPPORTED_BUILD_KINDS = ("keil", "cmake", "make", "cbuild", "platformio", "cargo", "custom")

_IGNORED_SCAN_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    "CMakeFiles",
    ".pio",
    "target",
}

# Recommendation priority (lower number = preferred when multiple runnable candidates exist).
_KIND_PRIORITY = {
    "cmake": 10,
    "cbuild": 20,
    "make": 30,
    "keil": 40,
    "platformio": 50,
    "cargo": 60,
}


def find_uv4() -> str | None:
    for path in KEIL_DEFAULT_PATHS:
        if os.path.isfile(path):
            return path
    return shutil.which("UV4") or shutil.which("UV4.exe")


def detect_build_tools(
    which: Callable[[str], str | None] | None = None,
    uv4_finder: Callable[[], str | None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Detect which firmware build tools are available on this host."""
    resolver = which or shutil.which
    uv4_path = (uv4_finder() if uv4_finder is not None else find_uv4())
    if not uv4_path:
        uv4_path = resolver("UV4") or resolver("UV4.exe")

    def _first(*names: str) -> str | None:
        for name in names:
            found = resolver(name)
            if found:
                return found
        return None

    tool_paths = {
        "uv4": uv4_path,
        "cmake": _first("cmake"),
        "make": _first("make", "mingw32-make", "gmake"),
        "ninja": _first("ninja"),
        "arm_none_eabi_gcc": _first("arm-none-eabi-gcc"),
        "cbuild": _first("cbuild"),
        "pio": _first("pio", "platformio"),
        "cargo": _first("cargo"),
    }
    return {
        name: {"available": bool(path), "path": path}
        for name, path in tool_paths.items()
    }


def _iter_scan_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_SCAN_DIRS)
        base = Path(dirpath)
        for filename in sorted(filenames):
            yield (base / filename).resolve()


def _rel_label(path: Path, root: Path) -> str:
    try:
        rel = path.relative_to(root).as_posix()
        return rel or "."
    except ValueError:
        return str(path)


def _parse_keil_targets(uvproj_path: Path) -> list[str]:
    try:
        tree = ET.parse(uvproj_path)
    except (ET.ParseError, OSError):
        return []
    targets: list[str] = []
    for elem in tree.iter("TargetName"):
        name = (elem.text or "").strip()
        if name and name not in targets:
            targets.append(name)
    return targets


def _parse_cmake_presets(presets_path: Path) -> list[str]:
    try:
        data = json.loads(presets_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []

    names: list[str] = []
    build_presets = data.get("buildPresets")
    if isinstance(build_presets, list):
        for entry in build_presets:
            if isinstance(entry, dict) and not entry.get("hidden"):
                name = entry.get("name")
                if isinstance(name, str) and name.strip() and name not in names:
                    names.append(name.strip())
    if names:
        return names

    configure_presets = data.get("configurePresets")
    if isinstance(configure_presets, list):
        for entry in configure_presets:
            if isinstance(entry, dict) and not entry.get("hidden"):
                name = entry.get("name")
                if isinstance(name, str) and name.strip() and name not in names:
                    names.append(name.strip())
    return names


def _parse_platformio_envs(ini_path: Path) -> list[str]:
    try:
        lines = ini_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    envs: list[str] = []
    for line in lines:
        match = re.match(r"^\s*\[env:([^\]]+)\]\s*$", line)
        if match:
            env_name = match.group(1).strip()
            if env_name and env_name not in envs:
                envs.append(env_name)
    return envs


def discover_build_candidates(
    project_root: str | None,
    host_tools: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scan a project directory and match build entrypoints against available host tools."""
    tools = host_tools if host_tools is not None else detect_build_tools()
    if not project_root:
        return {
            "selection_status": "none",
            "recommended": None,
            "candidates": [],
            "host_tools": tools,
        }

    root = Path(project_root).expanduser().resolve()
    if not root.is_dir():
        return {
            "selection_status": "none",
            "recommended": None,
            "candidates": [],
            "host_tools": tools,
        }

    uvproj_files: list[Path] = []
    cmake_preset_files: list[Path] = []
    cmake_lists_files: list[Path] = []
    cmake_cache_dirs: set[Path] = set()
    makefiles: list[Path] = []
    csolution_files: list[Path] = []
    pio_files: list[Path] = []
    cargo_files: list[Path] = []

    for path in _iter_scan_files(root):
        name = path.name
        lower = name.lower()
        if lower.endswith((".uvprojx", ".uvproj")):
            uvproj_files.append(path)
        elif name in ("CMakePresets.json", "CMakeUserPresets.json"):
            cmake_preset_files.append(path)
        elif name == "CMakeLists.txt":
            cmake_lists_files.append(path)
        elif name == "CMakeCache.txt":
            cmake_cache_dirs.add(path.parent)
        elif name in ("Makefile", "makefile", "GNUmakefile"):
            makefiles.append(path)
        elif lower.endswith((".csolution.yml", ".csolution.yaml")):
            csolution_files.append(path)
        elif lower == "platformio.ini":
            pio_files.append(path)
        elif name == "Cargo.toml":
            cargo_files.append(path)

    candidates: list[dict[str, Any]] = []
    cmake_avail = bool(tools.get("cmake", {}).get("available"))
    make_avail = bool(tools.get("make", {}).get("available"))
    uv4_avail = bool(tools.get("uv4", {}).get("available"))
    gcc_avail = bool(tools.get("arm_none_eabi_gcc", {}).get("available"))
    cbuild_avail = bool(tools.get("cbuild", {}).get("available"))
    pio_avail = bool(tools.get("pio", {}).get("available"))
    cargo_avail = bool(tools.get("cargo", {}).get("available"))

    # 1. CMake presets (highest signal when present)
    seen_preset_keys: set[tuple[str, str]] = set()
    has_cmake_presets = False
    for preset_file in cmake_preset_files:
        for preset_name in _parse_cmake_presets(preset_file):
            key = (str(preset_file.parent), preset_name)
            if key in seen_preset_keys:
                continue
            seen_preset_keys.add(key)
            has_cmake_presets = True
            warnings = [] if gcc_avail else ["arm-none-eabi-gcc not found on PATH"]
            candidates.append({
                "id": f"cmake:preset:{preset_name}",
                "kind": "cmake",
                "label": f"CMake preset '{preset_name}' ({_rel_label(preset_file, root)})",
                "configured": True,
                "available": cmake_avail,
                "missing_tools": [] if cmake_avail else ["cmake"],
                "warnings": warnings,
                "build_args": {
                    "kind": "cmake",
                    "preset": preset_name,
                    "cwd": str(preset_file.parent),
                },
            })

    # 2. Configured CMake build directories (CMakeCache.txt)
    for cache_dir in sorted(cmake_cache_dirs):
        rel = _rel_label(cache_dir, root)
        warnings = [] if gcc_avail else ["arm-none-eabi-gcc not found on PATH"]
        candidates.append({
            "id": f"cmake:{rel}",
            "kind": "cmake",
            "label": f"CMake build dir '{rel}'",
            "configured": True,
            "available": cmake_avail,
            "missing_tools": [] if cmake_avail else ["cmake"],
            "warnings": warnings,
            "build_args": {
                "kind": "cmake",
                "build_dir": str(cache_dir),
            },
        })

    # 3. Unconfigured CMakeLists.txt (only if no presets and no configured build dirs)
    if cmake_lists_files and not has_cmake_presets and not cmake_cache_dirs:
        top_cmake = min(cmake_lists_files, key=lambda p: (len(p.parts), str(p)))
        rel = _rel_label(top_cmake, root)
        candidates.append({
            "id": f"cmake:unconfigured:{rel}",
            "kind": "cmake",
            "label": f"CMake project '{rel}' (not configured yet)",
            "configured": False,
            "available": False,
            "missing_tools": [] if cmake_avail else ["cmake"],
            "reason": "CMakeLists.txt found but no configured build directory (CMakeCache.txt) or CMakePresets.json yet",
            "warnings": [] if gcc_avail else ["arm-none-eabi-gcc not found on PATH"],
            "build_args": {
                "kind": "cmake",
                "source_dir": str(top_cmake.parent),
                "build_dir": str(top_cmake.parent / "build"),
            },
        })

    # 4. Keil uVision projects
    for uvproj in uvproj_files:
        rel = _rel_label(uvproj, root)
        targets = _parse_keil_targets(uvproj)
        build_args: dict[str, Any] = {
            "kind": "keil",
            "project": str(uvproj),
        }
        if len(targets) == 1:
            build_args["target"] = targets[0]
        candidate: dict[str, Any] = {
            "id": f"keil:{rel}",
            "kind": "keil",
            "label": f"Keil uVision '{rel}'",
            "configured": True,
            "available": uv4_avail,
            "missing_tools": [] if uv4_avail else ["UV4.exe"],
            "build_args": build_args,
        }
        if targets:
            candidate["targets"] = targets
        if not uv4_avail:
            candidate["reason"] = "Keil uVision (UV4.exe) not found on this host"
        candidates.append(candidate)

    # 5. Makefiles (skip Makefiles generated inside a CMake build directory)
    for mf in makefiles:
        if mf.parent in cmake_cache_dirs:
            continue
        rel_dir = _rel_label(mf.parent, root)
        warnings = [] if gcc_avail else ["arm-none-eabi-gcc not found on PATH"]
        candidates.append({
            "id": f"make:{rel_dir}",
            "kind": "make",
            "label": f"Makefile in '{rel_dir}'",
            "configured": True,
            "available": make_avail,
            "missing_tools": [] if make_avail else ["make"],
            "warnings": warnings,
            "build_args": {
                "kind": "make",
                "directory": str(mf.parent),
            },
        })

    # 6. CMSIS-Toolbox (.csolution.yml)
    for csol in csolution_files:
        rel = _rel_label(csol, root)
        candidates.append({
            "id": f"cbuild:{rel}",
            "kind": "cbuild",
            "label": f"CMSIS-Toolbox '{rel}'",
            "configured": True,
            "available": cbuild_avail,
            "missing_tools": [] if cbuild_avail else ["cbuild"],
            "build_args": {
                "kind": "cbuild",
                "project": str(csol),
            },
        })

    # 7. PlatformIO (platformio.ini)
    for pio_ini in pio_files:
        rel = _rel_label(pio_ini, root)
        envs = _parse_platformio_envs(pio_ini)
        build_args = {
            "kind": "platformio",
            "directory": str(pio_ini.parent),
        }
        if len(envs) == 1:
            build_args["target"] = envs[0]
        candidate = {
            "id": f"platformio:{rel}",
            "kind": "platformio",
            "label": f"PlatformIO '{rel}'",
            "configured": True,
            "available": pio_avail,
            "missing_tools": [] if pio_avail else ["pio"],
            "build_args": build_args,
        }
        if envs:
            candidate["targets"] = envs
        candidates.append(candidate)

    # 8. Cargo (Rust)
    for cargo_toml in cargo_files:
        rel = _rel_label(cargo_toml, root)
        candidates.append({
            "id": f"cargo:{rel}",
            "kind": "cargo",
            "label": f"Cargo '{rel}'",
            "configured": True,
            "available": cargo_avail,
            "missing_tools": [] if cargo_avail else ["cargo"],
            "build_args": {
                "kind": "cargo",
                "cwd": str(cargo_toml.parent),
            },
        })

    runnable = [c for c in candidates if c["available"] and c.get("configured", True)]
    runnable.sort(
        key=lambda c: (
            _KIND_PRIORITY.get(c["kind"], 99),
            0 if c["id"].startswith("cmake:preset:") else 1,
            c["id"],
        )
    )

    if not candidates:
        status = "none"
        recommended = None
    elif len(runnable) == 0:
        status = "unavailable"
        recommended = None
    elif len(runnable) == 1:
        status = "ready"
        recommended = runnable[0]
    else:
        status = "ambiguous"
        recommended = runnable[0]

    return {
        "selection_status": status,
        "recommended": recommended,
        "candidates": candidates,
        "host_tools": tools,
    }


def resolve_build_command(
    kind,
    project=None,
    build_dir=None,
    directory=None,
    target=None,
    config=None,
    rebuild=False,
    uv4_path=None,
    log_path=None,
    command=None,
    preset=None,
):
    """Construct the build argv for a toolchain. Pure and unit-tested."""
    normalized = (kind or "").lower()

    if normalized == "keil":
        if not project:
            raise ValueError("keil build requires 'project' (a .uvprojx/.uvproj path)")
        cmd = [uv4_path or "UV4", "-r" if rebuild else "-b", project, "-j0"]
        if target:
            cmd += ["-t", target]
        if log_path:
            cmd += ["-o", log_path]
        return cmd

    if normalized == "cmake":
        if preset:
            cmd = ["cmake", "--build", "--preset", preset]
        elif build_dir:
            cmd = ["cmake", "--build", build_dir]
        else:
            raise ValueError("cmake build requires 'build_dir' or 'preset'")
        if target:
            cmd += ["--target", target]
        if config:
            cmd += ["--config", config]
        if rebuild:
            cmd.append("--clean-first")
        return cmd

    if normalized == "make":
        if not directory:
            raise ValueError("make build requires 'directory'")
        cmd = ["make", "-C", directory]
        if target:
            cmd.append(target)
        return cmd

    if normalized == "cbuild":
        if not project:
            raise ValueError("cbuild requires 'project' (a .csolution.yml path)")
        cmd = ["cbuild", project]
        if target:
            cmd += ["--context", target]
        if rebuild:
            cmd.append("--rebuild")
        return cmd

    if normalized == "platformio":
        cmd = ["pio", "run"]
        if directory:
            cmd += ["-d", directory]
        if target:
            cmd += ["-e", target]
        return cmd

    if normalized == "cargo":
        cmd = ["cargo", "build"]
        if config and config.lower() == "release":
            cmd.append("--release")
        if target:
            cmd += ["--bin", target]
        return cmd

    if normalized == "custom":
        if not command:
            raise ValueError("custom build requires 'command' (a list of argv strings)")
        return list(command)

    raise ValueError(
        f"Unsupported build kind: {kind!r}. Use {', '.join(SUPPORTED_BUILD_KINDS)}."
    )


def is_build_success(kind, returncode) -> bool:
    """Keil UV4 returns 1 for warnings-only (still a usable build); others need 0."""
    if (kind or "").lower() == "keil":
        return returncode <= 1
    return returncode == 0


def parse_keil_built_target(output: str) -> str | None:
    """Extract the target UV4 reports it actually built."""
    match = re.search(r"(?:Build|Rebuild) target '([^']+)'", output or "")
    return match.group(1) if match else None


def resolve_cmake_configure_command(
    source_dir: str | None = None,
    build_dir: str | None = None,
    preset: str | None = None,
) -> list[str]:
    """Construct the CMake configure argv for unconfigured CMake projects."""
    if preset:
        return ["cmake", "--preset", preset]
    if not source_dir or not build_dir:
        raise ValueError("cmake configure requires 'preset' or both 'source_dir' and 'build_dir'")
    return ["cmake", "-S", source_dir, "-B", build_dir]


# GCC / ArmClang / Clang: path/file.c:42:13: error: expected ';' before '}' token
_GCC_DIAG_RE = re.compile(
    r"^(?P<file>(?:[A-Za-z]:)?[^:\r\n]+?):(?P<line>\d+)(?::(?P<col>\d+))?:\s*"
    r"(?P<severity>fatal error|error|warning):\s*(?P<message>.+?)\s*$"
)
# Keil ArmCC (UV4): ..\Core\Src\main.c(42): error:  #65: expected a ";"
_KEIL_DIAG_RE = re.compile(
    r"^(?P<file>[^(\r\n]+?)\((?P<line>\d+)\):\s*"
    r"(?P<severity>error|warning):\s*(?:#(?P<code>\d+(?:-[A-Z])?):\s*)?(?P<message>.+?)\s*$",
    re.IGNORECASE,
)
# Keil armlink: .\Objects\app.axf: Error: L6218E: Undefined symbol foo (referred from main.o).
_KEIL_LINK_RE = re.compile(
    r"^(?:(?P<file>[^:\r\n]+?):\s*)?(?P<severity>Error|Warning):\s*(?P<code>L\d+[EW]):\s*(?P<message>.+?)\s*$"
)
# GNU ld undefined reference: main.c:12: undefined reference to `foo'
_LD_UNDEF_RE = re.compile(
    r"^(?P<file>(?:[A-Za-z]:)?[^:\r\n]+?):(?P<line>\d+):\s*(?P<message>undefined reference to .+?)\s*$"
)
# CMake Error at CMakeLists.txt:15 (target_link_libraries):
_CMAKE_DIAG_RE = re.compile(
    r"^CMake\s+(?P<severity>Error|Warning)(?:\s+\([^)]+\))?\s+at\s+(?P<file>[^:\r\n]+?):(?P<line>\d+)(?:\s+\([^)]*\))?:\s*(?P<message>.*)\s*$"
)


def _resolve_diag_file(file_str: str, base_dirs: list[str] | None) -> Path | None:
    if not file_str:
        return None
    raw = Path(file_str)
    if raw.is_absolute() and raw.is_file():
        return raw
    for base in base_dirs or []:
        if not base:
            continue
        base_path = Path(base).expanduser()
        if base_path.is_file():
            base_path = base_path.parent
        candidate = (base_path / file_str).resolve()
        if candidate.is_file():
            return candidate
    if raw.is_file():
        return raw.resolve()
    return None


def _read_source_snippet(path: Path, line_no: int, context_lines: int = 3) -> list[dict[str, Any]] | None:
    if line_no < 1 or context_lines < 0:
        return None
    try:
        all_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if line_no > len(all_lines):
        return None
    start = max(1, line_no - context_lines)
    end = min(len(all_lines), line_no + context_lines)
    snippet: list[dict[str, Any]] = []
    for num in range(start, end + 1):
        row: dict[str, Any] = {"line": num, "text": all_lines[num - 1]}
        if num == line_no:
            row["highlight"] = True
        snippet.append(row)
    return snippet


def parse_build_diagnostics(
    output: str,
    max_items: int = 50,
    base_dirs: list[str] | None = None,
    context_lines: int = 3,
    max_snippets: int = 10,
) -> dict[str, Any]:
    """Parse structured compiler/linker/CMake errors and warnings from build output."""
    diagnostics: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None, int | None, int | None, str]] = set()
    error_count = 0
    warning_count = 0
    snippets_attached = 0

    lines = (output or "").splitlines()
    for idx, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            continue

        entry: dict[str, Any] | None = None

        m = _GCC_DIAG_RE.match(line)
        if m:
            sev = "error" if "error" in m.group("severity").lower() else "warning"
            entry = {
                "file": m.group("file").strip(),
                "line": int(m.group("line")),
                "col": int(m.group("col")) if m.group("col") else None,
                "severity": sev,
                "message": m.group("message").strip(),
            }
        elif (m := _KEIL_DIAG_RE.match(line)):
            sev = m.group("severity").lower()
            entry = {
                "file": m.group("file").strip(),
                "line": int(m.group("line")),
                "col": None,
                "severity": sev,
                "message": m.group("message").strip(),
            }
            if m.group("code"):
                entry["code"] = f"#{m.group('code')}"
        elif (m := _KEIL_LINK_RE.match(line)):
            sev = m.group("severity").lower()
            entry = {
                "file": m.group("file").strip() if m.group("file") else None,
                "line": None,
                "col": None,
                "severity": sev,
                "code": m.group("code"),
                "message": m.group("message").strip(),
            }
        elif (m := _LD_UNDEF_RE.match(line)):
            entry = {
                "file": m.group("file").strip(),
                "line": int(m.group("line")),
                "col": None,
                "severity": "error",
                "message": m.group("message").strip(),
            }
        elif (m := _CMAKE_DIAG_RE.match(line)):
            sev = m.group("severity").lower()
            msg = m.group("message").strip()
            if not msg and idx + 1 < len(lines):
                msg = lines[idx + 1].strip()
            entry = {
                "file": m.group("file").strip(),
                "line": int(m.group("line")),
                "col": None,
                "severity": sev,
                "message": msg or "CMake error",
            }

        if entry is None:
            continue

        key = (entry["severity"], entry.get("file"), entry.get("line"), entry.get("col"), entry["message"])
        if key in seen:
            continue
        seen.add(key)

        if entry["severity"] == "error":
            error_count += 1
        else:
            warning_count += 1

        if len(diagnostics) < max_items:
            cleaned = {k: v for k, v in entry.items() if v is not None}
            if (
                base_dirs is not None
                and entry["severity"] == "error"
                and snippets_attached < max_snippets
                and isinstance(entry.get("file"), str)
                and isinstance(entry.get("line"), int)
            ):
                resolved_file = _resolve_diag_file(entry["file"], base_dirs)
                if resolved_file is not None:
                    snippet = _read_source_snippet(resolved_file, entry["line"], context_lines=context_lines)
                    if snippet:
                        cleaned["snippet"] = snippet
                        snippets_attached += 1
            diagnostics.append(cleaned)

    return {
        "diagnostics": diagnostics,
        "error_count": error_count,
        "warning_count": warning_count,
    }


def find_latest_artifact(search_roots: list[str], modified_after: float | None = None) -> str | None:
    """Return the most recently modified ELF/AXF artifact under ``search_roots``."""
    best_path: Path | None = None
    best_mtime = -1.0
    fallback_path: Path | None = None
    fallback_mtime = -1.0
    seen_roots: set[Path] = set()

    for raw in search_roots:
        if not raw:
            continue
        root = Path(raw).expanduser().resolve()
        if root.is_file():
            root = root.parent
        if not root.is_dir() or root in seen_roots:
            continue
        seen_roots.add(root)
        for path in _iter_scan_files(root):
            if path.suffix.lower() not in (".elf", ".axf"):
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime > fallback_mtime:
                fallback_mtime = mtime
                fallback_path = path
            if modified_after is not None and mtime >= modified_after - 1.0 and mtime > best_mtime:
                best_mtime = mtime
                best_path = path

    chosen = best_path or fallback_path
    return str(chosen) if chosen else None


def run_build(argv, timeout=600, cwd=None, log_path=None) -> dict:
    """Run the build and capture output (preferring Keil's -o log file when present)."""
    # stdin=DEVNULL: never let the build inherit the MCP server's JSON-RPC stdin
    # (a build step that reads stdin would otherwise hang the whole server).
    proc = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, cwd=cwd
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    if log_path and os.path.isfile(log_path):
        try:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                file_output = f.read()
            if file_output.strip():
                output = file_output
        except OSError:
            pass
    return {"returncode": proc.returncode, "output": output}
