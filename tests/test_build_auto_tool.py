"""End-to-end tests for build_firmware auto-detection, user choice, and profile memory."""

import asyncio
import json

from mcp_server import build as build_mod
from mcp_server import server


def _call_tool(name: str, arguments: dict) -> dict:
    result = asyncio.run(server.handle_call_tool(name, arguments))
    return json.loads(result[0].text)


def test_build_firmware_auto_single_candidate_and_remember(tmp_path, monkeypatch):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "CMakeCache.txt").write_text("CMAKE_PROJECT_NAME:STATIC=app\n", encoding="utf-8")
    elf = build_dir / "app.elf"
    elf.write_bytes(b"\x7fELF")

    # Reset profile cleanly
    monkeypatch.setattr(server, "debug_profile", server.DebugProfileStore())
    monkeypatch.setattr(
        build_mod,
        "detect_build_tools",
        lambda **_: {
            "cmake": {"available": True, "path": "/usr/bin/cmake"},
            "arm_none_eabi_gcc": {"available": True, "path": "/usr/bin/arm-none-eabi-gcc"},
            "uv4": {"available": False, "path": None},
            "make": {"available": False, "path": None},
            "ninja": {"available": False, "path": None},
            "cbuild": {"available": False, "path": None},
            "pio": {"available": False, "path": None},
            "cargo": {"available": False, "path": None},
        },
    )
    executed = []

    def fake_run_build(argv, timeout=600, cwd=None, log_path=None):
        executed.append((argv, cwd))
        return {"returncode": 0, "output": "Built target app.elf\n"}

    monkeypatch.setattr(build_mod, "run_build", fake_run_build)

    # First call: auto-detects the single CMake candidate and remembers it
    resp1 = _call_tool("build_firmware", {"project_root": str(tmp_path), "remember": True})
    assert resp1["ok"] is True
    assert resp1["data"]["resolution_source"] == "auto"
    assert resp1["data"]["kind"] == "cmake"
    assert resp1["data"]["remembered"] is True
    assert resp1["data"]["artifact_path"] == str(elf.resolve())
    assert executed[0][0] == ["cmake", "--build", str(build_dir.resolve())]

    # Second call: no args at all -> reuses saved profile build without rescanning
    resp2 = _call_tool("build_firmware", {})
    assert resp2["ok"] is True
    assert resp2["data"]["resolution_source"] == "profile"
    assert resp2["data"]["kind"] == "cmake"
    assert len(executed) == 2


def test_build_firmware_auto_ambiguous_requests_user_choice(tmp_path, monkeypatch):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "CMakeCache.txt").write_text("CMAKE_PROJECT_NAME:STATIC=app\n", encoding="utf-8")
    (tmp_path / "Makefile").write_text("all:\n\t@true\n", encoding="utf-8")

    monkeypatch.setattr(server, "debug_profile", server.DebugProfileStore())
    monkeypatch.setattr(
        build_mod,
        "detect_build_tools",
        lambda **_: {
            "cmake": {"available": True, "path": "/usr/bin/cmake"},
            "make": {"available": True, "path": "/usr/bin/make"},
            "arm_none_eabi_gcc": {"available": True, "path": "/usr/bin/arm-none-eabi-gcc"},
            "uv4": {"available": False, "path": None},
            "ninja": {"available": False, "path": None},
            "cbuild": {"available": False, "path": None},
            "pio": {"available": False, "path": None},
            "cargo": {"available": False, "path": None},
        },
    )

    resp = _call_tool("build_firmware", {"project_root": str(tmp_path)})

    assert resp["ok"] is False
    assert resp["error"]["code"] == "build_choice_required"
    raw = resp["raw_response"]
    assert raw["selection_status"] == "ambiguous"
    assert len(raw["candidates"]) == 2
    assert raw["recommended"]["id"] == "cmake:build"


def test_build_firmware_auto_unavailable_reports_missing_tools(tmp_path, monkeypatch):
    (tmp_path / "app.uvprojx").write_text("<Project />", encoding="utf-8")

    monkeypatch.setattr(server, "debug_profile", server.DebugProfileStore())
    monkeypatch.setattr(
        build_mod,
        "detect_build_tools",
        lambda **_: {
            "cmake": {"available": False, "path": None},
            "make": {"available": False, "path": None},
            "arm_none_eabi_gcc": {"available": False, "path": None},
            "uv4": {"available": False, "path": None},
            "ninja": {"available": False, "path": None},
            "cbuild": {"available": False, "path": None},
            "pio": {"available": False, "path": None},
            "cargo": {"available": False, "path": None},
        },
    )

    resp = _call_tool("build_firmware", {"project_root": str(tmp_path)})

    assert resp["ok"] is False
    assert resp["error"]["code"] == "build_not_available"
    assert resp["raw_response"]["selection_status"] == "unavailable"
    assert resp["raw_response"]["candidates"][0]["missing_tools"] == ["UV4.exe"]


