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

from .acquisition import (FORMATS, MAX_CHANNELS, MAX_RTT_FIELDS, Capture, Channel, ColumnarCapture,
                          RTTField, capture_filename, load_csv)
from .device_details import DeviceDetails, read_device_details
from .firmware import (find_symbol_address, firmware_stamp, load_frame_structures, load_symbols,
                       relink_channels)
from .probe import ProbeInfo, list_probes, probe_clock_options, reset_target as reset_probe_target
from .rtt import RTTConfig
from .sampling_process import SamplingProcess
from .settings import (BUFFER_ROW_OPTIONS, CAPTURE_DIR, CHANNEL_SETTINGS, DEFAULT_BUFFER_ROWS,
                       RTTSettings, TriggerSettings, load_archive_overflow, load_buffer_rows,
                       load_channel_scales, load_firmware_stamp, load_history_last_file,
                       load_history_timebase, load_rtt_settings, load_settings,
                       load_skip_delete_confirm, load_swd_clock, load_theme,
                       load_trigger_settings, save_settings)
from .theme import FONT, MONO_FONT, THEME_ROLES, THEMES, Theme, get_theme
from .timeline import COLORS, TIMEBASE_US, Timeline, display_value, short_time, timebase_label
from .trigger import TRIGGER_EDGE_LABELS, TRIGGER_EDGES, EdgeTrigger, TriggerConfig
from .widgets import (PARENT_BG, RoundedButton, RoundedPanel, checkbox_images, theme_widget,
                      themed_frame)


FRAME_PERIOD_NS = round(1_000_000_000 / 60)  # 所有采样模式共用 60 fps 绘制节拍。
MAX_SAMPLE_RATE_HZ = 5000  # 定速档位和手输频率的上限。
SWD_CLOCK_MIN_MHZ, SWD_CLOCK_MAX_MHZ = 0.05, 20  # 采样和设备详情共用的 SWD 请求范围。
SWD_CLOCK_RANGE_TEXT = f"{SWD_CLOCK_MIN_MHZ:g}–{SWD_CLOCK_MAX_MHZ:g} MHz"
MAX_RATE_OPTION = "最大速率"
RTT_MODE = "RTT 读取"
SAMPLE_ROWS = 6  # 表格始终只创建可见行，纵向滑块映射到完整缓冲。


def _clock_option_text(clock_hz: int) -> str:
    return f"{clock_hz / 1_000_000:g}"
HISTORY_TIMEBASE_US = 50_000  # 曲线重绘页打开文件时的默认每格时间（50 ms/Div）。
CHART_HELP = "Ctrl+滚轮 缩放时间  ·  Shift+滚轮 缩放数值  ·  拖动平移  ·  Ctrl+点击 游标 B"
CHART_SHORT_HELP = "Ctrl+滚轮 横轴 · Shift+滚轮 纵轴 · Ctrl+点击 B"


def label(parent, text="", size=10, color="ink", *, bold=False, **kwargs):
    root = parent._root()
    theme = getattr(root, "dap_theme", None) or get_theme()
    role = color in THEME_ROLES
    foreground = getattr(theme, color) if role else color
    widget = tk.Label(parent, text=text, font=(FONT, size, "bold" if bold else "normal"),
                      bg=parent.cget("bg"), fg=foreground, **kwargs)
    roles = {"background": PARENT_BG}
    if role:
        roles["foreground"] = color
    return theme_widget(widget, theme, **roles)


def _cursor_note(selected, second, help_text):
    if selected is not None and second is not None:
        delta = second.time_us - selected.time_us
        return (f"A {short_time(selected.time_us)}  ·  B {short_time(second.time_us)}"
                f"  ·  Δt {short_time(delta, signed=True)}")
    if selected is not None:
        return f"游标 {short_time(selected.time_us)}  ·  样本 {selected.sequence:,}"
    if second is not None:
        return f"游标 B {short_time(second.time_us)}  ·  样本 {second.sequence:,}"
    return help_text


