# Release Checklist

**English** | [简体中文](release.zh-CN.md)

Use this checklist when cutting a versioned release.

## Before Tagging

> **Bump every version FIRST, then run the gate.** The gate includes
> `test_release_versions_are_consistent`, which pins all version locations, so a
> gate run that happens before the bump proves nothing about what you are about to
> ship. This is not hypothetical: during v0.7.0 the gate was run first, the bump then
> missed `src/mcp_server/__init__.py`, and only CI caught it.

### 1. Bump the versions

All version locations must agree, and `test_release_versions_are_consistent` enforces it —
including its own pinned expectations:

- `pyproject.toml` → `version`
- `src/mcp_server/__init__.py` → `__version__` (easy to miss)
- `.claude-plugin/plugin.json` → `version`
- `.claude-plugin/marketplace.json` → the plugin entry's `version`
- `.cursor-plugin/plugin.json` → `version`
- `CHANGELOG.md` → a `## [X.Y.Z] - YYYY-MM-DD` heading
- `server.json` → top-level `version` **and** `packages[0].version` (MCP Registry entry)
- `tests/test_release_readiness.py` → the pinned expectations above

The plugin version tracks plugin packaging, bundled skills, hooks, and marketplace
metadata — **and it must also move whenever the bundled server source changes**, because
`marketplace.json` ships the plugin from `source: "./"`. A server release without a
plugin bump never reaches plugin users.

### 2. Then run the gate

- Confirm `main` is green in CI.
- Run the local quality gate:

```bash
python -m ruff check .
python -m pytest -q
python -m compileall src tests
python -m build
python scripts/check_dist_contents.py dist/*
cd dist && sha256sum *.whl *.tar.gz > SHA256SUMS.txt
```

- Run hardware-in-the-loop validation for hardware-facing changes.
- Run the skipped-by-default HIL smoke test when STM32 hardware is available:

```powershell
$env:STM32_GDB_MCP_HIL = "1"
$env:STM32_GDB_MCP_HIL_CONFIG = "examples/configs/stm32l431_openocd.yaml"
python -m pytest -q tests/hil -m hil
```

- Optionally build the STM32L431 example firmware when Arm GCC and CMake are available:

```bash
cmake -G Ninja -S examples/firmware/stm32l431_blinky -B build/stm32l431_blinky -DCMAKE_TOOLCHAIN_FILE=examples/firmware/stm32l431_blinky/cmake/arm-none-eabi.cmake
cmake --build build/stm32l431_blinky
```

- Update README examples when public behavior changed.
- Review new MCP tools for schema clarity and backward compatibility.
- Confirm generated distributions in `dist/` install in a clean environment.
- Confirm `python scripts/check_dist_contents.py dist/*` passes so local workspace
  state (`.codegraph`, `.vs`, `.claude`, caches, `build`, `dist`) cannot leak into
  the sdist or wheel.
- Confirm source entry points work with `python -S` before installation, and install the
  built wheel into a fresh virtual environment to smoke-test all console entry points.

## Versioning

`pyproject.toml` is the server/package version published to PyPI. The Claude Code
plugin version in `.claude-plugin/plugin.json` is intentionally separate and tracks
plugin packaging, bundled skills, hooks, marketplace metadata, and bundled server releases.
The MCP server reports a git short SHA in source checkouts and falls back to the installed
package version when `.git` metadata is unavailable.

## Tagging

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

Pushing a `v*` tag triggers `.github/workflows/release.yml`, which runs the quality gate,
builds the sdist + wheel, publishes them to PyPI, verifies `SHA256SUMS.txt`, and then creates
or updates the GitHub Release with all three assets.

## Publishing to PyPI

Publishing is automated via **PyPI Trusted Publishing (OIDC)** — no API token is
stored in the repo.

**One-time setup** (only needed before the first PyPI publish):

1. On PyPI, add a trusted publisher at
   <https://pypi.org/manage/account/publishing/> (use the "pending publisher"
   form if `stm32-gdb-mcp` does not exist on PyPI yet) with exactly:
   - **PyPI Project Name**: `stm32-gdb-mcp`
   - **Owner**: `Zeraissh`
   - **Repository name**: `stm32-gdb-mcp`
   - **Workflow name**: `release.yml`
   - **Environment name**: `pypi`
2. In the GitHub repo, create an Environment named `pypi`
   (Settings → Environments → New environment). Optionally add required
   reviewers to gate publishing behind a manual approval.
3. Ensure `pyproject.toml` `version` is the version you intend to publish, then
   tag and push (see **Tagging** above).

**Manual dry run**: trigger the workflow via *Actions → Release → Run workflow*
(`workflow_dispatch`). It runs the quality gate and build but **skips the publish step**
(that step only runs for `v*` tag pushes), so you can verify the pipeline without releasing.

**Existing tags**: a tag pushed before this workflow existed (e.g. `v0.3.0`) will not have
triggered it. To publish that version, either re-push the tag (`git push origin :refs/tags/vX.Y.Z`
then re-tag and push) or publish it once manually with `python -m build && python -m twine upload dist/*`.

## Publishing to the MCP Registry

The server is listed in the official [MCP Registry](https://registry.modelcontextprotocol.io)
from `server.json` at the repo root. The registry only stores metadata; it points at the
PyPI package, so **a version must be on PyPI before it can be published to the registry**.

**Ownership verification**: the registry downloads the PyPI release named in `server.json`
and looks for `mcp-name: io.github.Zeraissh/stm32-gdb-mcp` in its description (our README).
The marker is the HTML comment near the top of `README.md` — keep it, and keep it identical
to `name` in `server.json`. PyPI descriptions are frozen per release, so the **first**
registry publish must use a release built after the marker landed (0.15.0 on PyPI does not
carry it).

The `io.github.Zeraissh/*` namespace is granted by signing in as the GitHub user
`Zeraissh`; the case must match the GitHub login.

**Steps, after the tag's PyPI publish has succeeded**:

1. Confirm `server.json` `version` and `packages[0].version` equal the PyPI version just
   released (the version-consistency test already enforces this).
2. Install `mcp-publisher`
   (<https://github.com/modelcontextprotocol/registry/releases>, or `brew install mcp-publisher`).
3. Validate locally: `mcp-publisher validate` (run in the repo root).
4. Sign in: `mcp-publisher login github` — complete the device-code flow in the
   browser as `Zeraissh`. No token is stored in the repo.
5. Publish: `mcp-publisher publish`.
6. Verify:
   `curl "https://registry.modelcontextprotocol.io/v0/servers?search=io.github.Zeraissh/stm32-gdb-mcp"`.

Each later release repeats steps 1, 4, and 5; a version already in the registry cannot be
republished, so a metadata-only fix needs a new version.

## Release Notes

Include:

- new MCP tools or response-shape changes
- supported probe or MCU workflow changes
- compatibility notes
- test and HIL evidence
- known limits
