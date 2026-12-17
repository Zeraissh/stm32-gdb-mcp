import sys

import pytest

from mcp_server.build import (
    is_build_success,
    parse_keil_built_target,
    resolve_build_command,
    run_build,
)


def test_keil_build_uses_uv4_batch_flags():
    cmd = resolve_build_command("keil", project="fw.uvprojx", uv4_path="UV4.exe", log_path="b.log")
    assert cmd == ["UV4.exe", "-b", "fw.uvprojx", "-j0", "-o", "b.log"]


def test_keil_rebuild_uses_dash_r():
    cmd = resolve_build_command("keil", project="fw.uvprojx", rebuild=True, uv4_path="UV4.exe")
    assert cmd[:3] == ["UV4.exe", "-r", "fw.uvprojx"]


def test_keil_build_forwards_requested_target():
    cmd = resolve_build_command("keil", project="fw.uvprojx", target="Release", uv4_path="UV4.exe")
    assert cmd == ["UV4.exe", "-b", "fw.uvprojx", "-j0", "-t", "Release"]


def test_keil_log_reports_actual_built_target():
    assert parse_keil_built_target("Rebuild target 'Release'\n") == "Release"
    assert parse_keil_built_target("no target line") is None


def test_cmake_build_with_target_and_config():
    cmd = resolve_build_command("cmake", build_dir="build", target="app", config="Debug")
    assert cmd == ["cmake", "--build", "build", "--target", "app", "--config", "Debug"]


def test_make_build_with_target():
    assert resolve_build_command("make", directory="proj", target="all") == ["make", "-C", "proj", "all"]


def test_custom_command_passthrough():
    assert resolve_build_command("custom", command=["scons", "-j8"]) == ["scons", "-j8"]


def test_unknown_kind_and_missing_fields_raise():
    with pytest.raises(ValueError, match="Unsupported build kind"):
        resolve_build_command("xcode")
    with pytest.raises(ValueError, match="keil"):
        resolve_build_command("keil")
    with pytest.raises(ValueError, match="cmake"):
        resolve_build_command("cmake")


def test_keil_success_treats_warnings_as_ok_but_errors_as_failure():
    # UV4 exit codes: 0 = clean, 1 = warnings, >=2 = errors.
    assert is_build_success("keil", 0) is True
    assert is_build_success("keil", 1) is True
    assert is_build_success("keil", 2) is False
    # other kinds require a clean exit
    assert is_build_success("cmake", 0) is True
    assert is_build_success("cmake", 1) is False


def test_run_build_executes_and_captures_output():
    result = run_build([sys.executable, "-c", "print('built-ok')"], timeout=30)
    assert result["returncode"] == 0
    assert "built-ok" in result["output"]


def test_run_build_isolates_stdin_so_a_reading_build_cannot_hang():
    # A build step that reads stdin must get instant EOF (stdin=DEVNULL), not block on
    # the MCP server's JSON-RPC stdin. Without isolation this could hang forever.
    result = run_build(
        [sys.executable, "-c", "import sys; sys.stdin.read(); print('done')"], timeout=10
    )
    assert result["returncode"] == 0
    assert "done" in result["output"]


def test_extended_build_kinds_commands():
    assert resolve_build_command("cmake", preset="Debug", rebuild=True) == [
        "cmake", "--build", "--preset", "Debug", "--clean-first"
    ]
    assert resolve_build_command("cbuild", project="app.csolution.yml", target="app+Debug", rebuild=True) == [
        "cbuild", "app.csolution.yml", "--context", "app+Debug", "--rebuild"
    ]
    assert resolve_build_command("platformio", directory="pio_proj", target="nucleo_f401re") == [
        "pio", "run", "-d", "pio_proj", "-e", "nucleo_f401re"
    ]
    assert resolve_build_command("cargo", config="Release", target="fw") == [
        "cargo", "build", "--release", "--bin", "fw"
    ]


