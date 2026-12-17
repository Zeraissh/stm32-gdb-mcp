# 发布检查清单

[English](release.md) | **简体中文**

发布版本化 release 时使用此检查清单。

## 打标签前

> **先改完所有版本号，再跑门禁。** 门禁包含 `test_release_versions_are_consistent`，它锁定全部版本位置；在改版本号之前跑门禁，对即将发布的内容没有任何证明力。v0.7.0 就踩过坑：先跑门禁、后改版本，结果漏掉 `src/mcp_server/__init__.py`，靠 CI 才拦下。

### 1. 先改版本号

所有版本位置必须一致，且一致性测试自身的期望值也要同步修改：

- `pyproject.toml` → `version`
- `src/mcp_server/__init__.py` → `__version__`（最容易漏）
- `.claude-plugin/plugin.json` → `version`
- `.claude-plugin/marketplace.json` → 插件项的 `version`
- `.cursor-plugin/plugin.json` → `version`
- `CHANGELOG.md` → 新增 `## [X.Y.Z] - YYYY-MM-DD` 标题
- `server.json` → 顶层 `version` **和** `packages[0].version`（MCP Registry 条目）
- `tests/test_release_readiness.py` → 对应的版本号断言

插件版本除跟踪打包、skills、hooks、marketplace 元数据外，**只要打包进去的服务器源码变了也必须升**：`marketplace.json` 以 `source: "./"` 分发，不升版本插件用户永远拿不到这次发布。

### 2. 再跑门禁

- 确认 `main` 分支 CI 通过。
- 运行本地质量门禁：

```bash
python -m ruff check .
python -m pytest -q
python -m compileall src tests
python -m build
python scripts/check_dist_contents.py dist/*
cd dist && sha256sum *.whl *.tar.gz > SHA256SUMS.txt
```

- 对影响硬件行为的变更运行硬件在环验证。
- 有 STM32 硬件时运行默认跳过的 HIL 烟测：

```powershell
$env:STM32_GDB_MCP_HIL = "1"
$env:STM32_GDB_MCP_HIL_CONFIG = "examples/configs/stm32l431_openocd.yaml"
python -m pytest -q tests/hil -m hil
```

- 当 Arm GCC 和 CMake 可用时，可选构建 STM32L431 示例固件：

```bash
cmake -G Ninja -S examples/firmware/stm32l431_blinky -B build/stm32l431_blinky -DCMAKE_TOOLCHAIN_FILE=examples/firmware/stm32l431_blinky/cmake/arm-none-eabi.cmake
cmake --build build/stm32l431_blinky
```

- 当公开行为变化时更新 README 示例。
- 检查新增 MCP 工具的 schema 清晰度和向后兼容性。
- 确认 `dist/` 中生成的包可以在干净环境安装。
- 确认 `python scripts/check_dist_contents.py dist/*` 通过，避免本地索引、IDE 状态、缓存和构建目录（`.codegraph`、`.vs`、`.claude`、`build`、`dist`）泄漏进 sdist 或 wheel。
- 安装前用 `python -S` 验证源码入口，并将构建出的 wheel 安装到全新虚拟环境，对所有 console entry point 做烟测。

## 版本规则

`pyproject.toml` 是发布到 PyPI 的服务器/包版本。`.claude-plugin/plugin.json` 中的 Claude Code 插件版本与其独立，用于跟踪插件打包、内置 skills、hooks、marketplace 元数据及打包的服务器更新。源码 checkout 中 MCP 报告 Git 短 SHA；安装包缺少 `.git` 元数据时回退到包版本。

## 打标签

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

推送 `v*` 标签会触发 `.github/workflows/release.yml`：运行质量门禁、构建 sdist + wheel、发布到 PyPI、验证 `SHA256SUMS.txt`，随后创建或更新 GitHub Release 并附上三项资产。

## 发布到 PyPI

发布通过 **PyPI 可信发布（OIDC）** 自动完成，仓库中不保存任何 API token。

**一次性配置**（仅首次发布到 PyPI 前需要）：

1. 在 PyPI 的 <https://pypi.org/manage/account/publishing/> 添加可信发布者（若项目尚不存在则用 "pending publisher" 表单），五项须与下面完全一致：
   - **PyPI Project Name**：`stm32-gdb-mcp`
   - **Owner**：`Zeraissh`
   - **Repository name**：`stm32-gdb-mcp`
   - **Workflow name**：`release.yml`
   - **Environment name**：`pypi`
2. 在 GitHub 仓库 Settings → Environments 建一个名为 `pypi` 的环境（可加必需审核人以在发布前人工确认）。
3. 确认 `pyproject.toml` 版本号无误后打标签推送即可（见上方 **打标签**）。

**手动演练**：通过 *Actions → Release → Run workflow*（`workflow_dispatch`）手动触发只会跑质量门禁、构建和校验和生成，**跳过 PyPI 与 GitHub 发布步骤**（发布仅在 `v*` 标签推送时执行），可用于在不发布的情况下验证流水线。

**已存在的标签**：本工作流之前推送的标签（如 `v0.3.0`）不会自动触发；如需发布该版本，可删除并重推标签（`git push origin :refs/tags/vX.Y.Z` 后重打并推送），或用 `python -m build && python -m twine upload dist/*` 手动发布一次。

## 发布到 MCP Registry

服务器通过仓库根目录的 `server.json` 登记到官方 [MCP Registry](https://registry.modelcontextprotocol.io)。Registry 只存元数据、指向 PyPI 包，因此**某个版本必须先发布到 PyPI，才能发布到 Registry**。

**所有权验证**：Registry 会下载 `server.json` 指定的 PyPI 版本，在其描述（即 README）中查找 `mcp-name: io.github.Zeraissh/stm32-gdb-mcp`。标记是 `README.md` 顶部的 HTML 注释，务必保留，且与 `server.json` 的 `name` 完全一致。PyPI 描述按版本固化，所以**首次**发布到 Registry 必须使用加入标记之后构建的版本（PyPI 上的 0.15.0 不含该标记）。

`io.github.Zeraissh/*` 命名空间通过以 GitHub 用户 `Zeraissh` 登录获得，大小写须与 GitHub 登录名一致。

**在该标签的 PyPI 发布成功之后执行**：

1. 确认 `server.json` 的 `version` 与 `packages[0].version` 等于刚发布的 PyPI 版本（一致性测试已强制）。
2. 安装发布工具 `mcp-publisher`（<https://github.com/modelcontextprotocol/registry/releases> 或 `brew install mcp-publisher`）。
3. 本地校验：`mcp-publisher validate`（在仓库根目录执行）。
4. 登录：`mcp-publisher login github` — 按提示在浏览器中以 `Zeraissh` 完成设备码授权，仓库中不保存任何 token。
5. 发布：`mcp-publisher publish`。
6. 验证：`curl "https://registry.modelcontextprotocol.io/v0/servers?search=io.github.Zeraissh/stm32-gdb-mcp"`。

之后每次发版重复第 1、4、5 步；Registry 中已有的版本不能重复发布，仅改元数据也需要新版本号。

## 发布说明

请包含：

- 新增 MCP 工具或响应结构变化
- 支持的调试器或 MCU 工作流变化
- 兼容性说明
- 测试和 HIL 证据
- 已知限制
