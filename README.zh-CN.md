# DAP Scope

维护日期 2026-11-30

[English](README.md) | [简体中文](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/license-MIT-00776C?style=flat-square)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square)
![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D4?style=flat-square)
![pyOCD 0.46.1](https://img.shields.io/badge/pyOCD-0.46.1-10263C?style=flat-square)

DAP Scope 是一个 Windows 上位机，用于通过 CMSIS-DAP 或原生 SEGGER J-Link 探针观察 Cortex-M 目标的内存变量。程序使用 pyOCD 经 SWD 读取变量，并在共享的时间线、同步的样本表和 CSV 导出中呈现数据。

![DAP Scope 界面截图](docs/images/dap-scope.png)

*界面预览使用生成的示例样本；真实硬件测量数据见[性能](#性能)章节。*

界面基于 Tkinter。所有通道共用一条时间轴和一条数值轴，时间线与样本表共用一个样本游标。

## 功能

- 最多采样 **10 路内存变量**，支持定速 **1–5000 Hz**（默认 1000 Hz）和「最大速率」，下拉框提供 1、2、3、4、5 kHz 档位。
- 支持 `u8`、`i8`、`u16`、`i16`、`u32`、`i32`、`f32` 数据类型。
- SWD 时钟可请求 **0.05–20 MHz**（默认 10 MHz，支持小数 MHz）。
- 「设备详情」页签查看调试器、目标芯片型号、内核信息和实际采样性能。支持按硬件 ID 识别 STM32G4 型号范围。[设备详情说明](docs/项目文档.md#设备详情)
- 从与目标固件匹配的 ELF／AXF 导入变量，自动记住文件路径。
- 自动去重相同读取请求并按后端组合块读。CMSIS-DAP 支持分散地址合批传输。
- 共享时间线支持每格时间档位、滚轮缩放／平移、跟随最新和独立的横轴、纵轴适应。
- 波形与样本表双向定位。
- 将缓冲区内的全部样本导出为 CSV（UTF-8 BOM）。
- 通道配置保存到项目根目录的 `.dap-scope.json`。

## 环境要求

- Windows 10／11（已在 Windows 11 验证）。
- Python 3.11 或更新版本，需包含 Tkinter（已在 Python 3.14.6 验证）。
- pyOCD 支持的 CMSIS-DAP 探针，例如 WCH-Link（v1 HID 或 v2 Bulk），或 USB 原生模式的 J-Link。使用原生模式时需安装对应 Windows 版本的 [SEGGER J-Link 软件包](https://www.segger.com/downloads/jlink/)。
- 已供电的 Cortex-M 目标，连接 SWDIO、SWCLK 和 GND。若探针有 VTref，按探针接线说明连接目标参考电压。

依赖固定在 [requirements.txt](requirements.txt) 中：

```text
pyocd==0.46.1
pyelftools==0.32
```

## 安装

```powershell
git clone https://github.com/GY-LYIE/DAP-SCOPE.git
cd DAP-SCOPE
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 运行

```powershell
.\.venv\Scripts\python.exe -m dap_scope
```

程序启动时显示空时间线，并在一次扫描中查找两类 USB 探针。采样前请退出正在占用同一探针的调试会话。

## 使用步骤

1. **连接探针。** 将 SWDIO、SWCLK、GND 接到已供电的目标。若探针在启动后插入，点击「扫描」。
2. **选择探针。** 只发现一个探针时自动选中。发现多个时在同一列表选择，程序按该条目显示的后端连接。
3. **添加通道。** 点击「添加变量」。首次选择与目标固件匹配的 ELF／AXF，然后选择变量。最多可配置 10 路。
4. **设置采样。** 在频率栏手输 1–5000 Hz，或选择定速档位或「最大速率」。设置 SWD 时钟（0.05–20 MHz，默认 10 MHz）后点击「开始采样」。样本表上方显示实际采样频率。
5. **查看与导出。** 点击波形选择最近样本，点击表格行定位游标。停止后可继续浏览并导出 CSV。成功开始下一次采样会替换上次记录。

`.dap-scope.json` 保存通道和已选固件路径。重启后可直接打开上次的符号列表，点「更换固件…」可切换文件。

## 时间线操作

`时间 / Div` 下拉框控制相邻主刻度之间的时长。选 `5 ms / Div` 时，主刻度每隔 5 ms（例如 `+855 ms`、`+860 ms`），中间的短刻度间隔 1 ms。界面按每格时间显示秒、毫秒或微秒。首次打开使用 `100 ms / Div`。

| 操作 | 效果 |
| --- | --- |
| `Ctrl` + 滚轮或工具栏 `+`／`−` | 按 1／2／5 序列切换每格时间，并同步更新下拉框。滚轮以鼠标所指时间为中心，工具栏切换时可继续跟随最新样本。 |
| 底部滑块或拖动绘图区 | 左右移动时间窗口。 |
| `Shift` + 滚轮 | 以鼠标所指数值为中心缩放纵轴。 |
| 右侧滑块 | 上下移动数值窗口。 |
| 跟随最新 | 时间窗口跟随最新样本。 |
| 适应横轴 | 在横轴显示缓冲保留的全段样本。 |
| 适应纵轴 | 恢复当前时间段的纵轴自动量程。 |

所有通道叠加在一张图中，曲线和图例都使用不同颜色的实线。悬停显示样本时间和各通道读数。单击固定游标后可继续悬停查看读数，Δt 表示悬停样本相对固定样本的带符号时间差。样本表可用右侧滑块或滚轮浏览缓冲中的历史行。

### 从 ELF／AXF 添加变量

导入已链接且带 DWARF 调试信息的 32 位小端 Arm ELF／AXF，可以按成员路径搜索，例如 `foc_dq_i.iq` 和 `Encoder_ops.data.motor_speed`。导入器取变量的固定 RAM 地址，逐层加上结构体或联合体的成员偏移，再解析底层类型。已识别的变量直接添加并保存，列表会显示采样类型。

对于只有 ELF 符号表且宽度受支持的对象，列表标记「需确认」，添加时在同宽类型中手动选择。

固件变量列表按结构体和联合体分组，默认折叠。点分组前的箭头逐层查看成员，选择具体成员后可添加。搜索会展开匹配成员的上级分组，清空搜索会恢复此前的展开状态。添加后的通道名称保留完整成员路径。

当前支持有固定地址的标量和字节寻址成员。栈变量、寄存器变量、需要解引用的指针、数组索引和位域不在自动导入范围内。非对齐的 32 位 SRAM 成员可从两个对齐字中截取，其余非对齐成员按实际字节范围拆读。运行中的目标可能在分次读取之间更新该值。采样应使用可后台访问的 SRAM 地址，读取外设寄存器可能改变外设状态。

## CSV 输出

CSV 用 UTF-8 BOM 编码，保存导出时缓冲区仍保留的样本。

| 列 | 含义 |
| --- | --- |
| `sequence` | 样本序号 |
| `time_us` | 当前采样相对时间 |
| `read_us` | 一轮读耗时 |
| `missed_before` | 定速跳过的周期数，或最大速率的估算漏点数 |
| `source` | 探针后端，值为 `cmsis-dap` 或 `jlink` |
| 其余列 | 每通道一列，用通道名称、数据类型及地址标识 |

空单元格表示对应通道在该行读取失败。

## 采样行为

- 采样在独立子进程中运行，以约 16 ms 为一批发送样本（1 kHz 设置下通常每批 16 行）。
- 主进程接收批次并写入环形缓冲，保留最近 **50,000 行**。各定速频率和「最大速率」的实时波形统一按 60 fps 调度。
- 2 kHz 及以上定速在目标时间前最多忙等 200 µs，并在 Windows 上请求提高采样进程和采样线程的优先级。
- 最大速率模式连续读取并记录每轮样本。两种模式均以主机单调时钟记录每轮读取的起止中点。
- 读取计划估算整轮传输成本，在合批之外选用短块读。SRAM 内允许跨间隙读块。
- 合批或块读收到 `TransferFaultError` 时，逐一重读失败组中的请求。非对齐通道所需的对齐字若仍失败，则按通道的实际字节范围重读。失败通道留空。连续 5 轮全部读失败，或其他连接／读取异常，会停止采样。
- 定速按目标周期统计漏点，最大速率按实际轮间隔估算。漏点体现在序号跳变、界面汇总和 CSV 的 `missed_before` 列中。
- 环形缓冲写满后覆盖最旧行，界面显示已覆盖行数。

## 项目结构

| 路径 | 用途 |
| --- | --- |
| `dap_scope/__main__.py` | 入口，处理 Windows 的 `freeze_support()`。 |
| `dap_scope/app.py` | Tk 界面、60 fps 绘制调度、控件、样本表、CSV 导出。 |
| `dap_scope/probe.py` | 独占 SWD 会话、读取规划、块读／合批、故障回退。 |
| `dap_scope/sampling_process.py` | 采样子进程、批次传输、生命周期与关闭回收。 |
| `dap_scope/acquisition.py` | 单调时钟调度、时间戳、环形缓冲、统计。 |
| `dap_scope/timeline.py` | 共享坐标轴、游标、缩放／平移、绘制。 |
| `dap_scope/waveform.py` | 时间分桶降采样与波形增量更新。 |
| `dap_scope/firmware.py` | 解析 ELF／AXF 的 DWARF 固定地址、成员偏移、分组和类型。 |
| `dap_scope/settings.py` | 读写 `.dap-scope.json` 通道配置。 |
| `docs/` | 设计、实测和验证记录。 |

## 性能

当前版本的连续和分散通道数据见[最大速率实测](docs/实测/多通道高速采样实测.md#最大速率实测)。

以下是早期版本使用 WCH-Link（CMSIS-DAP v2 Bulk，64 字节包，仅 SWD）和 Cortex-M4 目标在 10 MHz SWD 下的定速实测。

| 方案 | 结果 |
| --- | --- |
| 8 通道，逐通道同步读（旧版循环） | 530–590 Hz，漏点 1200–1400 / 3000 |
| 8 通道，延迟批量读 | 994–996 Hz，漏点 11–17 / 3000 |
| 连续 8 字块读 | 996.6 Hz，漏点 10 / 3000 |
| 连续 4 字块读 | 998.9 Hz，漏点 3 / 3000 |
| 4 通道，目标 2 kHz | 1375 Hz，漏点 1879 / 6000 |

实际结果取决于探针、目标、接线、主机负载和通道布局。完整基准数据与测试方法见[多通道高速采样](docs/多通道高速采样.md)。

## 当前限制

当前版本覆盖变量观测。断点、单步、固件下载、功耗轨道和指令追踪尚未实现。目标端定时采样（由目标时钟确定节拍）在中文设计文档中作为后续方向描述。

## 许可证

本项目采用 [MIT License](LICENSE)，版权所有 (c) 2026 y-light。

## 相关文档

- [项目文档](docs/项目文档.md) — 架构、界面行为、验证记录。
- [多通道高速采样（1 kHz）方案与实测](docs/多通道高速采样.md) — 基准数据与优化过程。
- [WCH-Link 多通道高速采样实测](docs/实测/多通道高速采样实测.md) — 最新硬件实测。
- [同类项目对比](docs/同类项目对比.md) — 同类开源工具与差异定位。
- [SEGGER Ozone 用户手册](https://www.segger.com/downloads/jlink/UM08025_Ozone.pdf)
- [pyOCD 探针支持](https://pyocd.io/docs/debug_probes.html) · [pyOCD 会话选项](https://pyocd.io/docs/options.html)