def test_detect_build_tools_reports_availability():
    from mcp_server.build import detect_build_tools

    fake_bins = {"cmake": "/usr/bin/cmake", "arm-none-eabi-gcc": "/usr/bin/arm-none-eabi-gcc"}
    tools = detect_build_tools(which=fake_bins.get, uv4_finder=lambda: None)

    assert tools["cmake"] == {"available": True, "path": "/usr/bin/cmake"}
    assert tools["arm_none_eabi_gcc"] == {"available": True, "path": "/usr/bin/arm-none-eabi-gcc"}
    assert tools["uv4"] == {"available": False, "path": None}
    assert tools["make"] == {"available": False, "path": None}


def test_discover_build_candidates_single_ready_cmake_preset(tmp_path):
    import json

    from mcp_server.build import detect_build_tools, discover_build_candidates

    (tmp_path / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.22)\n", encoding="utf-8")
    (tmp_path / "CMakePresets.json").write_text(
        json.dumps({"buildPresets": [{"name": "Debug"}]}),
        encoding="utf-8",
    )
    tools = detect_build_tools(
        which={"cmake": "/usr/bin/cmake", "arm-none-eabi-gcc": "/usr/bin/arm-none-eabi-gcc"}.get,
        uv4_finder=lambda: None,
    )

    discovery = discover_build_candidates(str(tmp_path), host_tools=tools)

    assert discovery["selection_status"] == "ready"
    assert discovery["recommended"]["id"] == "cmake:preset:Debug"
    assert discovery["recommended"]["build_args"] == {
        "kind": "cmake",
        "preset": "Debug",
        "cwd": str(tmp_path.resolve()),
    }


def test_discover_build_candidates_ambiguous_multi_toolchain_and_skips_cmake_makefile(tmp_path):
    from mcp_server.build import detect_build_tools, discover_build_candidates

    # Configured CMake build dir (with a generated Makefile inside that must NOT be duplicated)
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "CMakeCache.txt").write_text("CMAKE_PROJECT_NAME:STATIC=app\n", encoding="utf-8")
    (build_dir / "Makefile").write_text("# generated by cmake\n", encoding="utf-8")

    # Keil project with two targets
    mdk = tmp_path / "MDK-ARM"
    mdk.mkdir()
    (mdk / "app.uvprojx").write_text(
        "<Project><Targets><Target><TargetName>Debug</TargetName></Target>"
        "<Target><TargetName>Release</TargetName></Target></Targets></Project>",
        encoding="utf-8",
    )

    # Standalone Makefile in root
    (tmp_path / "Makefile").write_text("all:\n\t@true\n", encoding="utf-8")

    tools = detect_build_tools(
        which={"cmake": "/usr/bin/cmake", "make": "/usr/bin/make", "arm-none-eabi-gcc": "/usr/bin/gcc"}.get,
        uv4_finder=lambda: r"C:\Keil_v5\UV4\UV4.exe",
    )

    discovery = discover_build_candidates(str(tmp_path), host_tools=tools)

    assert discovery["selection_status"] == "ambiguous"
    ids = [c["id"] for c in discovery["candidates"]]
    assert "cmake:build" in ids
    assert "keil:MDK-ARM/app.uvprojx" in ids
    assert "make:." in ids
    assert "make:build" not in ids  # skipped because build/ has CMakeCache.txt
    assert discovery["recommended"]["id"] == "cmake:build"

    keil = next(c for c in discovery["candidates"] if c["kind"] == "keil")
    assert keil["targets"] == ["Debug", "Release"]


def test_discover_build_candidates_unavailable_when_host_tool_missing(tmp_path):
    from mcp_server.build import detect_build_tools, discover_build_candidates

    (tmp_path / "app.uvprojx").write_text("<Project />", encoding="utf-8")
    tools = detect_build_tools(which=lambda _: None, uv4_finder=lambda: None)

    discovery = discover_build_candidates(str(tmp_path), host_tools=tools)

    assert discovery["selection_status"] == "unavailable"
    assert discovery["recommended"] is None
    assert discovery["candidates"][0]["missing_tools"] == ["UV4.exe"]