class App:
    def __init__(self, root, settings_path=CHANNEL_SETTINGS):
        self.root = root
        root.title("DAP Scope · SWD 变量采样")
        root.geometry("1220x820")
        root.minsize(1020, 725)
        self.theme_key = load_theme(settings_path)
        self.theme = get_theme(self.theme_key)
        self.skip_delete_confirm = load_skip_delete_confirm(settings_path)
        self.buffer_rows = load_buffer_rows(settings_path)
        self.archive_overflow = load_archive_overflow(settings_path)
        self.trigger_settings = load_trigger_settings(settings_path)
        self.channel_scales = load_channel_scales(settings_path)
        self._trigger_event = None
        root.dap_theme = self.theme
        root.configure(bg=self.theme.page)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._settings_window = None
        self._style()

        self.probe_choice = tk.StringVar()
        # 输入栏直接使用 MHz，默认选用 WCH-Link 已实测的 10 MHz。
        self.rate = tk.StringVar(value="1000")
        self.clock = tk.StringVar(value=load_swd_clock(settings_path))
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
        if rtt_settings.fields is None:
            # 旧配置的 RTT 帧格式与变量通道共用 channels，升级后复制为独立帧字段。
            self.rtt_fields = [RTTField(channel.name, channel.kind) for channel in self.channels]
        else:
            self.rtt_fields = list(rtt_settings.fields)
        self.mode = tk.StringVar(value=RTT_MODE if rtt_settings.enabled else "变量采样")
        self.rtt_address = tk.StringVar(
            value=f"0x{rtt_settings.address:08X}" if rtt_settings.address is not None else "")
        self.rtt_channel = tk.StringVar(value=str(rtt_settings.channel))
        self._firmware_cache = None
        self._firmware_stamp = load_firmware_stamp(self.settings_path)
        self._firmware_notice = ""
        self._firmware_warning = ""
        self.probes: list[ProbeInfo] = []  # 同一列表保留各探针的后端与序列号。
        self._clock_options: dict[tuple[str, str], tuple[int, ...] | None] = {}
        self._clock_notice = ""
        self.capture: Capture | None = None
        self._capture_path: Path | None = None
        self.sampling: SamplingProcess | None = None
        self.paused = False
        self.messages = queue.SimpleQueue()
        self.scanning = False
        # 详情、复位与采样都需独占探针。采样统计关联发起该次采集的探针及 SWD 设定。
        self.reading_device = False
        self._resetting = False
        # 采样中点击复位时先停止采样，收到 stopped 后再打开会话复位目标。
        self._pending_reset: tuple[ProbeInfo, int] | None = None
        self._reset_note = ""
        self.device_info: DeviceDetails | None = None
        # 暂停或采样占用探针时沿用上次读取成功的设备信息，避免界面被占位内容替换。
        self._device_snapshot: DeviceDetails | None = None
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
        # 窗口最小化或切换到其他程序时关闭通道名悬浮浮层，避免残留在其他窗口上方。
        root.bind("<FocusOut>", self._on_app_focus_out, add="+")
        root.bind("<Unmap>", self._on_app_unmap, add="+")
        self._frame_timer_api = None
        self._rendered_cursor = None
        self._shown_channels = None
        self._hidden_channels: set[str] = set()
        self._rtt_hidden_channels: set[str] = set()
        self._channel_vars = []
        self._history_hidden: set[int] = set()
        self._history_var_vars = []
        # CSV 回放页独立保存当前文件、文件列表与样本表状态。
        self.history_capture: Capture | ColumnarCapture | None = None
        self._history_loaded_path: Path | None = None
        self._history_loading_path: Path | None = None
        self._history_load_token = 0
        self._history_load_cancel: threading.Event | None = None
        self._exporting = False
        self._export_token = 0
        self._history_files: list[Path] = []
        self._history_all_files: list[Path] = []
        self._extra_csvs: list[Path] = []
        loaded_history = load_history_last_file(settings_path)
        self._history_last_file = loaded_history.resolve() if loaded_history is not None else None
        loaded_timebase = load_history_timebase(settings_path)
        self.history_timebase_us = (loaded_timebase if loaded_timebase in TIMEBASE_US
                                    else HISTORY_TIMEBASE_US)
        self._history_restore_done = False
        self._history_rename_entry = None
        self._history_rename_var = None
        self._history_rename_path = None
        self._history_rename_index = None
        self._history_search_focused = False
        self._history_table_rows = {}
        self._history_table_key = None
        self._history_sample_start = None
        self._history_sample_view = (0, 0, 0)
        self._rendered_history_cursor = None
        self._edit_buttons = []
        self._name_tooltip = None
        self._name_tooltip_edit_box = None
        self._sync_firmware_on_load()
        self._layout()
        if self._firmware_warning:
            self.root.after(150, self._show_firmware_warning)
        self.scan()
        self._poll()
        self._sample_tick()
        self._request_frame()
        if self._history_last_file is not None:
            self.root.after(0, self._restore_history_last_file)

    def _style(self):
        theme = self.theme
        style = ttk.Style(self.root)
        style.theme_use("clam")
        self.root.option_add("*TCombobox*Listbox.font", (FONT, 10))
        self.root.option_add("*TCombobox*Listbox.background", theme.input_bg)
        self.root.option_add("*TCombobox*Listbox.foreground", theme.ink)
        self.root.option_add("*TCombobox*Listbox.selectBackground", theme.select_bg)
        self.root.option_add("*TCombobox*Listbox.selectForeground", theme.ink)
        style.configure("TButton", font=(FONT, 9), padding=(10, 5), foreground=theme.button_fg,
                        background=theme.button_bg, bordercolor=theme.button_border, relief="flat")
        style.map("TButton", background=[("active", theme.button_hover), ("disabled", theme.button_disabled_bg)],
                  foreground=[("disabled", theme.button_disabled_fg)])
        style.configure("Primary.TButton", background=theme.accent, bordercolor=theme.accent,
                        foreground=theme.on_accent, font=(FONT, 10, "bold"), padding=(12, 6))
        style.map("Primary.TButton", background=[("active", theme.accent_active), ("disabled", theme.accent_disabled)],
                  foreground=[("disabled", theme.accent_disabled_fg)])
        # 「全选」按钮文字固定，通过切换态样式表示当前是否已全部勾选。
        style.configure("Selected.TButton", background=theme.toggle_bg, bordercolor=theme.toggle_border,
                        foreground=theme.toggle_fg, font=(FONT, 9), padding=(10, 5))
        style.map("Selected.TButton", background=[("active", theme.toggle_hover), ("disabled", theme.button_disabled_bg)],
                  foreground=[("disabled", theme.button_disabled_fg)])
        for name in ("TEntry", "TCombobox"):
            style.configure(name, padding=(7, 5), foreground=theme.ink, background=theme.input_bg,
                            bordercolor=theme.input_border, fieldbackground=theme.input_bg,
                            lightcolor=theme.input_bg, darkcolor=theme.input_bg, font=(FONT, 10))
        style.configure("TCombobox", arrowcolor=theme.muted, arrowsize=11, padding=(8, 5))
        style.map("TCombobox", fieldbackground=[("readonly", theme.input_bg), ("disabled", theme.input_disabled_bg)],
                  foreground=[("readonly", theme.ink), ("disabled", theme.muted)])
        # clam 主题默认在获得焦点时把输入框和下拉框边框改为深蓝色，这里保持常态配色。
        for name in ("TEntry", "TSpinbox", "TCombobox"):
            style.map(name, bordercolor=[("focus", theme.input_border)],
                      lightcolor=[("focus", theme.input_focus_light)])
        # 表格统一为现代扁平样式：白底无竖向网格线，表头浅灰蓝底、无单元格边框，行高放宽。
        style.configure("Treeview", font=(FONT, 9), rowheight=26, foreground=theme.ink,
                        background=theme.card, fieldbackground=theme.card,
                        bordercolor=theme.border, lightcolor=theme.card, darkcolor=theme.card,
                        borderwidth=0, relief="flat")
        style.configure("Treeview.Heading", font=(FONT, 9, "bold"), padding=(9, 7),
                        foreground=theme.muted, background=theme.heading_bg,
                        bordercolor=theme.heading_bg, lightcolor=theme.heading_bg,
                        darkcolor=theme.heading_bg, borderwidth=0, relief="flat")
        style.map("Treeview", background=[("selected", theme.select_bg)], foreground=[("selected", theme.ink)])
        style.map("Treeview.Heading", background=[("active", theme.heading_bg), ("pressed", theme.heading_bg)])
        # 详情开关和设置开关改用自绘对勾图标，未选中为浅色空框、选中为强调色实底白勾。
        checkbox_element = "DapCheck.TCheckbutton.indicator"
        images = checkbox_images(self.root, theme, getattr(self.root, "_dap_checkbox_images", None))
        self.root._dap_checkbox_images = images
        if checkbox_element not in style.element_names():
            style.element_create(checkbox_element, "image", images[0], ("selected", images[1]))
        checkbox_layout = [
            ("Checkbutton.padding", {"sticky": "nswe", "children": [
                (checkbox_element, {"side": "left", "sticky": ""}),
                ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                    ("Checkbutton.label", {"sticky": "nswe"})]}),
            ]}),
        ]
        style.layout("Device.TCheckbutton", checkbox_layout)
        style.layout("Settings.TCheckbutton", checkbox_layout)
        style.configure("Device.TCheckbutton", background=theme.card, foreground=theme.ink, font=(FONT, 9))
        style.map("Device.TCheckbutton", background=[("active", theme.card)])
        style.configure("Settings.TCheckbutton", background=theme.card, foreground=theme.ink, font=(FONT, 10))
        style.map("Settings.TCheckbutton", background=[("active", theme.card)])
        # 设备详情表头背景直接铺到边框，去掉 ttk 默认字段边框和留白。
        detail_layout = [("Treeview.treearea", {"sticky": "nswe"})]
        style.layout("DeviceOverview.Treeview", detail_layout)
        style.layout("DeviceDetailed.Treeview", detail_layout)
        # 默认页恢复第一版字段后用 20 像素行高，在最小窗口也能完整显示。
        style.configure("DeviceOverview.Treeview", rowheight=20)
        style.configure("DeviceDetailed.Treeview", rowheight=26)
        # 通道、时间线、样本表与固件选择器共用原时间线的细滚动条样式。
        for direction in ("Horizontal", "Vertical"):
            name = f"{direction}.TScrollbar"
            style.configure(name, arrowsize=9, gripcount=0, relief="flat", background=theme.scroll_bg,
                            troughcolor=theme.scroll_trough, bordercolor=theme.scroll_border,
                            lightcolor=theme.scroll_bg, darkcolor=theme.scroll_bg, arrowcolor=theme.scroll_arrow)
            style.map(name, background=[("pressed", theme.scroll_pressed), ("active", theme.scroll_active)])

    def _layout(self):
        theme = self.theme
        # 标题栏改为与内容一致的圆角卡片，浅色主题白底、经典主题保留深色底。
        header_wrap = themed_frame(self.root, theme, "page")
        header_wrap.pack(fill="x", padx=15, pady=(12, 0))
        banner = RoundedPanel(header_wrap, theme, radius=10, fill="banner_bg", outline="border")
        banner.pack(fill="x")
        label(banner, "DAP Scope", 20, "banner_fg", bold=True).pack(side="left", padx=(18, 15), pady=9)
        self.settings_button = RoundedButton(banner, text="设置", theme=theme, style="Header.Outline.TButton",
                                             takefocus=0, command=self.open_settings)
        self.settings_button.pack(side="right", padx=(0, 16), pady=8)
        label(banner, color="banner_status", bold=True, textvariable=self.status).pack(side="right", padx=(0, 14))
        # 页签放在标题与状态之间，完全使用现有标题栏高度。
        navigation = themed_frame(banner, theme, "banner_bg")
        navigation.pack(side="left", padx=(15, 0))
        self._page = tk.StringVar(value="rtt" if self._rtt_enabled() else "scope")
        self._nav_buttons = {}
        for value, title in (("scope", "变量采样"), ("rtt", "RTT 读取"),
                             ("history", "曲线重绘"), ("device", "设备详情")):
            button = RoundedButton(navigation, text=title, style="Header.TButton", theme=theme,
                                   takefocus=0, command=lambda page=value: self._switch_page_to(page))
            button.pack(side="left", padx=(0, 4))
            self._nav_buttons[value] = button
        self._update_nav_buttons()

        outer = themed_frame(self.root, theme, "page")
        outer.pack(fill="both", expand=True, padx=15, pady=(13, 8))
        outer.columnconfigure(1, weight=1)
        outer.rowconfigure(0, weight=1)
        sidebar = self.sidebar = themed_frame(outer, theme, "page", width=267)
        sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 12))
        sidebar.pack_propagate(False)
        # 两页共用原工作区单元格，隐藏页不参与布局，已有波形和样本也不必重建。
        self.scope_page = themed_frame(outer, theme, "page")
        self.scope_page.grid(row=0, column=1, sticky="nsew")
        self.history_tab = themed_frame(outer, theme, "page")
        self.device_tab = themed_frame(outer, theme, "page")
        self._connection(sidebar)
        self._channels(sidebar)
        self._charts(self.scope_page)
        self._history_layout()
        self._device_layout()
        for shortcut in ("<Control-Tab>", "<Control-Shift-Tab>"):
            self.root.bind(shortcut, self._cycle_page)
        footer = themed_frame(self.root, theme, "page")
        footer.pack(fill="x", padx=18, pady=(0, 8))
        label(footer, color="muted", textvariable=self.detail, anchor="w").pack(fill="x")

    def _active_mode_page(self):
        return "rtt" if self._rtt_enabled() else "scope"

    def _can_switch_page(self, page):
        if page in ("scope", "rtt") and page != self._active_mode_page():
            if self.sampling is not None or self.scanning or self.reading_device or self._resetting or self.closing:
                return False
        return True

    def _switch_page_to(self, page):
        if not self._can_switch_page(page):
            return
        self._page.set(page)
        self._switch_page()

    def _update_nav_buttons(self):
        page = self._page.get()
        active = self._active_mode_page()
        idle = (self.sampling is None and not self.scanning and not self.reading_device
                and not self._resetting and not self.closing)
        for value, button in getattr(self, "_nav_buttons", {}).items():
            state = "normal"
            if value in ("scope", "rtt") and not idle and value != active:
                state = "disabled"
            button.configure(style="Header.Selected.TButton" if value == page else "Header.TButton",
                             state=state)

    def _switch_page(self):
        page = self._page.get()
        self._update_nav_buttons()
        sampling_page = page in ("scope", "rtt")
        if sampling_page:
            self.scope_page.grid(row=0, column=1, sticky="nsew")
            self.history_tab.grid_remove()
            self.device_tab.grid_remove()
            self.sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 12))
            desired = RTT_MODE if page == "rtt" else "变量采样"
            if self.mode.get() != desired:
                self.mode.set(desired)
                self._apply_rtt_visibility()
                self._sync_controls()
                self._persist_rtt_settings()
        else:
            self.scope_page.grid_remove()
            self.sidebar.grid_remove()
            if page == "history":
                self.history_tab.grid(row=0, column=1, sticky="nsew")
                self.device_tab.grid_remove()
                self._refresh_history_files()
                self._restore_history_last_file()
            else:
                self.history_tab.grid_remove()
                self.device_tab.grid(row=0, column=1, sticky="nsew")
                self._refresh_device_tab()
        self._request_frame()

    def _cycle_page(self, _event):
        order = ("scope", "rtt", "history", "device")
        current = self._page.get()
        index = order.index(current)
        for step in range(1, len(order) + 1):
            candidate = order[(index + step) % len(order)]
            if self._can_switch_page(candidate):
                self._page.set(candidate)
                self._switch_page()
                break
        return "break"

    def _panel(self, parent):
        return RoundedPanel(parent, self.theme)

    def _connection(self, sidebar):
        theme = self.theme
        card = self._panel(sidebar)
        card.pack(fill="x")
        content = themed_frame(card, theme, "card")
        content.pack(fill="x", padx=12, pady=11)
        content.columnconfigure(0, weight=1, uniform="connection_columns")
        content.columnconfigure(1, weight=1, uniform="connection_columns")
        # 变量采样与 RTT 读取各占一个页签，侧栏标题随当前页签切换。
        header = themed_frame(content, theme, "card")
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        self.connection_title = label(header, "采样设置", 12, bold=True)
        self.connection_title.pack(side="left")
        # ttk 下拉选中后会把整段文字留在选中状态，统一由类绑定清除高亮。
        self.root.bind_class("TCombobox", "<<ComboboxSelected>>", self._clear_combo_selection, add="+")
        # 探针选择与扫描同行排列，使用内联标签压缩纵向空间。
        probe_row = themed_frame(content, theme, "card")
        probe_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        label(probe_row, "探针", 9, "muted").pack(side="left", padx=(0, 6))
        self.probe_combo = ttk.Combobox(probe_row, textvariable=self.probe_choice, width=12, font=(FONT, 9))
        self.probe_combo.pack(side="left", fill="x", expand=True)
        self.probe_combo.bind("<<ComboboxSelected>>", self._probe_selected)
        self.scan_button = RoundedButton(probe_row, text="扫描", theme=theme, style="TButton",
                                         takefocus=0, command=self.scan)
        self.scan_button.pack(side="left", padx=(6, 0))
        # 变量采样与 RTT 各用两行紧凑表单，交换时侧栏高度保持一致。
        self.variable_fields = themed_frame(content, theme, "card")
        self.variable_fields.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        self.variable_fields.columnconfigure(1, weight=1)
        label(self.variable_fields, "采样频率 (Hz)", 9, "muted").grid(
            row=0, column=0, sticky="w", padx=(0, 6), pady=(0, 4))
        # 频率栏以 Hz 显示每隔 1 kHz 的定速档位，同时支持手输和最大速率。
        rate_options = tuple(str(hz) for hz in range(1000, MAX_SAMPLE_RATE_HZ + 1, 1000)) + (MAX_RATE_OPTION,)
        self.rate_combo = ttk.Combobox(self.variable_fields, textvariable=self.rate, values=rate_options,
                                       width=8, font=(FONT, 10))
        self.rate_combo.grid(row=0, column=1, sticky="ew", pady=(0, 4))
        label(self.variable_fields, "SWD 时钟 (MHz)", 9, "muted").grid(row=1, column=0, sticky="w", padx=(0, 6))
        self.clock_entry = ttk.Combobox(self.variable_fields, textvariable=self.clock, values=(),
                                        width=8, font=(FONT, 10))
        self.clock_entry.grid(row=1, column=1, sticky="ew")
        for widget in (self.clock_entry,):
            widget.bind("<<ComboboxSelected>>", self._clock_changed)
            widget.bind("<FocusOut>", self._clock_changed)
            widget.bind("<Return>", self._clock_changed)
        self.rtt_frame = themed_frame(content, theme, "card")
        self.rtt_frame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        rtt_address_row = themed_frame(self.rtt_frame, theme, "card")
        rtt_address_row.pack(fill="x", pady=(0, 4))
        label(rtt_address_row, "RTT 地址（留空自动）", 9, "muted").pack(side="left", padx=(0, 4))
        self.rtt_address_entry = ttk.Entry(rtt_address_row, textvariable=self.rtt_address, font=(FONT, 10))
        self.rtt_address_entry.pack(side="left", fill="x", expand=True)
        rtt_channel_row = themed_frame(self.rtt_frame, theme, "card")
        rtt_channel_row.pack(fill="x")
        label(rtt_channel_row, "通道", 9, "muted").pack(side="left", padx=(0, 5))
        self.rtt_channel_spin = ttk.Spinbox(rtt_channel_row, from_=0, to=15, textvariable=self.rtt_channel,
                                            width=3, font=(FONT, 10))
        self.rtt_channel_spin.pack(side="left")
        label(rtt_channel_row, "SWD MHz", 9, "muted").pack(side="left", padx=(8, 5))
        self.rtt_clock_entry = ttk.Combobox(rtt_channel_row, textvariable=self.clock, values=(),
                                            width=5, font=(FONT, 10))
        self.rtt_clock_entry.pack(side="left", fill="x", expand=True)
        self.rtt_clock_entry.bind("<<ComboboxSelected>>", self._clock_changed)
        self.rtt_clock_entry.bind("<FocusOut>", self._clock_changed)
        self.rtt_clock_entry.bind("<Return>", self._clock_changed)
        self.rtt_frame.grid_remove()
        self.start_button = RoundedButton(content, text="开始", style="Primary.TButton", theme=theme,
                                          takefocus=0, command=self._toggle_sampling)
        self.start_button.grid(row=3, column=0, sticky="nsew", padx=(0, 3))
        self.pause_button = RoundedButton(content, text="暂停", theme=theme, takefocus=0, command=self._toggle_pause)
        self.pause_button.grid(row=3, column=1, sticky="nsew", padx=(3, 0))
        for widget in (self.rtt_address_entry, self.rtt_channel_spin):
            widget.bind("<FocusOut>", lambda _event: self._persist_rtt_settings())
        self._apply_rtt_visibility()

    def _channels(self, sidebar):
        theme = self.theme
        card = self._panel(sidebar)
        card.pack(fill="both", expand=True, pady=(12, 0))
        content = themed_frame(card, theme, "card")
        content.pack(fill="both", expand=True, padx=12, pady=11)
        top = themed_frame(content, theme, "card")
        top.pack(fill="x", pady=(0, 8))
        self.channel_title = label(top, "通道", 12, bold=True)
        self.channel_title.pack(side="left")
        self.channel_count = label(top, color="muted", size=9)
        self.channel_count.pack(side="left", padx=(6, 0))
        self.channel_select_button = RoundedButton(top, text="全选", width=7, style="TButton", theme=theme,
                                                   state="disabled", takefocus=0,
                                                   command=self._toggle_all_channels)
        self.channel_select_button.pack(side="right")
        actions = themed_frame(content, theme, "card")
        actions.pack(side="bottom", fill="x", pady=(7, 0))
        actions.columnconfigure(0, weight=1)
        actions.rowconfigure(0, weight=1)
        # 变量采样与 RTT 帧字段使用各自的操作区，互不共用通道配置。
        self.variable_actions = themed_frame(actions, theme, "card")
        self.variable_actions.grid(row=0, column=0, sticky="ew")
        self.variable_actions.columnconfigure(0, weight=1, uniform="channel_actions")
        self.variable_actions.columnconfigure(1, weight=1, uniform="channel_actions")
        self.firmware_button = RoundedButton(self.variable_actions, text="添加变量", theme=theme, takefocus=0,
                                             command=self.import_symbols)
        self.firmware_button.grid(row=0, column=0, sticky="ew")
        self.change_firmware_button = RoundedButton(self.variable_actions, text="更换固件", theme=theme,
                                                    takefocus=0,
                                                    command=lambda: self.import_symbols(change=True))
        self.change_firmware_button.grid(row=0, column=1, sticky="ew", padx=(6, 0))
        self.rtt_actions = themed_frame(actions, theme, "card")
        self.rtt_actions.grid(row=0, column=0, sticky="ew")
        for column in range(3):
            self.rtt_actions.columnconfigure(column, weight=1, uniform="channel_actions")
        self.rtt_add_button = RoundedButton(self.rtt_actions, text="添加字段", theme=theme, takefocus=0,
                                            command=self.edit_rtt_field)
        self.rtt_add_button.grid(row=0, column=0, sticky="ew")
        self.rtt_match_button = RoundedButton(self.rtt_actions, text="匹配字段", theme=theme, takefocus=0,
                                              command=self.match_rtt_fields)
        self.rtt_match_button.grid(row=0, column=1, sticky="ew", padx=(6, 0))
        self.rtt_firmware_button = RoundedButton(self.rtt_actions, text="选择固件", theme=theme, takefocus=0,
                                                 command=self.choose_firmware)
        self.rtt_firmware_button.grid(row=0, column=2, sticky="ew", padx=(6, 0))
        self.rtt_actions.grid_remove()
        # 小窗口也能滚动查看已配置的全部通道，底部添加按钮保持可见。
        list_panel = themed_frame(content, theme, "card")
        list_panel.pack(fill="both", expand=True, pady=(0, 7))
        self.channel_canvas = theme_widget(tk.Canvas(list_panel, bg=theme.card, highlightthickness=0),
                                           theme, background="card")
        scroll = ttk.Scrollbar(list_panel, orient="vertical", command=self.channel_canvas.yview)
        self.channel_canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y", padx=(3, 0))
        self.channel_canvas.pack(side="left", fill="both", expand=True)
        self.channel_rows = themed_frame(self.channel_canvas, theme, "card")
        rows = self.channel_canvas.create_window((0, 0), window=self.channel_rows, anchor="nw")
        self.channel_rows.bind("<Configure>", lambda _event: self._update_canvas_scrollregion(
            self.channel_canvas, self.channel_rows))
        self.channel_canvas.bind("<Configure>", lambda event: self._resize_canvas_list(
            self.channel_canvas, rows, self.channel_rows, event))
        self.channel_canvas.bind("<MouseWheel>", self._scroll_channels)
        self.channel_rows.bind("<MouseWheel>", self._scroll_channels)
        self._apply_rtt_visibility()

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
        self._hide_name_tooltip()
        self._scroll_canvas_with_wheel(self.channel_canvas, self.channel_rows, event)
        return "break"

    def _charts(self, workspace):
        theme = self.theme
        chart = self._panel(workspace)
        chart.pack(fill="both", expand=True)
        toolbar = themed_frame(chart, theme, "card")
        toolbar.pack(fill="x", padx=12, pady=(8, 2))
        label(toolbar, "时间线", 13, bold=True).pack(side="left")
        graph = themed_frame(chart, theme, "card")
        graph.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        graph.columnconfigure(0, weight=1)
        graph.rowconfigure(0, weight=1)
        self.timeline = Timeline(graph, self._request_frame, theme)
        self.timeline.grid(row=0, column=0, sticky="nsew")
        # 两个原生滑块分别对应绘图区的横轴和纵轴。
        time_scroll = ttk.Scrollbar(graph, orient="horizontal", command=self.timeline.scroll_x)
        time_scroll.grid(row=1, column=0, sticky="ew")
        value_scroll = ttk.Scrollbar(graph, orient="vertical", command=self.timeline.scroll_y)
        value_scroll.grid(row=0, column=1, sticky="ns")
        self.timeline.attach_scrollbars(time_scroll, value_scroll)
        for title, steps in (("+", 1), ("−", -1)):
            button = RoundedButton(toolbar, text=title, theme=theme, takefocus=0, width=3,
                                   command=lambda step=steps: self.timeline.zoom_x(step))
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
            button = RoundedButton(toolbar, text=title, theme=theme, takefocus=0, command=action)
            button.pack(side="right", padx=(5, 0))
        # 复位按钮放在「适应横轴」左侧；后 pack 的右侧控件会排在更左侧。
        self.reset_button = RoundedButton(toolbar, text="复位", theme=theme, style="Accent.TButton",
                                          takefocus=0, command=self._reset_target)
        self.reset_button.pack(side="right", padx=(5, 0))
        self.trigger_button = RoundedButton(
            toolbar, text="触发", theme=theme, takefocus=0, command=self.open_trigger_dialog,
            style="Selected.TButton" if self.trigger_settings.enabled else "TButton")
        self.trigger_button.pack(side="right", padx=(5, 0))
        # 操作提示与游标读数移到标题旁，腾出此前底部提示占用的绘图高度。
        self.chart_note = label(toolbar, CHART_HELP, 9, "muted", anchor="w")
        self.chart_note.pack(side="left", fill="x", expand=True, padx=(9, 4))
        self._chart_help_width = tk_font.Font(font=self.chart_note.cget("font")).measure(CHART_HELP) + 4

        samples = self._panel(workspace)
        samples.pack(fill="x", pady=(12, 0))
        header = themed_frame(samples, theme, "card")
        header.pack(fill="x", padx=12, pady=(7, 5))
        label(header, "样本", 12, bold=True).pack(side="left")
        self.metrics = label(header, size=9, color="muted")
        self.metrics.pack(side="left", padx=10)
        self.save_as_button = RoundedButton(header, text="另存为", theme=theme, takefocus=0,
                                            command=self.save_csv_as, state="disabled")
        self.save_as_button.pack(side="right")
        self.save_button = RoundedButton(header, text="保存", theme=theme, takefocus=0,
                                         command=self.save_csv, state="disabled")
        self.save_button.pack(side="right", padx=(0, 5))
        self.archive_var = tk.BooleanVar(value=self.archive_overflow)
        self.archive_check = ttk.Checkbutton(header, text="溢出转存", variable=self.archive_var,
                                             style="Settings.TCheckbutton", takefocus=0,
                                             command=self._archive_toggled)
        self.archive_check.pack(side="right", padx=(0, 10))
        table_frame = themed_frame(samples, theme, "card")
        table_frame.pack(fill="x", padx=12, pady=(7, 11))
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
        theme = self.theme
        self.history_tab.columnconfigure(1, weight=1)
        self.history_tab.rowconfigure(0, weight=1)
        sidebar = themed_frame(self.history_tab, theme, "page", width=267)
        sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 12))
        sidebar.pack_propagate(False)
        card = self._panel(sidebar)
        card.pack(fill="both", expand=True)
        content = themed_frame(card, theme, "card")
        content.pack(fill="both", expand=True, padx=12, pady=11)
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(1, weight=1, uniform="history_split")
        content.grid_rowconfigure(4, weight=1, uniform="history_split")
        files_header = themed_frame(content, theme, "card")
        files_header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        label(files_header, "历史数据", 12, bold=True).pack(side="left")
        self.history_delete_button = RoundedButton(files_header, text="删除", theme=theme,
                                                   state="disabled", takefocus=0,
                                                   command=self._delete_history_csv)
        self.history_delete_button.pack(side="right")
        actions = themed_frame(content, theme, "card")
        actions.grid(row=5, column=0, sticky="ew", pady=(7, 0))
        actions.columnconfigure(0, weight=1, uniform="history_actions")
        actions.columnconfigure(1, weight=1, uniform="history_actions")
        RoundedButton(actions, text="导入 CSV", theme=theme, takefocus=0,
                      command=self._import_history_csv).grid(row=0, column=0, sticky="ew")
        RoundedButton(actions, text="打开文件夹", theme=theme, takefocus=0,
                      command=self._open_history_dir).grid(row=0, column=1, sticky="ew", padx=(6, 0))
        list_frame = themed_frame(content, theme, "card")
        list_frame.grid(row=1, column=0, sticky="nsew")
        # 等宽字体让 SWD-/RTT- 前缀与时间戳逐列对齐。
        self.history_list = tk.Listbox(list_frame, font=(MONO_FONT, 9), activestyle="none",
                                       selectmode="extended",
                                       relief="flat", highlightthickness=1,
                                       highlightbackground=theme.border, highlightcolor=theme.border,
                                       selectbackground=theme.select_bg,
                                       selectforeground=theme.ink, bg=theme.input_bg, fg=theme.ink,
                                       exportselection=False)
        theme_widget(self.history_list, theme, background="input_bg", foreground="ink",
                     selectbackground="select_bg", selectforeground="ink",
                     highlightbackground="border", highlightcolor="border")
        self._history_list_frame = list_frame
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self._history_list_scroll)
        self.history_list.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.history_list.pack(side="left", fill="both", expand=True)
        self.history_list.bind("<<ListboxSelect>>", self._history_selected)
        self.history_list.bind("<Double-Button-1>", self._history_double_click)
        self.history_list.bind("<Button-1>", self._history_list_click, add="+")
        self.history_list.bind("<Configure>", self._history_list_configure, add="+")
        self.history_list.bind("<MouseWheel>", self._history_list_wheel, add="+")
        self.history_list.bind("<Delete>", self._history_key_delete)
        self.history_list.bind("<KP_Delete>", self._history_key_delete)
        self.history_list.bind("<F2>", self._history_key_rename)
        self.history_list.bind("<Control-a>", self._history_select_all)
        self.history_list.bind("<Control-A>", self._history_select_all)
        # 搜索框位于历史列表与变量列表之间，按文件名实时筛选。
        search_frame = themed_frame(content, theme, "card")
        search_frame.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        self.history_search_var = tk.StringVar()
        self.history_search_entry = ttk.Entry(search_frame, textvariable=self.history_search_var,
                                               font=(FONT, 9))
        self.history_search_entry.pack(fill="x")
        self.history_search_hint = theme_widget(
            tk.Label(search_frame, text="搜索文件名…", font=(FONT, 9), anchor="w"),
            theme, background="input_bg", foreground="muted")
        self.history_search_hint.place(x=9, rely=0.5, anchor="w")
        self.history_search_hint.bind("<Button-1>", self._focus_history_search)
        self.history_search_entry.bind("<FocusIn>", self._history_search_focus_in)
        self.history_search_entry.bind("<FocusOut>", self._history_search_focus_out)
        self.history_search_entry.bind("<Escape>", self._clear_history_search)
        self.history_search_entry.bind("<Control-a>", self._history_search_select_all)
        self.history_search_entry.bind("<Control-A>", self._history_search_select_all)
        self.history_search_var.trace_add("write", self._history_search_changed)
        vars_header = themed_frame(content, theme, "card")
        vars_header.grid(row=3, column=0, sticky="ew", pady=(8, 2))
        label(vars_header, "变量", 9, "muted", anchor="w").pack(side="left")
        self.history_select_button = RoundedButton(vars_header, text="全选", width=7, style="TButton",
                                                   theme=theme, state="disabled", takefocus=0,
                                                   command=self._toggle_all_history_variables)
        self.history_select_button.pack(side="right")
        vars_panel = themed_frame(content, theme, "card", highlight="border")
        vars_panel.grid(row=4, column=0, sticky="nsew")
        self.history_vars_canvas = theme_widget(
            tk.Canvas(vars_panel, bg=theme.card, highlightthickness=0, height=120),
            theme, background="card")
        vars_scroll = ttk.Scrollbar(vars_panel, orient="vertical", command=self.history_vars_canvas.yview)
        self.history_vars_canvas.configure(yscrollcommand=vars_scroll.set)
        vars_scroll.pack(side="right", fill="y")
        self.history_vars_canvas.pack(side="left", fill="both", expand=True)
        self.history_vars_rows = themed_frame(self.history_vars_canvas, theme, "card")
        vars_window = self.history_vars_canvas.create_window((0, 0), window=self.history_vars_rows, anchor="nw")
        self.history_vars_rows.bind("<Configure>", lambda _event: self._update_canvas_scrollregion(
            self.history_vars_canvas, self.history_vars_rows))
        self.history_vars_canvas.bind("<Configure>", lambda event: self._resize_canvas_list(
            self.history_vars_canvas, vars_window, self.history_vars_rows, event))
        self.history_vars_canvas.bind("<MouseWheel>", self._scroll_history_vars)

        workspace = themed_frame(self.history_tab, theme, "page")
        workspace.grid(row=0, column=1, sticky="nsew")
        chart = self._panel(workspace)
        chart.pack(fill="both", expand=True)
        toolbar = themed_frame(chart, theme, "card")
        toolbar.pack(fill="x", padx=12, pady=(8, 2))
        label(toolbar, "时间线", 13, bold=True).pack(side="left")
        graph = themed_frame(chart, theme, "card")
        graph.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        graph.columnconfigure(0, weight=1)
        graph.rowconfigure(0, weight=1)
        self.history_timeline = Timeline(graph, self._history_timeline_changed, theme)
        self.history_timeline.grid(row=0, column=0, sticky="nsew")
        self.history_timeline.fit_x(self.history_timebase_us)
        time_scroll = ttk.Scrollbar(graph, orient="horizontal", command=self.history_timeline.scroll_x)
        time_scroll.grid(row=1, column=0, sticky="ew")
        value_scroll = ttk.Scrollbar(graph, orient="vertical", command=self.history_timeline.scroll_y)
        value_scroll.grid(row=0, column=1, sticky="ns")
        self.history_timeline.attach_scrollbars(time_scroll, value_scroll)
        for title, steps in (("+", 1), ("−", -1)):
            RoundedButton(toolbar, text=title, width=3, theme=theme, takefocus=0,
                          command=lambda step=steps: self.history_timeline.zoom_x(step)).pack(
                side="right", padx=(5, 0))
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
            RoundedButton(toolbar, text=title, theme=theme, takefocus=0, command=action).pack(
                side="right", padx=(5, 0))
        self.history_note = label(toolbar, CHART_HELP, 9, "muted", anchor="w")
        self.history_note.pack(side="left", fill="x", expand=True, padx=(9, 4))
        self._history_help_width = tk_font.Font(font=self.history_note.cget("font")).measure(CHART_HELP) + 4

        samples = self._panel(workspace)
        samples.pack(fill="x", pady=(12, 0))
        header = themed_frame(samples, theme, "card")
        header.pack(fill="x", padx=12, pady=(7, 5))
        label(header, "样本", 12, bold=True).pack(side="left")
        self.history_metrics = label(header, size=9, color="muted")
        self.history_metrics.pack(side="left", padx=10)
        table_frame = themed_frame(samples, theme, "card")
        table_frame.pack(fill="x", padx=12, pady=(7, 11))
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
        theme = self.theme
        header = self._panel(self.device_tab)
        header.pack(fill="x", pady=(0, 10))
        actions = themed_frame(header, theme, "card")
        actions.pack(fill="x", padx=12, pady=(8, 3))
        label(actions, "探针与目标", 13, bold=True).pack(side="left")
        self.device_button = RoundedButton(actions, text="读取详情", theme=theme, takefocus=0,
                                           command=self._read_device)
        self.device_button.pack(side="right")
        # 默认摘要与详细内容使用同一份硬件快照，切换开关时不重新连接。
        self.device_detailed = tk.BooleanVar(value=False)
        ttk.Checkbutton(actions, text="详细信息", variable=self.device_detailed,
                        style="Device.TCheckbutton", takefocus=0,
                        command=self._toggle_device_details).pack(side="right", padx=(0, 12))
        self.device_options = themed_frame(header, theme, "card")
        # HSE 是板级输入，留空时保留时钟来源与倍数，由用户提供频率后再计算。
        label(self.device_options, "HSE (MHz，可选)", 9, "muted").pack(side="left")
        self.device_hse = ttk.Entry(self.device_options, width=8)
        self.device_hse.pack(side="left", padx=5)
        self.device_feedback = label(header, size=9, color="muted", anchor="w", justify="left")
        self.device_feedback.pack(fill="x", padx=12, pady=(0, 6))
        self.device_feedback.bind("<Configure>", lambda event: self.device_feedback.configure(wraplength=event.width))
        self.device_metrics = label(header, size=9, anchor="w", justify="left")
        self.device_metrics.pack(fill="x", padx=12, pady=(0, 10))

        # 属性表支持横向滚动以保留完整的芯片型号、序列号和 UID。
        card = self._panel(self.device_tab)
        card.pack(fill="both", expand=True)
        table_frame = themed_frame(card, theme, "card")
        table_frame.pack(fill="both", expand=True, padx=12, pady=11)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.device_table = ttk.Treeview(table_frame, columns=("value",), selectmode="browse",
                                         style="DeviceOverview.Treeview")
        self.device_table.heading("#0", text="属性")
        self.device_table.heading("value", text="设备报告与规格")
        self.device_table.column("#0", width=170, minwidth=140, stretch=False)
        self.device_table.column("value", width=430, minwidth=380)
        self.device_table.tag_configure("section", background=theme.heading_bg,
                                        foreground=theme.section_fg, font=(FONT, 9, "bold"))
        self.device_vertical = ttk.Scrollbar(table_frame, orient="vertical", command=self.device_table.yview)
        self.device_horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=self.device_table.xview)
        self.device_table.configure(yscrollcommand=self.device_vertical.set, xscrollcommand=self._device_xscroll)
        self.device_table.grid(row=0, column=0, sticky="nsew")
        # 用 1 像素细线勾勒设备详情表头并分隔两列，避免单元格边框在相邻边叠加成双线。
        self._device_header_rules = tuple(
            themed_frame(table_frame, theme, "toggle_border", bd=0, highlightthickness=0)
            for _ in range(6)
        )
        for rule in self._device_header_rules:
            rule.lift()
        self.device_table.bind("<Configure>", self._layout_device_header_rules, add="+")
        self._show_device_details()
        self.device_table.after_idle(self._layout_device_header_rules)

    def _device_xscroll(self, first, last):
        self.device_horizontal.set(first, last)
        self._layout_device_header_rules()

    def _layout_device_header_rules(self, _event=None):
        rules = getattr(self, "_device_header_rules", None)
        if not rules or not hasattr(self, "device_table"):
            return
        table = self.device_table
        try:
            width, height = table.winfo_width(), table.winfo_height()
        except tk.TclError:
            return
        # 通过行区域探测表头底边，兼容字体、内边距和主题变化。
        probe_x = min(8, max(0, width - 1))
        heading_end = 0
        if width > 1 and height > 1:
            limit = min(height, 120)
            while heading_end < limit and table.identify_region(probe_x, heading_end) != "heading":
                heading_end += 1
            while heading_end < limit and table.identify_region(probe_x, heading_end) == "heading":
                heading_end += 1
        if heading_end <= 1:
            for rule in rules:
                rule.place_forget()
            return
        columns = ("#0", "value")
        col0 = int(table.column("#0", "width"))
        total = sum(int(table.column(name, "width")) for name in columns)
        offset = table.xview()[0] * total if total > 0 else 0.0
        split_x = round(col0 - offset)
        top, heading_bottom, left, right, split, bottom = rules
        top.place(x=0, y=0, width=width, height=1)
        heading_bottom.place(x=0, y=heading_end - 1, width=width, height=1)
        left.place(x=0, y=0, width=1, height=height)
        right.place(x=width - 1, y=0, width=1, height=height)
        bottom.place(x=0, y=height - 1, width=width, height=1)
        if 0 < split_x < width - 1:
            split.place(x=split_x, y=1, width=1, height=max(1, heading_end - 2))
        else:
            split.place_forget()
        for rule in rules:
            rule.lift()

    def _toggle_device_details(self):
        # 详细页沿用原表格行高，展开滚动条及 HSE 换算设置。
        if self.device_detailed.get():
            self.device_table.configure(style="DeviceDetailed.Treeview")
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
        self.device_table.after_idle(self._layout_device_header_rules)

    def _selected_probe(self) -> ProbeInfo | None:
        index = self.probe_combo.current()
        return self.probes[index] if 0 <= index < len(self.probes) else None

    def _probe_selected(self, _event=None):
        # 探针切换或重新扫描后清掉旧结果，避免将前一个目标的信息显示给新连接。
        self.device_info = None
        self._device_snapshot = None
        self._apply_clock_options()
        self._show_device_details()
        self._sync_controls()
        self._refresh_device_tab()

    def _apply_clock_options(self):
        # J-Link 提供离散档位表时改为只读下拉，并把当前值落到可实际生效的档位。
        selected = self._selected_probe()
        options = self._clock_options.get(selected.key) if selected else None
        values = tuple(_clock_option_text(clock_hz) for clock_hz in options) if options else ()
        self.clock_entry.configure(values=values)
        self.rtt_clock_entry.configure(values=values)
        self._clock_notice = ""
        if not values:
            return
        try:
            current_hz = round(float(self.clock.get().strip()) * 1_000_000)
        except ValueError:
            current_hz = None
        if current_hz is None:
            chosen = values[0]
        else:
            usable = [clock_hz for clock_hz in options if clock_hz <= current_hz]
            chosen_hz = usable[0] if usable else options[-1]
            chosen = _clock_option_text(chosen_hz)
        previous = self.clock.get().strip()
        if selected and selected.backend == "jlink":
            prefix = f"J-Link SWD 可用档位最高 {values[0]} MHz"
        else:
            prefix = f"CMSIS-DAP 常用 SWD 档位 {values[-1]}–{values[0]} MHz"
        if previous != chosen:
            self.clock.set(chosen)
            self._persist_rtt_settings()
            self._clock_notice = f"{prefix}，原 {previous} MHz 已调整为 {chosen} MHz。"
        else:
            self._clock_notice = f"{prefix}。"
        detail = self.detail.get()
        if self._clock_notice not in detail:
            self.detail.set(f"{detail}  {self._clock_notice}".strip() if detail else self._clock_notice)

    def _refresh_device_tab(self):
        if self._page.get() == "device":
            if not self.paused:
                self._refresh_device_metrics()
            # 暂停期间只保留上次内容，不重新连接探针或自动读取设备详情。
            if self.device_info is None and not self.paused and self.sampling is None:
                self._read_device(automatic=True)

    def _read_device(self, *, automatic=False):
        selected = self._selected_probe()
        if (not selected or self.reading_device or self.scanning or self.sampling is not None
                or self._resetting or self.closing):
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

    def _reset_target(self):
        if (self.closing or self._resetting or self._pending_reset is not None
                or self.scanning or self.reading_device):
            return
        selected = self._selected_probe()
        if not selected:
            return
        try:
            clock_hz = self._swd_clock_hz()
        except ValueError:
            messagebox.showerror("复位", f"SWD 时钟为 {SWD_CLOCK_RANGE_TEXT}。", parent=self.root)
            return
        if self.sampling is not None:
            # 探针由采样子进程独占，先停止并回收采样会话，再统一复位目标。
            self._pending_reset = (selected, clock_hz)
            if not self.sampling.stopping:
                self.stop()
            self.status.set("正在停止")
            self.detail.set("正在停止采样，随后复位目标…")
            self._sync_controls()
            return
        self._start_reset(selected, clock_hz)

    def _start_reset(self, selected: ProbeInfo, clock_hz: int, note: str = ""):
        self._resetting = True
        self._reset_note = note
        self.status.set("正在复位")
        self.detail.set("正在通过 SWD 复位目标…")
        self._sync_controls()

        def reset():
            try:
                method = reset_probe_target(selected, clock_hz)
                self.messages.put(("reset_done", ("", method)))
            except Exception as exc:
                self.messages.put(("reset_done", (str(exc) or type(exc).__name__, "")))

        try:
            # 打开探针和 SWD 复位可能耗时，放到后台线程避免阻塞 Tk。
            threading.Thread(target=reset, name="DAP Scope 目标复位").start()
        except RuntimeError as exc:
            self.messages.put(("reset_done", (str(exc) or type(exc).__name__, "")))

    def _show_device_details(self):
        info = self.device_info
        if info is not None:
            self._device_snapshot = info
        elif self.sampling is not None and self._device_snapshot is not None:
            # 采样或暂停占用探针时显示之前读取的内容，不重新读取或清空表格。
            info = self._device_snapshot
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
        idle = (not busy and not self.scanning and not self.reading_device
                and not self._resetting and not self.closing)
        editable = not busy and not self.closing
        rtt_enabled = self._rtt_enabled()
        selected = self._selected_probe()
        self._update_nav_buttons()
        self.probe_combo.configure(state="readonly" if idle else "disabled")
        self.scan_button.configure(state="normal" if idle else "disabled")
        clock_options = self._clock_options.get(selected.key) if selected else None
        clock_state = ("disabled" if not editable
                       else "readonly" if clock_options else "normal")
        self.clock_entry.configure(state=clock_state)
        self.rtt_clock_entry.configure(state=clock_state)
        self.archive_check.configure(state="normal" if editable else "disabled")
        self.rate_combo.configure(state="normal" if idle and not rtt_enabled else "disabled")
        rtt_state = "normal" if idle and rtt_enabled else "disabled"
        self.rtt_address_entry.configure(state=rtt_state)
        self.rtt_channel_spin.configure(state=rtt_state)
        if busy:
            stopping = self.sampling.stopping
            self.start_button.configure(text="停止中" if stopping else "停止",
                                        state="disabled" if stopping else "normal")
            self.pause_button.configure(
                text="继续" if self.paused else "暂停",
                style="Selected.TButton" if self.paused and not stopping else "TButton",
                state="disabled" if stopping else "normal")
        else:
            self.start_button.configure(
                text="开始",
                state="normal" if idle and self._display_channels() and self.probe_combo.current() >= 0 else "disabled")
            self.pause_button.configure(text="暂停", style="TButton", state="disabled")
        self.device_button.configure(text="重新读取" if self.device_info else "读取详情",
                                     state="normal" if idle and selected else "disabled")
        reset_state = ("disabled" if self._resetting or self._pending_reset is not None
                       or self.closing or not selected or self.scanning or self.reading_device
                       else "normal")
        self.reset_button.configure(text="复位", state=reset_state)
        # 读取期间固定本次时钟输入，结果仍显示所使用的 HSE 频率。
        self.device_hse.configure(state="normal" if idle else "disabled")
        if self.reading_device:
            feedback = "正在读取调试器和 SWD 目标…"
        elif self.scanning:
            feedback = "正在扫描 USB 调试器…"
        elif self._resetting:
            feedback = "正在复位目标…"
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
        channels = self._display_channels()
        variable_channels = tuple(self.channels)
        # 开始、连接成功、停止都会切换控件状态，只在当前列表或读取页签变动时重建行。
        shown_key = (rtt_enabled, channels)
        if shown_key != self._shown_channels:
            self._show_channels(channels, rtt_enabled)
        self._apply_channel_scales(rtt_enabled)
        for button in self._edit_buttons:
            button.configure(state="normal" if editable else "disabled")
        self.trigger_button.configure(state="normal" if idle else "disabled")
        self.firmware_button.configure(
            state="normal" if editable and len(variable_channels) < MAX_CHANNELS else "disabled")
        self.change_firmware_button.configure(
            state="normal" if editable and self.firmware_path else "disabled")
        self.rtt_add_button.configure(
            state="normal" if editable and len(self.rtt_fields) < MAX_RTT_FIELDS else "disabled")
        self.rtt_match_button.configure(state="normal" if editable else "disabled")
        self.rtt_firmware_button.configure(
            text="更换固件" if self.firmware_path else "选择固件",
            state="normal" if editable else "disabled")

    def _display_channels(self):
        return tuple(self.rtt_fields) if self._rtt_enabled() else tuple(self.channels)

    def _active_hidden_channels(self) -> set[str]:
        return self._rtt_hidden_channels if self._rtt_enabled() else self._hidden_channels

    def _show_channels(self, channels, rtt_mode):
        self._shown_channels = (rtt_mode, channels)
        self.timeline.channels = channels
        hidden = self._active_hidden_channels()
        hidden &= {channel.name for channel in channels}
        limit = MAX_RTT_FIELDS if rtt_mode else MAX_CHANNELS
        self.channel_count.configure(text=f"{len(channels)} / {limit}")
        self._hide_name_tooltip()
        self._edit_buttons.clear()
        self._channel_vars.clear()
        for child in self.channel_rows.winfo_children():
            child.destroy()
        theme = self.theme
        if not channels:
            hint = ("点击「匹配字段」从固件结构体自动匹配，或「添加字段」手动定义 RTT 帧格式。" if rtt_mode
                    else "从目标固件的 ELF / AXF 添加变量。")
            label(self.channel_rows, hint, 9, "muted",
                  wraplength=220, justify="left").pack(anchor="w", pady=6)
        for index, channel in enumerate(channels):
            row = themed_frame(self.channel_rows, theme, "card", highlight="border")
            row.pack(fill="x", pady=(0, 6))
            color_strip = tk.Frame(row, bg=COLORS[index], width=4)
            color_strip.pack(side="left", fill="y")
            button = RoundedButton(
                row, text="编辑", width=4, style="Small.TButton", theme=theme, takefocus=0,
                command=(lambda i=index: self.edit_rtt_field(index=i)) if rtt_mode
                else (lambda i=index: self.edit_channel(index=i)))
            button.pack(side="right", padx=(4, 5), pady=2)
            self._edit_buttons.append(button)
            if rtt_mode:
                label(row, channel.kind, 8, "muted").pack(side="right", padx=(2, 0))
            visible = tk.BooleanVar(value=channel.name not in hidden)
            self._channel_vars.append(visible)
            check = tk.Checkbutton(row, variable=visible, bg=theme.card, activebackground=theme.card,
                                   selectcolor=theme.card,
                                   highlightthickness=0, bd=0, padx=0,
                                   command=lambda n=channel.name, v=visible: self._toggle_channel(n, v))
            theme_widget(check, theme, background="card", activebackground="card", selectcolor="card")
            check.pack(side="left", padx=(3, 0))
            texts = themed_frame(row, theme, "card")
            texts.pack(side="left", fill="x", expand=True)
            truncated = len(channel.name) >= 20
            name = channel.name[:19] + "…" if truncated else channel.name
            # 默认只显示名称；RTT 字段额外在右侧显示数据类型，完整设置在「编辑」中查看。
            name_label = label(texts, name, 9, color=COLORS[index], bold=True, anchor="w")
            name_label.pack(fill="x", padx=2)
            name_label.bind(
                "<Enter>",
                lambda event, n=channel.name, c=COLORS[index], l=name_label, b=button, r=row, v=visible:
                self._show_name_tooltip(
                    n, c, l, b, r,
                    toggle=lambda name=n, visible=v: self._click_channel_row(name, visible)))
            name_label.bind("<ButtonPress>", lambda _event: self._hide_name_tooltip())
            name_label.bind("<Button-3>", lambda _event, n=channel.name:
                            self._copy_channel_name(n))
            # 除「编辑」按钮外，整行任意位置点击都可切换该通道的显示状态。
            for widget in (row, color_strip, check, texts, *texts.winfo_children()):
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>", lambda _event, n=channel.name, v=visible:
                            self._click_channel_row(n, v))
                widget.bind("<MouseWheel>", self._scroll_channels)
        self._apply_channel_visibility()
        self._apply_channel_scales(rtt_mode)
        self._sync_channel_select_button()

    def _scale_mode(self, rtt_mode=None):
        if rtt_mode is None:
            rtt_mode = self._rtt_enabled()
        return "rtt" if rtt_mode else "variable"

    def _apply_channel_scales(self, rtt_mode=None):
        mode = self._scale_mode(rtt_mode)
        mapping = self.channel_scales.get(mode, {})
        channels = self.timeline.channels
        self.timeline.set_scales({index: mapping[channel.name]
                                  for index, channel in enumerate(channels)
                                  if channel.name in mapping})

    def _show_name_tooltip(self, name, color, name_label, edit_button, row, *, toggle=None):
        # 浮层与通道名区域重合：左对齐原名称，右侧覆盖到编辑按钮，悬停编辑按钮时立即关闭。
        self._hide_name_tooltip()
        left = name_label.winfo_rootx()
        top = row.winfo_rooty()
        row_height = row.winfo_height()
        right = edit_button.winfo_rootx() + edit_button.winfo_width() + 5
        width = max(80, right - left)
        tooltip = tk.Toplevel(self.root)
        tooltip.overrideredirect(True)
        try:
            tooltip.attributes("-topmost", True)
        except tk.TclError:
            pass
        border = color or self.theme.border
        tooltip.configure(bg=border)
        content = tk.Label(tooltip, text=name, font=(FONT, 9), bg=self.theme.card,
                           fg=self.theme.ink, justify="left", anchor="w",
                           wraplength=max(60, width - 8), padx=2, pady=2)
        content.pack(padx=1, pady=1, fill="both", expand=True)
        tooltip.update_idletasks()
        height = max(row_height, tooltip.winfo_reqheight())
        x = max(0, min(left, self.root.winfo_screenwidth() - width))
        y = top + (row_height - height) // 2
        y = max(0, min(y, self.root.winfo_screenheight() - height))
        tooltip.geometry(f"{width}x{height}+{x}+{y}")
        self._name_tooltip = tooltip
        self._name_tooltip_edit_box = (
            edit_button.winfo_rootx(), edit_button.winfo_rooty(),
            edit_button.winfo_rootx() + edit_button.winfo_width(),
            edit_button.winfo_rooty() + edit_button.winfo_height(),
        )
        # 子控件事件会沿 bindtag 冒泡到顶层窗口，只在顶层绑定避免重复触发。
        tooltip.bind("<Leave>", lambda _event: self._hide_name_tooltip())
        tooltip.bind("<Motion>", self._name_tooltip_motion)
        # 浮层自身若获得焦点，切换其他程序时 FocusOut 不会经过主窗口路径。
        tooltip.bind("<FocusOut>", self._on_app_focus_out, add="+")
        if toggle is not None:
            def click(_event):
                # 点击只执行原操作，不关闭浮层；鼠标不移开时保持显示。
                toggle()
                return "break"
            tooltip.bind("<Button-1>", click)
        tooltip.bind("<Button-3>", lambda _event, n=name: self._copy_channel_name(n))

    def _name_tooltip_motion(self, event):
        box = self._name_tooltip_edit_box
        if box is not None and box[0] <= event.x_root < box[2] and box[1] <= event.y_root < box[3]:
            self._hide_name_tooltip()

    def _on_app_focus_out(self, _event=None):
        if self._name_tooltip is not None:
            self.root.after_idle(self._hide_tooltip_if_inactive)

    def _hide_tooltip_if_inactive(self):
        if self._name_tooltip is None:
            return
        try:
            focus = self.root.focus_get()
        except (KeyError, tk.TclError):
            focus = None
        if focus is None:
            self._hide_name_tooltip()

    def _on_app_unmap(self, event):
        if event.widget is self.root:
            self._hide_name_tooltip()

    def _hide_name_tooltip(self):
        tooltip = self._name_tooltip
        self._name_tooltip = None
        self._name_tooltip_edit_box = None
        if tooltip is not None:
            try:
                tooltip.destroy()
            except tk.TclError:
                pass

    def _copy_channel_name(self, name):
        self.root.clipboard_clear()
        self.root.clipboard_append(name)
        self.detail.set(f"已复制通道名：{name}")
        return "break"

    def _click_channel_row(self, name, variable):
        variable.set(not variable.get())
        self._toggle_channel(name, variable)
        return "break"

    def _toggle_channel(self, name, variable):
        hidden = self._active_hidden_channels()
        if variable.get():
            hidden.discard(name)
        else:
            hidden.add(name)
        self._apply_channel_visibility()
        self._sync_channel_select_button()

    def _toggle_all_channels(self):
        # 有任一通道未勾选时全选，全部勾选时取消全部勾选。
        if not self._channel_vars:
            return
        hidden = self._active_hidden_channels()
        channels = self._display_channels()
        select_all = any(channel.name in hidden for channel in channels)
        if select_all:
            hidden.clear()
        else:
            hidden.update(channel.name for channel in channels)
        for variable in self._channel_vars:
            variable.set(select_all)
        self._apply_channel_visibility()
        self._sync_channel_select_button()

    def _sync_channel_select_button(self):
        if not self._channel_vars:
            self.channel_select_button.configure(text="全选", style="TButton", state="disabled")
            return
        hidden = self._active_hidden_channels()
        all_selected = not any(channel.name in hidden for channel in self._display_channels())
        self.channel_select_button.configure(
            text="全选", style="Selected.TButton" if all_selected else "TButton", state="normal")

    def _apply_channel_visibility(self):
        hidden = self._active_hidden_channels()
        hidden_indices = {index for index, channel in enumerate(self._display_channels())
                          if channel.name in hidden}
        self.timeline.set_hidden(hidden_indices)

    def scan(self):
        # 程序启动后立即枚举真实探针，插拔后可手动重新扫描。
        if (self.scanning or self.reading_device or self.sampling is not None
                or self._resetting or self.closing):
            return
        self.scanning = True
        self.status.set("正在扫描")
        self.detail.set("正在扫描 USB 探针。")
        self._sync_controls()

        def scan_task():
            try:
                probes, errors = list_probes()
                clock_options = {}
                min_hz = round(SWD_CLOCK_MIN_MHZ * 1_000_000)
                max_hz = round(SWD_CLOCK_MAX_MHZ * 1_000_000)
                for probe in probes:
                    try:
                        clock_options[probe.key] = probe_clock_options(probe, min_hz, max_hz)
                    except Exception:
                        clock_options[probe.key] = None
                self.messages.put(("probes", (probes, errors, clock_options)))
            except Exception as exc:
                self.messages.put(("scan_error", str(exc) or type(exc).__name__))

        threading.Thread(target=scan_task, daemon=True).start()

    def _dialog(self, title, width=400, height=260):
        window = tk.Toplevel(self.root)
        window.title(title)
        window.transient(self.root)
        window.geometry(f"{width}x{height}+{self.root.winfo_rootx() + 60}+{self.root.winfo_rooty() + 60}")
        theme_widget(window, self.theme, background="card")
        window.grab_set()
        window.bind("<Escape>", lambda _event: window.destroy())
        return window

    def open_settings(self):
        existing = self._settings_window
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    existing.grab_set()
                    return
            except tk.TclError:
                pass
        theme = self.theme
        window = self._dialog("设置", 380, 380)
        self._settings_window = window
        content = themed_frame(window, theme, "card")
        content.pack(fill="both", expand=True, padx=18, pady=14)
        label(content, "外观", 12, bold=True).pack(anchor="w")
        label(content, "配色主题", 9, "muted").pack(anchor="w", pady=(10, 4))
        names = [item.name for item in THEMES.values()]
        theme_var = tk.StringVar(value=self.theme.name)
        combo = ttk.Combobox(content, textvariable=theme_var, values=names, state="readonly",
                             font=(FONT, 10))
        combo.pack(fill="x")
        label(content, "切换后立即生效，并保存到配置文件。", 9, "muted", anchor="w",
              justify="left").pack(fill="x", pady=(8, 0))
        label(content, "采样缓冲", 12, bold=True).pack(anchor="w", pady=(16, 6))
        buffer_labels = {
            50_000: "50k 行",
            100_000: "100k 行",
            200_000: "200k 行",
            500_000: "500k 行",
            1_000_000: "1000k 行",
        }
        buffer_by_label = {text: rows for rows, text in buffer_labels.items()}
        buffer_var = tk.StringVar(value=buffer_labels.get(self.buffer_rows,
                                                          buffer_labels[DEFAULT_BUFFER_ROWS]))
        buffer_combo = ttk.Combobox(content, textvariable=buffer_var,
                                    values=[buffer_labels[rows] for rows in BUFFER_ROW_OPTIONS],
                                    state="readonly", font=(FONT, 10))
        buffer_combo.pack(fill="x")
        label(content, "下次开始采样时生效。", 9, "muted", anchor="w").pack(fill="x", pady=(6, 0))
        label(content, "历史数据", 12, bold=True).pack(anchor="w", pady=(16, 6))
        skip_var = tk.BooleanVar(value=self.skip_delete_confirm)
        ttk.Checkbutton(content, text="删除历史数据时不再弹出确认", variable=skip_var,
                        style="Settings.TCheckbutton", takefocus=0,
                        command=lambda: self._set_skip_delete_confirm(bool(skip_var.get()))).pack(anchor="w")
        label(content, "开启后点击「删除」将直接移除所选 CSV 文件。", 9, "muted", anchor="w",
              justify="left").pack(fill="x", pady=(6, 0))
        by_name = {item.name: key for key, item in THEMES.items()}

        def choose(_event=None):
            key = by_name.get(theme_var.get())
            if key is not None:
                self._apply_theme(key)

        def choose_buffer(_event=None):
            rows = buffer_by_label.get(buffer_var.get())
            if rows is not None:
                self._set_buffer_rows(rows)

        combo.bind("<<ComboboxSelected>>", choose)
        buffer_combo.bind("<<ComboboxSelected>>", choose_buffer)

    def _set_skip_delete_confirm(self, skip):
        self.skip_delete_confirm = bool(skip)
        self._persist_rtt_settings()

    def _set_buffer_rows(self, rows):
        if rows not in BUFFER_ROW_OPTIONS:
            return
        self.buffer_rows = rows
        self._persist_rtt_settings()

    def _archive_toggled(self):
        self._set_archive_overflow(bool(self.archive_var.get()))

    def _set_archive_overflow(self, enabled):
        self.archive_overflow = bool(enabled)
        if hasattr(self, "archive_var") and self.archive_var.get() != self.archive_overflow:
            self.archive_var.set(self.archive_overflow)
        self._persist_rtt_settings()

    def _apply_theme(self, key):
        new = get_theme(key)
        old = self.theme
        if new.key == old.key:
            return
        self._hide_name_tooltip()
        self.theme = new
        self.theme_key = new.key
        self.root.dap_theme = new
        self.root.configure(bg=new.page)
        alive = []
        dynamic = []
        for widget, roles in getattr(self.root, "_dap_theme_bindings", []):
            try:
                if not widget.winfo_exists():
                    continue
                fixed = {}
                follows_parent = {}
                for option, role in roles.items():
                    if role == PARENT_BG:
                        follows_parent[option] = True
                    else:
                        fixed[option] = getattr(new, role)
                if fixed:
                    widget.configure(**fixed)
                alive.append((widget, roles))
                if follows_parent:
                    dynamic.append((widget, follows_parent))
            except tk.TclError:
                continue
        self.root._dap_theme_bindings = alive
        self._apply_custom_theme(self.root, new)
        for widget, options in dynamic:
            try:
                widget.configure(**{option: widget.master.cget("bg") for option in options})
            except tk.TclError:
                pass
        self._style()
        if hasattr(self, "device_table"):
            self.device_table.tag_configure("section", background=new.heading_bg,
                                            foreground=new.section_fg, font=(FONT, 9, "bold"))
            self._layout_device_header_rules()
        self._persist_rtt_settings()
        self._request_frame()

    def _apply_custom_theme(self, widget, theme):
        for child in widget.winfo_children():
            apply = getattr(child, "apply_theme", None)
            if callable(apply):
                try:
                    apply(theme)
                except tk.TclError:
                    continue
            self._apply_custom_theme(child, theme)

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
        candidate = {key: dict(value) for key, value in self.channel_scales.items()
                     if isinstance(value, dict)}
        names = {channel.name for channel in self.channels}
        mapping = {name: pair for name, pair in candidate.get("variable", {}).items()
                   if name in names}
        if mapping:
            candidate["variable"] = mapping
        else:
            candidate.pop("variable", None)
        try:
            save_settings(self.settings_path, self.channels, path,
                          self._current_rtt_settings(), stamp, self.theme_key,
                          self.skip_delete_confirm, self.buffer_rows, self._current_clock_text(),
                          self.archive_overflow, trigger=self.trigger_settings,
                          channel_scales=candidate)
            self.channel_scales = candidate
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

    def _save_channel_list(self, channels, window, *, scale_rename=None, scale_update=None):
        candidate = {key: dict(value) for key, value in self.channel_scales.items()
                     if isinstance(value, dict)}
        mapping = dict(candidate.get("variable", {}))
        if scale_rename is not None:
            old_name, new_name = scale_rename
            if old_name in mapping:
                mapping[new_name] = mapping.pop(old_name)
        if scale_update is not None:
            name, gain, offset = scale_update
            if gain == 1.0 and offset == 0.0:
                mapping.pop(name, None)
            else:
                mapping[name] = (gain, offset)
        names = {channel.name for channel in channels}
        mapping = {name: pair for name, pair in mapping.items() if name in names}
        if mapping:
            candidate["variable"] = mapping
        else:
            candidate.pop("variable", None)
        try:
            save_settings(self.settings_path, channels, self.firmware_path,
                          self._current_rtt_settings(), self._firmware_stamp, self.theme_key,
                          self.skip_delete_confirm, self.buffer_rows, self._current_clock_text(),
                          self.archive_overflow, trigger=self.trigger_settings,
                          channel_scales=candidate)
        except OSError as exc:
            messagebox.showerror("无法保存通道", str(exc), parent=window)
            return False
        self.channel_scales = candidate
        self.channels = channels
        self.settings_error = ""
        window.destroy()
        self._sync_controls()
        return True

    def _scale_editor(self, parent, mode, name):
        gain, offset = self.channel_scales.get(mode, {}).get(name, (1.0, 0.0))
        gain_var = tk.StringVar(value=f"{gain:g}")
        offset_var = tk.StringVar(value=f"{offset:g}")
        label(parent, "显示缩放", 10, bold=True, anchor="w").pack(fill="x", padx=16, pady=(12, 0))
        label(parent, "显示值 = 原始值 × 增益 + 偏移，仅影响波形与游标读数。",
              8, "muted", anchor="w", justify="left").pack(fill="x", padx=16, pady=(2, 4))
        form = themed_frame(parent, self.theme, "card")
        form.pack(fill="x", padx=16)
        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)
        label(form, "增益", 9, "muted").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(form, textvariable=gain_var, width=10, font=(FONT, 10)).grid(
            row=0, column=1, sticky="ew", padx=(0, 12))
        label(form, "偏移", 9, "muted").grid(row=0, column=2, sticky="w", padx=(0, 6))
        ttk.Entry(form, textvariable=offset_var, width=10, font=(FONT, 10)).grid(
            row=0, column=3, sticky="ew")
        RoundedButton(parent, text="恢复默认", style="Small.TButton", width=8,
                      theme=self.theme, takefocus=0,
                      command=lambda: (gain_var.set("1"), offset_var.set("0"))).pack(
            anchor="e", padx=16, pady=(4, 0))
        return gain_var, offset_var

    def _read_scale_inputs(self, gain_var, offset_var, parent):
        try:
            gain = float(gain_var.get().strip())
            offset = float(offset_var.get().strip())
        except ValueError:
            messagebox.showerror("缩放设置", "增益和偏移必须是有限数值。", parent=parent)
            return None
        if not (isfinite(gain) and isfinite(offset)):
            messagebox.showerror("缩放设置", "增益和偏移必须是有限数值。", parent=parent)
            return None
        return gain, offset

    def edit_channel(self, *, index=None, symbol=None):
        original = self.channels[index] if index is not None else None
        window = self._dialog("编辑通道" if original else "添加通道", 400, 390 if original else 260)
        if original:
            defaults = (original.name, f"0x{original.address:08X}", original.kind)
            kinds = tuple(FORMATS)
        else:
            # 缺少调试类型时只给出同宽候选，留空等待确认，避免把 float 默认为整数。
            defaults = (symbol.name, f"0x{symbol.address:08X}", symbol.kind or "")
            kinds = tuple(kind for kind, decoder in FORMATS.items() if decoder.size == symbol.size)
        fields = [tk.StringVar(value=value) for value in defaults]
        for i, title in enumerate(("通道名称", "RAM 地址（十进制或 0x 十六进制）", "数据类型")):
            label(window, title, 9, "muted", anchor="w").pack(fill="x", padx=16, pady=(8, 2))
            field = (ttk.Entry(window, textvariable=fields[i], font=(FONT, 10)) if i < 2 else
                     ttk.Combobox(window, textvariable=fields[i], values=kinds,
                                  state="readonly", font=(FONT, 10)))
            field.pack(fill="x", padx=16)
            if i == 0:
                field.focus_set()
        gain_var = offset_var = None
        if original:
            gain_var, offset_var = self._scale_editor(window, "variable", original.name)
        bar = themed_frame(window, self.theme, "card")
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
            scale_update = None
            if original:
                scale = self._read_scale_inputs(gain_var, offset_var, window)
                if scale is None:
                    return
                scale_update = (channel.name, scale[0], scale[1])
            # 成功写盘后再切换界面配置，避免保存失败造成重启时找不到变更。
            channels = self.channels.copy()
            rename = None
            if index is None:
                channels.append(channel)
            else:
                channels[index] = channel
                if original.name != channel.name:
                    rename = (original.name, channel.name)
            if (self._save_channel_list(channels, window, scale_rename=rename,
                                        scale_update=scale_update) and index is None):
                self.root.after_idle(lambda: self.channel_canvas.yview_moveto(1))

        def remove():
            channels = self.channels.copy()
            del channels[index]
            self._save_channel_list(channels, window)

        RoundedButton(bar, text="保存", style="Primary.TButton", theme=self.theme,
                      takefocus=0, command=save).pack(side="right")
        if original:
            RoundedButton(bar, text="移除通道", theme=self.theme,
                          takefocus=0, command=remove).pack(side="left")
        window.bind("<Return>", lambda _event: save())

    def _apply_rtt_fields(self, fields, parent=None, *, scale_rename=None, scale_update=None):
        rtt = self._current_rtt_settings()
        settings = RTTSettings(rtt.enabled, rtt.address, rtt.channel, tuple(fields))
        candidate = {key: dict(value) for key, value in self.channel_scales.items()
                     if isinstance(value, dict)}
        mapping = dict(candidate.get("rtt", {}))
        if scale_rename is not None:
            old_name, new_name = scale_rename
            if old_name in mapping:
                mapping[new_name] = mapping.pop(old_name)
        if scale_update is not None:
            name, gain, offset = scale_update
            if gain == 1.0 and offset == 0.0:
                mapping.pop(name, None)
            else:
                mapping[name] = (gain, offset)
        names = {field.name for field in fields}
        mapping = {name: pair for name, pair in mapping.items() if name in names}
        if mapping:
            candidate["rtt"] = mapping
        else:
            candidate.pop("rtt", None)
        try:
            save_settings(self.settings_path, self.channels, self.firmware_path,
                          settings, self._firmware_stamp, self.theme_key,
                          self.skip_delete_confirm, self.buffer_rows, self._current_clock_text(),
                          self.archive_overflow, trigger=self.trigger_settings,
                          channel_scales=candidate)
        except OSError as exc:
            messagebox.showerror("无法保存 RTT 字段", str(exc), parent=parent or self.root)
            return False
        self.channel_scales = candidate
        self.rtt_fields = list(fields)
        self.settings_error = ""
        return True

    def _save_rtt_fields(self, fields, window, *, scale_rename=None, scale_update=None):
        if not self._apply_rtt_fields(fields, window, scale_rename=scale_rename,
                                      scale_update=scale_update):
            return False
        window.destroy()
        self._sync_controls()
        return True

    def _apply_matched_structure(self, structure, window=None):
        if not self._apply_rtt_fields(structure.fields, window or self.root):
            return False
        if window is not None:
            window.destroy()
        self._sync_controls()
        self.detail.set(f"已从固件结构体 {structure.name} 匹配 {len(structure.fields)} 个 RTT 字段。")
        self.root.after_idle(lambda: self.channel_canvas.yview_moveto(1))
        return True

    def match_rtt_fields(self):
        if self.sampling is not None or self.reading_device or self.scanning or self.closing:
            return
        path = self.firmware_path
        if path is None:
            chosen = filedialog.askopenfilename(
                parent=self.root, title="选择固件符号文件",
                filetypes=[("Arm ELF / AXF", "*.elf *.axf *.out"), ("全部文件", "*")])
            if not chosen:
                return
            path = Path(chosen)
            try:
                stamp = firmware_stamp(path)
                if stamp is None:
                    raise OSError(f"无法读取固件文件：{path}")
                scan = load_frame_structures(path)
            except Exception as exc:
                messagebox.showerror("无法匹配 RTT 字段", f"{path}\n{exc}", parent=self.root)
                return
            # 仅用于 RTT 的固件不强制包含可采样 RAM 变量，但仍保存路径供自动查找控制块地址。
            try:
                symbols = load_symbols(path)
            except Exception as exc:
                self.firmware_path = path
                self._firmware_stamp = stamp
                self._firmware_notice = f"已选择固件 {path.name}，变量通道未同步：{exc}"
                try:
                    save_settings(self.settings_path, self.channels, path,
                                  self._current_rtt_settings(), stamp, self.theme_key,
                                  self.skip_delete_confirm, self.buffer_rows, self._current_clock_text(),
                          self.archive_overflow)
                except OSError as save_exc:
                    messagebox.showerror("无法保存固件设置", str(save_exc), parent=self.root)
                    return
                self._sync_controls()
            else:
                result = self._apply_firmware_sync(path, stamp, symbols)
                self._sync_controls()
                if self._firmware_notice:
                    self.detail.set(self._firmware_notice)
                if result.invalid:
                    self._show_firmware_warning()
        else:
            try:
                scan = load_frame_structures(path)
            except Exception as exc:
                messagebox.showerror("无法匹配 RTT 字段", f"{path}\n{exc}", parent=self.root)
                return
        if not scan.structures:
            message = ("未在当前固件的 DWARF 调试信息中找到可用帧结构体。\n\n"
                       "结构体需满足：字段为受支持的标量类型（u8/i8/u16/i16/u32/i32/f32）、"
                       "字段数 1–16、成员之间和末尾均无对齐填充（建议使用 #pragma pack(1)），"
                       "且不含数组、位域或嵌套结构体。也可以继续使用「添加字段」手动配置。")
            if scan.rejected:
                details = "\n".join(f"· {name}：{reason}" for name, reason in scan.rejected[:6])
                if len(scan.rejected) > 6:
                    details += f"\n· …另有 {len(scan.rejected) - 6} 个"
                message += f"\n\n已跳过的相似结构体：\n{details}"
            messagebox.showinfo("RTT 字段匹配", message, parent=self.root)
            return
        current = tuple(self.rtt_fields)
        if len(scan.structures) == 1 and (not current or scan.structures[0].fields == current):
            self._apply_matched_structure(scan.structures[0])
            return
        self._select_frame_structure(scan.structures, path)

    def _select_frame_structure(self, structures, path):
        current = tuple(self.rtt_fields)
        current_names = tuple(field.name for field in current)
        current_size = sum(FORMATS[field.kind].size for field in current)

        def rank(index):
            structure = structures[index]
            names = tuple(field.name for field in structure.fields)
            return (structure.fields == current,
                    names == current_names,
                    structure.size == current_size,
                    bool(current) and names[:len(current)] == current_names,
                    -index)

        best = max(range(len(structures)), key=rank)
        previews = [", ".join(f"{field.name} [{field.kind}]" for field in structure.fields)
                    for structure in structures]
        window = self._dialog("从固件匹配 RTT 字段", 560, 400)
        label(window, f"固件 {path.name} 中找到 {len(structures)} 个可用帧结构体，"
                      "选择后替换当前 RTT 帧字段：", 9, "muted", anchor="w",
              justify="left", wraplength=520).pack(fill="x", padx=16, pady=(12, 6))
        search_frame = themed_frame(window, self.theme, "card")
        search_frame.pack(fill="x", padx=16, pady=(0, 6))
        search_var = tk.StringVar()
        search_entry = ttk.Entry(search_frame, textvariable=search_var, font=(FONT, 9))
        search_entry.pack(fill="x")
        search_hint = theme_widget(
            tk.Label(search_frame, text="搜索结构体名称或字段…", font=(FONT, 9), anchor="w"),
            self.theme, background="input_bg", foreground="muted")
        search_hint.place(x=9, rely=0.5, anchor="w")
        search_focused = False

        def update_hint():
            show = not search_focused and not search_var.get()
            if show:
                search_hint.place(x=9, rely=0.5, anchor="w")
                search_hint.lift()
            else:
                search_hint.place_forget()

        def search_focus_in(_event=None):
            nonlocal search_focused
            search_focused = True
            update_hint()

        def search_focus_out(_event=None):
            nonlocal search_focused
            search_focused = False
            update_hint()

        def focus_search(_event=None):
            search_entry.focus_set()
            return "break"

        search_hint.bind("<Button-1>", focus_search)
        search_entry.bind("<FocusIn>", search_focus_in)
        search_entry.bind("<FocusOut>", search_focus_out)
        search_entry.bind("<Control-a>", lambda _event: (search_entry.select_range(0, "end"),
                                                         search_entry.icursor("end"), "break")[-1])
        search_entry.bind("<Control-A>", lambda _event: (search_entry.select_range(0, "end"),
                                                         search_entry.icursor("end"), "break")[-1])
        tree_frame = themed_frame(window, self.theme, "card")
        tree_frame.pack(fill="both", expand=True, padx=16)
        tree = ttk.Treeview(tree_frame, columns=("size", "fields"), show="tree headings",
                            selectmode="browse", height=8)
        for key, text, width, stretch in (("#0", "结构体", 145, False),
                                          ("size", "字节", 52, False),
                                          ("fields", "字段（帧内顺序）", 300, True)):
            tree.heading(key, text=text)
            tree.column(key, width=width, stretch=stretch, anchor="w" if key != "size" else "center")
        scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        bar = themed_frame(window, self.theme, "card")
        bar.pack(fill="x", padx=16, pady=10)

        def selected_structure():
            selection = tree.selection()
            return structures[int(selection[0])] if selection else None

        def apply(_event=None):
            structure = selected_structure()
            if structure is not None:
                self._apply_matched_structure(structure, window)
            return "break"

        def update_state(_event=None):
            apply_button.configure(state="normal" if selected_structure() is not None else "disabled")

        def refresh_filter(*_args):
            update_hint()
            query = search_var.get().strip().casefold()
            selection = tree.selection()
            previous = selection[0] if selection else None
            tree.delete(*tree.get_children())
            visible = []
            for i, structure in enumerate(structures):
                if query and query not in structure.name.casefold() \
                        and query not in previews[i].casefold():
                    continue
                tree.insert("", "end", iid=str(i), text=structure.name,
                            values=(structure.size, previews[i]))
                visible.append(str(i))
            if visible:
                if previous in visible:
                    target = previous
                elif str(best) in visible:
                    target = str(best)
                else:
                    target = visible[0]
                tree.selection_set(target)
                tree.focus(target)
                tree.see(target)
            update_state()

        def clear_search_or_close(_event=None):
            if search_var.get():
                search_var.set("")
                return "break"
            window.destroy()
            return "break"

        def double_click(event):
            item = tree.identify_row(event.y)
            if item:
                tree.selection_set(item)
                apply()
                return "break"
            return None

        apply_button = RoundedButton(bar, text="应用", style="Primary.TButton", theme=self.theme,
                                     takefocus=0, command=apply)
        apply_button.pack(side="right")
        RoundedButton(bar, text="取消", theme=self.theme, takefocus=0,
                      command=window.destroy).pack(side="left")
        search_var.trace_add("write", refresh_filter)
        tree.bind("<<TreeviewSelect>>", update_state)
        tree.bind("<Double-Button-1>", double_click)
        window.bind("<Return>", apply)
        window.bind("<Escape>", clear_search_or_close)
        refresh_filter()
        search_entry.focus_set()

    def edit_rtt_field(self, *, index=None):
        if self.sampling is not None or self.reading_device or self.scanning or self.closing:
            return
        if index is None and len(self.rtt_fields) >= MAX_RTT_FIELDS:
            return
        original = self.rtt_fields[index] if index is not None else None
        window = self._dialog("编辑 RTT 字段" if original else "添加 RTT 字段",
                              400, 370 if original else 245)
        defaults = (original.name if original else "", original.kind if original else "f32")
        fields = [tk.StringVar(value=value) for value in defaults]
        kinds = tuple(FORMATS)
        for i, title in enumerate(("字段名称", "数据类型")):
            label(window, title, 9, "muted", anchor="w").pack(fill="x", padx=16, pady=(8, 2))
            field = (ttk.Entry(window, textvariable=fields[i], font=(FONT, 10)) if i == 0 else
                     ttk.Combobox(window, textvariable=fields[i], values=kinds,
                                  state="readonly", font=(FONT, 10)))
            field.pack(fill="x", padx=16)
            if i == 0:
                field.focus_set()
        label(window, "字段顺序从上到下即帧内字节顺序；RTT 不使用 RAM 地址。", 8, "muted",
              anchor="w", justify="left").pack(fill="x", padx=16, pady=(8, 0))
        gain_var = offset_var = None
        if original:
            gain_var, offset_var = self._scale_editor(window, "rtt", original.name)
        bar = themed_frame(window, self.theme, "card")
        bar.pack(fill="x", padx=16, pady=10)

        def save():
            try:
                field = RTTField(fields[0].get().strip(), fields[1].get())
                if any(item.name == field.name for i, item in enumerate(self.rtt_fields) if i != index):
                    raise ValueError("字段名称已存在。")
            except ValueError as exc:
                messagebox.showerror("RTT 字段设置", str(exc), parent=window)
                return
            scale_update = None
            if original:
                scale = self._read_scale_inputs(gain_var, offset_var, window)
                if scale is None:
                    return
                scale_update = (field.name, scale[0], scale[1])
            updated = self.rtt_fields.copy()
            rename = None
            if index is None:
                updated.append(field)
            else:
                updated[index] = field
                if original.name != field.name:
                    rename = (original.name, field.name)
            if (self._save_rtt_fields(updated, window, scale_rename=rename,
                                      scale_update=scale_update) and index is None):
                self.root.after_idle(lambda: self.channel_canvas.yview_moveto(1))

        def remove():
            updated = self.rtt_fields.copy()
            del updated[index]
            self._save_rtt_fields(updated, window)

        def move(delta):
            target = index + delta
            if not 0 <= target < len(self.rtt_fields):
                return
            updated = self.rtt_fields.copy()
            updated[index], updated[target] = updated[target], updated[index]
            self._save_rtt_fields(updated, window)

        RoundedButton(bar, text="保存", style="Primary.TButton", theme=self.theme,
                      takefocus=0, command=save).pack(side="right")
        if original is not None:
            RoundedButton(bar, text="下移", theme=self.theme, takefocus=0, command=lambda: move(1),
                          state="normal" if index < len(self.rtt_fields) - 1 else "disabled").pack(
                side="left", padx=(0, 4))
            RoundedButton(bar, text="上移", theme=self.theme, takefocus=0, command=lambda: move(-1),
                          state="normal" if index > 0 else "disabled").pack(side="left", padx=(0, 4))
            RoundedButton(bar, text="移除字段", theme=self.theme, takefocus=0,
                          command=remove).pack(side="left", padx=(0, 4))
        window.bind("<Return>", lambda _event: save())

    def open_trigger_dialog(self):
        if self.sampling is not None or self.reading_device or self.scanning or self.closing:
            return
        names = [channel.name for channel in self._display_channels()]
        current = self.trigger_settings
        window = self._dialog("简单触发", 390, 370)
        content = themed_frame(window, self.theme, "card")
        content.pack(fill="both", expand=True, padx=18, pady=14)
        enabled_var = tk.BooleanVar(value=current.enabled)
        ttk.Checkbutton(content, text="启用触发", variable=enabled_var,
                        style="Settings.TCheckbutton", takefocus=0).pack(anchor="w")
        label(content, "单次边沿触发：满足条件后自动停止采样，并保留触发前后的缓冲数据。",
              9, "muted", anchor="w", justify="left", wraplength=340).pack(fill="x", pady=(4, 10))
        label(content, "触发通道", 9, "muted", anchor="w").pack(fill="x", pady=(0, 2))
        channel_var = tk.StringVar(
            value=current.channel if current.channel in names else (names[0] if names else ""))
        channel_combo = ttk.Combobox(content, textvariable=channel_var, values=names,
                                     state="readonly" if names else "normal", font=(FONT, 10))
        channel_combo.pack(fill="x", pady=(0, 8))
        label(content, "边沿", 9, "muted", anchor="w").pack(fill="x", pady=(0, 2))
        edge_labels = tuple(TRIGGER_EDGE_LABELS[edge] for edge in TRIGGER_EDGES)
        edge_var = tk.StringVar(value=TRIGGER_EDGE_LABELS.get(current.edge, edge_labels[0]))
        edge_combo = ttk.Combobox(content, textvariable=edge_var, values=edge_labels,
                                  state="readonly", font=(FONT, 10))
        edge_combo.pack(fill="x", pady=(0, 8))
        label(content, "阈值", 9, "muted", anchor="w").pack(fill="x", pady=(0, 2))
        threshold_var = tk.StringVar(value=f"{current.threshold:g}")
        threshold_entry = ttk.Entry(content, textvariable=threshold_var, font=(FONT, 10))
        threshold_entry.pack(fill="x")
        bar = themed_frame(window, self.theme, "card")
        bar.pack(fill="x", padx=18, pady=(0, 14), side="bottom")

        def save():
            name = channel_var.get().strip()
            if enabled_var.get() and name not in names:
                messagebox.showerror("触发设置", "启用触发前请从当前采样列表选择触发通道。", parent=window)
                return
            try:
                threshold = float(threshold_var.get().strip())
            except ValueError:
                messagebox.showerror("触发设置", "触发阈值必须是有限数值。", parent=window)
                return
            if not isfinite(threshold):
                messagebox.showerror("触发设置", "触发阈值必须是有限数值。", parent=window)
                return
            edge = next(key for key, text in TRIGGER_EDGE_LABELS.items() if text == edge_var.get())
            settings = TriggerSettings(bool(enabled_var.get()), name, edge, threshold)
            if not self._persist_display_settings(trigger=settings,
                                                   channel_scales=self.channel_scales,
                                                   parent=window, error_title="无法保存触发设置"):
                return
            self.trigger_settings = settings
            window.destroy()
            self._sync_trigger_button()
            if settings.enabled:
                self.detail.set(self._trigger_summary(settings, prefix="触发已启用"))
            else:
                self.detail.set("触发已关闭。")

        RoundedButton(bar, text="保存", style="Primary.TButton", theme=self.theme,
                      takefocus=0, command=save).pack(side="right")
        window.bind("<Return>", lambda _event: save())
        threshold_entry.focus_set()
        threshold_entry.selection_range(0, "end")

    def _sync_trigger_button(self):
        if not hasattr(self, "trigger_button"):
            return
        try:
            self.trigger_button.configure(
                style="Selected.TButton" if self.trigger_settings.enabled else "TButton")
        except tk.TclError:
            pass

    @staticmethod
    def _trigger_summary(settings, *, prefix=""):
        edge = TRIGGER_EDGE_LABELS.get(settings.edge, settings.edge)
        text = f"通道 {settings.channel or '未选择'} · {edge} {settings.threshold:g}"
        return f"{prefix} · {text}" if prefix else text

    @staticmethod
    def _trigger_detail(event, *, prefix):
        edge = TRIGGER_EDGE_LABELS.get(event.edge, event.edge)
        return (f"{prefix} · 通道 {event.channel_name} {edge} {event.threshold:g}"
                f" · 样本 {event.sequence:,} · {short_time(event.time_us)}"
                f" · 值 {display_value(event.value, precision=9)}")

    def choose_firmware(self):
        if self.sampling is not None or self.reading_device or self.scanning or self.closing:
            return
        path = self.firmware_path
        chosen = filedialog.askopenfilename(parent=self.root, title="选择固件符号文件",
                                            initialdir=str(path.parent) if path else None,
                                            filetypes=[("Arm ELF / AXF", "*.elf *.axf *.out"), ("全部文件", "*")])
        if not chosen:
            return
        path = Path(chosen)
        try:
            stamp, symbols = self._firmware_symbols(path)
        except Exception as exc:
            messagebox.showerror("无法导入固件", f"{path}\n{exc}", parent=self.root)
            return
        if path != self.firmware_path or stamp != self._firmware_stamp:
            result = self._apply_firmware_sync(path, stamp, symbols)
            self._sync_controls()
            if self._firmware_notice:
                self.detail.set(self._firmware_notice)
            if result.invalid:
                self._show_firmware_warning()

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
        label(window, "按名称或结构体成员路径查找 RAM 变量", 9, "muted", anchor="w").pack(
            fill="x", padx=15, pady=(10, 2))
        search = tk.StringVar()
        entry = ttk.Entry(window, textvariable=search, font=(FONT, 10))
        entry.pack(fill="x", padx=15)
        tree_frame = themed_frame(window, self.theme, "card")
        tree_frame.pack(fill="both", expand=True, padx=15, pady=8)
        # 树列显示折叠层级，其他列保留成员的地址、类型与宽度。
        tree = ttk.Treeview(tree_frame, columns=("address", "kind", "size"), show="tree headings", selectmode="browse")
        for key, name, width in (("#0", "变量／成员", 320), ("address", "地址", 125),
                                 ("kind", "采样类型", 82), ("size", "字节", 56)):
            tree.heading(key, text=name)
            tree.column(key, width=width, stretch=key == "#0")
        tree.tag_configure("group", font=(FONT, 9, "bold"))
        scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        note = label(window, size=9, color="muted")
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
        add_button = RoundedButton(window, text="添加选中变量", style="Primary.TButton",
                                   theme=self.theme, takefocus=0,
                                   command=lambda: add_variable(selected_item()))
        add_button.pack(side="right", padx=15, pady=(0, 10))
        populate()
        entry.focus_set()

    def _rtt_enabled(self) -> bool:
        return self.mode.get() == RTT_MODE

    def _apply_rtt_visibility(self):
        rtt_enabled = self._rtt_enabled()
        if hasattr(self, "connection_title"):
            self.connection_title.configure(text="RTT 设置" if rtt_enabled else "采样设置")
        if rtt_enabled:
            self.variable_fields.grid_remove()
            self.rtt_frame.grid()
        else:
            self.rtt_frame.grid_remove()
            self.variable_fields.grid()
        if hasattr(self, "variable_actions"):
            self.channel_title.configure(text="RTT 帧字段" if rtt_enabled else "通道")
            if rtt_enabled:
                self.variable_actions.grid_remove()
                self.rtt_actions.grid()
            else:
                self.rtt_actions.grid_remove()
                self.variable_actions.grid()

    def _blur_inputs_on_click(self, event):
        # 只有点击输入类控件本身才保留焦点，其余区域把焦点还给顶层窗口。
        if not isinstance(event.widget, (tk.Entry, ttk.Entry, tk.Listbox, ttk.Treeview)):
            self.root.focus_set()

    @staticmethod
    def _clear_combo_selection(event):
        # SelectEntry 会把下拉项整段设为选中，焦点还在控件上时显示为深色文本高亮。
        event.widget.selection_clear()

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
        return RTTSettings(self._rtt_enabled(), address, channel, tuple(self.rtt_fields))

    def _clock_changed(self, _event=None):
        self._persist_rtt_settings()

    def _current_clock_text(self):
        # 输入无效时保留上次已保存的有效档位，避免一次误输入清掉时钟配置。
        clock = self.clock.get().strip()
        try:
            mhz = float(clock)
            if not SWD_CLOCK_MIN_MHZ <= mhz <= SWD_CLOCK_MAX_MHZ:
                raise ValueError
            return clock
        except ValueError:
            return load_swd_clock(self.settings_path)

    def _persist_display_settings(self, *, trigger, channel_scales, parent=None,
                                  error_title="无法保存设置"):
        try:
            save_settings(self.settings_path, self.channels, self.firmware_path,
                          self._current_rtt_settings(), self._firmware_stamp, self.theme_key,
                          self.skip_delete_confirm, self.buffer_rows, self._current_clock_text(),
                          self.archive_overflow, trigger=trigger, channel_scales=channel_scales)
            return True
        except OSError as exc:
            if parent is not None:
                messagebox.showerror(error_title, str(exc), parent=parent)
            return False

    def _persist_rtt_settings(self):
        self._persist_display_settings(trigger=self.trigger_settings,
                                       channel_scales=self.channel_scales)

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
        if (self.sampling is not None or self.scanning or self.reading_device
                or self._resetting or self.closing):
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
            channels = tuple(self.rtt_fields)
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
            channels = tuple(self.channels)
        selected = self._selected_probe()
        if not channels or not selected:
            return
        trigger = None
        if self.trigger_settings.enabled:
            names = [channel.name for channel in channels]
            setting = self.trigger_settings
            if setting.channel not in names:
                messagebox.showerror(
                    "触发设置",
                    f"触发通道「{setting.channel or '未选择'}」不在当前采样列表中，"
                    "请重新设置触发或关闭触发。", parent=self.root)
                return
            try:
                trigger = EdgeTrigger(TriggerConfig(names.index(setting.channel), setting.edge,
                                                    setting.threshold, setting.channel))
            except ValueError as exc:
                messagebox.showerror("触发设置", str(exc), parent=self.root)
                return
        # 采集来源写入 CSV，后端与序列号共同关联本次采集和设备详情；RTT 在来源后加 -rtt。
        source = f"{selected.backend}-rtt" if rtt else selected.backend
        capture = Capture(channels, rate, source, maxlen=self.buffer_rows,
                          archive_dir=CAPTURE_DIR if self.archive_overflow else None)
        self._persist_rtt_settings()
        self._trigger_event = None
        try:
            sampler = SamplingProcess(selected, clock_hz, capture, self.messages, rtt, trigger=trigger)
            sampler.start()
        except Exception as exc:
            self.status.set("采样异常")
            self.detail.set(f"启动采样进程失败 · {str(exc) or type(exc).__name__}")
            return
        self.sampling = sampler
        self.paused = False
        self._sampling_link = (selected.key, clock_hz)
        self.status.set("正在连接")
        detail = "正在通过 SWD 附加到目标并定位 RTT 控制块。" if rtt else "正在通过 SWD 附加到目标。"
        if trigger is not None:
            detail += f"  {self._trigger_summary(self.trigger_settings, prefix='触发已布防')}。"
        self.detail.set(detail)
        self._sync_controls()

    def _toggle_sampling(self):
        if self.sampling is None:
            self.start()
        else:
            self.stop()

    def _toggle_pause(self):
        if self.paused:
            self.resume()
        else:
            self.pause()

    def _flush_archive(self, *, final=False):
        capture = self.capture
        if capture is None or not capture.archive_enabled:
            return ""
        capture.archive_flush(final=final)
        if capture.archive_error:
            return f"自动保存 CSV 失败：{capture.archive_error}"
        path = capture.archive_path
        if path is None:
            return ""
        self._refresh_history_files()
        return f"已自动保存至 {path.name}"

    def _flush_archive_on_pause(self):
        if self.paused and self.sampling is not None and not self.closing:
            note = self._flush_archive()
            if note:
                self.detail.set(
                    f"采样已暂停，点击「继续」恢复；点击「停止」结束本次采样。  {note}")

    def pause(self):
        if self.sampling is None or self.sampling.stopping or self.paused:
            return
        self.paused = True
        self.sampling.request_pause()
        self.status.set("已暂停")
        note = self._flush_archive()
        detail = "采样已暂停，点击「继续」恢复；点击「停止」结束本次采样。"
        self.detail.set(f"{detail}  {note}" if note else detail)
        self._sync_controls()
        # 暂停时子进程会送出最后一批样本，稍后再绘制一帧使其显示。
        self.root.after(40, self._request_frame)
        # 子进程最后一批样本到达后再补写一次尚未转存的行。
        self.root.after(80, self._flush_archive_on_pause)

    def resume(self):
        if self.sampling is None or self.sampling.stopping or not self.paused:
            return
        self.paused = False
        self.sampling.request_resume()
        self.status.set("正在采样")
        self.detail.set("采样时间来自主机单调时钟。")
        self._sync_controls()
        self._request_frame()

    def stop(self):
        if self.sampling is not None:
            self.paused = False
            self.sampling.request_stop()
            self.status.set("正在停止")
            self.detail.set("等待探针断开并接收最后一批样本。")
            self._sync_controls()

    def close(self):
        self.closing = True
        self._hide_name_tooltip()
        if self._history_load_cancel is not None:
            self._history_load_cancel.set()
        self._persist_rtt_settings()
        if self.reading_device or self._resetting:
            # 详情／复位线程在关闭 SWD／USB 后才会送回结果，等待现有轮询完成关闭。
            self._sync_controls()
            return
        if self.sampling is None:
            if self._exporting:
                # 等待后台 CSV 写入完成，避免退出时留下不完整文件。
                self.root.after(50, self.close)
                return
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
                if event == "probes":
                    self.probes, errors, self._clock_options = data
                else:
                    self.probes, errors, self._clock_options = [], [data], {}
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
            elif event == "reset_done":
                error, method = data
                note = self._reset_note
                self._reset_note = ""
                self._resetting = False
                if self.closing:
                    self.close()
                    return
                if error:
                    self.status.set("复位失败")
                    detail = f"目标复位失败 · {error}"
                else:
                    self.status.set("已复位")
                    detail = f"目标已复位 · {method}"
                    self.device_info = None
                self.detail.set(f"{detail}  {note}" if note else detail)
                if not error:
                    self._refresh_device_tab()
            elif event == "history_started":
                token, path, capture, add_extra = data
                if token != self._history_load_token or self.closing:
                    continue
                # 先显示已解析的首批数据，剩余部分继续在后台静默加载。
                self._apply_history_capture(path, capture)
                self.history_metrics.configure(text=f"{path.name}  ·  正在加载…")
                continue
            elif event == "history_loaded":
                token, path, capture, error, add_extra = data
                if token != self._history_load_token or self.closing:
                    continue
                self._history_loading_path = None
                self._history_load_cancel = None
                if error is not None:
                    if capture is not None and self.history_capture is capture:
                        self._update_history_metrics()
                    else:
                        self._refresh_history_files()
                    messagebox.showerror("无法打开 CSV", f"{path}\n{error}", parent=self.root)
                elif capture is not None and self.history_capture is capture:
                    # 渐进加载已完成，保留当前视图并补齐统计、样本表与进度条范围。
                    if (add_extra and path.parent != CAPTURE_DIR.resolve()
                            and path not in self._extra_csvs):
                        self._extra_csvs.append(path)
                    self._update_history_metrics()
                    self._refresh_history_samples()
                    if add_extra:
                        self._refresh_history_files(select=path)
                    self._request_frame()
                else:
                    if (add_extra and path.parent != CAPTURE_DIR.resolve()
                            and path not in self._extra_csvs):
                        self._extra_csvs.append(path)
                    self._apply_history_capture(path, capture)
                    if add_extra:
                        self._refresh_history_files(select=path)
                continue
            elif event == "export_done":
                token, capture, path, error = data
                if token != self._export_token:
                    continue
                self._exporting = False
                if error is not None:
                    if self.closing:
                        self.detail.set(f"保存失败 · {error}")
                    else:
                        messagebox.showerror("保存失败", error, parent=self.root)
                else:
                    if capture is self.capture:
                        self._capture_path = path
                    if path.parent != CAPTURE_DIR.resolve() and path not in self._extra_csvs:
                        self._extra_csvs.append(path)
                    self.detail.set(f"已保存 {path.name}")
                    self._refresh_history_files()
                self._refresh_samples()
            elif event == "capture":
                self.capture = data
                self._capture_path = None
                # 子进程确认连接后再把实际采样记录关联到本次探针与时钟。
                self._capture_link = self._sampling_link
                self.timeline.set_capture(data)
                self._table_columns(data.channels)
                if not self.sampling.stopping:
                    self._begin_frame_timer_resolution()
                    if self.paused:
                        self.status.set("已暂停")
                        self.detail.set("采样已暂停，点击「继续」恢复；点击「停止」结束本次采样。")
                    else:
                        self.status.set("正在采样")
                        detail = "采样时间来自主机单调时钟。"
                        if self.trigger_settings.enabled:
                            detail += f"  {self._trigger_summary(self.trigger_settings)}，满足后自动停止。"
                        self.detail.set(detail)
            elif event == "triggered":
                self._trigger_event = data
                if self.sampling is not None and not self.sampling.stopping:
                    self.sampling.request_stop()
                self.status.set("已触发")
                self.detail.set(self._trigger_detail(
                    data, prefix="已触发，正在停止并接收最后一批样本"))
                self._sync_controls()
            elif event == "stopped":
                self._end_frame_timer_resolution()
                # 接收线程已处理末批并回收子进程，才允许再次启动或关闭窗口。
                self.sampling = None
                self.paused = False
                self._sampling_link = None
                archive_note = self._flush_archive(final=True)
                pending_reset = self._pending_reset
                self._pending_reset = None
                trigger_event = self._trigger_event
                self._trigger_event = None
                if self.closing:
                    self.close()
                    return
                if pending_reset is not None:
                    note = archive_note or (f"采样异常 · {data}" if data else "")
                    self._start_reset(*pending_reset, note=note)
                elif trigger_event is not None and not data:
                    self.status.set("已触发")
                    detail = self._trigger_detail(trigger_event, prefix="触发停止")
                    self.detail.set(f"{detail}  {archive_note}" if archive_note else detail)
                    capture = self.capture
                    if capture is not None:
                        bounds = capture.bounds()
                        if bounds and bounds[0] <= trigger_event.time_us <= bounds[1]:
                            sample = capture.nearest(trigger_event.time_us, bounds[0], bounds[1])
                            if sample is not None and sample.sequence == trigger_event.sequence:
                                self.timeline.select(sample)
                    self._refresh_device_tab()
                else:
                    self.status.set("采样异常" if data else "已停止")
                    detail = f"采样异常 · {data}" if data else "采样已停止，可查看或导出已保留样本。"
                    self.detail.set(f"{detail}  {archive_note}" if archive_note else detail)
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
        columns = ("seq", "time", *(f"ch{i}" for i in range(len(channels))))
        headings = ("序号", "时间 (µs)", *(ch.name for ch in channels))
        self.table.configure(columns=columns)
        for key, name, width in zip(columns, headings, (66, 104, *([115] * len(channels)))):
            self.table.heading(key, text=name, anchor="w")
            # 关闭自动拉伸，手动拖动表头调整后的列宽不会被布局事件弹回。
            self.table.column(key, width=width, minwidth=40, stretch=False, anchor="w")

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
        if (self.sampling is not None and not self.sampling.stopping
                and not self.paused and self.timeline.follow):
            self._schedule_frame(live=True)

    def _sample_tick(self):
        self._sample_timer = None
        self._refresh_samples()
        if self._page.get() == "device" and not self.paused:
            self._refresh_device_metrics()
        if self.sampling is not None and not self.paused:
            # 低频更新历史边界，也在时钟投递失败后恢复 Tk 定时绘制。
            self._request_frame()
        self._sample_timer = self.root.after(250, self._sample_tick)

    def _refresh_chart_header(self):
        index = TIMEBASE_US.index(self.timeline.timebase_us)
        if self.timebase_combo.current() != index:
            self.timebase_combo.current(index)
        # 小窗口优先保留时基和按钮，标题旁使用较短的快捷键说明。
        help_text = CHART_HELP if self.chart_note.winfo_width() >= self._chart_help_width else CHART_SHORT_HELP
        note = _cursor_note(self.timeline.selected, self.timeline.selected_b, help_text)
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
        export_state = "normal" if length and not self._exporting else "disabled"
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
                self.table.insert("", "end", iid=ident, values=(
                    row.sequence, row.time_us, *(display_value(value) for value in row.values)))
            if selected and str(selected.sequence) in self._table_rows:
                self.table.selection_set(str(selected.sequence))
        stats = capture.stats()
        # 自由运行的漏点由实际间隔推算，在汇总处标出统计口径；RTT 由目标写入节奏决定。
        missed_label = "漏点" if capture.source.endswith("-rtt") else ("估算漏点" if capture.rate_hz is None else "漏点")
        self.metrics.configure(text=f"{stats.count:,} 行  ·  {stats.hz:.1f} Hz  ·  {missed_label} {stats.missed:,}  ·  "
                                    f"读失败 {stats.read_errors:,}  ·  覆盖 {stats.overwritten:,}")

    def save_csv(self):
        capture = self.capture
        if not capture or not capture.bounds() or self._exporting:
            return
        # 保存总是按来源与时间戳命名写入 captures 目录，不覆盖其他文件。
        now = datetime.now()
        path = CAPTURE_DIR / capture_filename(capture.source, now)
        index = 1
        while path.exists():
            path = CAPTURE_DIR / capture_filename(capture.source, now, index)
            index += 1
        self._write_csv(capture, path.resolve())

    def save_csv_as(self):
        capture = self.capture
        if not capture or not capture.bounds() or self._exporting:
            return
        try:
            CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        initialdir = str(self._capture_path.parent) if self._capture_path else str(CAPTURE_DIR)
        initialfile = (self._capture_path.name if self._capture_path
                       else capture_filename(capture.source))
        chosen = filedialog.asksaveasfilename(
            parent=self.root, title="另存采样数据", defaultextension=".csv",
            initialdir=initialdir, initialfile=initialfile, filetypes=[("CSV", "*.csv")])
        if chosen:
            self._write_csv(capture, Path(chosen).resolve())

    def _write_csv(self, capture, path):
        if self._exporting:
            return False
        self._exporting = True
        self._export_token += 1
        token = self._export_token
        self.save_button.configure(state="disabled")
        self.save_as_button.configure(state="disabled")
        self.detail.set(f"正在保存 {path.name}…")

        def write():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                capture.export(path)
                error = None
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            self.messages.put(("export_done", (token, capture, path, error)))

        try:
            threading.Thread(target=write, name="DAP Scope CSV 保存").start()
        except RuntimeError as exc:
            self._exporting = False
            self._refresh_samples()
            messagebox.showerror("保存失败", str(exc) or type(exc).__name__, parent=self.root)
            return False
        return True

    def _history_layout_ready(self) -> bool:
        return hasattr(self, "history_list")

    def _history_search_query(self):
        try:
            return self.history_search_var.get().strip().casefold()
        except (AttributeError, tk.TclError):
            return ""

    def _refresh_history_files(self, select=None):
        candidates = []
        if CAPTURE_DIR.is_dir():
            try:
                candidates = [path.resolve() for path in CAPTURE_DIR.glob("*.csv")]
            except OSError:
                candidates = []
        for path in self._extra_csvs:
            if path.is_file() and path not in candidates:
                candidates.append(path)

        def created_key(path):
            try:
                stat = path.stat()
                stamp = getattr(stat, "st_birthtime_ns", None) or stat.st_ctime_ns
            except OSError:
                stamp = 0
            return stamp, path.name.lower()

        # 严格按文件创建时间倒序排列，重命名不会改变历史数据的位置。
        all_files = sorted(candidates, key=created_key, reverse=True)
        query = self._history_search_query()
        files = ([path for path in all_files if query in path.name.casefold()]
                 if query else all_files)
        self._history_all_files = all_files
        self._history_files = files
        if not self._history_layout_ready():
            return
        self.history_list.delete(0, "end")
        for path in files:
            self.history_list.insert("end", path.name)
        target = select or self._history_loading_path or self._history_loaded_path
        if target is not None:
            try:
                index = files.index(target)
            except ValueError:
                index = -1
            if index >= 0:
                self.history_list.selection_set(index)
                self.history_list.see(index)
        self._sync_history_delete_button()
        if self._history_rename_entry is not None:
            try:
                rename_index = files.index(self._history_rename_path)
            except ValueError:
                self._history_rename_close()
            else:
                self._history_rename_index = rename_index
                self._history_rename_place()

    def _sync_history_delete_button(self):
        if not hasattr(self, "history_delete_button"):
            return
        picked = self.history_list.curselection() if self._history_layout_ready() else ()
        valid = any(index < len(self._history_files) for index in picked)
        self.history_delete_button.configure(state="normal" if valid else "disabled")

    def _history_selected(self, _event):
        self._sync_history_delete_button()
        picked = self.history_list.curselection()
        # 多选用于批量删除，不切换当前显示的曲线。
        if len(picked) != 1 or picked[0] >= len(self._history_files):
            return
        path = self._history_files[picked[0]]
        if path != self._history_loaded_path and path != self._history_loading_path:
            self._open_history_csv(path)

    def _history_double_click(self, event):
        index = self.history_list.nearest(event.y)
        if index < 0 or index >= len(self._history_files):
            return "break"
        bbox = self.history_list.bbox(index)
        if bbox is None or not bbox[1] <= event.y <= bbox[1] + bbox[3]:
            return "break"
        self._begin_history_rename(index)
        return "break"

    def _rename_history_csv(self, path):
        try:
            index = self._history_files.index(path)
        except ValueError:
            return
        self._begin_history_rename(index)

    def _begin_history_rename(self, index):
        if self._history_rename_entry is not None:
            return
        if not (0 <= index < len(self._history_files)):
            return
        path = self._history_files[index]
        self.history_list.selection_clear(0, "end")
        self.history_list.selection_set(index)
        self.history_list.activate(index)
        self.history_list.see(index)
        self._sync_history_delete_button()
        name_var = tk.StringVar(value=path.name)
        entry = tk.Entry(self._history_list_frame, font=(MONO_FONT, 9), relief="flat",
                         bd=0, highlightthickness=1)
        theme_widget(entry, self.theme, background="input_bg", foreground="ink",
                     selectbackground="select_bg", selectforeground="ink",
                     insertbackground="ink", highlightbackground="input_border",
                     highlightcolor="input_border")
        entry.configure(textvariable=name_var)
        entry.bind("<Return>", self._history_rename_return)
        entry.bind("<KP_Enter>", self._history_rename_return)
        entry.bind("<Escape>", self._history_rename_cancel)
        entry.bind("<FocusOut>", self._history_rename_focus_out)
        entry.bind("<Control-a>", self._history_rename_select_all)
        entry.bind("<Control-A>", self._history_rename_select_all)
        self._history_rename_entry = entry
        self._history_rename_var = name_var
        self._history_rename_path = path
        self._history_rename_index = index
        self._history_rename_place()
        entry.focus_set()
        # 与资源管理器一致：选中文件名主体，保留 .csv 扩展名不被整段替换。
        end = len(path.name) - 4 if path.name.lower().endswith(".csv") else len(path.name)
        entry.select_range(0, max(0, end))
        entry.icursor(max(0, end))

    def _history_rename_place(self):
        entry = self._history_rename_entry
        index = self._history_rename_index
        if entry is None or index is None:
            return
        try:
            bbox = self.history_list.bbox(index)
        except tk.TclError:
            return
        if bbox is None:
            return
        x = self.history_list.winfo_x() + bbox[0]
        y = self.history_list.winfo_y() + bbox[1]
        width = max(bbox[2], self.history_list.winfo_width() - 2)
        entry.place(x=x, y=y, width=width, height=bbox[3])
        entry.lift()

    def _history_rename_close(self):
        entry = self._history_rename_entry
        self._history_rename_entry = None
        self._history_rename_var = None
        self._history_rename_path = None
        self._history_rename_index = None
        if entry is not None:
            try:
                entry.destroy()
            except tk.TclError:
                pass

    def _history_rename_cancel(self, _event=None):
        if self._history_rename_entry is None:
            return "break"
        path = self._history_rename_path
        index = self._history_rename_index
        self._history_rename_close()
        if path is not None and index is not None and 0 <= index < len(self._history_files):
            self.history_list.selection_clear(0, "end")
            self.history_list.selection_set(index)
            self.history_list.activate(index)
            self._sync_history_delete_button()
        return "break"

    def _history_rename_select_all(self, _event=None):
        entry = self._history_rename_entry
        if entry is not None:
            entry.select_range(0, "end")
            entry.icursor("end")
        return "break"

    def _history_rename_return(self, _event=None):
        self._history_rename_finish(cancel_on_error=False)
        return "break"

    def _history_rename_focus_out(self, _event=None):
        if self._history_rename_entry is not None:
            self._history_rename_finish(cancel_on_error=True)

    def _history_rename_finish(self, *, cancel_on_error=False):
        entry = self._history_rename_entry
        path = self._history_rename_path
        if entry is None or path is None:
            return True
        raw = self._history_rename_var.get().strip()
        error = ""
        target = None
        if not raw:
            error = "文件名不能为空。"
        else:
            name = raw if raw.lower().endswith(".csv") else f"{raw}.csv"
            if (any(ch in name for ch in '<>:"/\\|?*') or any(ord(ch) < 32 for ch in name)
                    or name == ".csv" or name.endswith((".", " "))):
                error = "文件名包含无效字符。"
            else:
                target = path.with_name(name)
                if target != path and target.exists():
                    error = "同名文件已存在。"
        if error:
            if cancel_on_error:
                self._history_rename_close()
                self.detail.set(error)
                self._refresh_history_files(select=path)
                return False
            self.detail.set(error)
            entry.focus_set()
            return False
        self._history_rename_close()
        if target == path:
            self._refresh_history_files(select=path)
            return True
        if self._history_loading_path == path:
            self._cancel_history_load()
        try:
            path.rename(target)
        except OSError as exc:
            self.detail.set(f"重命名失败：{exc}")
            self._refresh_history_files(select=path)
            return False
        if path in self._extra_csvs:
            self._extra_csvs[self._extra_csvs.index(path)] = target
        if self._capture_path == path:
            self._capture_path = target
        if self._history_loaded_path == path:
            self._history_loaded_path = target
            self._update_history_metrics()
        if self._history_last_file == path:
            self._history_last_file = target
            self._persist_history_state()
        self._refresh_history_files(select=target)
        self.detail.set(f"已重命名为 {target.name}")
        return True

    def _history_list_scroll(self, *args):
        if self._history_rename_entry is not None:
            self._history_rename_finish(cancel_on_error=True)
        self.history_list.yview(*args)

    def _history_list_click(self, _event=None):
        if self._history_rename_entry is not None:
            self._history_rename_finish(cancel_on_error=True)

    def _history_list_configure(self, _event=None):
        if self._history_rename_entry is not None:
            self._history_rename_place()

    def _history_list_wheel(self, _event=None):
        if self._history_rename_entry is not None:
            return "break"

    def _history_key_delete(self, _event=None):
        if self._history_rename_entry is None:
            self._delete_history_csv()
        return "break"

    def _history_key_rename(self, _event=None):
        if self._history_rename_entry is not None:
            return "break"
        picked = self.history_list.curselection()
        if not picked:
            return "break"
        active = self.history_list.index("active")
        index = active if active in picked else picked[0]
        self._begin_history_rename(index)
        return "break"

    def _history_select_all(self, _event=None):
        count = self.history_list.size()
        if count:
            self.history_list.selection_set(0, count - 1)
            self.history_list.activate(0)
            self._sync_history_delete_button()
        return "break"

    def _history_search_changed(self, *_args):
        self._update_history_search_hint()
        if self._history_layout_ready():
            self._refresh_history_files()

    def _update_history_search_hint(self):
        if not hasattr(self, "history_search_hint"):
            return
        show = not self._history_search_focused and not self.history_search_var.get()
        if show:
            self.history_search_hint.place(x=9, rely=0.5, anchor="w")
            self.history_search_hint.lift()
        else:
            self.history_search_hint.place_forget()

    def _history_search_focus_in(self, _event=None):
        self._history_search_focused = True
        self._update_history_search_hint()

    def _history_search_focus_out(self, _event=None):
        self._history_search_focused = False
        self._update_history_search_hint()

    def _focus_history_search(self, _event=None):
        self.history_search_entry.focus_set()
        return "break"

    def _clear_history_search(self, _event=None):
        if self.history_search_var.get():
            self.history_search_var.set("")
        return "break"

    def _history_search_select_all(self, _event=None):
        self.history_search_entry.select_range(0, "end")
        self.history_search_entry.icursor("end")
        return "break"

    def _delete_history_csv(self):
        picked = self.history_list.curselection()
        paths = [self._history_files[index] for index in picked
                 if 0 <= index < len(self._history_files)]
        if not paths:
            return
        if not self.skip_delete_confirm:
            if len(paths) == 1:
                message = f"确定要删除以下历史数据吗？\n{paths[0]}\n\n此操作不可撤销。"
            else:
                shown = "\n".join(str(path) for path in paths[:8])
                if len(paths) > 8:
                    shown += f"\n… 共 {len(paths)} 个文件"
                message = f"确定要删除选中的 {len(paths)} 个历史数据吗？\n{shown}\n\n此操作不可撤销。"
            if not messagebox.askyesno("删除历史数据", message, parent=self.root):
                return
        if self._history_loading_path in paths:
            self._cancel_history_load()
        failures = []
        deleted = 0
        last_file_cleared = False
        for path in paths:
            try:
                path.unlink()
            except OSError as exc:
                failures.append(f"{path.name}：{exc}")
                continue
            deleted += 1
            if path in self._extra_csvs:
                self._extra_csvs.remove(path)
            if path == self._history_last_file:
                self._history_last_file = None
                last_file_cleared = True
            if path == self._history_loaded_path:
                self._clear_history_view()
        if last_file_cleared:
            self._persist_history_state()
        if failures:
            messagebox.showerror("删除失败", "\n".join(failures), parent=self.root)
        self._refresh_history_files()
        if len(paths) == 1 and not failures:
            self.detail.set(f"已删除 {paths[0].name}")
        elif failures:
            self.detail.set(f"已删除 {deleted} 个，{len(failures)} 个删除失败")
        else:
            self.detail.set(f"已删除 {deleted} 个历史数据")

    def _update_history_metrics(self):
        capture = self.history_capture
        path = self._history_loaded_path
        if capture is None or path is None:
            self.history_metrics.configure(text="")
            return
        stats = capture.stats()
        self.history_metrics.configure(
            text=f"{path.name}  ·  {stats.count:,} 行  ·  {len(capture.channels)} 通道")

    def _persist_history_state(self):
        try:
            save_settings(self.settings_path, self.channels, self.firmware_path,
                          self._current_rtt_settings(), self._firmware_stamp, self.theme_key,
                          self.skip_delete_confirm, self.buffer_rows, self._current_clock_text(),
                          self.archive_overflow,
                          history_last_file=self._history_last_file,
                          history_timebase_us=self.history_timebase_us)
        except OSError:
            pass

    def _remember_history_file(self, path):
        path = Path(path).resolve()
        if self._history_last_file == path:
            return
        self._history_last_file = path
        self._persist_history_state()

    def _history_timeline_changed(self):
        self._remember_history_timebase()
        self._request_frame()

    def _remember_history_timebase(self):
        current = self.history_timeline.timebase_us
        if current == self.history_timebase_us:
            return
        self.history_timebase_us = current
        self._persist_history_state()

    def _restore_history_last_file(self):
        if self.closing or self._history_restore_done:
            return
        self._history_restore_done = True
        path = self._history_last_file
        if path is None or self.history_capture is not None or self._history_loading_path is not None:
            return
        try:
            exists = path.is_file()
        except OSError:
            exists = False
        if not exists:
            self._history_last_file = None
            self._persist_history_state()
            if self._history_layout_ready():
                self._refresh_history_files()
            return
        self._open_history_csv(path, add_extra=True)
        if self._history_layout_ready():
            self._refresh_history_files(select=path)

    def _cancel_history_load(self):
        cancel = self._history_load_cancel
        self._history_load_cancel = None
        if cancel is not None:
            cancel.set()
        if self._history_loading_path is None:
            return
        self._history_load_token += 1
        self._history_loading_path = None
        self._update_history_metrics()

    def _clear_history_view(self):
        self.history_capture = None
        self._history_loaded_path = None
        self._rendered_history_cursor = None
        self.history_timeline.set_capture(None)
        self.history_timeline.fit_x(self.history_timebase_us)
        self._history_table_columns(())
        self._show_history_variables(())
        self.history_metrics.configure(text="")
        self._refresh_history_header()
        self._request_frame()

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
        self._open_history_csv(path, add_extra=True)

    def _open_history_csv(self, path, *, add_extra=False):
        if self.closing:
            return
        path = Path(path).resolve()
        # 大 CSV 在后台线程解析，完成后通过轮询队列回到主线程更新界面。
        previous_cancel = self._history_load_cancel
        if previous_cancel is not None:
            previous_cancel.set()
        cancel = threading.Event()
        self._history_load_cancel = cancel
        self._history_load_token += 1
        token = self._history_load_token
        self._history_loading_path = path
        self.history_metrics.configure(text=f"{path.name}  ·  正在加载…")

        started = False
        current_capture = None

        def progress(capture):
            nonlocal started, current_capture
            if cancel.is_set():
                return
            current_capture = capture
            if not started:
                started = True
                self.messages.put(("history_started", (token, path, capture, add_extra)))

        def load():
            nonlocal current_capture
            try:
                capture = load_csv(path, cancel=cancel, progress=progress)
                current_capture = capture
                error = None
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            self.messages.put(
                ("history_loaded", (token, path, current_capture, error, add_extra)))

        try:
            threading.Thread(target=load, name="DAP Scope CSV 加载", daemon=True).start()
        except RuntimeError as exc:
            self._cancel_history_load()
            self._refresh_history_files()
            messagebox.showerror("无法打开 CSV", f"{path}\n{exc}", parent=self.root)

    def _apply_history_capture(self, path, capture):
        self.history_capture = capture
        self._history_loaded_path = path
        self._remember_history_file(path)
        self._rendered_history_cursor = None
        self.history_timeline.set_capture(capture)
        self.history_timeline.fit_x(self.history_timebase_us)
        self._history_table_columns(capture.channels)
        self._show_history_variables(capture.channels)
        self._update_history_metrics()
        self._refresh_history_samples()
        self._request_frame()

    def _refresh_history_header(self):
        index = TIMEBASE_US.index(self.history_timeline.timebase_us)
        if self.history_timebase_combo.current() != index:
            self.history_timebase_combo.current(index)
        help_text = (CHART_HELP if self.history_note.winfo_width() >= self._history_help_width
                     else CHART_SHORT_HELP)
        note = _cursor_note(self.history_timeline.selected, self.history_timeline.selected_b, help_text)
        if self.history_note.cget("text") != note:
            self.history_note.configure(text=note)

    def _history_table_columns(self, channels):
        self.history_table.delete(*self.history_table.get_children())
        self._history_table_rows = {}
        self._history_table_key = None
        self._history_sample_start = None
        self._history_sample_view = (0, 0, 0)
        self.history_sample_scroll.set(0, 1)
        columns = ("seq", "time", *(f"ch{i}" for i in range(len(channels))))
        headings = ("序号", "时间 (µs)", *(ch.name for ch in channels))
        self.history_table.configure(columns=columns)
        for key, name, width in zip(columns, headings, (66, 104, *([115] * len(channels)))):
            self.history_table.heading(key, text=name, anchor="w")
            self.history_table.column(key, width=width, minwidth=40, stretch=False, anchor="w")

    def _show_history_variables(self, channels):
        for child in self.history_vars_rows.winfo_children():
            child.destroy()
        self._history_var_vars.clear()
        self._history_hidden = set()
        self.history_timeline.set_hidden(())
        theme = self.theme
        if not channels:
            label(self.history_vars_rows, "加载 CSV 后显示变量", 9, "muted").pack(anchor="w", padx=4, pady=4)
            self._sync_history_select_button()
            return
        for index, channel in enumerate(channels):
            visible = tk.BooleanVar(value=True)
            self._history_var_vars.append((visible, index))
            color = COLORS[index % len(COLORS)]
            check = tk.Checkbutton(
                self.history_vars_rows, text=channel.name, variable=visible,
                bg=theme.card, activebackground=theme.card, anchor="w", font=(FONT, 9),
                fg=color, activeforeground=color, selectcolor=theme.card,
                highlightthickness=0, bd=0, padx=2,
                command=lambda i=index, v=visible: self._toggle_history_channel(i, v))
            theme_widget(check, theme, background="card", activebackground="card", selectcolor="card")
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
                    row.sequence, row.time_us, *(display_value(value) for value in row.values)))
            if selected and str(selected.sequence) in self._history_table_rows:
                self.history_table.selection_set(str(selected.sequence))


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()
