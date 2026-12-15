import csv
import ctypes
import os
import queue
from datetime import datetime
import sys
import threading
import time
from math import isfinite
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font as tk_font, messagebox, ttk

from .acquisition import FORMATS, MAX_CHANNELS, Capture, Channel, load_csv
from .device_details import DeviceDetails, read_device_details
from .firmware import find_symbol_address, firmware_stamp, load_symbols, relink_channels
from .probe import ProbeInfo, list_probes
from .rtt import RTTConfig
from .sampling_process import SamplingProcess
from .settings import (CAPTURE_DIR, CHANNEL_SETTINGS, RTTSettings, load_firmware_stamp, load_rtt_settings,
                       load_settings, save_settings)
from .timeline import BORDER, COLORS, INK, MUTED, TIMEBASE_US, Timeline, display_value, short_time, timebase_label


FONT = "Microsoft YaHei UI"
PAGE = "#EDF3F7"
NAVY = "#10263C"
TEAL = "#00776C"
FRAME_PERIOD_NS = round(1_000_000_000 / 60)  # 所有采样模式共用 60 fps 绘制节拍。
MAX_SAMPLE_RATE_HZ = 5000  # 定速档位和手输频率的上限。
SWD_CLOCK_MIN_MHZ, SWD_CLOCK_MAX_MHZ = 0.05, 20  # 采样和设备详情共用的 SWD 请求范围。
SWD_CLOCK_RANGE_TEXT = f"{SWD_CLOCK_MIN_MHZ:g}–{SWD_CLOCK_MAX_MHZ:g} MHz"
MAX_RATE_OPTION = "最大速率"
RTT_MODE = "RTT 读取"
SAMPLE_ROWS = 6  # 表格始终只创建可见行，纵向滑块映射到完整缓冲。
HISTORY_TIMEBASE_US = 50_000  # 曲线重绘页打开文件时的默认每格时间（50 ms/Div）。
CHART_HELP = "Ctrl+滚轮 缩放时间  ·  Shift+滚轮 缩放数值  ·  拖动平移"
CHART_SHORT_HELP = "Ctrl+滚轮 横轴 · Shift+滚轮 纵轴"


def panel(parent):
    # 子控件获得焦点时 Tk 会用 highlightcolor 重绘外框，与 highlightbackground 保持一致。
    return tk.Frame(parent, bg="white", highlightthickness=1,
                    highlightbackground=BORDER, highlightcolor=BORDER)


def label(parent, text="", size=10, color=INK, *, bold=False, **kwargs):
    return tk.Label(parent, text=text, font=(FONT, size, "bold" if bold else "normal"),
                    bg=parent.cget("bg"), fg=color, **kwargs)


