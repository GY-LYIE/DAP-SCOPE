# DAP Scope

Updated 2026-12-15

[English](README.md) | [简体中文](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/license-MIT-00776C?style=flat-square)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square)
![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D4?style=flat-square)
![pyOCD 0.46.1](https://img.shields.io/badge/pyOCD-0.46.1-10263C?style=flat-square)

DAP Scope is a Windows desktop application for observing Cortex-M memory variables through a CMSIS-DAP or native SEGGER J-Link probe. It samples variables over SWD and displays them on a shared timeline, synchronized sample table, and CSV files; saved or external CSVs can be redrawn on the Curve Redraw tab.

![DAP Scope screenshot](docs/images/dap-scope.png)

*UI preview with generated demo samples; hardware measurements are in the [measurement log](docs/实测/多通道高速采样实测.md).*

The UI is built with Tkinter, defaults to a light-blue-and-white palette, and can switch to the classic navy/teal theme. All channels share one time axis and one value axis, and the waveform and sample table share a single sample cursor.

## Features

- Sample up to **10 variables** at a fixed rate of **1–5000 Hz** (default 1000 Hz) or **Maximum Rate**, with types `u8`, `i8`, `u16`, `i16`, `u32`, `i32`, `f32`.
- CMSIS-DAP (DAP-Link) and native J-Link probes; J-Link prefers probe-side High-Speed Sampling (HSS) and falls back to host-polled reads when unavailable.
- SEGGER RTT reading and variable import from a matching ELF/AXF file.
- Configurable SWD clock request from **0.05 MHz to 20 MHz** (default 10 MHz).
- Shared timeline with zoom/pan, follow-latest, independent time/value axis fitting, and two-way table navigation.
- Device Details shows probe, target, CPU, and measured sampling performance; Curve Redraw browses, imports, and deletes history CSVs.
- Pause/resume sampling; paused time is excluded from the timeline and does not count as missed samples.
- CSV saving (UTF-8 with BOM); channels, firmware, RTT, and theme settings persist in `.dap-scope.json`.

## Requirements

- Windows 10/11; Python 3.11 or newer with Tkinter.
- A pyOCD-supported CMSIS-DAP probe or a native-mode USB J-Link (install the [SEGGER J-Link Software Pack](https://www.segger.com/downloads/jlink/)). Close any debug session already using the probe before sampling.
- A powered Cortex-M target connected over SWDIO, SWCLK, and GND.
- Dependencies are pinned in [requirements.txt](requirements.txt) (`pyocd==0.46.1`, `pyelftools==0.32`).

## Install and Run

```powershell
git clone https://github.com/GY-LYIE/DAP-SCOPE.git
cd DAP-SCOPE
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m dap_scope
```

## Quick Start

1. **Connect and select a probe.** Wire SWD and click **Scan**; a single probe is selected automatically, or choose one from the list.
2. **Add variables.** Click **Add Variables**, choose the matching ELF/AXF file, and pick up to 10 variables.
3. **Configure sampling.** In Sampling Settings choose variable sampling or **RTT Read**, set the rate and SWD clock or RTT parameters, then click **Start**. While active, the left button is **Stop** and the right button toggles **Pause**/**Continue**.
4. **Inspect and save.** Hover or click waveforms to use the cursor and click table rows to sync; **Save** writes a timestamped CSV to `captures/`, or use **Save As**.
5. **Redraw history.** Open the **Curve Redraw** tab, select or **Import CSV** from the History Data list, and use **Delete** to remove a history file.

## Documentation

- [Project document](docs/项目文档.md) (Chinese): architecture, UI and settings, device details, timeline controls, ELF variable import, Curve Redraw, CSV format, sampling behavior, modules, and verification records.
- [RTT Usage Guide](docs/RTT使用指南.md) (Chinese): firmware integration, frame format, examples, setup, and troubleshooting.
- [Multi-channel high-speed sampling](docs/多通道高速采样.md) and [measurement log](docs/实测/多通道高速采样实测.md) (Chinese): performance data and optimization.
- [Comparison with similar tools](docs/同类项目对比.md) (Chinese).
- External references: [SEGGER Ozone User Manual](https://www.segger.com/downloads/jlink/UM08025_Ozone.pdf), [pyOCD debug probes](https://pyocd.io/docs/debug_probes.html), [pyOCD session options](https://pyocd.io/docs/options.html).

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 y-light.
