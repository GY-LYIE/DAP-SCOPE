# DAP Scope

Updated 2026-12-15

[English](README.md) | [简体中文](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/license-MIT-00776C?style=flat-square)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square)
![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D4?style=flat-square)
![pyOCD 0.46.1](https://img.shields.io/badge/pyOCD-0.46.1-10263C?style=flat-square)

DAP Scope is a Windows desktop application for observing Cortex-M memory variables through a CMSIS-DAP or native SEGGER J-Link probe. It samples variables over SWD with pyOCD and displays them on a shared, zoomable timeline, a synchronized sample table, and CSV saves. Saved or external CSV files can be redrawn on the Curve Redraw tab.

![DAP Scope screenshot](docs/images/dap-scope.png)

*UI preview with generated demo samples. Real hardware measurements are reported in [Performance](#performance).*

The UI is built with Tkinter. All channels share one time axis and one value axis, and the waveform and sample table share a single sample cursor.

> Detailed design and measurement notes are currently written in Chinese. See [Documentation](#documentation).

## Features

- Sample up to **10 memory variables** at a fixed rate of **1–5000 Hz** (default 1000 Hz) or at the maximum read rate. The dropdown includes 1, 2, 3, 4, and 5 kHz presets.
- Data types: `u8`, `i8`, `u16`, `i16`, `u32`, `i32`, `f32`.
- Native J-Link sampling prefers probe-side High-Speed Sampling (HSS): the probe reads variables on schedule and returns timestamped data in batches, falling back to host-polled reads when unavailable. J-Link BASE/PLUS/EDU support up to 10 memory blocks at 1 kHz with HSS.
- SEGGER RTT reading: firmware writes sample frames into an RTT up-buffer, and both CMSIS-DAP (DAP-Link) and native J-Link read it over SWD. Switch **Read Mode** (`读取方式`) to **RTT Read** (`RTT 读取`) in Sampling Settings.
- SWD clock request configurable from **0.05 MHz to 20 MHz** (default 10 MHz, decimal MHz supported).
- The Device Details tab shows probe information, target identification, CPU features, and measured sampling performance. Hardware IDs identify STM32G4 model families. [Device Details](docs/项目文档.md#设备详情)
- The Curve Redraw tab lists saved CSVs from `captures/`, lets you switch between them or import a CSV from anywhere, and redraws curves with the cursor, zoom controls, and synchronized sample table. [Curve Redraw](docs/项目文档.md#曲线重绘)
- Add variables from a matching ELF/AXF file and reuse that file on subsequent launches.
- Deduplicated read requests and block reads. CMSIS-DAP also batches scattered reads.
- Shared timeline with per-division time base, wheel zoom/pan, follow-latest, and fit-all.
- Bidirectional navigation between the waveform and the sample table.
- **Save** writes retained samples to `captures/` with a timestamp name; **Save As** lets you choose a path (CSV, UTF-8 with BOM).
- Channel configuration persisted to `.dap-scope.json` in the project root.

## Requirements

- Windows 10/11 (verified on Windows 11).
- Python 3.11 or newer with Tkinter (verified on Python 3.14.6).
- A CMSIS-DAP probe supported by pyOCD, such as WCH-Link (v1 HID or v2 Bulk), or a USB J-Link in native mode. For native mode, install the matching Windows version of the [SEGGER J-Link Software and Documentation Pack](https://www.segger.com/downloads/jlink/).
- A powered Cortex-M target connected over SWDIO, SWCLK, and GND. Connect VTref according to the probe's wiring instructions if the probe provides it.

Dependencies are pinned in [requirements.txt](requirements.txt):

```text
pyocd==0.46.1
pyelftools==0.32
```

## Installation

```powershell
git clone https://github.com/GY-LYIE/DAP-SCOPE.git
cd DAP-SCOPE
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Running

```powershell
.\.venv\Scripts\python.exe -m dap_scope
```

On startup the application shows an empty timeline while it scans for both types of USB probes in one scan. Close any debug session that already owns the probe before sampling.

## Usage

1. **Connect the probe.** Connect SWDIO, SWCLK, and GND to a powered target. If the probe was plugged in after startup, click **Scan**.
2. **Select a probe.** The only result is selected automatically. If multiple probes are found, choose one from the list. DAP Scope connects through the backend shown in the list.
3. **Add channels.** Click **Add Variables** to select variables from an ELF/AXF file matching the target firmware. Up to 10 channels are supported.
4. **Configure sampling.** Sampling Settings uses a compact layout: the Read Mode dropdown sits at the right of the title row, and the probe selector shares a row with the Scan button; variable sampling and RTT reading each use a two-row form, so the sidebar keeps the same height when switching modes. With **Read Mode** (`读取方式`) set to variable sampling, enter a fixed rate of 1–5000 Hz, select a preset, or choose **Maximum Rate** (`最大速率`). Set the SWD clock (0.05–20 MHz, default 10 MHz), then click **Start**. The statistics above the sample table show the observed rate. For RTT, set **Read Mode** to **RTT Read** (`RTT 读取`), enter the control block address (leave blank to look up the `_SEGGER_RTT` symbol in the selected firmware ELF/AXF), and choose the up-channel; see [RTT Reading](#rtt-reading).
5. **Inspect and save.** Hover over the solid, color-coded waveforms to see the nearest sample time and channel values. Click to pin the cursor, or select a row to move it. While pinned, hovering displays the signed time difference between the hovered sample and the pinned sample. Use the wheel or the vertical scrollbar to browse retained samples. After stopping, you can keep browsing and save CSV: **Save** writes a timestamped file to `captures/`, and **Save As** lets you choose a path. Starting a new capture replaces the previous record.
6. **Redraw historical data.** Switch to the **Curve Redraw** tab and pick a CSV from the History Data list on the left, or click **Import CSV…** to load a file from another location.

Channel settings, the selected firmware file, a firmware fingerprint, and RTT settings (read mode, control block address, up-channel) are saved in `.dap-scope.json`. **Add Variables** reopens the saved file, and **Change Firmware** opens the file chooser. When the firmware file (AXF/ELF) is rebuilt or replaced, existing channel addresses are re-resolved by variable name from the new firmware and saved automatically; channels that are missing or whose type or width changed are removed with a warning instead of silently reading stale addresses.

## RTT Reading

Added 2026-12-15. Set **Read Mode** (`读取方式`) to **RTT Read** (`RTT 读取`) to stop polling variable addresses and instead read the SEGGER RTT up-buffer ring buffer in target memory over SWD. CMSIS-DAP (DAP-Link) and native J-Link share the same memory-access implementation.

See the [RTT Usage Guide](docs/RTT使用指南.md) (in Chinese) for firmware-side integration with complete examples, the frame format, DAP Scope setup, troubleshooting, and a pre-flight checklist.

- **Control block address**: when left blank, the application looks up `_SEGGER_RTT` or `SEGGER_RTT` in the selected firmware's (ELF/AXF) symbol table before sampling. You can also enter the address directly, for example `0x200000A0`.
- **Up-channel**: select the RTT up-channel (0–15), default 0.
- **Frame format**: each sample frame packs channel values in top-to-bottom channel list order using each channel type's little-endian representation, with no padding, concatenated back to back. For example, channels `u32` and `f32` produce an 8-byte frame: one 32-bit unsigned integer followed by one 32-bit float. The frame size must be smaller than the RTT up-buffer size.
- **Target-side example** (the firmware must integrate SEGGER RTT and initialize RTT and the control block first):

```c
#pragma pack(push, 1)
typedef struct {
    uint32_t tick;
    float iq;
} SampleFrame;
#pragma pack(pop)

static uint8_t rtt_up_buffer[1024];

void scope_init(void) {
    SEGGER_RTT_Init();
    SEGGER_RTT_ConfigUpBuffer(0, "Scope", rtt_up_buffer,
                              sizeof(rtt_up_buffer), SEGGER_RTT_MODE_NO_BLOCK_SKIP);
}

void scope_sample(uint32_t tick, float iq) {
    SampleFrame frame = { tick, iq };
    SEGGER_RTT_Write(0, &frame, sizeof(frame));
}
```

- **Timestamps and statistics**: the sampling rate control is disabled in RTT mode. The host distributes each batch's frame timestamps evenly across the interval since the previous read; `read_us` records the time to read RTT offsets and the buffer, and missed samples are reported as 0. If the target-side buffer overflows, SEGGER RTT itself may drop unsent data, which the host cannot count as missed frames.
- **Read process**: after connecting, the application validates the RTT control block ID, channel count, and descriptor, then repeatedly reads `WrOff`/`RdOff`, copies available ring-buffer data, and writes the new `RdOff` back to the target. A wrong control block address, missing channel, uninitialized buffer, or frame larger than the buffer is reported when sampling starts.
- **CSV source**: RTT captures write `cmsis-dap-rtt` or `jlink-rtt` in the `source` column.

## Timeline Controls

The time base dropdown (`Time / Div`) sets the duration between major ticks. With `5 ms / Div`, major ticks are 5 ms apart (for example `+855 ms`, `+860 ms`) and minor ticks are 1 ms. Units switch automatically between seconds, milliseconds, and microseconds. The sampling page starts at `100 ms / Div`; the Curve Redraw tab opens files at `50 ms / Div`.

| Action | Effect |
| --- | --- |
| `Ctrl` + wheel, or toolbar `+` / `−` | Step through the 1/2/5 time-base sequence and update the dropdown. Wheel zoom centers on the time under the pointer; toolbar changes can keep following the latest sample. |
| Bottom slider, or drag the plot | Pan the time window. |
| `Shift` + wheel | Zoom the value axis around the value under the pointer. |
| Right slider | Pan the value window. |
| Follow latest | Keep the time window on the newest samples. |
| Fit Time Axis | Show the full time range of retained samples. |
| Fit Value Axis | Clear the accumulated automatic range and refit the value axis to the current view. |

All channels are overlaid on one plot with distinct line colors, no channel legend above the plot, and no "数值" axis title in the top-left corner (it overlapped the highest tick label); waveform lines are 1 px wide and cursor value badges have a 2 px border. Channel names in the channel list use the same color as their curves (matching the color strip, waveform, and cursor readout); channel rows no longer show the variable type and memory address by default, which remain available in the Edit dialog. Each channel row and each Curve Redraw variable has a checkbox; click anywhere on a sampling channel row except the Edit button to toggle it. Both the channel list and the Curve Redraw variable list scroll with the mouse wheel; when the content is shorter than the viewport, scrolling up no longer leaves blank space at the top, and longer content scrolls normally. Unchecking hides that variable's curve and cursor readout while it is still sampled and kept in the sample table. The channel and variable headers each have a select-all button: its label is always 全选, and it uses a highlighted selected style when all items are checked and the normal style otherwise. Clicking still toggles between selecting all and clearing all, and the style updates automatically as individual checkboxes change; the button does not take keyboard focus, so no dotted focus outline appears after clicking. All buttons in the interface (including the header tabs and the Details toggle) are configured not to take keyboard focus, so clicking them does not show a dotted focus outline. After picking an item from a dropdown, its text selection highlight is cleared immediately, and a card's border keeps its normal light color when an input inside it receives focus; dropdowns and text fields keep their normal light border when focused as well; clicking labels, panels, or buttons elsewhere releases focus from a text field so the caret does not stay behind. The automatic value axis only expands: it grows when a sample's minimum or maximum exceeds the current range and never shrinks when older peaks scroll out. Click **Fit Value Axis** to refit to the current view. After manual zoom or pan, the selected value range is kept. When channel ranges differ greatly, small curves may appear compressed. Select a sample to read every channel's value in the sample table.

### Adding Variables from ELF/AXF

Import a linked, 32-bit little-endian Arm ELF/AXF file with DWARF debug information. Variables can be searched by member path, for example `foc_dq_i.iq` or `Encoder_ops.data.motor_speed`. The importer uses the variable's fixed RAM address, applies struct/union member offsets, and resolves the underlying scalar type. Recognized variables are added and saved directly; the list shows their sampling type.

For objects that only have an ELF symbol table entry but a supported width, the list marks them as **needs confirmation**, and you choose among same-width types when adding.

The firmware variable list groups variables by struct and union and is collapsed by default. Expand groups to reach members. Searching expands the parent groups of matches; clearing the search restores the previous expansion state. Imported channel names keep the full member path.

Supported today: scalars and byte-addressable members at fixed addresses. Stack variables, register variables, pointer dereferences, array indexing, and bitfields are outside automatic import. Unaligned 32-bit SRAM members can be decoded from two aligned words. Other unaligned members use exact byte-range reads. A running target may update a value between partial reads. Prefer SRAM addresses that can be accessed in the background; reading peripheral registers may change peripheral state.

## Curve Redraw

The Curve Redraw tab sits between Sampling and Device Details. On this page the sampling settings and channels sidebar is hidden and replaced by the History Data list:

- The History Data pane is split evenly top and bottom: the upper file list shows CSV files in `captures/` (click to load and redraw; files saved elsewhere with Save As or imported during the session are also listed); the lower Variable list shows variable names recognized from the current CSV, named `变量1`, `变量2`, etc. when no name is identified.
- Uncheck a variable to hide its curve and cursor readout; the select-all button (highlighted when all are selected) at the top right of the Variable list shows or hides all variables at once.
- **Import CSV…** loads a CSV from any location; **Open Folder** beside it opens the `captures/` history data directory in the system file manager.
- The timeline is above the sample table on the right, with hover/pinned cursor, two-way table navigation, zoom/pan, Follow Latest, Fit Value Axis, and Fit Time Axis.
- Files open at `50 ms / Div` starting from the first sample; the timeline retains every sample in the file.

## CSV Output

CSV files are UTF-8 with BOM and contain the samples still held in the buffer at save time. **Save** writes `dap-scope-YYYYMMDD-HHMMSS.csv` into `captures/` (adding a suffix on same-second collisions, never overwriting); **Save As** lets you choose a path.

| Column | Meaning |
| --- | --- |
| `sequence` | Sample sequence number |
| `time_us` | Sample time relative to the start of the capture |
| `read_us` | Duration of one read round |
| `missed_before` | Skipped periods at a fixed rate or estimated gaps at the maximum rate |
| `source` | Probe backend, `cmsis-dap` or `jlink`; RTT mode appends `-rtt` |
| Remaining columns | One per channel, identified by name, data type, and address |

An empty cell means that channel's read failed for that row.

## Sampling Behavior

- Native J-Link uses SEGGER HSS when available (up to about 1 kHz on BASE/PLUS): the probe samples on schedule and the host retrieves microsecond timestamps and raw channel values via `JLINK_HSS_Read`. If the target is halted, HSS is unsupported, or start fails, sampling falls back to host-polled reads. In HSS mode `read_us` is recorded as 0.
- In RTT mode the target firmware controls the write cadence. The host continuously reads the selected RTT up-channel and decodes binary frames in channel-list order. Both CMSIS-DAP and J-Link read through SWD memory access; J-Link does not use HSS or address polling in RTT mode. The sampling rate control is disabled in RTT mode.
- Sampling runs in a separate process that sends samples in batches of about 16 ms (typically 16 rows per batch at 1 kHz).
- The main process receives batches into a ring buffer that keeps the latest **50,000 rows**. Live plotting targets 60 fps at every fixed rate and in Maximum Rate mode.
- At fixed rates of 2 kHz and above, the sampler busy-waits for up to 200 µs before each deadline and requests higher priority for the Windows sampling process and thread.
- Maximum Rate reads continuously and records every round. In both modes, each row uses the midpoint of the read round on the host monotonic clock.
- The read planner uses estimated transfer costs to choose short blocks and a batched transfer. Block reads can span gaps in SRAM.
- If a block or batch raises `TransferFaultError`, requested addresses in that group are re-read individually. If an aligned word needed by an unaligned channel still fails, the sampler retries the channel's exact byte range. Failed channels are left blank. Sampling stops after five consecutive rounds in which every channel read fails, or on another connection or read error.
- The fixed rate counts missed target periods. Maximum Rate estimates misses from measured intervals between rounds. Both counts appear as sequence jumps, in the UI summary, and in the CSV column `missed_before`.
- The ring buffer wraps, and the UI reports the number of overwritten rows.

## Project Layout

| Path | Purpose |
| --- | --- |
| `dap_scope/__main__.py` | Entry point with Windows `freeze_support()` handling. |
| `dap_scope/app.py` | Tk UI, 60 fps drawing schedule, controls, sample table, CSV save and Curve Redraw tab. |
| `dap_scope/probe.py` | Exclusive SWD session, J-Link HSS reading and fallback, RTT read entry, read planning, block/batched reads, fault fallback. |
| `dap_scope/rtt.py` | SEGGER RTT control block validation, up-buffer ring-buffer reads, frame decoding, and host timestamp assignment. |
| `dap_scope/jlink.py` | Native J-Link probe wrapper and SEGGER HSS DLL interface. |
| `dap_scope/sampling_process.py` | Sampling subprocess, batch transport, lifecycle and shutdown. |
| `dap_scope/acquisition.py` | Monotonic-clock scheduling, timestamps, ring buffer, statistics, CSV read/write. |
| `dap_scope/timeline.py` | Shared axes, cursor, zoom/pan, drawing. |
| `dap_scope/waveform.py` | Time-bucket downsampling and incremental waveform updates. |
| `dap_scope/firmware.py` | ELF/AXF DWARF parsing for fixed addresses, member offsets, grouping, and types, plus symbol-table lookup for `_SEGGER_RTT`. |
| `dap_scope/settings.py` | Load/save `.dap-scope.json` channel, firmware, and RTT configuration and provide the default `captures/` directory. |
| `docs/` | Chinese design, measurement, and verification notes. |

## Performance

See [Maximum-rate measurements](docs/实测/多通道高速采样实测.md#最大速率实测) for the current results with contiguous and scattered channel addresses.

The following fixed-rate results were measured on earlier versions with a WCH-Link (CMSIS-DAP v2 Bulk, 64-byte packets, SWD only) and a Cortex-M4 target at 10 MHz SWD.

| Scenario | Result |
| --- | --- |
| 8 channels, per-channel synchronous reads (old loop) | 530–590 Hz, 1200–1400 missed / 3000 |
| 8 channels, batched reads | 994–996 Hz, 11–17 missed / 3000 |
| 8 contiguous words, block read | 996.6 Hz, 10 missed / 3000 |
| 4 contiguous words, block read | 998.9 Hz, 3 missed / 3000 |
| 4 channels, target 2 kHz | 1375 Hz, 1879 missed / 6000 |

Results depend on the probe, target, wiring, host load, and channel layout. See [多通道高速采样](docs/多通道高速采样.md) for the full benchmark and methodology.

## Limitations

This version covers variable observation only. Breakpoints, single-step, firmware download, power tracing, and instruction tracing are not implemented. RTT reading requires the target firmware to integrate SEGGER RTT and write sample frames in channel-list order; lower-level sampling frames with precise target-clock timestamps can still be extended later.

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 y-light.

## Documentation

- [项目文档](docs/项目文档.md) — architecture, UI behavior, verification records.
- [RTT 使用指南](docs/RTT使用指南.md) — RTT firmware integration, setup steps, and troubleshooting (Chinese).
- [多通道高速采样（1 kHz）方案与实测](docs/多通道高速采样.md) — benchmark data and optimization history.
- [WCH-Link 多通道高速采样实测](docs/实测/多通道高速采样实测.md) — latest hardware measurements.
- [同类项目对比](docs/同类项目对比.md) — similar open-source tools and positioning.
- [SEGGER Ozone User Manual](https://www.segger.com/downloads/jlink/UM08025_Ozone.pdf)
- [pyOCD debug probes](https://pyocd.io/docs/debug_probes.html) · [pyOCD session options](https://pyocd.io/docs/options.html)
