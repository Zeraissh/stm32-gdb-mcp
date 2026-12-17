"""Tests for automatic SVD discovery from Keil packs, CubeIDE, project dirs, and peripheral tools."""

import asyncio
import json

from mcp_server import server, svd_discovery
from mcp_server.svd_parser import SVDParser

_MINI_SVD = """\
<?xml version="1.0" encoding="utf-8"?>
<device>
  <name>STM32L4x1</name>
  <peripherals>
    <peripheral>
      <name>GPIOA</name>
      <baseAddress>0x48000000</baseAddress>
      <registers>
        <register>
          <name>ODR</name>
          <addressOffset>0x14</addressOffset>
          <size>32</size>
          <fields>
            <field>
              <name>OD0</name>
              <bitOffset>0</bitOffset>
              <bitWidth>1</bitWidth>
            </field>
          </fields>
        </register>
      </registers>
    </peripheral>
  </peripherals>
</device>
"""


def test_score_svd_match_handles_exact_and_st_wildcards(tmp_path):
    assert svd_discovery.score_svd_match("STM32L431CCT6", tmp_path / "STM32L431.svd") == 100
    assert svd_discovery.score_svd_match("STM32L431CCT6", tmp_path / "STM32L4x1.svd") >= 85
    assert svd_discovery.score_svd_match("STM32F407VGT6", tmp_path / "STM32F40x.svd") >= 85
    assert svd_discovery.score_svd_match("STM32L431CCT6", tmp_path / "STM32F407.svd") == 0


def test_discover_svd_finds_keil_pack_and_prefers_project_local(tmp_path):
    pack_svd_dir = tmp_path / "packs" / "STM32L4xx_DFP" / "2.6.1" / "CMSIS" / "SVD"
    pack_svd_dir.mkdir(parents=True)
    pack_svd = pack_svd_dir / "STM32L4x1.svd"
    pack_svd.write_text(_MINI_SVD, encoding="utf-8")

    found_pack = svd_discovery.discover_svd("STM32L431CCT6", search_roots=[tmp_path / "packs"])
    assert found_pack["found"] is True
    assert found_pack["best"]["path"] == str(pack_svd.resolve())
    assert found_pack["best"]["source"] == "custom"

    # Exact project-local SVD beats pack wildcard
    proj = tmp_path / "proj"
    proj.mkdir()
    proj_svd = proj / "STM32L431.svd"
    proj_svd.write_text(_MINI_SVD, encoding="utf-8")

    found_proj = svd_discovery.discover_svd(
        "STM32L431CCT6",
        project_root=proj,
        search_roots=[tmp_path / "packs"],
    )
    assert found_proj["best"]["path"] == str(proj_svd.resolve())
    assert found_proj["best"]["source"] == "project"


def test_load_svd_and_read_peripheral_register_auto_discover_from_env(tmp_path, monkeypatch):
    svd_dir = tmp_path / "Keil" / "STM32L4xx_DFP" / "2.6.1" / "CMSIS" / "SVD"
    svd_dir.mkdir(parents=True)
    svd_file = svd_dir / "STM32L4x1.svd"
    svd_file.write_text(_MINI_SVD, encoding="utf-8")

    monkeypatch.setenv(svd_discovery.SVD_DIRS_ENV, str(tmp_path / "Keil"))
    profile = server.DebugProfileStore()
    profile.update({"mcu": "STM32L431CCT6"})
    monkeypatch.setattr(server, "debug_profile", profile)
    monkeypatch.setattr(server, "svd_parser", SVDParser())

    # 1. load_svd() with no filepath auto-discovers from STM32_GDB_MCP_SVD_DIRS
    resp = asyncio.run(server.handle_call_tool("load_svd", {}))
    payload = json.loads(resp[0].text)
    assert payload["ok"] is True
    assert payload["data"]["auto_discovered"] is True
    assert payload["data"]["filepath"] == str(svd_file.resolve())

    # 2. Reset svd_parser and clear svd_path: read_peripheral_register auto-loads SVD transparently
    profile2 = server.DebugProfileStore()
    profile2.update({"mcu": "STM32L431CCT6"})
    monkeypatch.setattr(server, "debug_profile", profile2)
    monkeypatch.setattr(server, "svd_parser", SVDParser())

    class _FakeGdb:
        def read_memory(self, address, length):
            return [{"type": "result", "message": "done", "payload": {"memory": [{"contents": "01000000"}]}}]

        def core_state(self):
            return "halted"

    monkeypatch.setattr(server, "gdb_client", _FakeGdb())
    reg_resp = asyncio.run(server.handle_call_tool(
        "read_peripheral_register",
        {"peripheral": "GPIOA", "register": "ODR"},
    ))
    reg_payload = json.loads(reg_resp[0].text)
    assert reg_payload["ok"] is True
    assert reg_payload["data"]["value"] == "0x00000001"