class App:
    def __init__(self, root, settings_path=CHANNEL_SETTINGS):
        self.root = root
        root.title("DAP Scope · SWD 变量采样")
        root.geometry("1220x820")
        root.minsize(1020, 725)
        root.configure(bg=PAGE)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._style()

        self.probe_choice = tk.StringVar()
        # 输入栏直接使用 MHz，默认选用 WCH-Link 已实测的 10 MHz。
        self.rate = tk.StringVar(value="1000")
        self.clock = tk.StringVar(value="10")
        self.status = tk.StringVar(value="就绪")
        self.detail = tk.StringVar()
        self.settings_path = settings_path
        self.settings_error = ""
        # 启动时恢复路径；固件发生变化时再解析符号并按变量名刷新通道地址。
        try:
            self.channels, self.firmware_path = load_settings(self.settings_path)
        except (OSError, ValueError) as exc:
            self.channels, self.firmware_path = [], None
            self.settings_error = str(exc)
        rtt_settings = load_rtt_settings(self.settings_path)
        self.mode = tk.StringVar(value=RTT_MODE if rtt_settings.enabled else "变量采样")
        self.rtt_address = tk.StringVar(
            value=f"0x{rtt_settings.address:08X}" if rtt_settings.address is not None else "")
        self.rtt_channel = tk.StringVar(value=str(rtt_settings.channel))
        self._firmware_cache = None
        self._firmware_stamp = load_firmware_stamp(self.settings_path)
        self._firmware_notice = ""
        self._firmware_warning = ""
        self.probes: list[ProbeInfo] = []  # 同一列表保留各探针的后端与序列号。
        self.capture: Capture | None = None
        self._capture_path: Path | None = None
        self.sampling: SamplingProcess | None = None
        self.messages = queue.SimpleQueue()
        self.scanning = False
        # 详情与采样都需独占探针。采样统计关联发起该次采集的探针及 SWD 设定。
        self.reading_device = False
        self.device_info: DeviceDetails | None = None
        self._sampling_link = self._capture_link = None
        self.closing = False
        self._poll_timer = self._sample_timer = self._frame_timer = None
        self._frame_deadline_ns = 0
        # 实时帧由独立时钟唤醒，画布操作仍由 Tk 主线程执行。
        self._frame_jobs: queue.SimpleQueue[int | None] = queue.SimpleQueue()
        self._frame_clock = None
        self._frame_pending = False
        root.bind("<<ScopeFrameReady>>", self._render_live_frame)
        # 点击标签、面板和按钮等非输入区域时释放输入框焦点，避免光标一直停留。
        root.bind("<ButtonPress-1>", self._blur_inputs_on_click, add="+")
        self._frame_timer_api = None
        self._rendered_cursor = None
        self._shown_channels = None
        self._hidden_channels: set[str] = set()
        self._channel_vars = []
        self._history_hidden: set[int] = set()
        self._history_var_vars = []
        # CSV 回放页独立保存当前文件、文件列表与样本表状态。
        self.history_capture: Capture | None = None
        self._history_loaded_path: Path | None = None
        self._history_files: list[Path] = []
        self._extra_csvs: list[Path] = []
        self._history_table_rows = {}
        self._history_table_key = None
        self._history_sample_start = None
        self._history_sample_view = (0, 0, 0)
        self._rendered_history_cursor = None
        self._edit_buttons = []
        self._sync_firmware_on_load()
        self._layout()
        if self._firmware_warning:
            self.root.after(150, self._show_firmware_warning)
        self.scan()
        self._poll()
        self._sample_tick()
        self._request_frame()

    def _style(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        self.root.option_add("*TCombobox*Listbox.font", (FONT, 10))
        style.configure("TButton", font=(FONT, 9), padding=(10, 6), foreground=INK,
                        background="#F3F7FB", bordercolor=BORDER, relief="flat")
        style.map("TButton", background=[("active", "#E4EEF6"), ("disabled", "#F6F8FA")])
        style.configure("Primary.TButton", background=TEAL, bordercolor=TEAL,
                        foreground="white", font=(FONT, 10, "bold"), padding=(11, 7))
        style.map("Primary.TButton", background=[("active", "#006357"), ("disabled", "#EDF4F3")],
                  foreground=[("disabled", MUTED)])
        # 「全选」按钮文字固定，通过高亮样式表示当前是否已全部勾选。
        style.configure("Selected.TButton", background=TEAL, bordercolor=TEAL,
                        foreground="white", font=(FONT, 9, "bold"), padding=(10, 6))
        style.map("Selected.TButton", background=[("active", "#006357"), ("disabled", "#EDF4F3")],
                  foreground=[("disabled", MUTED)])
        for name in ("TEntry", "TCombobox"):
            style.configure(name, padding=(7, 5), foreground=INK, bordercolor=BORDER,
                            fieldbackground="white", font=(FONT, 10))
        style.map("TCombobox", fieldbackground=[("readonly", "white"), ("disabled", "#F4F6F8")],
                  foreground=[("readonly", INK), ("disabled", MUTED)])
        # clam 主题默认在获得焦点时把输入框和下拉框边框改为深蓝色，这里保持常态配色。
        for name in ("TEntry", "TSpinbox", "TCombobox"):
            style.map(name, bordercolor=[("focus", BORDER)], lightcolor=[("focus", "#eeebe7")])
        style.configure("Treeview", font=(FONT, 9), rowheight=24, foreground=INK,
                        background="white", fieldbackground="white", bordercolor=BORDER)
        style.configure("Treeview.Heading", font=(FONT, 9, "bold"), padding=(5, 5),
                        foreground=INK, background="#EBF2F7")
        style.map("Treeview", background=[("selected", "#DCEFEA")], foreground=[("selected", INK)])
        # 标题栏用按钮外观呈现单选页签，并保留键盘焦点和选中状态。
        style.layout("Header.TRadiobutton", style.layout("TButton"))
        style.configure("Header.TRadiobutton", font=(FONT, 10, "bold"), padding=(14, 6),
                        background=NAVY, foreground="#C1D9E7", bordercolor=NAVY,
                        focuscolor="#A6E8D9", relief="flat")
        style.map("Header.TRadiobutton", background=[("selected", "#234158"), ("active", "#1B364D")],
                  foreground=[("selected", "#A6E8D9"), ("active", "white")],
                  bordercolor=[("selected", "#3A6575")])
        # 详情开关和白底工具栏共用配色。
        style.configure("Device.TCheckbutton", background="white", foreground=INK, font=(FONT, 9))
        style.map("Device.TCheckbutton", background=[("active", "white")])
        # 默认页恢复第一版字段后用 20 像素行高，在最小窗口也能完整显示。
        style.configure("DeviceOverview.Treeview", rowheight=20)
        # 通道、时间线、样本表与固件选择器共用原时间线的细滚动条样式。
        for direction in ("Horizontal", "Vertical"):
            name = f"{direction}.TScrollbar"
            style.configure(name, arrowsize=9, gripcount=0, relief="flat", background="#AEC1D1",
                            troughcolor="#EDF3F7", bordercolor=BORDER, lightcolor="#AEC1D1",
                            darkcolor="#AEC1D1", arrowcolor=MUTED)
            style.map(name, background=[("pressed", "#829DB2"), ("active", "#96AFC2")])

    def _layout(self):
        banner = tk.Frame(self.root, bg=NAVY)
        banner.pack(fill="x")
        label(banner, "DAP Scope", 22, "white", bold=True).pack(side="left", padx=(22, 13), pady=10)
        label(banner, color="#A6E8D9", bold=True, textvariable=self.status).pack(side="right", padx=23)
        # 页签放在标题与状态之间，完全使用现有标题栏高度。
        navigation = tk.Frame(banner, bg=NAVY)
        navigation.pack(side="left", padx=(22, 0))
        self._page = tk.StringVar(value="scope")
        for value, title in (("scope", "变量采样"), ("history", "曲线重绘"), ("device", "设备详情")):
            ttk.Radiobutton(navigation, text=title, value=value, variable=self._page,
                            style="Header.TRadiobutton", takefocus=0,
                            command=self._switch_page).pack(side="left", padx=(0, 4))

        outer = tk.Frame(self.root, bg=PAGE)
        outer.pack(fill="both", expand=True, padx=15, pady=(13, 8))
        outer.columnconfigure(1, weight=1)
        outer.rowconfigure(0, weight=1)
        sidebar = self.sidebar = tk.Frame(outer, bg=PAGE, width=267)
        sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 12))
        sidebar.pack_propagate(False)
        # 两页共用原工作区单元格，隐藏页不参与布局，已有波形和样本也不必重建。
        self.scope_page = tk.Frame(outer, bg=PAGE)
        self.scope_page.grid(row=0, column=1, sticky="nsew")
        self.history_tab = tk.Frame(outer, bg=PAGE)
        self.device_tab = tk.Frame(outer, bg=PAGE)
        self._connection(sidebar)
        self._channels(sidebar)
        self._charts(self.scope_page)
        self._history_layout()
        self._device_layout()
        for shortcut in ("<Control-Tab>", "<Control-Shift-Tab>"):
            self.root.bind(shortcut, self._cycle_page)
        footer = tk.Frame(self.root, bg=PAGE)
        footer.pack(fill="x", padx=18, pady=(0, 8))
        label(footer, color=MUTED, textvariable=self.detail, anchor="w").pack(fill="x")

    def _switch_page(self):
        page = self._page.get()
        for name, frame in (("scope", self.scope_page), ("history", self.history_tab), ("device", self.device_tab)):
            if name == page:
                frame.grid(row=0, column=1, sticky="nsew")
            else:
                frame.grid_remove()
        # 曲线重绘页用历史数据列表替换采样设置与通道侧栏。
        if page == "history":
            self.sidebar.grid_remove()
        else:
            self.sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 12))
        if page == "device":
            self._refresh_device_tab()
        elif page == "history":
            self._refresh_history_files()
        self._request_frame()

    def _cycle_page(self, _event):
        order = ("scope", "history", "device")
        index = order.index(self._page.get())
        self._page.set(order[(index + 1) % len(order)])
        self._switch_page()
        return "break"

    def _connection(self, sidebar):
        card = panel(sidebar)
        card.pack(fill="x")
        content = tk.Frame(card, bg="white")
        content.pack(fill="x", padx=12, pady=11)
        content.columnconfigure(0, weight=1)
        content.columnconfigure(1, weight=1)
        # 标题行右侧直接放置读取方式，避免再占一整行，让通道列表获得更多高度。
        header = tk.Frame(content, bg="white")
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        label(header, "采样设置", 12, bold=True).pack(side="left")
        self.mode_combo = ttk.Combobox(header, textvariable=self.mode, values=("变量采样", RTT_MODE),
                                       state="readonly", width=9, font=(FONT, 9))
        self.mode_combo.pack(side="right")
        self.mode_combo.bind("<<ComboboxSelected>>", self._mode_selected)
        # ttk 下拉选中后会把整段文字留在选中状态，统一由类绑定清除高亮。
        self.root.bind_class("TCombobox", "<<ComboboxSelected>>", self._clear_combo_selection, add="+")
        label(header, "读取方式", 9, MUTED).pack(side="right", padx=(0, 5))
        # 探针选择与扫描同行排列，使用内联标签压缩纵向空间。
        probe_row = tk.Frame(content, bg="white")
        probe_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        label(probe_row, "探针", 9, MUTED).pack(side="left", padx=(0, 6))
        self.probe_combo = ttk.Combobox(probe_row, textvariable=self.probe_choice, width=12, font=(FONT, 9))
        self.probe_combo.pack(side="left", fill="x", expand=True)
        self.probe_combo.bind("<<ComboboxSelected>>", self._probe_selected)
        self.scan_button = ttk.Button(probe_row, text="扫描", takefocus=0, command=self.scan)
        self.scan_button.pack(side="left", padx=(6, 0))
        # 变量采样与 RTT 各用两行紧凑表单，交换时侧栏高度保持一致。
        self.variable_fields = tk.Frame(content, bg="white")
        self.variable_fields.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        self.variable_fields.columnconfigure(1, weight=1)
        label(self.variable_fields, "采样频率 (Hz)", 9, MUTED).grid(
            row=0, column=0, sticky="w", padx=(0, 6), pady=(0, 4))
        # 频率栏以 Hz 显示每隔 1 kHz 的定速档位，同时支持手输和最大速率。
        rate_options = tuple(str(hz) for hz in range(1000, MAX_SAMPLE_RATE_HZ + 1, 1000)) + (MAX_RATE_OPTION,)
        self.rate_combo = ttk.Combobox(self.variable_fields, textvariable=self.rate, values=rate_options,
                                       width=8, font=(FONT, 10))
        self.rate_combo.grid(row=0, column=1, sticky="ew", pady=(0, 4))
        label(self.variable_fields, "SWD 时钟 (MHz)", 9, MUTED).grid(row=1, column=0, sticky="w", padx=(0, 6))
        self.clock_entry = ttk.Entry(self.variable_fields, textvariable=self.clock, width=8, font=(FONT, 10))
        self.clock_entry.grid(row=1, column=1, sticky="ew")
        self.rtt_frame = tk.Frame(content, bg="white")
        self.rtt_frame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        rtt_address_row = tk.Frame(self.rtt_frame, bg="white")
        rtt_address_row.pack(fill="x", pady=(0, 4))
        label(rtt_address_row, "RTT 地址（留空自动）", 9, MUTED).pack(side="left", padx=(0, 4))
        self.rtt_address_entry = ttk.Entry(rtt_address_row, textvariable=self.rtt_address, font=(FONT, 10))
        self.rtt_address_entry.pack(side="left", fill="x", expand=True)
        rtt_channel_row = tk.Frame(self.rtt_frame, bg="white")
        rtt_channel_row.pack(fill="x")
        label(rtt_channel_row, "通道", 9, MUTED).pack(side="left", padx=(0, 5))
        self.rtt_channel_spin = ttk.Spinbox(rtt_channel_row, from_=0, to=15, textvariable=self.rtt_channel,
                                            width=3, font=(FONT, 10))
        self.rtt_channel_spin.pack(side="left")
        label(rtt_channel_row, "SWD MHz", 9, MUTED).pack(side="left", padx=(8, 5))
        self.rtt_clock_entry = ttk.Entry(rtt_channel_row, textvariable=self.clock, width=4, font=(FONT, 10))
        self.rtt_clock_entry.pack(side="left", fill="x", expand=True)
        self.rtt_frame.grid_remove()
        self.start_button = ttk.Button(content, text="开始采样", style="Primary.TButton",
                                       takefocus=0, command=self.start)
        self.start_button.grid(row=3, column=0, sticky="ew")
        self.stop_button = ttk.Button(content, text="停止", takefocus=0, command=self.stop)
        self.stop_button.grid(row=3, column=1, sticky="ew", padx=(7, 0))
        for widget in (self.rtt_address_entry, self.rtt_channel_spin):
            widget.bind("<FocusOut>", lambda _event: self._persist_rtt_settings())
        self._apply_rtt_visibility()

    def _channels(self, sidebar):
        card = panel(sidebar)
        card.pack(fill="both", expand=True, pady=(12, 0))
        content = tk.Frame(card, bg="white")
        content.pack(fill="both", expand=True, padx=12, pady=11)
        top = tk.Frame(content, bg="white")
        top.pack(fill="x", pady=(0, 8))
        label(top, "通道", 12, bold=True).pack(side="left")
        self.channel_count = label(top, color=MUTED, size=9)
        self.channel_count.pack(side="left", padx=(6, 0))
        self.channel_select_button = ttk.Button(top, text="全选", width=7, style="TButton",
                                                state="disabled", takefocus=0,
                                                command=self._toggle_all_channels)
        self.channel_select_button.pack(side="right")
        actions = tk.Frame(content, bg="white")
        actions.pack(side="bottom", fill="x", pady=(7, 0))
        # 常用的添加操作复用上次固件，更换固件有单独入口。
        self.firmware_button = ttk.Button(actions, text="添加变量", takefocus=0, command=self.import_symbols)
        self.firmware_button.pack(side="left", fill="x", expand=True)
        self.change_firmware_button = ttk.Button(actions, text="更换固件…", takefocus=0,
                                                 command=lambda: self.import_symbols(change=True))
        self.change_firmware_button.pack(side="right", padx=(5, 0))
        # 小窗口也能滚动查看已配置的全部通道，底部添加按钮保持可见。
        list_panel = tk.Frame(content, bg="white")
        list_panel.pack(fill="both", expand=True, pady=(0, 7))
        self.channel_canvas = tk.Canvas(list_panel, bg="white", highlightthickness=0)
        scroll = ttk.Scrollbar(list_panel, orient="vertical", command=self.channel_canvas.yview)
        self.channel_canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y", padx=(3, 0))
        self.channel_canvas.pack(side="left", fill="both", expand=True)
        self.channel_rows = tk.Frame(self.channel_canvas, bg="white")
        rows = self.channel_canvas.create_window((0, 0), window=self.channel_rows, anchor="nw")
        self.channel_rows.bind("<Configure>", lambda _event: self._update_canvas_scrollregion(
            self.channel_canvas, self.channel_rows))
        self.channel_canvas.bind("<Configure>", lambda event: self._resize_canvas_list(
            self.channel_canvas, rows, self.channel_rows, event))
        self.channel_canvas.bind("<MouseWheel>", self._scroll_channels)
        self.channel_rows.bind("<MouseWheel>", self._scroll_channels)

    @staticmethod
    def _update_canvas_scrollregion(canvas, content):
        # 内容短于窗口时仍让滚动区域至少与窗口等高，避免滚轮上滑把内容推到下方留下空白。
        width = max(canvas.winfo_width(), content.winfo_reqwidth())
        height = max(canvas.winfo_height(), content.winfo_reqheight())
        canvas.configure(scrollregion=(0, 0, width, height))

    def _resize_canvas_list(self, canvas, window, content, event):
        canvas.itemconfigure(window, width=event.width)
        self._update_canvas_scrollregion(canvas, content)

    @staticmethod
    def _scroll_canvas_with_wheel(canvas, content, event):
        if content.winfo_reqheight() <= canvas.winfo_height():
            canvas.yview_moveto(0)
            return
        canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _scroll_channels(self, event):
        self._scroll_canvas_with_wheel(self.channel_canvas, self.channel_rows, event)
        return "break"

    def _charts(self, workspace):
        chart = panel(workspace)
        chart.pack(fill="both", expand=True)
        toolbar = tk.Frame(chart, bg="white")
        toolbar.pack(fill="x", padx=10, pady=(5, 2))
        label(toolbar, "时间线", 13, bold=True).pack(side="left")
        graph = tk.Frame(chart, bg="white")
        graph.pack(fill="both", expand=True, padx=4, pady=(0, 5))
        graph.columnconfigure(0, weight=1)
        graph.rowconfigure(0, weight=1)
        self.timeline = Timeline(graph, self._request_frame)
        self.timeline.grid(row=0, column=0, sticky="nsew")
        # 两个原生滑块分别对应绘图区的横轴和纵轴。
        time_scroll = ttk.Scrollbar(graph, orient="horizontal", command=self.timeline.scroll_x)
        time_scroll.grid(row=1, column=0, sticky="ew")
        value_scroll = ttk.Scrollbar(graph, orient="vertical", command=self.timeline.scroll_y)
        value_scroll.grid(row=0, column=1, sticky="ns")
        self.timeline.attach_scrollbars(time_scroll, value_scroll)
        for title, steps in (("+", 1), ("−", -1)):
            button = ttk.Button(toolbar, text=title, takefocus=0,
                                command=lambda step=steps: self.timeline.zoom_x(step), width=3)
            button.pack(side="right", padx=(5, 0))
        # 每个档位表示相邻主刻度之间的时间，与滚轮及加减按钮使用同一时基。
        self.timebase_combo = ttk.Combobox(toolbar, values=tuple(map(timebase_label, TIMEBASE_US)),
                                          state="readonly", width=12, height=14, font=(FONT, 9))
        self.timebase_combo.current(TIMEBASE_US.index(self.timeline.timebase_us))
        self.timebase_combo.pack(side="right", padx=(5, 0))
        self.timebase_combo.bind("<<ComboboxSelected>>", lambda _event: self.timeline.set_timebase(
            TIMEBASE_US[self.timebase_combo.current()]))
        # 纵轴自动量程和横轴全段各有入口，按钮用文字宽度以给窄窗口腾出空间。
        for title, action in (("跟随最新", self._follow_latest), ("适应纵轴", self.timeline.fit_y),
                              ("适应横轴", self.timeline.fit_x)):
            button = ttk.Button(toolbar, text=title, takefocus=0, command=action)
            button.pack(side="right", padx=(5, 0))
        # 操作提示与游标读数移到标题旁，腾出此前底部提示占用的绘图高度。
        self.chart_note = label(toolbar, CHART_HELP, 9, MUTED, anchor="w")
        self.chart_note.pack(side="left", fill="x", expand=True, padx=(9, 4))
        self._chart_help_width = tk_font.Font(font=self.chart_note.cget("font")).measure(CHART_HELP) + 4

        samples = panel(workspace)
        samples.pack(fill="x", pady=(12, 0))
        header = tk.Frame(samples, bg="white")
        header.pack(fill="x", padx=12, pady=(7, 5))
        label(header, "样本", 12, bold=True).pack(side="left")
        self.metrics = label(header, size=9, color=MUTED)
        self.metrics.pack(side="left", padx=10)
        self.save_as_button = ttk.Button(header, text="另存为", takefocus=0,
                                         command=self.save_csv_as, state="disabled")
        self.save_as_button.pack(side="right")
        self.save_button = ttk.Button(header, text="保存", takefocus=0,
                                      command=self.save_csv, state="disabled")
        self.save_button.pack(side="right", padx=(0, 5))
        table_frame = tk.Frame(samples, bg="white")
        table_frame.pack(fill="x", padx=12, pady=(0, 7))
        table_frame.columnconfigure(0, weight=1)
        self.table = ttk.Treeview(table_frame, show="headings", selectmode="browse", height=SAMPLE_ROWS)
        self.table.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.table.xview)
        scroll.grid(row=1, column=0, sticky="ew")
        # 纵向滑块直接操作缓冲区页码，Treeview 只保存屏幕显示的几行。
        self.sample_scroll = ttk.Scrollbar(table_frame, orient="vertical", command=self._scroll_samples)
        self.sample_scroll.grid(row=0, column=1, sticky="ns")
        self.table.configure(xscrollcommand=scroll.set)
        for widget in (self.table, self.sample_scroll):
            widget.bind("<MouseWheel>", self._wheel_samples)
        self.table.bind("<<TreeviewSelect>>", self._table_selected)
        self._table_columns(())

    def _history_layout(self):
        self.history_tab.columnconfigure(1, weight=1)
        self.history_tab.rowconfigure(0, weight=1)
        sidebar = tk.Frame(self.history_tab, bg=PAGE, width=267)
        sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 12))
        sidebar.pack_propagate(False)
        card = panel(sidebar)
        card.pack(fill="both", expand=True)
        content = tk.Frame(card, bg="white")
        content.pack(fill="both", expand=True, padx=12, pady=11)
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(1, weight=1, uniform="history_split")
        content.grid_rowconfigure(3, weight=1, uniform="history_split")
        label(content, "历史数据", 12, bold=True).grid(row=0, column=0, sticky="w", pady=(0, 8))
        actions = tk.Frame(content, bg="white")
        actions.grid(row=4, column=0, sticky="ew", pady=(7, 0))
        ttk.Button(actions, text="导入 CSV…", takefocus=0,
                   command=self._import_history_csv).pack(side="left", fill="x", expand=True)
        ttk.Button(actions, text="打开文件夹", takefocus=0,
                   command=self._open_history_dir).pack(side="right", padx=(5, 0))
        list_frame = tk.Frame(content, bg="white")
        list_frame.grid(row=1, column=0, sticky="nsew")
        self.history_list = tk.Listbox(list_frame, font=(FONT, 9), activestyle="none",
                                       relief="flat", highlightthickness=1,
                                       highlightbackground=BORDER, highlightcolor=BORDER,
                                       selectbackground="#DCEFEA",
                                       selectforeground=INK, bg="white", fg=INK,
                                       exportselection=False)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.history_list.yview)
        self.history_list.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.history_list.pack(side="left", fill="both", expand=True)
        self.history_list.bind("<<ListboxSelect>>", self._history_selected)
        vars_header = tk.Frame(content, bg="white")
        vars_header.grid(row=2, column=0, sticky="ew", pady=(8, 2))
        label(vars_header, "变量", 9, MUTED, anchor="w").pack(side="left")
        self.history_select_button = ttk.Button(vars_header, text="全选", width=7, style="TButton",
                                                state="disabled", takefocus=0,
                                                command=self._toggle_all_history_variables)
        self.history_select_button.pack(side="right")
        vars_panel = tk.Frame(content, bg="white", highlightthickness=1,
                              highlightbackground=BORDER, highlightcolor=BORDER)
        vars_panel.grid(row=3, column=0, sticky="nsew")
        self.history_vars_canvas = tk.Canvas(vars_panel, bg="white", highlightthickness=0, height=120)
        vars_scroll = ttk.Scrollbar(vars_panel, orient="vertical", command=self.history_vars_canvas.yview)
        self.history_vars_canvas.configure(yscrollcommand=vars_scroll.set)
        vars_scroll.pack(side="right", fill="y")
        self.history_vars_canvas.pack(side="left", fill="both", expand=True)
        self.history_vars_rows = tk.Frame(self.history_vars_canvas, bg="white")
        vars_window = self.history_vars_canvas.create_window((0, 0), window=self.history_vars_rows, anchor="nw")
        self.history_vars_rows.bind("<Configure>", lambda _event: self._update_canvas_scrollregion(
            self.history_vars_canvas, self.history_vars_rows))
        self.history_vars_canvas.bind("<Configure>", lambda event: self._resize_canvas_list(
            self.history_vars_canvas, vars_window, self.history_vars_rows, event))
        self.history_vars_canvas.bind("<MouseWheel>", self._scroll_history_vars)

        workspace = tk.Frame(self.history_tab, bg=PAGE)
        workspace.grid(row=0, column=1, sticky="nsew")
        chart = panel(workspace)
        chart.pack(fill="both", expand=True)
        toolbar = tk.Frame(chart, bg="white")
        toolbar.pack(fill="x", padx=10, pady=(5, 2))
        label(toolbar, "时间线", 13, bold=True).pack(side="left")
        graph = tk.Frame(chart, bg="white")
        graph.pack(fill="both", expand=True, padx=4, pady=(0, 5))
        graph.columnconfigure(0, weight=1)
        graph.rowconfigure(0, weight=1)
        self.history_timeline = Timeline(graph, self._request_frame)
        self.history_timeline.grid(row=0, column=0, sticky="nsew")
        time_scroll = ttk.Scrollbar(graph, orient="horizontal", command=self.history_timeline.scroll_x)
        time_scroll.grid(row=1, column=0, sticky="ew")
        value_scroll = ttk.Scrollbar(graph, orient="vertical", command=self.history_timeline.scroll_y)
        value_scroll.grid(row=0, column=1, sticky="ns")
        self.history_timeline.attach_scrollbars(time_scroll, value_scroll)
        for title, steps in (("+", 1), ("−", -1)):
            ttk.Button(toolbar, text=title, width=3, takefocus=0,
                       command=lambda step=steps: self.history_timeline.zoom_x(step)).pack(side="right", padx=(5, 0))
        self.history_timebase_combo = ttk.Combobox(
            toolbar, values=tuple(map(timebase_label, TIMEBASE_US)), state="readonly",
            width=12, height=14, font=(FONT, 9))
        self.history_timebase_combo.current(TIMEBASE_US.index(self.history_timeline.timebase_us))
        self.history_timebase_combo.pack(side="right", padx=(5, 0))
        self.history_timebase_combo.bind("<<ComboboxSelected>>", lambda _event: self.history_timeline.set_timebase(
            TIMEBASE_US[self.history_timebase_combo.current()]))
        for title, action in (("跟随最新", self.history_timeline.set_follow),
                              ("适应纵轴", self.history_timeline.fit_y),
                              ("适应横轴", self.history_timeline.fit_x)):
            ttk.Button(toolbar, text=title, takefocus=0, command=action).pack(side="right", padx=(5, 0))
        self.history_note = label(toolbar, CHART_HELP, 9, MUTED, anchor="w")
        self.history_note.pack(side="left", fill="x", expand=True, padx=(9, 4))
        self._history_help_width = tk_font.Font(font=self.history_note.cget("font")).measure(CHART_HELP) + 4

        samples = panel(workspace)
        samples.pack(fill="x", pady=(12, 0))
        header = tk.Frame(samples, bg="white")
        header.pack(fill="x", padx=12, pady=(7, 5))
        label(header, "样本", 12, bold=True).pack(side="left")
        self.history_metrics = label(header, size=9, color=MUTED)
        self.history_metrics.pack(side="left", padx=10)
        table_frame = tk.Frame(samples, bg="white")
        table_frame.pack(fill="x", padx=12, pady=(0, 7))
        table_frame.columnconfigure(0, weight=1)
        self.history_table = ttk.Treeview(table_frame, show="headings", selectmode="browse", height=SAMPLE_ROWS)
        self.history_table.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.history_table.xview)
        scroll.grid(row=1, column=0, sticky="ew")
        self.history_sample_scroll = ttk.Scrollbar(table_frame, orient="vertical",
                                                   command=self._scroll_history_samples)
        self.history_sample_scroll.grid(row=0, column=1, sticky="ns")
        self.history_table.configure(xscrollcommand=scroll.set)
        for widget in (self.history_table, self.history_sample_scroll):
            widget.bind("<MouseWheel>", self._history_wheel_samples)
        self.history_table.bind("<<TreeviewSelect>>", self._history_table_selected)
        self._history_table_columns(())
        self._show_history_variables(())

    def _device_layout(self):
        header = panel(self.device_tab)
        header.pack(fill="x", pady=(0, 10))
        actions = tk.Frame(header, bg="white")
        actions.pack(fill="x", padx=12, pady=(8, 3))
        label(actions, "探针与目标", 13, bold=True).pack(side="left")
        self.device_button = ttk.Button(actions, text="读取详情", takefocus=0, command=self._read_device)
        self.device_button.pack(side="right")
        # 默认摘要与详细内容使用同一份硬件快照，切换开关时不重新连接。
        self.device_detailed = tk.BooleanVar(value=False)
        ttk.Checkbutton(actions, text="详细信息", variable=self.device_detailed,
                        style="Device.TCheckbutton", takefocus=0,
                        command=self._toggle_device_details).pack(side="right", padx=(0, 12))
        self.device_options = tk.Frame(header, bg="white")
        # HSE 是板级输入，留空时保留时钟来源与倍数，由用户提供频率后再计算。
        label(self.device_options, "HSE (MHz，可选)", 9, MUTED).pack(side="left")
        self.device_hse = ttk.Entry(self.device_options, width=8)
        self.device_hse.pack(side="left", padx=5)
        self.device_feedback = label(header, size=9, color=MUTED, anchor="w", justify="left")
        self.device_feedback.pack(fill="x", padx=12, pady=(0, 6))
        self.device_feedback.bind("<Configure>", lambda event: self.device_feedback.configure(wraplength=event.width))
        self.device_metrics = label(header, size=9, anchor="w", justify="left")
        self.device_metrics.pack(fill="x", padx=12, pady=(0, 10))

        # 属性表支持横向滚动以保留完整的芯片型号、序列号和 UID。
        card = panel(self.device_tab)
        card.pack(fill="both", expand=True)
        card.rowconfigure(0, weight=1)
        card.columnconfigure(0, weight=1)
        self.device_table = ttk.Treeview(card, columns=("value",), selectmode="browse",
                                         style="DeviceOverview.Treeview")
        self.device_table.heading("#0", text="属性")
        self.device_table.heading("value", text="设备报告与规格")
        self.device_table.column("#0", width=170, minwidth=140, stretch=False)
        self.device_table.column("value", width=430, minwidth=380)
        self.device_table.tag_configure("section", background="#EBF2F7", foreground=NAVY, font=(FONT, 9, "bold"))
        self.device_vertical = ttk.Scrollbar(card, orient="vertical", command=self.device_table.yview)
        self.device_horizontal = ttk.Scrollbar(card, orient="horizontal", command=self.device_table.xview)
        self.device_table.configure(yscrollcommand=self.device_vertical.set, xscrollcommand=self.device_horizontal.set)
        self.device_table.grid(row=0, column=0, sticky="nsew")
        self._show_device_details()

    def _toggle_device_details(self):
        # 详细页沿用原表格行高，展开滚动条及 HSE 换算设置。
        if self.device_detailed.get():
            self.device_table.configure(style="Treeview")
            self.device_options.pack(fill="x", padx=12, pady=(0, 6), before=self.device_feedback)
            self.device_vertical.grid(row=0, column=1, sticky="ns")
            self.device_horizontal.grid(row=1, column=0, sticky="ew")
        else:
            self.device_table.configure(style="DeviceOverview.Treeview")
            self.device_options.pack_forget()
            self.device_vertical.grid_remove()
            self.device_horizontal.grid_remove()
        self._show_device_details()
        self._sync_controls()
        self._refresh_device_metrics()

    def _selected_probe(self) -> ProbeInfo | None:
        index = self.probe_combo.current()
        return self.probes[index] if 0 <= index < len(self.probes) else None

    def _probe_selected(self, _event=None):
        # 探针切换或重新扫描后清掉旧结果，避免将前一个目标的信息显示给新连接。
        self.device_info = None
        self._show_device_details()
        self._sync_controls()
        self._refresh_device_tab()

    def _refresh_device_tab(self):
        if self._page.get() == "device":
            self._refresh_device_metrics()
            if self.device_info is None:
                self._read_device(automatic=True)

    def _read_device(self, *, automatic=False):
        selected = self._selected_probe()
        if not selected or self.reading_device or self.scanning or self.sampling is not None or self.closing:
            return
        try:
            clock_hz = self._swd_clock_hz()
        except ValueError:
            if not automatic:
                self.device_feedback.configure(text=f"请输入 {SWD_CLOCK_RANGE_TEXT} 范围内的 SWD 时钟。")
            return
        hse_text = self.device_hse.get().strip()
        try:
            hse_mhz = float(hse_text) if hse_text else None
            if hse_mhz is not None and (not isfinite(hse_mhz) or hse_mhz <= 0):
                raise ValueError
        except ValueError:
            self.device_feedback.configure(text="HSE 请输入大于 0 的 MHz 数值，未知时可留空。")
            return
        self.reading_device = True
        self.device_info = None
        self._show_device_details()
        self._sync_controls()

        def read():
            self.messages.put(("device_details", read_device_details(selected, clock_hz, hse_mhz)))

        # USB 与 SWD 读取在后台执行，Tk 控件只在主线程更新。
        try:
            threading.Thread(target=read, name="DAP Scope 设备详情").start()
        except RuntimeError as exc:
            self.messages.put(("device_details", DeviceDetails(
                (("设备", selected.description), ("序列号 / ID", selected.uid)), error=str(exc))))

    def _show_device_details(self):
        info = self.device_info
        selected = self._selected_probe()
        if info is None:
            info = DeviceDetails((("设备", selected.description), ("序列号 / ID", selected.uid)) if selected else ())
        # 只创建有数据的区块，连接失败时仍可显示已读到的 USB 探针资料。
        target, probe = info.display_rows(detailed=self.device_detailed.get())
        self.device_table.delete(*self.device_table.get_children())
        for title, rows in (("目标芯片", target), ("调试器", probe)):
            if not rows:
                continue
            section = self.device_table.insert("", "end", text=title, open=True, tags=("section",))
            for name, value in rows:
                self.device_table.insert(section, "end", text=name, values=(value,))
        self.device_table.yview_moveto(0)
        self.device_table.xview_moveto(0)

    def _refresh_device_metrics(self):
        selected = self._selected_probe()
        if not selected or self._capture_link is None or self._capture_link[0] != selected.key:
            self.device_metrics.configure(text="采样性能 · 当前探针暂无采样记录")
            return
        # 使用已有样本统计与最新一轮耗时，查看详情不产生额外的 SWD 传输。
        capture = self.capture
        stats = capture.stats()
        clock_mhz = self._capture_link[1] / 1_000_000
        # 本次采集确认连接时会复用同一设置元组，连接期间仍显示最近一次成功的记录。
        phase = "本次采样" if self._capture_link is self._sampling_link else "上次采样"
        rtt_capture = capture.source.endswith("-rtt")
        rate = f"{capture.rate_hz:,} Hz" if capture.rate_hz is not None else MAX_RATE_OPTION
        rows = capture.page(1)[3]
        latest = f"{rows[0].read_us:,} µs" if rows else "—"
        measured = f"{stats.hz:,.1f} Hz" if stats.count >= 2 else "—"
        if not self.device_detailed.get():
            # 摘要只保留实际速率与最近一轮读耗时，完整统计随详细信息展开。
            self.device_metrics.configure(text=f"{phase} · {measured}  ·  最近一轮 {latest}")
            return
        missed = "漏点" if rtt_capture else ("估算漏点" if capture.rate_hz is None else "漏点")
        setting = "RTT 读取" if rtt_capture else f"目标 {rate}"
        self.device_metrics.configure(
            text=f"{phase} · SWD 设定 {clock_mhz:g} MHz  ·  {setting}  ·  实际 {measured}\n"
                 f"{stats.count:,} 行  ·  最近一轮 {latest}  ·  {missed} {stats.missed:,}  ·  读失败 {stats.read_errors:,}")

    def _sync_controls(self):
        busy = self.sampling is not None
        idle = not busy and not self.scanning and not self.reading_device and not self.closing
        editable = not busy and not self.closing
        rtt_enabled = self._rtt_enabled()
        self.mode_combo.configure(state="readonly" if idle else "disabled")
        self.probe_combo.configure(state="readonly" if idle else "disabled")
        self.scan_button.configure(state="normal" if idle else "disabled")
        self.clock_entry.configure(state="normal" if editable else "disabled")
        self.rtt_clock_entry.configure(state="normal" if editable else "disabled")
        self.rate_combo.configure(state="normal" if idle and not rtt_enabled else "disabled")
        rtt_state = "normal" if idle and rtt_enabled else "disabled"
        self.rtt_address_entry.configure(state=rtt_state)
        self.rtt_channel_spin.configure(state=rtt_state)
        self.start_button.configure(state="normal" if idle and self.channels and
                                    self.probe_combo.current() >= 0 else "disabled")
        self.stop_button.configure(state="normal" if busy and not self.sampling.stopping else "disabled")
        selected = self._selected_probe()
        self.device_button.configure(text="重新读取" if self.device_info else "读取详情",
                                     state="normal" if idle and selected else "disabled")
        # 读取期间固定本次时钟输入，结果仍显示所使用的 HSE 频率。
        self.device_hse.configure(state="normal" if idle else "disabled")
        if self.reading_device:
            feedback = "正在读取调试器和 SWD 目标…"
        elif self.scanning:
            feedback = "正在扫描 USB 调试器…"
        elif busy:
            feedback = "采样会话正在使用探针。停止采样后可重新读取。"
        elif self.device_info:
            feedback = self.device_info.error
            if feedback and not self.device_detailed.get():
                feedback = feedback.partition(" · ")[0] + "。展开「详细信息」查看原因。"
            if not feedback:
                feedback = "已完成读取。"
        elif selected:
            feedback = "点击「读取详情」查询所选调试器及目标。"
        elif self.probes:
            feedback = "请从列表中选择调试器。"
        else:
            feedback = "未发现 USB 调试器。连接探针后点击「扫描」。"
        self.device_feedback.configure(text=feedback)
        channels = tuple(self.channels)
        # 开始、连接成功、停止都会切换控件状态，只在通道列表内容变动时重建行。
        if channels != self._shown_channels:
            self._show_channels(channels)
        for button in self._edit_buttons:
            button.configure(state="normal" if editable else "disabled")
        self.firmware_button.configure(state="normal" if editable and len(channels) < MAX_CHANNELS else "disabled")
        self.change_firmware_button.configure(state="normal" if editable and self.firmware_path else "disabled")

    def _show_channels(self, channels):
        self._shown_channels = self.timeline.channels = channels
        self._hidden_channels &= {channel.name for channel in channels}
        self.channel_count.configure(text=f"{len(channels)} / {MAX_CHANNELS}")
        self._edit_buttons.clear()
        self._channel_vars.clear()
        for child in self.channel_rows.winfo_children():
            child.destroy()
        if not channels:
            label(self.channel_rows, "从目标固件的 ELF / AXF 添加变量。", 9, MUTED,
                  wraplength=220, justify="left").pack(anchor="w", pady=6)
        for index, channel in enumerate(channels):
            row = tk.Frame(self.channel_rows, bg="white", highlightbackground=BORDER,
                           highlightcolor=BORDER, highlightthickness=1)
            row.pack(fill="x", pady=(0, 3))
            color_strip = tk.Frame(row, bg=COLORS[index], width=4)
            color_strip.pack(side="left", fill="y")
            button = ttk.Button(row, text="编辑", width=4, takefocus=0,
                                command=lambda i=index: self.edit_channel(index=i))
            button.pack(side="right", padx=3)
            self._edit_buttons.append(button)
            visible = tk.BooleanVar(value=channel.name not in self._hidden_channels)
            self._channel_vars.append(visible)
            check = tk.Checkbutton(row, variable=visible, bg="white", activebackground="white",
                                   highlightthickness=0, bd=0, padx=0,
                                   command=lambda n=channel.name, v=visible: self._toggle_channel(n, v))
            check.pack(side="left", padx=(3, 0))
            texts = tk.Frame(row, bg="white")
            texts.pack(side="left", fill="x", expand=True)
            name = channel.name if len(channel.name) < 20 else channel.name[:19] + "…"
            # 默认只显示通道名称；类型和地址可在「编辑」对话框中查看。
            label(texts, name, 9, color=COLORS[index], bold=True, anchor="w").pack(fill="x", padx=2)
            # 除「编辑」按钮外，整行任意位置点击都可切换该通道的显示状态。
            for widget in (row, color_strip, check, texts, *texts.winfo_children()):
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>", lambda _event, n=channel.name, v=visible:
                            self._click_channel_row(n, v))
                widget.bind("<MouseWheel>", self._scroll_channels)
        self._apply_channel_visibility()
        self._sync_channel_select_button()

    def _click_channel_row(self, name, variable):
        variable.set(not variable.get())
        self._toggle_channel(name, variable)
        return "break"

    def _toggle_channel(self, name, variable):
        if variable.get():
            self._hidden_channels.discard(name)
        else:
            self._hidden_channels.add(name)
        self._apply_channel_visibility()
        self._sync_channel_select_button()

    def _toggle_all_channels(self):
        # 有任一通道未勾选时全选，全部勾选时取消全部勾选。
        if not self._channel_vars:
            return
        select_all = any(channel.name in self._hidden_channels for channel in self.channels)
        if select_all:
            self._hidden_channels.clear()
        else:
            self._hidden_channels = {channel.name for channel in self.channels}
        for variable in self._channel_vars:
            variable.set(select_all)
        self._apply_channel_visibility()
        self._sync_channel_select_button()

    def _sync_channel_select_button(self):
        if not self._channel_vars:
            self.channel_select_button.configure(text="全选", style="TButton", state="disabled")
            return
        all_selected = not any(channel.name in self._hidden_channels for channel in self.channels)
        self.channel_select_button.configure(
            text="全选", style="Selected.TButton" if all_selected else "TButton", state="normal")

    def _apply_channel_visibility(self):
        hidden = {index for index, channel in enumerate(self.channels) if channel.name in self._hidden_channels}
        self.timeline.set_hidden(hidden)

    def scan(self):
        # 程序启动后立即枚举真实探针，插拔后可手动重新扫描。
        if self.scanning or self.reading_device or self.sampling is not None or self.closing:
            return
        self.scanning = True
        self.status.set("正在扫描")
        self.detail.set("正在扫描 USB 探针。")
        self._sync_controls()

        def scan_task():
            try:
                self.messages.put(("probes", list_probes()))
            except Exception as exc:
                self.messages.put(("scan_error", str(exc) or type(exc).__name__))

        threading.Thread(target=scan_task, daemon=True).start()

    def _dialog(self, title, width=400, height=260):
        window = tk.Toplevel(self.root)
        window.title(title)
        window.transient(self.root)
        window.configure(bg="white")
        window.geometry(f"{width}x{height}+{self.root.winfo_rootx() + 60}+{self.root.winfo_rooty() + 60}")
        window.grab_set()
        window.bind("<Escape>", lambda _event: window.destroy())
        return window

    def _firmware_symbols(self, path):
        stamp = firmware_stamp(path)
        if stamp is None:
            raise OSError(f"无法读取固件文件：{path}")
        key = path, stamp.sha256
        if not self._firmware_cache or self._firmware_cache[0] != key:
            self._firmware_cache = key, load_symbols(path)
        return stamp, self._firmware_cache[1]

    def _apply_firmware_sync(self, path, stamp, symbols):
        # 按变量名刷新已有通道地址；无法匹配的通道从列表移除，避免继续读取旧地址。
        result = relink_channels(self.channels, symbols)
        self.channels = list(result.channels)
        self.firmware_path = path
        self._firmware_stamp = stamp
        self.settings_error = ""
        notices = []
        if result.changed:
            notices.append(f"固件已更新，已按新符号刷新 {len(result.changed)} 个通道地址。")
        if result.invalid:
            notices.append(f"已移除 {len(result.invalid)} 个失效通道。")
        try:
            save_settings(self.settings_path, self.channels, path,
                          self._current_rtt_settings(), stamp)
        except OSError as exc:
            notices.append(f"通道地址未能保存：{exc}")
        self._firmware_notice = "  ".join(notices)
        if result.invalid:
            details = "\n".join(f"· {name}：{reason}" for name, reason in result.invalid)
            self._firmware_warning = (
                f"固件 {path.name} 已变化，以下通道无法按变量名重新匹配，已从通道列表移除：\n"
                f"{details}\n请点击「添加变量」重新选择这些变量。")
        else:
            self._firmware_warning = ""
        return result

    def _sync_firmware_on_load(self):
        if not self.channels or self.firmware_path is None:
            return
        try:
            stamp, symbols = self._firmware_symbols(self.firmware_path)
        except Exception as exc:
            self._firmware_notice = f"未校验通道地址：{exc}"
            return
        if stamp != self._firmware_stamp:
            self._apply_firmware_sync(self.firmware_path, stamp, symbols)

    def _refresh_firmware_if_changed(self):
        if not self.channels or self.firmware_path is None:
            return
        try:
            stamp, symbols = self._firmware_symbols(self.firmware_path)
        except Exception as exc:
            self._firmware_notice = f"未校验通道地址：{exc}"
            return
        if stamp == self._firmware_stamp:
            return
        result = self._apply_firmware_sync(self.firmware_path, stamp, symbols)
        self._sync_controls()
        if self._firmware_notice:
            self.detail.set(self._firmware_notice)
        if result.invalid:
            self._show_firmware_warning()

    def _show_firmware_warning(self):
        warning = self._firmware_warning
        if not warning or self.closing:
            return
        self._firmware_warning = ""
        messagebox.showwarning("通道地址已更新", warning, parent=self.root)

    def _save_channel_list(self, channels, window):
        try:
            save_settings(self.settings_path, channels, self.firmware_path,
                          self._current_rtt_settings(), self._firmware_stamp)
        except OSError as exc:
            messagebox.showerror("无法保存通道", str(exc), parent=window)
            return False
        self.channels = channels
        self.settings_error = ""
        window.destroy()
        self._sync_controls()
        return True

    def edit_channel(self, *, index=None, symbol=None):
        original = self.channels[index] if index is not None else None
        window = self._dialog("编辑通道" if original else "添加通道")
        if original:
            defaults = (original.name, f"0x{original.address:08X}", original.kind)
            kinds = tuple(FORMATS)
        else:
            # 缺少调试类型时只给出同宽候选，留空等待确认，避免把 float 默认为整数。
            defaults = (symbol.name, f"0x{symbol.address:08X}", symbol.kind or "")
            kinds = tuple(kind for kind, decoder in FORMATS.items() if decoder.size == symbol.size)
        fields = [tk.StringVar(value=value) for value in defaults]
        for i, title in enumerate(("通道名称", "RAM 地址（十进制或 0x 十六进制）", "数据类型")):
            label(window, title, 9, MUTED, anchor="w").pack(fill="x", padx=16, pady=(8, 2))
            field = (ttk.Entry(window, textvariable=fields[i], font=(FONT, 10)) if i < 2 else
                     ttk.Combobox(window, textvariable=fields[i], values=kinds,
                                  state="readonly", font=(FONT, 10)))
            field.pack(fill="x", padx=16)
            if i == 0:
                field.focus_set()
        bar = tk.Frame(window, bg="white")
        bar.pack(fill="x", padx=16, pady=10)

        def save():
            try:
                address_text = fields[1].get().strip()
                address = int(address_text, 16 if address_text.lower().startswith("0x") else 10)
            except ValueError:
                messagebox.showerror("地址无效", "请输入十进制地址或带 0x 前缀的十六进制地址。", parent=window)
                return
            try:
                channel = Channel(fields[0].get().strip(), address, fields[2].get())
                if any(item.name == channel.name for i, item in enumerate(self.channels) if i != index):
                    raise ValueError("通道名称已存在。")
            except ValueError as exc:
                messagebox.showerror("通道设置", str(exc), parent=window)
                return
            # 成功写盘后再切换界面配置，避免保存失败造成重启时找不到变更。
            channels = self.channels.copy()
            if index is None:
                channels.append(channel)
            else:
                channels[index] = channel
            if self._save_channel_list(channels, window) and index is None:
                self.root.after_idle(lambda: self.channel_canvas.yview_moveto(1))

        def remove():
            channels = self.channels.copy()
            del channels[index]
            self._save_channel_list(channels, window)

        ttk.Button(bar, text="保存", style="Primary.TButton", takefocus=0, command=save).pack(side="right")
        if original:
            ttk.Button(bar, text="移除通道", takefocus=0, command=remove).pack(side="left")
        window.bind("<Return>", lambda _event: save())

    def import_symbols(self, *, change=False):
        path = self.firmware_path
        if change or path is None:
            chosen = filedialog.askopenfilename(parent=self.root, title="选择固件符号文件",
                                                initialdir=str(path.parent) if path else None,
                                                filetypes=[("Arm ELF / AXF", "*.elf *.axf *.out"), ("全部文件", "*")])
            if not chosen:
                return
            path = Path(chosen)

        try:
            # 同一路径重新编译后内容指纹变化，会重新解析并刷新已有通道地址。
            stamp, symbols = self._firmware_symbols(path)
        except Exception as exc:
            messagebox.showerror("无法导入固件", f"{path}\n{exc}", parent=self.root)
            return
        if path != self.firmware_path or stamp != self._firmware_stamp:
            result = self._apply_firmware_sync(path, stamp, symbols)
            self.change_firmware_button.configure(state="normal")
            self._sync_controls()
            if self._firmware_notice:
                self.detail.set(self._firmware_notice)
            if result.invalid:
                self._show_firmware_warning()
        if len(self.channels) >= MAX_CHANNELS:
            return
        window = self._dialog(f"固件符号 · {path.name}", 650, 450)
        label(window, "按名称或结构体成员路径查找 RAM 变量", 9, MUTED, anchor="w").pack(
            fill="x", padx=15, pady=(10, 2))
        search = tk.StringVar()
        entry = ttk.Entry(window, textvariable=search, font=(FONT, 10))
        entry.pack(fill="x", padx=15)
        frame = tk.Frame(window, bg="white")
        frame.pack(fill="both", expand=True, padx=15, pady=8)
        # 树列显示折叠层级，其他列保留成员的地址、类型与宽度。
        tree = ttk.Treeview(frame, columns=("address", "kind", "size"), show="tree headings", selectmode="browse")
        for key, name, width in (("#0", "变量／成员", 320), ("address", "地址", 125),
                                 ("kind", "采样类型", 82), ("size", "字节", 56)):
            tree.heading(key, text=name)
            tree.column(key, width=width, stretch=key == "#0")
        tree.tag_configure("group", font=(FONT, 9, "bold"))
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        note = label(window, size=9, color=MUTED)
        note.pack(side="left", padx=15)
        folders = {}
        open_before_search = set()
        previous_query = ""

        def populate(*_args):
            nonlocal previous_query, open_before_search
            query = search.get().casefold().strip()
            if not previous_query:
                open_before_search = {path for path, item in folders.items() if tree.item(item, "open")}
            previous_query = query
            tree.delete(*tree.get_children())
            folders.clear()
            count = 0
            for index, symbol in enumerate(symbols):
                if query not in symbol.name.casefold():
                    continue
                parent, parent_path = "", ""
                for depth, group in enumerate(symbol.groups, start=1):
                    trail = symbol.groups[:depth]
                    if trail not in folders:
                        name = group.path.removeprefix(parent_path + ".") if parent_path else group.path
                        # 搜索结果展开祖先，清空搜索后恢复之前的手动折叠状态。
                        folders[trail] = tree.insert(parent, "end", text=name, tags=("group",),
                                                     values=(f"0x{group.address:08X}",),
                                                     open=bool(query) or trail in open_before_search)
                    parent, parent_path = folders[trail], group.path
                name = symbol.name.removeprefix(parent_path + ".") if parent_path else symbol.name
                tree.insert(parent, "end", iid=f"variable:{index}", text=name,
                            values=(f"0x{symbol.address:08X}", symbol.kind or "需确认", symbol.size))
                count += 1
            note.configure(text=f"找到 {count} / {len(symbols)} 个变量" if query else f"共 {count} 个变量")
            update_add_state()

        def selected_item():
            return next(iter(tree.selection()), "")

        def update_add_state(_event=None):
            add_button.configure(state="normal" if selected_item().startswith("variable:") else "disabled")

        def add_variable(item):
            if not item.startswith("variable:"):
                return
            symbol = symbols[int(item.removeprefix("variable:"))]
            if symbol.kind is None or any(item.name == symbol.name for item in self.channels):
                window.destroy()
                self.edit_channel(symbol=symbol)
                return
            # 已识别类型的标量成员直接添加并保存，不再弹出类型选择窗口。
            try:
                channel = Channel(symbol.name, symbol.address, symbol.kind)
            except ValueError as exc:
                messagebox.showerror("无法添加变量", str(exc), parent=window)
                return
            if self._save_channel_list([*self.channels, channel], window):
                self.root.after_idle(lambda: self.channel_canvas.yview_moveto(1))

        def double_click(event):
            item = tree.identify_row(event.y)
            if item.startswith("variable:"):
                add_variable(item)
                return "break"

        def enter(_event):
            item = selected_item()
            if item.startswith("variable:"):
                add_variable(item)
            elif item:
                tree.item(item, open=not tree.item(item, "open"))
            return "break"

        search.trace_add("write", populate)
        tree.bind("<<TreeviewSelect>>", update_add_state)
        tree.bind("<Double-Button-1>", double_click)
        window.bind("<Return>", enter)
        add_button = ttk.Button(window, text="添加选中变量", style="Primary.TButton", takefocus=0,
                                command=lambda: add_variable(selected_item()))
        add_button.pack(side="right", padx=15, pady=(0, 10))
        populate()
        entry.focus_set()

    def _rtt_enabled(self) -> bool:
        return self.mode.get() == RTT_MODE

    def _apply_rtt_visibility(self):
        if self._rtt_enabled():
            self.variable_fields.grid_remove()
            self.rtt_frame.grid()
        else:
            self.rtt_frame.grid_remove()
            self.variable_fields.grid()

    def _blur_inputs_on_click(self, event):
        # 只有点击输入类控件本身才保留焦点，其余区域把焦点还给顶层窗口。
        if not isinstance(event.widget, (tk.Entry, ttk.Entry, tk.Listbox, ttk.Treeview)):
            self.root.focus_set()

    @staticmethod
    def _clear_combo_selection(event):
        # SelectEntry 会把下拉项整段设为选中，焦点还在控件上时显示为深色文本高亮。
        event.widget.selection_clear()

    def _mode_selected(self, _event=None):
        self._apply_rtt_visibility()
        self._sync_controls()
        self._persist_rtt_settings()

    def _current_rtt_settings(self) -> RTTSettings:
        address = None
        text = self.rtt_address.get().strip()
        if text:
            try:
                value = int(text, 16 if text.lower().startswith("0x") else 10)
            except ValueError:
                value = None
            if value is not None and 0 <= value <= 0xFFFFFFFF:
                address = value
        try:
            channel = int(self.rtt_channel.get().strip())
        except ValueError:
            channel = 0
        if not 0 <= channel <= 15:
            channel = 0
        return RTTSettings(self._rtt_enabled(), address, channel)

    def _persist_rtt_settings(self):
        try:
            save_settings(self.settings_path, self.channels, self.firmware_path,
                          self._current_rtt_settings(), self._firmware_stamp)
        except OSError:
            pass

    def _resolve_rtt_config(self) -> RTTConfig:
        text = self.rtt_address.get().strip()
        if text:
            try:
                address = int(text, 16 if text.lower().startswith("0x") else 10)
            except ValueError:
                raise ValueError("RTT 控制块地址格式无效，请输入十进制或 0x 开头的十六进制地址。")
            if not 0 <= address <= 0xFFFFFFFF:
                raise ValueError("RTT 控制块地址应在 0x00000000–0xFFFFFFFF 范围内。")
        else:
            if self.firmware_path is None:
                raise ValueError("未选择固件，无法自动查找 _SEGGER_RTT；请填写 RTT 控制块地址。")
            try:
                address = find_symbol_address(self.firmware_path, ("_SEGGER_RTT", "SEGGER_RTT"))
            except Exception as exc:
                raise ValueError(f"无法从固件中查找 _SEGGER_RTT：{exc}") from exc
            if address is None:
                raise ValueError("固件符号表中未找到 _SEGGER_RTT，请填写 RTT 控制块地址。")
        try:
            channel = int(self.rtt_channel.get().strip())
        except ValueError:
            raise ValueError("RTT 上行通道请输入 0–15 的整数。")
        if not 0 <= channel <= 15:
            raise ValueError("RTT 上行通道请输入 0–15 的整数。")
        return RTTConfig(address, channel)

    def _swd_clock_hz(self) -> int:
        # 详情与采样使用同一输入范围，pyOCD 接收由 MHz 换算出的整数 Hz。
        clock_mhz = float(self.clock.get())
        if not SWD_CLOCK_MIN_MHZ <= clock_mhz <= SWD_CLOCK_MAX_MHZ:
            raise ValueError
        return round(clock_mhz * 1_000_000)

    def start(self):
        if self.sampling is not None or self.scanning or self.reading_device or self.closing:
            return
        self._refresh_firmware_if_changed()
        try:
            clock_hz = self._swd_clock_hz()
        except ValueError:
            messagebox.showerror("采样设置", f"SWD 时钟为 {SWD_CLOCK_RANGE_TEXT}。", parent=self.root)
            return
        rtt = None
        if self._rtt_enabled():
            try:
                rtt = self._resolve_rtt_config()
            except ValueError as exc:
                messagebox.showerror("RTT 设置", str(exc), parent=self.root)
                return
            # RTT 的采样节奏由目标写入缓冲区决定，采样频率栏在 RTT 模式下不使用。
            rate = None
        else:
            try:
                rate_text = self.rate.get().strip()
                # 最大速率传入 None，定速输入继续校验数值范围。
                rate = None if rate_text == MAX_RATE_OPTION else int(rate_text)
                if rate is not None and not 1 <= rate <= MAX_SAMPLE_RATE_HZ:
                    raise ValueError
            except ValueError:
                messagebox.showerror("采样设置",
                                     f"请输入 1–{MAX_SAMPLE_RATE_HZ} Hz 或选择「{MAX_RATE_OPTION}」。",
                                     parent=self.root)
                return
        selected = self._selected_probe()
        if not self.channels or not selected:
            return
        channels = tuple(self.channels)
        # 采集来源写入 CSV，后端与序列号共同关联本次采集和设备详情；RTT 在来源后加 -rtt。
        source = f"{selected.backend}-rtt" if rtt else selected.backend
        capture = Capture(channels, rate, source)
        self._persist_rtt_settings()
        try:
            sampler = SamplingProcess(selected, clock_hz, capture, self.messages, rtt)
            sampler.start()
        except Exception as exc:
            self.status.set("采样异常")
            self.detail.set(f"启动采样进程失败 · {str(exc) or type(exc).__name__}")
            return
        self.sampling = sampler
        self._sampling_link = (selected.key, clock_hz)
        self.status.set("正在连接")
        self.detail.set("正在通过 SWD 附加到目标并定位 RTT 控制块。" if rtt else "正在通过 SWD 附加到目标。")
        self._sync_controls()

    def stop(self):
        if self.sampling is not None:
            self.sampling.request_stop()
            self.status.set("正在停止")
            self.detail.set("等待探针断开并接收最后一批样本。")
            self._sync_controls()

    def close(self):
        self.closing = True
        self._persist_rtt_settings()
        if self.reading_device:
            # 详情线程在关闭 SWD／USB 后才会送回结果，等待现有轮询完成关闭。
            self._sync_controls()
            return
        if self.sampling is None:
            if self._frame_pending:
                # 时钟线程可能正在向 Tk 投递事件，等本次投递结束后再销毁窗口。
                self.root.after(10, self.close)
                return
            self._end_frame_timer_resolution()
            if self._frame_clock is not None and self._frame_clock.is_alive():
                self._frame_jobs.put(None)
                self._frame_clock.join()
            for timer in (self._poll_timer, self._sample_timer, self._frame_timer):
                if timer is not None:
                    self.root.after_cancel(timer)
            self.root.destroy()
            return
        self.stop()

    def _poll(self):
        self._poll_timer = None
        while True:
            try:
                event, data = self.messages.get_nowait()
            except queue.Empty:
                break
            if event in ("probes", "scan_error"):
                self.scanning = False
                previous = self._selected_probe()
                self.probes, errors = data if event == "probes" else ([], [data])
                options = [f"{probe.backend_name} · {probe.description} · {probe.uid}" for probe in self.probes]
                self.probe_combo.configure(values=options)
                # 单个探针自动选中。多个探针时按后端和序列号恢复原选择。
                index = next((i for i, probe in enumerate(self.probes) if previous and probe.key == previous.key), -1)
                if len(options) == 1:
                    index = 0
                if index >= 0:
                    self.probe_combo.current(index)
                else:
                    self.probe_choice.set("")
                if options:
                    summary = f"发现 {len(options)} 个探针。" if index >= 0 else f"发现 {len(options)} 个探针，请选择。"
                else:
                    summary = "未发现 USB 探针。原生 J-Link 需要安装 SEGGER J-Link 软件。"
                self.status.set(("扫描部分失败" if options else "扫描失败") if errors else "就绪")
                self.detail.set("  ".join((summary, *errors)))
                if self.settings_error:
                    self.detail.set(f"{self.detail.get()}  未恢复通道配置 · {self.settings_error}")
                if self._firmware_notice:
                    self.detail.set(f"{self.detail.get()}  {self._firmware_notice}")
                self._probe_selected()
            elif event == "device_details":
                self.reading_device = False
                if self.closing:
                    self.close()
                    return
                self.device_info = data
                self._show_device_details()
            elif event == "capture":
                self.capture = data
                self._capture_path = None
                # 子进程确认连接后再把实际采样记录关联到本次探针与时钟。
                self._capture_link = self._sampling_link
                self.timeline.set_capture(data)
                self._table_columns(data.channels)
                if not self.sampling.stopping:
                    self._begin_frame_timer_resolution()
                    self.status.set("正在采样")
                    self.detail.set("采样时间来自主机单调时钟。")
            elif event == "stopped":
                self._end_frame_timer_resolution()
                # 接收线程已处理末批并回收子进程，才允许再次启动或关闭窗口。
                self.sampling = None
                self._sampling_link = None
                if self.closing:
                    self.close()
                    return
                self.status.set("采样异常" if data else "已停止")
                self.detail.set(f"采样异常 · {data}" if data else "采样已停止，可查看或导出已保留样本。")
                self._refresh_device_tab()
            self._sync_controls()
            self._refresh_samples()
            self._request_frame()
        # 队列轮询只处理会话事件，采样表和波形各自定时更新。
        self._poll_timer = self.root.after(25, self._poll)

    def _table_columns(self, channels):
        self.table.delete(*self.table.get_children())
        self._table_rows = {}
        self._table_key = None
        self._sample_start = None  # None 表示实时跟随最后一页。
        self._sample_view = (0, 0, 0)
        self.sample_scroll.set(0, 1)
        columns = ("seq", "time", "read", "missed", *(f"ch{i}" for i in range(len(channels))))
        headings = ("序号", "时间 (µs)", "读取 (µs)", "漏点", *(ch.name for ch in channels))
        self.table.configure(columns=columns)
        for key, name, width in zip(columns, headings, (66, 104, 86, 60, *([115] * len(channels)))):
            self.table.heading(key, text=name, anchor="w")
            self.table.column(key, width=width, minwidth=width, stretch=key.startswith("ch"), anchor="w")

    def _table_selected(self, _event):
        picked = self.table.selection()
        row = self._table_rows.get(picked[0]) if picked else None
        if row is not None and row != self.timeline.selected:
            self.timeline.select(row)

    def _follow_latest(self):
        self._sample_start = None
        self.timeline.set_follow()
        self._refresh_samples()

    def _wheel_samples(self, event):
        if event.delta:
            # 按 Windows 滚轮分度移动行，保留触控板发出的细小滚动量。
            units = max(1, abs(event.delta) // 120) * 3
            self._scroll_samples("scroll", -units if event.delta > 0 else units, "units")
        return "break"

    def _scroll_samples(self, action, amount, unit=None):
        first, start, length = self._sample_view
        if length <= SAMPLE_ROWS:
            return
        last = first + length - SAMPLE_ROWS
        if action == "moveto":
            desired = first + round(float(amount) * length)
        else:
            desired = start + int(amount) * (SAMPLE_ROWS - 1 if unit == "pages" else 1)
        self._sample_start = None if desired >= last else max(first, desired)
        self._refresh_samples()

    def _begin_frame_timer_resolution(self):
        # Windows 10 2004 起支持进程级分辨率。采样绘图期间申请 1 ms，停止后成对释放。
        if sys.platform != "win32" or sys.getwindowsversion().build < 19041 or self._frame_timer_api is not None:
            return
        try:
            api = ctypes.WinDLL("winmm")
        except OSError:
            return
        if api.timeBeginPeriod(1) == 0:
            self._frame_timer_api = api

    def _end_frame_timer_resolution(self):
        if self._frame_timer_api is not None:
            self._frame_timer_api.timeEndPeriod(1)
            self._frame_timer_api = None

    def _request_frame(self):
        # 连续拖动、缩放和窗口变化合并到同一帧。
        if not self.closing and self._frame_timer is None and not self._frame_pending:
            self._frame_deadline_ns = max(self._frame_deadline_ns, time.perf_counter_ns())
            self._schedule_frame()

    def _schedule_frame(self, *, live=False):
        if live:
            if self._frame_clock is None:
                self._frame_clock = threading.Thread(
                    target=self._wait_for_frames, name="DAP Scope 波形时钟", daemon=True)
                try:
                    self._frame_clock.start()
                except RuntimeError:
                    pass  # 线程启动失败时仍可用 Tk 定时刷新。
            if self._frame_clock.is_alive():
                # 每次绘制结束只提交一个时刻，界面忙碌时不会积压待画帧。
                self._frame_pending = True
                self._frame_jobs.put(self._frame_deadline_ns)
                return
        delay_ns = self._frame_deadline_ns - time.perf_counter_ns()
        if delay_ns <= 0:
            # 到期时让 Tk 先处理待绘内容，再开始新的一帧。
            self._frame_timer = self.root.after_idle(self._render_frame)
        else:
            delay_ms = (delay_ns + 999_999) // 1_000_000
            self._frame_timer = self.root.after(delay_ms, self._render_frame)

    def _wait_for_frames(self):
        while (deadline := self._frame_jobs.get()) is not None:
            remaining = (deadline - time.perf_counter_ns()) / 1_000_000_000
            if remaining > 0:
                time.sleep(remaining)
            try:
                # 时钟线程只投递 Tk 事件，波形绘制留在界面线程。
                self.root.event_generate("<<ScopeFrameReady>>", when="tail")
            except (tk.TclError, RuntimeError):
                self._frame_pending = False
                return

    def _render_live_frame(self, _event):
        self._frame_pending = False
        if not self.closing:
            self._render_frame()

    def _render_frame(self):
        self._frame_timer = None
        # 帧开始时合并已错过的时间点，绘制结束后可立即排队下一帧。
        now = time.perf_counter_ns()
        periods = max(1, (now - self._frame_deadline_ns) // FRAME_PERIOD_NS + 1)
        self._frame_deadline_ns += periods * FRAME_PERIOD_NS
        self.timeline.draw()
        if self._page.get() == "history":
            self.history_timeline.draw()
        self._refresh_chart_header()
        if self._page.get() == "history":
            self._refresh_history_header()
        if self.timeline.selected is not self._rendered_cursor:
            self._rendered_cursor = self.timeline.selected
            self._refresh_samples(focus=self._rendered_cursor)
        if self.history_timeline.selected is not self._rendered_history_cursor:
            self._rendered_history_cursor = self.history_timeline.selected
            self._refresh_history_samples(focus=self._rendered_history_cursor)
        if self.sampling is not None and not self.sampling.stopping and self.timeline.follow:
            self._schedule_frame(live=True)

    def _sample_tick(self):
        self._sample_timer = None
        self._refresh_samples()
        if self._page.get() == "device":
            self._refresh_device_metrics()
        if self.sampling is not None:
            # 低频更新历史边界，也在时钟投递失败后恢复 Tk 定时绘制。
            self._request_frame()
        self._sample_timer = self.root.after(250, self._sample_tick)

    def _refresh_chart_header(self):
        index = TIMEBASE_US.index(self.timeline.timebase_us)
        if self.timebase_combo.current() != index:
            self.timebase_combo.current(index)
        selected = self.timeline.selected
        # 小窗口优先保留时基和按钮，标题旁使用较短的快捷键说明。
        help_text = CHART_HELP if self.chart_note.winfo_width() >= self._chart_help_width else CHART_SHORT_HELP
        note = f"游标 {short_time(selected.time_us)}  ·  样本 {selected.sequence:,}" if selected else help_text
        if self.chart_note.cget("text") != note:
            self.chart_note.configure(text=note)

    def _refresh_samples(self, *, focus=None):
        selected = self.timeline.selected
        capture = self.capture
        if capture is None:
            self.save_button.configure(state="disabled")
            self.save_as_button.configure(state="disabled")
            self.metrics.configure(text="")
            return
        # 新游标跳到对应页。浏览历史时页首保持稳定，直到用户滚回末尾或缓冲覆盖该页。
        sequence = focus.sequence if focus and str(focus.sequence) not in self._table_rows else None
        if focus:
            self._sample_start = self._sample_view[1]
        first, start, length, rows = capture.page(SAMPLE_ROWS, start=self._sample_start, sequence=sequence)
        if self._sample_start is not None:
            self._sample_start = start
        self._sample_view = (first, start, length)
        export_state = "normal" if length else "disabled"
        self.save_button.configure(state=export_state)
        self.save_as_button.configure(state=export_state)
        if not length:
            self.metrics.configure(text="")
            return
        self.sample_scroll.set((start - first) / length, (start - first + len(rows)) / length)
        key = (start, len(rows), selected.sequence if selected else None)
        if key != self._table_key:
            self._table_key = key
            self.table.delete(*self.table.get_children())
            self._table_rows = {str(row.sequence): row for row in rows}
            for ident, row in self._table_rows.items():
                self.table.insert("", "end", iid=ident, values=(row.sequence, row.time_us, row.read_us,
                                  row.missed_before, *(display_value(value) for value in row.values)))
            if selected and str(selected.sequence) in self._table_rows:
                self.table.selection_set(str(selected.sequence))
        stats = capture.stats()
        # 自由运行的漏点由实际间隔推算，在汇总处标出统计口径；RTT 由目标写入节奏决定。
        missed_label = "漏点" if capture.source.endswith("-rtt") else ("估算漏点" if capture.rate_hz is None else "漏点")
        self.metrics.configure(text=f"{stats.count:,} 行  ·  {stats.hz:.1f} Hz  ·  {missed_label} {stats.missed:,}  ·  "
                                    f"读失败 {stats.read_errors:,}  ·  覆盖 {stats.overwritten:,}")

    def save_csv(self):
        capture = self.capture
        if not capture or not capture.bounds():
            return
        # 保存总是按时间戳命名写入 captures 目录，不覆盖其他文件。
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = CAPTURE_DIR / f"dap-scope-{stamp}.csv"
        suffix = 1
        while path.exists():
            path = CAPTURE_DIR / f"dap-scope-{stamp}-{suffix}.csv"
            suffix += 1
        self._write_csv(capture, path.resolve())

    def save_csv_as(self):
        capture = self.capture
        if not capture or not capture.bounds():
            return
        try:
            CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        initialdir = str(self._capture_path.parent) if self._capture_path else str(CAPTURE_DIR)
        initialfile = self._capture_path.name if self._capture_path else "dap-scope.csv"
        chosen = filedialog.asksaveasfilename(
            parent=self.root, title="另存采样数据", defaultextension=".csv",
            initialdir=initialdir, initialfile=initialfile, filetypes=[("CSV", "*.csv")])
        if chosen:
            self._write_csv(capture, Path(chosen).resolve())

    def _write_csv(self, capture, path):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            capture.export(path)
        except OSError as exc:
            messagebox.showerror("保存失败", str(exc), parent=self.root)
            return False
        self._capture_path = path
        if path.parent != CAPTURE_DIR.resolve() and path not in self._extra_csvs:
            self._extra_csvs.append(path)
        self.detail.set(f"已保存 {path.name}")
        self._refresh_history_files()
        return True

    def _history_layout_ready(self) -> bool:
        return hasattr(self, "history_list")

    def _refresh_history_files(self, select=None):
        files = []
        if CAPTURE_DIR.is_dir():
            try:
                files = sorted((path.resolve() for path in CAPTURE_DIR.glob("*.csv")),
                               key=lambda path: path.stat().st_mtime, reverse=True)
            except OSError:
                files = []
        for path in self._extra_csvs:
            if path.is_file() and path not in files:
                files.append(path)
        self._history_files = files
        if not self._history_layout_ready():
            return
        self.history_list.delete(0, "end")
        for path in files:
            self.history_list.insert("end", path.name)
        target = select or self._history_loaded_path
        if target is not None:
            try:
                index = files.index(target)
            except ValueError:
                index = -1
            if index >= 0:
                self.history_list.selection_set(index)
                self.history_list.see(index)

    def _history_selected(self, _event):
        picked = self.history_list.curselection()
        if not picked or picked[0] >= len(self._history_files):
            return
        path = self._history_files[picked[0]]
        if path != self._history_loaded_path:
            self._open_history_csv(path)

    def _open_history_dir(self):
        try:
            CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(CAPTURE_DIR)
        except (OSError, AttributeError) as exc:
            messagebox.showerror("无法打开文件夹", str(exc), parent=self.root)

    def _import_history_csv(self):
        chosen = filedialog.askopenfilename(
            parent=self.root, title="导入 CSV",
            initialdir=str(CAPTURE_DIR if CAPTURE_DIR.is_dir() else Path.home()),
            filetypes=[("CSV", "*.csv"), ("全部文件", "*")])
        if not chosen:
            return
        path = Path(chosen).resolve()
        if not self._open_history_csv(path):
            return
        if path.parent != CAPTURE_DIR.resolve() and path not in self._extra_csvs:
            self._extra_csvs.append(path)
        self._refresh_history_files(select=path)

    def _open_history_csv(self, path) -> bool:
        try:
            capture = load_csv(path)
        except (OSError, ValueError, csv.Error) as exc:
            self._refresh_history_files()
            messagebox.showerror("无法打开 CSV", f"{path}\n{exc}", parent=self.root)
            return False
        self.history_capture = capture
        self._history_loaded_path = path
        self._rendered_history_cursor = None
        self.history_timeline.set_capture(capture)
        self.history_timeline.fit_x(HISTORY_TIMEBASE_US)
        self._history_table_columns(capture.channels)
        self._show_history_variables(capture.channels)
        stats = capture.stats()
        self.history_metrics.configure(
            text=f"{path.name}  ·  {stats.count:,} 行  ·  {len(capture.channels)} 通道")
        self._refresh_history_samples()
        self._request_frame()
        return True

    def _refresh_history_header(self):
        index = TIMEBASE_US.index(self.history_timeline.timebase_us)
        if self.history_timebase_combo.current() != index:
            self.history_timebase_combo.current(index)
        selected = self.history_timeline.selected
        help_text = (CHART_HELP if self.history_note.winfo_width() >= self._history_help_width
                     else CHART_SHORT_HELP)
        note = f"游标 {short_time(selected.time_us)}  ·  样本 {selected.sequence:,}" if selected else help_text
        if self.history_note.cget("text") != note:
            self.history_note.configure(text=note)

    def _history_table_columns(self, channels):
        self.history_table.delete(*self.history_table.get_children())
        self._history_table_rows = {}
        self._history_table_key = None
        self._history_sample_start = None
        self._history_sample_view = (0, 0, 0)
        self.history_sample_scroll.set(0, 1)
        columns = ("seq", "time", "read", "missed", *(f"ch{i}" for i in range(len(channels))))
        headings = ("序号", "时间 (µs)", "读取 (µs)", "漏点", *(ch.name for ch in channels))
        self.history_table.configure(columns=columns)
        for key, name, width in zip(columns, headings, (66, 104, 86, 60, *([115] * len(channels)))):
            self.history_table.heading(key, text=name, anchor="w")
            self.history_table.column(key, width=width, minwidth=width,
                                      stretch=key.startswith("ch"), anchor="w")

    def _show_history_variables(self, channels):
        for child in self.history_vars_rows.winfo_children():
            child.destroy()
        self._history_var_vars.clear()
        self._history_hidden = set()
        self.history_timeline.set_hidden(())
        if not channels:
            label(self.history_vars_rows, "加载 CSV 后显示变量", 9, MUTED).pack(anchor="w", padx=4, pady=4)
            self._sync_history_select_button()
            return
        for index, channel in enumerate(channels):
            visible = tk.BooleanVar(value=True)
            self._history_var_vars.append((visible, index))
            color = COLORS[index % len(COLORS)]
            check = tk.Checkbutton(
                self.history_vars_rows, text=channel.name, variable=visible,
                bg="white", activebackground="white", anchor="w", font=(FONT, 9),
                fg=color, activeforeground=color, selectcolor="white",
                highlightthickness=0, bd=0, padx=2,
                command=lambda i=index, v=visible: self._toggle_history_channel(i, v))
            check.pack(anchor="w", fill="x")
            check.bind("<MouseWheel>", self._scroll_history_vars)
        self._sync_history_select_button()

    def _toggle_history_channel(self, index, variable):
        if variable.get():
            self._history_hidden.discard(index)
        else:
            self._history_hidden.add(index)
        self.history_timeline.set_hidden(self._history_hidden)
        self._sync_history_select_button()

    def _toggle_all_history_variables(self):
        # 有任一变量未勾选时全选，全部勾选时取消全部勾选。
        if not self._history_var_vars:
            return
        select_all = bool(self._history_hidden)
        if select_all:
            self._history_hidden.clear()
        else:
            self._history_hidden = {index for _, index in self._history_var_vars}
        for variable, _ in self._history_var_vars:
            variable.set(select_all)
        self.history_timeline.set_hidden(self._history_hidden)
        self._sync_history_select_button()

    def _sync_history_select_button(self):
        if not self._history_var_vars:
            self.history_select_button.configure(text="全选", style="TButton", state="disabled")
            return
        all_selected = not self._history_hidden
        self.history_select_button.configure(
            text="全选", style="Selected.TButton" if all_selected else "TButton", state="normal")

    def _scroll_history_vars(self, event):
        self._scroll_canvas_with_wheel(self.history_vars_canvas, self.history_vars_rows, event)
        return "break"

    def _history_table_selected(self, _event):
        picked = self.history_table.selection()
        row = self._history_table_rows.get(picked[0]) if picked else None
        if row is not None and row != self.history_timeline.selected:
            self.history_timeline.select(row)
            self._request_frame()

    def _history_wheel_samples(self, event):
        if event.delta:
            units = max(1, abs(event.delta) // 120) * 3
            self._scroll_history_samples("scroll", -units if event.delta > 0 else units, "units")
        return "break"

    def _scroll_history_samples(self, action, amount, unit=None):
        first, start, length = self._history_sample_view
        if length <= SAMPLE_ROWS:
            return
        last = first + length - SAMPLE_ROWS
        if action == "moveto":
            desired = first + round(float(amount) * length)
        else:
            desired = start + int(amount) * (SAMPLE_ROWS - 1 if unit == "pages" else 1)
        self._history_sample_start = None if desired >= last else max(first, desired)
        self._refresh_history_samples()

    def _refresh_history_samples(self, *, focus=None):
        capture = self.history_capture
        if capture is None:
            return
        selected = self.history_timeline.selected
        sequence = (focus.sequence if focus and str(focus.sequence) not in self._history_table_rows
                    else None)
        if focus:
            self._history_sample_start = self._history_sample_view[1]
        first, start, length, rows = capture.page(SAMPLE_ROWS, start=self._history_sample_start,
                                                  sequence=sequence)
        if self._history_sample_start is not None:
            self._history_sample_start = start
        self._history_sample_view = (first, start, length)
        self.history_sample_scroll.set((start - first) / length, (start - first + len(rows)) / length)
        key = (start, len(rows), selected.sequence if selected else None)
        if key != self._history_table_key:
            self._history_table_key = key
            self.history_table.delete(*self.history_table.get_children())
            self._history_table_rows = {str(row.sequence): row for row in rows}
            for ident, row in self._history_table_rows.items():
                self.history_table.insert("", "end", iid=ident, values=(
                    row.sequence, row.time_us, row.read_us, row.missed_before,
                    *(display_value(value) for value in row.values)))
            if selected and str(selected.sequence) in self._history_table_rows:
                self.history_table.selection_set(str(selected.sequence))


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()
