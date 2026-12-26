# DAP Scope

维护日期 2026-12-24

[English](README.md) | [简体中文](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/license-MIT-00776C?style=flat-square)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square)
![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D4?style=flat-square)
![pyOCD 0.46.1](https://img.shields.io/badge/pyOCD-0.46.1-10263C?style=flat-square)

DAP Scope 是一个 Windows 上位机，用于通过 CMSIS-DAP 或原生 SEGGER J-Link 探针观察 Cortex-M 目标的内存变量。程序经 SWD 读取变量，在共享时间线、同步样本表和 CSV 中呈现数据，并可在「曲线重绘」页签重新绘制历史 CSV。

![DAP Scope 界面截图](docs/images/dap-scope.png)

*界面预览使用生成的示例样本；读取方案与实测数据见[多通道高速采样](docs/多通道高速采样.md)。*

界面基于 Tkinter，默认浅蓝白配色，支持切换经典蓝绿主题；所有通道共用时间轴和数值轴，支持 A/B 双游标、每通道显示缩放与单次边沿触发；时间线 A 游标与样本表联动。

## 功能概览

- 最多采样 **16 路变量**，支持定速 **1–5000 Hz**（默认 1000 Hz）或「最大速率」，类型包括 `u8`、`i8`、`u16`、`i16`、`u32`、`i32`、`f32`。通道／RTT 字段名过长被省略号截断时，鼠标悬停显示完整名称（带对应通道颜色的 1 px 边框）；右键通道名可直接复制到剪贴板。
- 支持 CMSIS-DAP（DAP-Link）与原生 J-Link；J-Link 优先使用探针端高速采样（HSS），不可用时回退主机逐轮读取。
- 支持 SEGGER RTT 读取（J-Link 优先使用 DLL 原生 RTT 终端，失败时回退 DLL 批量内存接口；CMSIS-DAP 走直连批量内存层；无法启用时回退 pyOCD 内存访问），RTT 帧字段（名称、类型、顺序，最多 16 个）与变量采样通道分开配置，并可「匹配字段」从固件 ELF／AXF 的无填充标量结构体自动生成；J-Link 原生 RTT 的分块积压会先合并为同一批再分配时间戳；RTT 解析在后台线程执行并按列式批次跨进程传输，避免主机处理占用同步读取周期；实时波形按 60 fps 绘制；以及从匹配的 ELF／AXF 导入变量。
- SWD 时钟可请求 **0.05–20 MHz**（默认 10 MHz），选择的档位会保存并在下次启动时恢复；J-Link 探针以下拉框显示实际可用档位（默认只列 1 MHz 及以上，探针最高档位低于 1 MHz 时才显示低速档位），CMSIS-DAP 显示 1–20 MHz 常用档位。
- 共享时间线支持缩放、平移、跟随最新和独立适应横纵轴，并与样本表双向定位；单击固定 A 游标、`Ctrl`+单击固定 B 游标，同时显示 A/B 时间、Δt 与每通道 Δv（悬停仍可预览最近样本）；右键绘图区可删除 A 游标、B 游标或全部游标。每个通道／RTT 字段的「编辑」对话框可设置显示增益和偏移（`显示值 = 原始值 × 增益 + 偏移`，对话框内「恢复默认」可重置），仅影响波形、纵轴与游标读数，样本表和 CSV 保留原始值；缩放按变量采样／RTT 模式及通道名保存在 `.dap-scope.json`。高倍放大时连接视窗左右相邻样本并裁剪到绘图区，曲线保持连续；密集曲线在一次遍历中完成裁剪与像素坐标换算，视窗内点走无裁剪快路径，通道缩放直接内联到坐标变换中，多通道最大化窗口下仍能稳定 60 fps 绘制。
- 「设备详情」显示探针、目标芯片、内核信息与实际采样性能；「曲线重绘」支持按创建时间浏览、文件名搜索筛选、等宽字体对齐 `SWD-`／`RTT-` 前缀、后台加载、列式低内存存储、行内重命名（`F2`／双击）、多选批量删除（`Delete`、`Ctrl+A` 全选）和导入历史 CSV，并记住上次打开的文件与时基。
- 支持暂停／继续采样，暂停时长不计入时间轴且不产生漏点。
- 时间线工具栏「触发」按钮配置单通道边沿触发（上升沿／下降沿＋阈值）：单次触发，满足条件后自动停止采样并定位到触发样本，保留触发前后的缓冲数据；配置保存到 `.dap-scope.json`。
- 时间线工具栏「适应横轴」左侧提供「复位」按钮：空闲时通过 `AIRCR.SYSRESETREQ` 软件复位目标（不依赖 nRESET 接线；CMSIS-DAP 失败时依次回退 `DAP_ResetTarget` 与 nRESET 引脚），采样中点击会先停止当前采样再复位目标。
- 实时采样环形缓冲默认保留 200k 行，可在「设置 → 采样缓冲」选择 50k–1000k 行；缓冲按列式数组保存以显著降低内存占用，超过容量后自动丢弃最旧样本，采样不中断。勾选「样本」标题栏的「溢出转存」后，旧样本改为经有界队列交给后台写盘线程，按顺序写入 `captures/` 下的 CSV，不阻塞采样接收；暂停或停止时自动补齐并刷盘，停止时关闭文件。
- 可保存 CSV（UTF-8 BOM）；变量通道、RTT 帧字段、固件、主题、触发配置（`trigger`）与每通道缩放（`channel_scales`）保存到 `.dap-scope.json`（旧配置的共用通道会迁移为 RTT 帧字段）。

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

## 运行测试

回归测试使用标准库 `unittest`，不需要连接探针或目标板：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

测试覆盖采样环形缓冲与列式批量写入、CSV 导出／加载、波形分桶与边界补点、时间线裁剪／每通道缩放与双游标、RTT 布局／解析／分块合并、采样进程协议与边沿触发、配置读写及基础 Tk 绘制冒烟；GitHub Actions 会在 Windows 上自动运行同一命令。

## 快速使用

1. **连接并选择探针。** 接好 SWD 连线后点击「扫描」；只发现一个探针时自动选中，多个时在列表中切换。
2. **添加变量。** 点击「添加变量」，选择与目标固件匹配的 ELF／AXF，再选择变量（最多 16 路）。
3. **设置采样。** 在「采样设置」选择「变量采样」或「RTT 读取」，设置频率、SWD 时钟或 RTT 参数后点击「开始」；RTT 模式下左侧「RTT 帧字段」列表独立配置帧顺序和类型（点击「匹配字段」可从固件打包结构体自动匹配，也可「添加字段」手动配置并用「编辑」上移／下移／移除，需要自动查找控制块地址时点击「选择固件」）。采样中左侧按钮为「停止」，右侧为「暂停」／「继续」；时间线工具栏「适应横轴」左侧的「复位」按钮可复位目标芯片，空闲时直接复位，采样或暂停中点击会先停止采样再复位，复位完成后可重新点击「开始」。
4. **查看与保存。** 悬停或点击波形查看游标，单击固定 A 游标、`Ctrl`+单击固定 B 游标，右键绘图区可删除游标，点击表格行同步定位 A；通道行「编辑」对话框设置每通道增益／偏移；工具栏「触发」按钮设置单次边沿触发。点击「保存」在后台写入 `captures/`，默认按采样来源与时间戳命名为 `SWD-时间.csv` 或 `RTT-时间.csv`，或通过「另存为」选择路径；保存期间显示「正在保存…」且不阻塞界面。
5. **重绘历史数据。** 切换「曲线重绘」页签，在左侧「历史数据」按创建时间倒序浏览，可在列表下方搜索框按文件名筛选；点击条目后先显示当前可见区间，剩余数据在后台静默加载（标题下方显示「正在加载…」，不阻塞界面）。按住 `Ctrl` 点击可多选后批量删除，`Ctrl+A` 全选、`Delete` 删除；双击条目或按 `F2` 直接在列表内重命名，回车或失去焦点保存、`Esc` 取消；也可「导入 CSV」加载外部文件。波形按屏幕分辨率自适应抽稀（保留每列首尾与极值），放大时逐步增加描点，直至逐点绘制。程序会记住上次打开的历史文件与上次使用的时基，下次启动自动恢复。

## 相关文档

详细说明见以下文档：

- [项目文档](docs/项目文档.md)：架构、界面与设置、设备详情、时间线操作、ELF 变量导入、曲线重绘、CSV 输出、采样行为、模块说明与验证记录。
- [RTT 使用指南](docs/RTT使用指南.md)：固件接入、帧格式、完整示例、配置步骤与故障排查。
- [多通道高速采样（1 kHz）方案与实测](docs/多通道高速采样.md)：读取方案、性能数据与优化过程。
- [同类项目对比](docs/同类项目对比.md)：同类开源工具与差异定位。
- 外部资料：[SEGGER Ozone 用户手册](https://www.segger.com/downloads/jlink/UM08025_Ozone.pdf)、[pyOCD 探针支持](https://pyocd.io/docs/debug_probes.html)、[pyOCD 会话选项](https://pyocd.io/docs/options.html)。

## 许可证

本项目采用 [MIT License](LICENSE)，版权所有 (c) 2026 y-light。
