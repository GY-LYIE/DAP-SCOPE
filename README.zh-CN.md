# DAP Scope

维护日期 2026-12-15

[English](README.md) | [简体中文](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/license-MIT-00776C?style=flat-square)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square)
![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D4?style=flat-square)
![pyOCD 0.46.1](https://img.shields.io/badge/pyOCD-0.46.1-10263C?style=flat-square)

DAP Scope 是一个 Windows 上位机，用于通过 CMSIS-DAP 或原生 SEGGER J-Link 探针观察 Cortex-M 目标的内存变量。程序经 SWD 读取变量，在共享时间线、同步样本表和 CSV 中呈现数据，并可在「曲线重绘」页签重新绘制历史 CSV。

![DAP Scope 界面截图](docs/images/dap-scope.png)

*界面预览使用生成的示例样本；实测数据见[多通道高速采样实测](docs/实测/多通道高速采样实测.md)。*

界面基于 Tkinter，默认浅蓝白配色，支持切换经典蓝绿主题；所有通道共用时间轴和数值轴，时间线与样本表共用同一个样本游标。

## 功能概览

- 最多采样 **10 路变量**，支持定速 **1–5000 Hz**（默认 1000 Hz）或「最大速率」，类型包括 `u8`、`i8`、`u16`、`i16`、`u32`、`i32`、`f32`。
- 支持 CMSIS-DAP（DAP-Link）与原生 J-Link；J-Link 优先使用探针端高速采样（HSS），不可用时回退主机逐轮读取。
- 支持 SEGGER RTT 读取，以及从匹配的 ELF／AXF 导入变量。
- SWD 时钟可请求 **0.05–20 MHz**（默认 10 MHz）。
- 共享时间线支持缩放、平移、跟随最新和独立适应横纵轴，并与样本表双向定位。
- 「设备详情」显示探针、目标芯片、内核信息与实际采样性能；「曲线重绘」支持浏览、导入和删除历史 CSV。
- 支持暂停／继续采样，暂停时长不计入时间轴且不产生漏点。
- 可保存 CSV（UTF-8 BOM）；通道、固件、RTT 与主题配置保存到 `.dap-scope.json`。

## 环境要求

- Windows 10／11；Python 3.11 或更新版本，需包含 Tkinter。
- pyOCD 支持的 CMSIS-DAP 探针，或 USB 原生模式的 J-Link；原生模式需安装 [SEGGER J-Link 软件包](https://www.segger.com/downloads/jlink/)。
- 已供电的 Cortex-M 目标，连接 SWDIO、SWCLK 和 GND；采样前退出占用同一探针的调试会话。
- 依赖固定在 [requirements.txt](requirements.txt) 中（`pyocd==0.46.1`、`pyelftools==0.32`）。

## 安装与运行

```powershell
git clone https://github.com/GY-LYIE/DAP-SCOPE.git
cd DAP-SCOPE
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m dap_scope
```

## 快速使用

1. **连接并选择探针。** 接好 SWD 连线后点击「扫描」；只发现一个探针时自动选中，多个时在列表中切换。
2. **添加变量。** 点击「添加变量」，选择与目标固件匹配的 ELF／AXF，再选择变量（最多 10 路）。
3. **设置采样。** 在「采样设置」选择「变量采样」或「RTT 读取」，设置频率、SWD 时钟或 RTT 参数后点击「开始」；采样中左侧按钮为「停止」，右侧为「暂停」／「继续」。
4. **查看与保存。** 悬停或点击波形查看游标，点击表格行同步定位；点击「保存」按时间戳写入 `captures/`，或通过「另存为」选择路径。
5. **重绘历史数据。** 切换「曲线重绘」页签，在左侧「历史数据」选择或「导入 CSV」，选中后可点击「删除」移除历史文件。

## 相关文档

详细说明见以下文档：

- [项目文档](docs/项目文档.md)：架构、界面与设置、设备详情、时间线操作、ELF 变量导入、曲线重绘、CSV 输出、采样行为、模块说明与验证记录。
- [RTT 使用指南](docs/RTT使用指南.md)：固件接入、帧格式、完整示例、配置步骤与故障排查。
- [多通道高速采样（1 kHz）](docs/多通道高速采样.md) 与 [实测记录](docs/实测/多通道高速采样实测.md)：性能数据与优化过程。
- [同类项目对比](docs/同类项目对比.md)：同类开源工具与差异定位。
- 外部资料：[SEGGER Ozone 用户手册](https://www.segger.com/downloads/jlink/UM08025_Ozone.pdf)、[pyOCD 探针支持](https://pyocd.io/docs/debug_probes.html)、[pyOCD 会话选项](https://pyocd.io/docs/options.html)。

## 许可证

本项目采用 [MIT License](LICENSE)，版权所有 (c) 2026 y-light。
