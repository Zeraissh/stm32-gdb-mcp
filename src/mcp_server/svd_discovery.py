"""Automatic SVD file discovery from local Keil CMSIS Packs, STM32CubeIDE/CLT, and project dirs.

Lets users decode STM32 peripheral registers without manually hunting for an ``.svd`` file:
given an MCU name (e.g. ``STM32L431CCT6``), scans standard local pack/IDE locations and
matches both exact stems (``STM32L431.svd``) and ST's wildcard naming (``STM32L4x1.svd``,
``STM32F40x.svd``, ``STM32F103xx.svd``).
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

SVD_DIRS_ENV = "STM32_GDB_MCP_SVD_DIRS"

_MCU_RE = re.compile(r"^(STM32[A-Z]\d)([A-Z0-9]{2,3})", re.IGNORECASE)


def default_svd_search_roots() -> list[Path]:
    """Return existing local directories that commonly hold STM32 CMSIS SVD files."""
    candidates: list[Path] = []

    env_val = os.environ.get(SVD_DIRS_ENV)
    if env_val:
        for raw in env_val.split(os.pathsep):
            if raw.strip():
                candidates.append(Path(raw.strip()).expanduser())

    home = Path.home()
    if sys.platform.startswith("win"):
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        candidates.extend([
            local_app / "Arm" / "Packs" / "Keil",
            Path(r"C:\Keil_v5\ARM\PACK\Keil"),
            Path(r"C:\Keil\ARM\PACK\Keil"),
            Path(r"C:\Arm\Packs\Keil"),
        ])
        st_root = Path(r"C:\ST")
        if st_root.is_dir():
            candidates.extend(sorted(st_root.glob("STM32Cube*"), reverse=True))
    elif sys.platform == "darwin":
        candidates.extend([
            home / ".cache" / "arm" / "packs" / "Keil",
            home / "Arm" / "Packs" / "Keil",
            Path("/Applications/STM32CubeIDE.app/Contents/Eclipse/plugins"),
        ])
        st_root = Path("/opt/ST")
        if st_root.is_dir():
            candidates.extend(sorted(st_root.glob("STM32Cube*"), reverse=True))
    else:
        candidates.extend([
            home / ".cache" / "arm" / "packs" / "Keil",
            home / "Arm" / "Packs" / "Keil",
            home / "st",
            Path("/opt/st"),
        ])

    existing: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            existing.append(resolved)
    return existing


def _stem_to_pattern(stem: str) -> re.Pattern[str]:
    """Convert an SVD filename stem like ``STM32L4x1`` or ``STM32F103xx`` into a regex."""
    upper = stem.upper()
    # Strip trailing _CM4 / _CM7 / _CM33 core suffixes when matching the base MCU name.
    base = re.sub(r"_CM\d+$", "", upper)
    parts: list[str] = []
    for ch in base:
        if ch == "X":
            parts.append("[0-9A-Z]")
        else:
            parts.append(re.escape(ch))
    return re.compile("^" + "".join(parts), re.IGNORECASE)


def score_svd_match(mcu: str, svd_path: Path) -> int:
    """Score how well ``svd_path`` matches ``mcu`` (0 = no match, 100 = exact line match)."""
    norm_mcu = re.sub(r"[^A-Za-z0-9]", "", (mcu or "")).upper()
    if not norm_mcu.startswith("STM32"):
        return 0

    stem = svd_path.stem.upper()
    clean_stem = re.sub(r"_CM\d+$", "", stem)
    if not clean_stem.startswith("STM32"):
        return 0

    # Family prefix must agree (e.g. STM32L4 == STM32L4, STM32F4 == STM32F4, STM32H7 == STM32H7).
    if norm_mcu[:7] != clean_stem[:7]:
        return 0

    # 1. Exact stem prefix match without wildcards (e.g. STM32L431.svd matches STM32L431CCT6)
    if "X" not in clean_stem and norm_mcu.startswith(clean_stem) and len(clean_stem) >= 9:
        return 100

    # 2. Wildcard stem match (e.g. STM32L4x1.svd or STM32L431xx.svd matches STM32L431CCT6)
    pattern = _stem_to_pattern(clean_stem)
    if pattern.match(norm_mcu):
        wildcard_count = clean_stem.count("X")
        return max(75, 95 - wildcard_count * 5)

    # 3. Same 8-char sub-line prefix (e.g. STM32L43x vs STM32L431)
    if len(norm_mcu) >= 8 and len(clean_stem) >= 8 and norm_mcu[:8] == clean_stem[:8]:
        return 60

    # 4. Same 7-char family (fallback)
    return 40


def _iter_svd_files(root: Path, max_depth: int = 6) -> Iterable[Path]:
    root_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        depth = len(current.parts) - root_depth
        if depth >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in {".git", ".venv", "venv", "node_modules", "__pycache__", "build"}
            )
        for fname in sorted(filenames):
            if fname.lower().endswith(".svd"):
                yield (current / fname).resolve()


def discover_svd(
    mcu: str | None,
    *,
    project_root: str | Path | None = None,
    search_roots: list[str | Path] | None = None,
    max_candidates: int = 5,
) -> dict[str, Any]:
    """Find the best matching local ``.svd`` file for ``mcu``."""
    if not mcu or not mcu.strip():
        return {"mcu": mcu, "found": False, "best": None, "candidates": []}

    roots_with_source: list[tuple[Path, str]] = []
    if project_root:
        pr = Path(project_root).expanduser().resolve()
        if pr.is_dir():
            roots_with_source.append((pr, "project"))

    if search_roots is not None:
        for raw in search_roots:
            p = Path(raw).expanduser().resolve()
            if p.is_dir():
                roots_with_source.append((p, "custom"))
    else:
        for p in default_svd_search_roots():
            roots_with_source.append((p, "pack"))

    scored: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()
    for root, source in roots_with_source:
        for svd_path in _iter_svd_files(root):
            if svd_path in seen_paths:
                continue
            seen_paths.add(svd_path)
            score = score_svd_match(mcu, svd_path)
            if score <= 0:
                continue
            bonus = 5 if source == "project" else 0
            scored.append({
                "path": str(svd_path),
                "filename": svd_path.name,
                "score": score + bonus,
                "source": source,
            })

    scored.sort(key=lambda item: (item["score"], item["path"]), reverse=True)
    top = scored[:max_candidates]
    return {
        "mcu": mcu,
        "found": bool(top),
        "best": top[0] if top else None,
        "candidates": top,
    }