def test_build_firmware_cmake_configure_and_structured_diagnostics(tmp_path, monkeypatch):
    (tmp_path / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.22)\n", encoding="utf-8")

    monkeypatch.setattr(server, "debug_profile", server.DebugProfileStore())
    monkeypatch.setattr(
        build_mod,
        "detect_build_tools",
        lambda **_: {
            "cmake": {"available": True, "path": "/usr/bin/cmake"},
            "arm_none_eabi_gcc": {"available": True, "path": "/usr/bin/arm-none-eabi-gcc"},
            "uv4": {"available": False, "path": None},
            "make": {"available": False, "path": None},
            "ninja": {"available": False, "path": None},
            "cbuild": {"available": False, "path": None},
            "pio": {"available": False, "path": None},
            "cargo": {"available": False, "path": None},
        },
    )
    invocations = []

    def fake_run_build(argv, timeout=600, cwd=None, log_path=None):
        invocations.append(argv)
        if "-S" in argv:
            return {"returncode": 0, "output": "-- Configuring done\n"}
        return {"returncode": 2, "output": "Core/Src/main.c:12:5: error: undeclared identifier 'foo'\n"}

    monkeypatch.setattr(build_mod, "run_build", fake_run_build)

    resp = _call_tool("build_firmware", {"project_root": str(tmp_path), "configure": True})

    assert resp["ok"] is False
    assert resp["error"]["code"] == "build_failed"
    assert len(invocations) == 2
    assert invocations[0][:2] == ["cmake", "-S"]
    assert invocations[1][:2] == ["cmake", "--build"]
    raw = resp["raw_response"]
    assert raw["error_count"] == 1
    assert raw["diagnostics"][0]["file"] == "Core/Src/main.c"
    assert raw["diagnostics"][0]["line"] == 12


def test_flash_and_run_with_build_true_builds_and_flashes_artifact(tmp_path, monkeypatch):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "CMakeCache.txt").write_text("CMAKE_PROJECT_NAME:STATIC=app\n", encoding="utf-8")
    elf = build_dir / "app.elf"
    elf.write_bytes(b"\x7fELF")

    profile = server.DebugProfileStore()
    profile.update({"project_root": str(tmp_path), "build": {"kind": "cmake", "build_dir": str(build_dir)}})
    monkeypatch.setattr(server, "debug_profile", profile)
    monkeypatch.setattr(build_mod, "run_build", lambda *a, **kw: {"returncode": 0, "output": "ok\n"})

    flashed = []

    def fake_flash_and_run(gdb_client, *, file_path, **kwargs):
        flashed.append(file_path)
        return {"flashed": True, "file_path": file_path, "stop": {"reason": "breakpoint-hit"}}

    monkeypatch.setattr(server, "flash_and_run", fake_flash_and_run)

    resp = _call_tool("flash_and_run", {"build": True})

    assert resp["ok"] is True
    assert flashed == [str(elf.resolve())]
    assert resp["data"]["build"]["kind"] == "cmake"
    assert resp["data"]["build"]["artifact_path"] == str(elf.resolve())


def test_flash_and_run_with_build_true_aborts_on_build_failure(tmp_path, monkeypatch):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    profile = server.DebugProfileStore()
    profile.update({"build": {"kind": "cmake", "build_dir": str(build_dir)}})
    monkeypatch.setattr(server, "debug_profile", profile)
    monkeypatch.setattr(
        build_mod,
        "run_build",
        lambda *a, **kw: {"returncode": 1, "output": "main.c:3:1: error: broken\n"},
    )

    flashed = []
    monkeypatch.setattr(server, "flash_and_run", lambda *a, **kw: flashed.append(True))

    resp = _call_tool("flash_and_run", {"build": True})

    assert resp["ok"] is False
    assert resp["error"]["code"] == "build_failed"
    assert resp["raw_response"]["error_count"] == 1
    assert flashed == []

