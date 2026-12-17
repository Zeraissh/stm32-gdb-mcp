# 硬件在环验证（HIL）

[English](hil-validation.md) | **简体中文**

硬件在环检查设计为手动触发。普通 CI 必须保持不依赖硬件；HIL 工作流则运行在可信的自托管 runner 上，该机器需要连接探针和目标板，并安装 GDB 与受支持的 GDB Server。

## Runner 要求

- 带有 `self-hosted` 和 `stm32` 标签的自托管 GitHub Actions runner
- Python 3.10 或更新版本
- `PATH` 中可用的 `arm-none-eabi-gdb`
- `PATH` 中至少有一种受支持的 GDB Server：OpenOCD、J-Link 或 ST-Link
- 已连接的 STM32 目标板
- 面向该目标板的调试 YAML 配置
- 可选：SmartUSBHub 与 `pip install 'stm32-gdb-mcp[hub]'`，用于一次调度运行多块板（见下文机架模式）
- 验证日志采集时需要可选的 RTT 或 UART 主机工具

## 手动工作流

运行名为 `Hardware-in-the-loop` 的 GitHub Actions 工作流。

输入参数：

- `boards`：要运行的板卡列表（JSON 数组），例如 `["l431"]` 或 `["l151","l431","u535"]`，每项对应一个 matrix 分支。没有 Hub 时只填当前物理连接的那一块。
- `config_path`：可选 YAML 路径覆盖（仅单板）；留空时使用 `examples/configs/stm32<board>_openocd.yaml`
- `use_hub`：运行前用 Hub 隔离每块板
- `rack_config`：Hub 机架接线配置，默认 `examples/configs/rack_hub.yaml`
- `smoke_command`：安装和配置校验后执行的可选烟测命令

分支始终串行执行（`max-parallel: 1`）：只有一个 Hub、一个 USB-CDC 控制口，且 SWD 是独占的，并发分支会互相争抢。

## 机架模式

接上可编程 USB Hub（`pip install 'stm32-gdb-mcp[hub]'`）后，`boards` 的含义从「人插了哪块板」变成「这次要跑哪些板」。每个分支执行：

```bash
python scripts/hil_rack.py isolate --config examples/configs/rack_hub.yaml --board l431
```

这会断开其余通道的 USB 数据线，使 `detect_probe` 只看到一个探针，`session(action=start)` 的单探针自动选择安全路径恒成立。结尾用 `if: always()` 步骤恢复机架：

```bash
python scripts/hil_rack.py restore --config examples/configs/rack_hub.yaml
```

### 机架接线

1. 将每块板的探针接到 Hub 通道上，复制 `examples/configs/rack_hub.yaml`。
2. 为每个通道设置与板卡 profile 名匹配的 `label`（如 `l151`、`l431`、`u535`）。`label` 与**调试会话名精确比对**，因此这些名字同时也是各会话必须使用的名字（`session="l431"`）。
3. 插好所有板后运行一次 `hub(action=discover, apply=true)` 自动填好 serial。该调用在 Windows 上较慢（遍历整个 USB 设备树，每通道约 8.5 秒），因此设计为显式一次性运行而非每次启动会话都做。discovery 不会覆盖手动设置的 `label`。**无序列号的克隆 ST-Link** 只能按 USB 端口建 key，那能认出通道却无法选中通道，因此这类通道**必须**靠 `label` 或显式 `hub: {channel: N}` 选择。
4. 在每块板自己的配置中加上 `hub: {channel: N}`，让 `session(action=recover)`、`reset_target(strategy="cold")` 和 `hub(action=measure)` 知道该板所在端口。
5. **给每个需要的会话都加载机架配置**：调试 profile 按会话隔离，在一个会话里加载的映射对另一个会话不可见，此时 hub 调用会以 `hub_unavailable: hub channel unmapped` 失败；profile 是纯内存的，服务器重启后同样需要重新加载。选中成功时结果会带 `channel_source: "map_label"`，请以该字段为准。

### Hub 让哪些测试成为可能

- **冷启动与热启动**：`reset_target(strategy="cold")` 切断电源，使 `.noinit` 持久性、`RCC_CSR` POR 标志和 RAM 衰减真正可测；未映射通道时会明确报错而不是静默退回热复位。
- **看门狗与掉电行为**：SWD 复位无法复现的场景。
- **低功耗电流测量**：`hub(action=measure)` 在内核运行时读取供电轨电流，把是否真正进入 Stop/Standby 变成可量化数字。
- **无人值守恢复**：卡死的探针由 `session(action=recover)` 的恢复阶梯自动清理，无需人工拔插。

`tests/hil/test_real_hub_smoke.py` 在真机上覆盖上述能力，并额外由 `STM32_GDB_MCP_HIL_HUB=1` 控制，因此没有 Hub 的台子照常只跑原有烟测。

烟测命令示例：

```bash
python -m pytest -q tests -m hil
```

本地烟测（L151 或 U535 请替换配置）：

```powershell
$env:STM32_GDB_MCP_HIL = "1"
$env:STM32_GDB_MCP_HIL_CONFIG = "examples/configs/stm32l431_openocd.yaml"
$env:STM32_GDB_MCP_HIL_REPORT = "artifacts/hil-l431.json"
python -m pytest -q tests/hil -m hil --junitxml=artifacts/hil-l431-junit.xml
```

默认 HIL 烟测不烧录固件，并使用与 AI 客户端相同的公开 MCP 调用链：`session(action=start)` → `self_check` → `execution(action=continue)` → `session(action=stop)`。测试必须得到已解码的 ARM CPUID、与配置完全一致的 Cortex-M 内核，并通过预期 MCU 系列/器件检查；仅仅「原始内存读取未报错」不算成功。

仓库内置的是通用、配置驱动的目标身份烟测。依赖具体接线、复位行为或专有固件镜像的行为测试，在能够脱敏并泛化之前应保留在私有环境中。

## 建议烟测覆盖

- 校验调试配置
- 启动调试会话
- 运行 `self_check` 并断言已解码的 CPUID、内核和系列
- 恢复运行并关闭会话

额外的板卡专用检查可包括：

- 仅在明确批准后烧录已知固件镜像
- 复位并暂停
- 读取内核寄存器
- 在 `main` 附近设置并命中断点
- 采集调试快照
- 解码一个 SVD 外设寄存器
- 当固件使用 FreeRTOS 时读取当前任务
- 启用时采集 RTT 或 UART 日志

## 需要保留的证据

每次 HIL 运行请保留：

- 工作流运行 URL
- 配置路径和脱敏后的配置内容
- 调试器和目标板标识
- 固件 commit 或构建 ID
- 烟测序列对应的 MCP 响应
- 故障前后的目标日志
- 上传的 JSON 结果与 JUnit 报告（`artifacts/`）

这些证据能帮助 AI 客户端或维护者区分主机环境问题、固件问题、调试器问题和 MCP 自身问题。
