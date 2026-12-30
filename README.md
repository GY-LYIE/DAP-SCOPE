# DAP Scope

Updated 2026-12-30

[English](README.md) | [简体中文](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/license-MIT-00776C?style=flat-square)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square)
![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D4?style=flat-square)
![pyOCD 0.46.1](https://img.shields.io/badge/pyOCD-0.46.1-10263C?style=flat-square)

DAP Scope is a Windows desktop application for observing Cortex-M memory variables through a CMSIS-DAP or native SEGGER J-Link probe. It samples variables over SWD and displays them on a shared timeline, synchronized sample table, and CSV files; saved or external CSVs can be redrawn on the Curve Redraw tab.

![DAP Scope screenshot](docs/images/dap-scope.png)

*UI preview with generated demo samples; see [multi-channel high-speed sampling](docs/多通道高速采样.md) for the reading scheme and hardware measurements.*

The UI is built with Tkinter, defaults to a light-blue-and-white palette, and can switch to the classic navy/teal theme. All channels share one time axis and one value axis, with A/B dual cursors, per-channel display scaling, and a single-shot edge trigger; cursor A stays synchronized with the sample table.

## Features

- Sample up to **16 variables** at a fixed rate of **1–5000 Hz** (default 1000 Hz) or **Maximum Rate**, with types `u8`, `i8`, `u16`, `i16`, `u32`, `i32`, `f32`. Hovering any channel/RTT field name shows an overlay with the full name, aligned with the original name on the left and extending over the Edit button on the right, with a 1 px border in the channel color (truncated names become fully readable); moving onto the Edit button closes the overlay immediately; left/right clicks inside the overlay keep it open while the pointer stays there (left click toggles channel visibility, right click copies the name); minimizing the window or switching to another application closes the overlay.
- CMSIS-DAP (DAP-Link) and native J-Link probes; J-Link prefers probe-side High-Speed Sampling (HSS) and falls back to host-polled reads when unavailable.
- SEGGER RTT reading (J-Link prefers the native DLL RTT terminal and falls back to DLL bulk memory; CMSIS-DAP uses a direct bulk-memory layer; otherwise falls back to pyOCD memory access) with a separate RTT frame-field list (name, type, order, up to 16 fields) configured independently from variable-sampling channels; **Match Fields** can derive it automatically from a packed scalar struct in the firmware ELF/AXF. Chunked J-Link native RTT backlogs are coalesced into one batch before timestamps are assigned. RTT parsing runs in a background thread and transfers columnar batches across processes, so host processing stays off the synchronous read loop; live waveform drawing runs at 60 fps. Variable import from a matching ELF/AXF file is also supported.
- Configurable SWD clock request from **0.05 MHz to 20 MHz** (default 10 MHz); the selected step is saved and restored on the next launch. J-Link probes expose actual speed steps (1 MHz and above, or lower only if the probe's maximum is below 1 MHz) as a read-only dropdown, while CMSIS-DAP shows common 1–20 MHz steps.
- Shared timeline with zoom/pan, follow-latest, independent time/value axis fitting, and two-way table navigation; click to pin cursor A and **Ctrl+click** to pin cursor B, showing A/B times, Δt, and per-channel Δv (hover still previews the nearest sample); right-click the plot to remove cursor A, cursor B, or both. Each channel's **Edit** dialog sets display gain and offset (`displayed = raw × gain + offset`, with **Reset Default** in the same dialog for variables and RTT fields), affecting only waveforms, the value axis, and cursor readouts while the sample table and CSV keep raw values; scales persist per sampling mode and channel name in `.dap-scope.json`. At high zoom the timeline connects neighboring samples beyond the viewport edges and clips to the plot area so curves remain continuous. Dense curves are clipped and mapped to pixel coordinates in a single pass with a fast path for points inside the viewport, and channel scaling is folded into that transform, keeping 60 fps drawing responsive on maximized multi-channel captures.
- Device Details shows probe, target, CPU, and measured sampling performance; Curve Redraw lists history CSVs by creation time, filters by filename, uses a monospace font so `SWD-`/`RTT-` prefixes align column by column, loads them in the background into a low-memory columnar store, and supports inline rename (`F2` or double-click), Ctrl-click multi-selection with batch delete (`Delete`, `Ctrl+A`), CSV import, and remembering the last opened file and timebase.
- Pause/resume sampling; paused time is excluded from the timeline and does not count as missed samples.
- A **Trigger** button in the timeline toolbar configures a single-channel edge trigger (rising/falling edge plus threshold): single-shot, it automatically stops sampling when the condition is met and selects the trigger sample, keeping buffered data from before and after the trigger; the configuration is saved in `.dap-scope.json`.
- A **Reset** button to the left of **Fit X** in the timeline toolbar resets the target via software `AIRCR.SYSRESETREQ` without requiring the nRESET wire (CMSIS-DAP falls back to `DAP_ResetTarget`, then the nRESET pin); clicking it during sampling stops the current capture first.
- The live sample ring buffer keeps 200k rows by default and can be set to 50k–1000k rows under **Settings → Sample Buffer**; rows are stored in columnar arrays to reduce memory, and once full the oldest rows are dropped while sampling continues. With **Overflow Archive** checked in the sample panel header, evicted rows are queued to a background writer thread (bounded queue) and appended to a CSV in `captures/` instead; unwritten rows are flushed on pause or stop, and the file is closed on stop.
- CSV saving (UTF-8 with BOM); variable channels, RTT frame fields, firmware, theme, trigger settings (`trigger`), and per-channel scales (`channel_scales`) persist in `.dap-scope.json` (legacy shared channels migrate into RTT frame fields).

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

## Run Tests

Regression tests use the standard-library `unittest` runner and need no probe or target hardware:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

They cover the columnar capture ring buffer and column batches, CSV export/load, waveform bucketing and boundary samples, timeline clipping, per-channel scaling, and dual cursors, RTT layout/parsing/drain merging, the sampling process protocol and edge trigger, settings persistence, and a basic Tk draw smoke test. GitHub Actions runs the same command on Windows.

## Quick Start

1. **Connect and select a probe.** Wire SWD and click **Scan**; a single probe is selected automatically, or choose one from the list.
2. **Add variables.** Click **Add Variables**, choose the matching ELF/AXF file, and pick up to 16 variables.
3. **Configure sampling.** Use the header tabs **Variable Sampling** and **RTT Read** (RTT Read sits between Variable Sampling and Curve Redraw). On Variable Sampling set the rate and SWD clock; on the RTT Read tab set the RTT address, channel and SWD clock and configure the left **RTT Frame Fields** list independently (**Match Fields** derives it from a packed firmware struct, **Add Field** adds manually, and **Edit** moves up/down or removes fields; **Select Firmware** is only needed for automatic `_SEGGER_RTT` lookup), then click **Start**. The variable/RTT tab switch is disabled while sampling or while the probe is busy. While active, the left button is **Stop** and the right button toggles **Pause**/**Continue**. The **Reset** button to the left of **Fit X** in the timeline toolbar resets the target chip directly when idle; when clicked during sampling or while paused it stops the current capture first, and sampling can be restarted after reset completes.
4. **Inspect and save.** Hover or click waveforms for cursor readouts; click to pin cursor A, **Ctrl+click** to pin cursor B, right-click the plot to remove cursors, and click table rows to sync cursor A; set per-channel gain/offset in each channel's **Edit** dialog, and configure the single-shot edge trigger with the toolbar **Trigger** button. **Save** writes in the background to `captures/` using the default name `SWD-<time>.csv` or `RTT-<time>.csv` depending on the sampling source, or use **Save As**. Saving shows a progress message without blocking the UI.
5. **Redraw history.** Open the **Curve Redraw** tab; the History Data list is sorted by creation time and can be filtered by filename from the search box below it. Click an item to show the visible range first while the rest loads silently in the background (the metrics row shows a loading status and the UI stays responsive). Ctrl-click selects multiple files, `Ctrl+A` selects all, and `Delete` deletes selected files; double-click or press `F2` to rename inline (Enter or focus loss saves, `Esc` cancels). **Import CSV** loads external files. Curves are adaptively thinned to screen resolution (keeping each column's first/last values and extrema) and gain detail as you zoom in, down to drawing every sample. The last opened history file and timebase are restored on the next launch.

## Documentation

- [Project document](docs/项目文档.md) (Chinese): architecture, UI and settings, device details, timeline controls, ELF variable import, Curve Redraw, CSV format, sampling behavior, modules, and verification records.
- [RTT Usage Guide](docs/RTT使用指南.md) (Chinese): firmware integration, frame format, examples, setup, and troubleshooting.
- [Multi-channel high-speed sampling](docs/多通道高速采样.md) (Chinese): reading scheme, performance data, and optimization.
- [Comparison with similar tools](docs/同类项目对比.md) (Chinese).
- External references: [SEGGER Ozone User Manual](https://www.segger.com/downloads/jlink/UM08025_Ozone.pdf), [pyOCD debug probes](https://pyocd.io/docs/debug_probes.html), [pyOCD session options](https://pyocd.io/docs/options.html).

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 y-light.