def test_discover_build_candidates_cbuild_platformio_cargo(tmp_path):
    from mcp_server.build import detect_build_tools, discover_build_candidates

    (tmp_path / "fw.csolution.yml").write_text("solution: {}\n", encoding="utf-8")
    (tmp_path / "platformio.ini").write_text("[env:nucleo_f401re]\nplatform = ststm32\n", encoding="utf-8")
    (tmp_path / "Cargo.toml").write_text("[package]\nname = 'fw'\n", encoding="utf-8")

    tools = detect_build_tools(
        which={"cbuild": "/usr/bin/cbuild", "pio": "/usr/bin/pio", "cargo": "/usr/bin/cargo"}.get,
        uv4_finder=lambda: None,
    )
    discovery = discover_build_candidates(str(tmp_path), host_tools=tools)

    assert discovery["selection_status"] == "ambiguous"
    kinds = {c["kind"] for c in discovery["candidates"]}
    assert kinds == {"cbuild", "platformio", "cargo"}
    pio = next(c for c in discovery["candidates"] if c["kind"] == "platformio")
    assert pio["targets"] == ["nucleo_f401re"]
    assert pio["build_args"]["target"] == "nucleo_f401re"


def test_find_latest_artifact_prefers_newest_elf(tmp_path):
    import os

    from mcp_server.build import find_latest_artifact

    old_elf = tmp_path / "old.elf"
    new_elf = tmp_path / "new.axf"
    old_elf.write_bytes(b"\x7fELF")
    new_elf.write_bytes(b"\x7fELF")
    os.utime(old_elf, (1000, 1000))
    os.utime(new_elf, (2000, 2000))

    assert find_latest_artifact([str(tmp_path)], modified_after=1500) == str(new_elf.resolve())


def test_resolve_cmake_configure_command():
    from mcp_server.build import resolve_cmake_configure_command

    assert resolve_cmake_configure_command(preset="Debug") == ["cmake", "--preset", "Debug"]
    assert resolve_cmake_configure_command(source_dir="src", build_dir="build") == [
        "cmake", "-S", "src", "-B", "build"
    ]
    with pytest.raises(ValueError, match="cmake configure requires"):
        resolve_cmake_configure_command()


def test_parse_build_diagnostics_gcc_keil_linker_and_cmake():
    from mcp_server.build import parse_build_diagnostics

    log = "\n".join([
        "Core/Src/main.c:42:13: error: expected ';' before '}' token",
        "Core/Src/main.c:42:13: error: expected ';' before '}' token",
        "Core/Src/main.c:10:5: warning: unused variable 'x' [-Wunused-variable]",
        r"..\Core\Src\drv.c(88): error:  #65: expected a ';'",
        r".\Objects\app.axf: Error: L6218E: Undefined symbol foo (referred from main.o).",
        "Core/Src/main.c:99: undefined reference to `bar'",
        "CMake Error at CMakeLists.txt:15 (target_link_libraries):",
        "  Cannot specify link libraries for target 'app'",
    ])
    parsed = parse_build_diagnostics(log)

    assert parsed["error_count"] == 5
    assert parsed["warning_count"] == 1
    diags = parsed["diagnostics"]
    assert diags[0] == {
        "file": "Core/Src/main.c",
        "line": 42,
        "col": 13,
        "severity": "error",
        "message": "expected ';' before '}' token",
    }
    assert any(d.get("code") == "#65" and d["line"] == 88 for d in diags)
    assert any(d.get("code") == "L6218E" for d in diags)
    assert any(d["file"] == "CMakeLists.txt" and d["line"] == 15 for d in diags)


def test_parse_build_diagnostics_attaches_source_snippets(tmp_path):
    from mcp_server.build import parse_build_diagnostics

    src_dir = tmp_path / "Core" / "Src"
    src_dir.mkdir(parents=True)
    main_c = src_dir / "main.c"
    main_c.write_text(
        "\n".join([
            "int main(void) {",
            "    int a = 1;",
            "    int b = 2;",
            "    int c = a + b",
            "    return c;",
            "}",
        ]),
        encoding="utf-8",
    )

    parsed = parse_build_diagnostics(
        "Core/Src/main.c:4:22: error: expected ';' before 'return'\n",
        base_dirs=[str(tmp_path)],
        context_lines=2,
    )
    diag = parsed["diagnostics"][0]
    assert "snippet" in diag
    assert [row["line"] for row in diag["snippet"]] == [2, 3, 4, 5, 6]
    highlighted = [row for row in diag["snippet"] if row.get("highlight")]
    assert highlighted == [{"line": 4, "text": "    int c = a + b", "highlight": True}]



