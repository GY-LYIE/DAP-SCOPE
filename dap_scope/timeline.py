import bisect
import math
import tkinter as tk
from itertools import pairwise
from tkinter import font as tk_font

from .acquisition import Capture, Sample
from .waveform import Waveform


INK = "#14263D"
MUTED = "#50647A"
BORDER = "#DCE5ED"
# 以微秒记录每格时间，按 1／2／5 三档递进到长时间记录所需的范围。
TIMEBASE_US = tuple(step * 10 ** power for power in range(11) for step in (1, 2, 5))
DEFAULT_TIMEBASE_US = 100_000  # 每格默认 100 ms，实时观测从较短窗口开始。
# 第九、十路补齐颜色和线型，使通道列表、曲线和游标使用同一索引。
COLORS = ("#007D72", "#245DCE", "#9A5017", "#7B44AE",
          "#AA3A58", "#21698D", "#647315", "#666C9B", "#276442", "#A23286")
# 波形和图例共用线型，曲线重叠时虚线间隔仍可露出下方的通道。
LINE_DASHES = (None, (8, 4), (3, 3), (10, 3, 3, 3),
               (5, 3), (11, 4), (2, 4), (7, 3, 2, 3, 2, 3), (12, 3, 2, 3), (4, 3, 4, 6))


def display_value(value) -> str:
    if value is None:
        return "—"
    return f"{value:.6g}" if isinstance(value, float) else str(value)


def short_time(us: float) -> str:
    if abs(us) >= 1_000_000:
        return f"{us / 1_000_000:.4g} s"
    if abs(us) >= 1_000:
        return f"{us / 1_000:.5g} ms"
    return f"{us:.0f} µs"


def _tick_step(span: float, divisions: int) -> float:
    # 纵轴自动选择 1／2／5 刻度，横轴的间距由时基档位决定。
    target_step = span / divisions
    base = 10 ** math.floor(math.log10(target_step))
    return next(multiplier * base for multiplier in (1, 2, 5, 10) if multiplier * base >= target_step)


def _time_unit(division):
    # 刻度单位按每格时间确定，放大后同一时间可读为秒、毫秒或微秒。
    if division >= 1_000_000:
        return 1_000_000, "s"
    if division >= 1_000:
        return 1_000, "ms"
    return 1, "µs"


def timebase_label(division):
    scale, unit = _time_unit(division)
    return f"{division // scale} {unit} / Div"


def _ruler_ticks(start, end, step):
    # 滑块位置换算有浮点舍入误差，保留紧贴窗口边界的刻度。
    first = math.ceil(math.nextafter(start / step, -math.inf))
    last = math.floor(math.nextafter(end / step, math.inf))
    return range(first, last + 1)


def _clamp_view(start, span, lower, upper):
    return max(lower, min(start, upper - span))


def _scroll_start(args, start, span, lower, upper):
    if args[0] == "moveto":
        target = lower + float(args[1]) * (upper - lower)
    else:
        target = start + int(args[1]) * span * (0.9 if args[2] == "pages" else 0.1)
    return _clamp_view(target, span, lower, upper)


def _clip_curve(points, lower, upper):
    # 手动调整纵轴时只画落在图内的线段，跨边界处插值求出交点。
    if len(points) == 1:
        if lower <= points[0][1] <= upper:
            yield points
        return
    visible = []
    for (x0, y0), (x1, y1) in pairwise(points):
        if max(y0, y1) < lower or min(y0, y1) > upper:
            continue
        if not visible:
            start = min(upper, max(lower, y0))
            x = x0 if start == y0 else x0 + (x1 - x0) * (start - y0) / (y1 - y0)
            visible.append((x, start))
        end = min(upper, max(lower, y1))
        x = x1 if end == y1 else x0 + (x1 - x0) * (end - y0) / (y1 - y0)
        visible.append((x, end))
        if end != y1:
            yield visible
            visible = []
    if visible:
        yield visible


class Timeline(tk.Canvas):
    def __init__(self, parent, changed):
        super().__init__(parent, bg="white", highlightthickness=0, cursor="crosshair")
        self.changed = changed
        self.capture: Capture | None = None
        self.channels = ()
        self.selected: Sample | None = None
        self.follow = True
        self.timebase_us = DEFAULT_TIMEBASE_US
        self._time_divisions = 8
        self.span = self.timebase_us * self._time_divisions
        self.start = 0.0
        self.y_view: tuple[float, float] | None = None
        self._auto_y = (-1.0, 1.0)
        self._drag = None
        self._drawn = None
        self._waveform = Waveform()
        self._items = {}
        self._seen_items = set()
        self._stack_changed = False
        self._plot_time = (0, 0)
        self._plot_x = (0, 1)
        self._plot_y: tuple[int, int] | None = None
        self._time_scroll = self._value_scroll = None
        self._legend_font = tk_font.Font(self, family="Microsoft YaHei UI", size=9, weight="bold")
        self._axis_font = tk_font.Font(self, family="Consolas", size=9)
        self.bind("<Configure>", lambda _event: self.changed())
        self.bind("<Control-MouseWheel>", self._wheel_x)
        self.bind("<Shift-MouseWheel>", self._wheel_y)
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._move)
        self.bind("<ButtonRelease-1>", self._release)

    def attach_scrollbars(self, time_scroll, value_scroll):
        self._time_scroll = time_scroll
        self._value_scroll = value_scroll

    def set_capture(self, capture: Capture):
        self.capture = capture
        self.selected = None
        self.follow = True
        self.start = 0.0
        self.y_view = None
        self._waveform = Waveform()
        self.changed()

    def set_follow(self):
        self.follow = True
        self.selected = None
        self.changed()

    def fit(self):
        bounds = self.capture.bounds() if self.capture else None
        self.follow = False
        self.start = bounds[0] if bounds else 0
        self.timebase_us = DEFAULT_TIMEBASE_US
        if bounds and bounds[1] > bounds[0]:
            # 向上取时基档位，保证适应全段时最后一个样本仍在可视窗口内。
            required = (bounds[1] - bounds[0]) / self._time_divisions
            index = min(bisect.bisect_left(TIMEBASE_US, required), len(TIMEBASE_US) - 1)
            self.timebase_us = TIMEBASE_US[index]
        self.span = self.timebase_us * self._time_divisions
        self.y_view = None
        self.changed()

    def select(self, row: Sample):
        self.selected = row
        self.follow = False
        if not self.start <= row.time_us <= self.start + self.span:
            self.start = row.time_us - self.span / 2
        self.changed()

    def _plot_limits(self):
        return self._plot_x

    def _wheel_x(self, event):
        if event.delta:
            # Windows 每格滚轮为 120，每个滚轮分度切换一个时基档位。
            steps = max(1, abs(event.delta) // 120)
            self.zoom_x(steps if event.delta > 0 else -steps, event.x)
        return "break"

    def _wheel_y(self, event):
        self.zoom_y(0.75 ** (event.delta / 120), event.y)
        return "break"

    def _time_range(self):
        bounds = self.capture.bounds() if self.capture else None
        return bounds or (0, DEFAULT_TIMEBASE_US * self._time_divisions)

    def _value_range(self):
        low, high = self._auto_y
        bottom, top = self.y_view or self._auto_y
        # 在自动范围上下各保留半个量程，自动适应后仍可拖动纵轴滑块。
        margin = (high - low) / 2
        return min(low - margin, bottom), max(high + margin, top)

    def zoom_x(self, steps, x=None):
        index = TIMEBASE_US.index(self.timebase_us) - steps
        self.set_timebase(TIMEBASE_US[max(0, min(index, len(TIMEBASE_US) - 1))], x)

    def set_timebase(self, division, x=None):
        if division == self.timebase_us:
            return
        left, right = self._plot_limits()
        fraction = 0.5 if x is None else min(1, max(0, (x - left) / (right - left)))
        if x is None and self.selected and self.start <= self.selected.time_us <= self.start + self.span:
            fraction = (self.selected.time_us - self.start) / self.span
        span = division * self._time_divisions
        # 滚轮围绕鼠标时间缩放，工具栏改档时可继续跟随采样尾端。
        self.follow = self.follow and x is None
        self.start += fraction * (self.span - span)
        self.span = span
        self.timebase_us = division
        self.changed()

    def zoom_y(self, factor, y):
        if not self._plot_y:
            return
        top, bottom = self._plot_y
        fraction = min(1, max(0, (bottom - y) / (bottom - top)))
        low, high = self.y_view or self._auto_y
        lower, upper = self._value_range()
        # 限制纵向放大，防止变化小于刻度显示精度或浮点间距。
        min_span = max((self._auto_y[1] - self._auto_y[0]) * 1e-6,
                       max(abs(low), abs(high)) * 1e-8)
        span = min(upper - lower, max(min_span, (high - low) * factor))
        low = _clamp_view(low + fraction * (high - low - span), span, lower, upper)
        self.y_view = low, low + span
        self.changed()

    def scroll_x(self, *args):
        low, high = self._time_range()
        self.follow = False
        self.start = _scroll_start(args, self.start, self.span, low, max(high, low + self.span))
        self.changed()

    def scroll_y(self, *args):
        low, high = self.y_view or self._auto_y
        lower, upper = self._value_range()
        # Tk 滑块从上向下计量，数值轴则向上增大，换成负坐标后共用滚动逻辑。
        start = _scroll_start(args, -high, high - low, -upper, -lower)
        self.y_view = -start - (high - low), -start
        self.changed()

    def _press(self, event):
        left, right = self._plot_limits()
        if self._plot_y and left <= event.x <= right and self._plot_y[0] <= event.y <= self._plot_y[1]:
            # 拖动中刻度变宽时仍按起始图宽换算位移，避免时间窗口突然跳动。
            self._drag = event.x, self.start, right - left

    def _move(self, event):
        if self._drag and self.capture and abs(event.x - self._drag[0]) > 4:
            self.follow = False
            self.start = self._drag[1] - (event.x - self._drag[0]) * self.span / self._drag[2]
            self.changed()

    def _release(self, event):
        drag, self._drag = self._drag, None
        if not drag or abs(event.x - drag[0]) > 4 or not self.capture or not self._plot_y:
            return
        left, right = self._plot_limits()
        start, end = self._plot_time
        instant = start + (event.x - left) * (end - start) / (right - left)
        sample = self.capture.nearest(instant, start, end)
        if sample is not None:
            self.select(sample)

    def _paint(self, key, kind, layer, *coords, **style):
        # 复用 Canvas 对象，只有坐标或样式真的变化时才发给 Tcl。
        self._seen_items.add(key)
        saved = self._items.get(key)
        if saved is None:
            create = getattr(self, f"create_{kind}")
            item = create(*coords, tags=(layer,), **style)
            self._stack_changed = True
        else:
            item, last_coords, last_style = saved
            if coords != last_coords:
                self.coords(item, *coords)
            if style != last_style:
                self.itemconfigure(item, **style)
        self._items[key] = item, coords, style
        return item

    def _finish_frame(self):
        for key in self._items.keys() - self._seen_items:
            item, _, _ = self._items.pop(key)
            self.delete(item)
        if self._stack_changed:
            for layer in ("background", "scales", "legend", "waves", "message_bg", "overlay"):
                self.tag_raise(layer)
            self._stack_changed = False

    def _draw_legend(self, channels, left, right, y):
        # 图例随窗口宽度换行，采样较多通道时仍能按颜色和线型区分。
        x = left
        row_height = self._legend_font.metrics("linespace") + 2
        max_label_width = min(190, right - left - 37)
        for index, channel in enumerate(channels):
            name = channel.name
            if self._legend_font.measure(name) > max_label_width:
                name = name[:40].rstrip() + "…"
                while len(name) > 1 and self._legend_font.measure(name) > max_label_width:
                    name = name[:-2] + "…"
            item_width = 37 + self._legend_font.measure(name)
            if x + item_width > right and x > left:
                x, y = left, y + row_height
            self._paint(("legend_line", index), "line", "legend", x, y, x + 20, y,
                        fill=COLORS[index], width=2, dash=LINE_DASHES[index])
            self._paint(("legend_text", index), "text", "legend", x + 25, y,
                        text=name, anchor="w", fill=INK, font=self._legend_font)
            x += item_width
        return y

    def draw(self):
        width, height = self.winfo_width(), self.winfo_height()
        if width >= 200:
            # 主格约每 105 像素一个，窗口变宽时增加格数，每格时间保持不变。
            divisions = max(2, round((width - 60) / 105))
            if divisions != self._time_divisions:
                span = self.timebase_us * divisions
                if not self.follow:
                    self.start += (self.span - span) / 2
                self._time_divisions = divisions
                self.span = span
        capture = self.capture
        bounds = capture.bounds() if capture else None
        first, last = bounds or (0, DEFAULT_TIMEBASE_US * self._time_divisions)
        rightmost = max(last, first + self.span)
        if self.follow:
            self.start = last - self.span if bounds else 0
        if bounds and self.selected and self.selected.time_us < first:
            self.selected = None
        self.start = _clamp_view(self.start, self.span, first, rightmost)
        end = self.start + self.span
        if self._time_scroll is not None:
            # 采样继续写入但视窗停在历史时，只更新滑块，无需重绘未改变的曲线。
            self._time_scroll.set((self.start - first) / (rightmost - first),
                                  (end - first) / (rightmost - first))
        selected = self.selected
        visible_end = min(bounds[1], end) if bounds else None
        channels = capture.channels if capture else self.channels
        state = (width, height, visible_end, id(capture), channels, self.start, self.span,
                 self.timebase_us, self.y_view, selected)
        if state == self._drawn:
            return
        self._drawn = state
        self._seen_items.clear()
        last_plot_y, self._plot_y = self._plot_y, None
        # 空图也绘制坐标、刻度和网格，控件布局从启动时就与采样状态一致。
        if height < 90 or width < 200:
            self._finish_frame()
            return

        curves, low, high = [], math.inf, -math.inf
        if bounds:
            # 约 3 个屏幕像素为一列，各通道在该列共用时间分桶并保留峰值。
            column_us = max(1, math.ceil(self.span / (width // 3)))
            curves, low, high = self._waveform.curves(capture, self.start, min(last, end), column_us)
        axis_line = self._axis_font.metrics("linespace")
        legend_line = self._legend_font.metrics("linespace")
        legend_y = 2 + legend_line // 2
        bottom = height - axis_line - 11
        divisions = max(2, (bottom - legend_line - axis_line) // 48)
        if math.isfinite(low):
            # 自动适应为常值保留刻度空间，为变化信号保留上下边距。
            margin = (high - low) * 0.04 if high > low else max(1, abs(low) * 0.04)
            step = _tick_step(high - low + 2 * margin, divisions)
            self._auto_y = math.floor((low - margin) / step) * step, math.ceil((high + margin) / step) * step
        elif not bounds:
            self._auto_y = (-1.0, 1.0)
        y_min, y_max = self.y_view or self._auto_y
        y_step = _tick_step(y_max - y_min, divisions)
        first_y, last_y = math.ceil(y_min / y_step), math.floor(y_max / y_step)
        ticks = [(index * y_step, f"{index * y_step:.10g}") for index in range(first_y, last_y + 1)]
        # 左侧只为实际刻度宽度留空间，短刻度时绘图区延伸到更靠左的位置。
        label_width = max(self._legend_font.measure("数值"),
                          max((self._axis_font.measure(text) for _, text in ticks), default=0))
        left, right = max(46, label_width + 12), width - 9
        if right - left <= 37:
            self._finish_frame()
            return
        last_legend_y = self._draw_legend(channels, left, right, legend_y)
        top = last_legend_y + (legend_line + axis_line) // 2 + 2
        if bottom <= top:
            self._finish_frame()
            return
        self._plot_time = self.start, end
        self._plot_y = top, bottom
        if self._time_scroll is not None and self._plot_x != (left, right):
            self._time_scroll.grid_configure(padx=(left, width - right))
        self._plot_x = left, right
        scale = (bottom - top) / (y_max - y_min)
        if self._value_scroll is not None:
            lower, upper = self._value_range()
            self._value_scroll.set((upper - y_max) / (upper - lower), (upper - y_min) / (upper - lower))
            if last_plot_y != (top, bottom):
                self._value_scroll.grid_configure(pady=(top, height - bottom))

        def y_at(value):
            return bottom - (value - y_min) * scale

        def x_at(us):
            return left + (us - self.start) * (right - left) / self.span

        self._paint("plot", "rectangle", "background", left, top, right, bottom, fill="#F6FAFC", outline=BORDER)
        self._paint("ruler", "rectangle", "background", left, bottom, right, height, fill="#F0F5F9", outline="")
        self._paint("ylabel", "text", "legend", left - 7, legend_y, text="数值",
                    fill=MUTED, anchor="e", font=self._legend_font)
        for slot, (value, text) in enumerate(ticks):
            y = y_at(value)
            self._paint(("ygrid", slot), "line", "scales", left, y, right, y,
                        fill="#B9CBD9" if value == 0 else "#DCE8EF")
            self._paint(("ytick", slot), "text", "scales", left - 7, y,
                        text=text, fill=MUTED, font=self._axis_font, anchor="e")

        time_scale, time_unit = _time_unit(self.timebase_us)
        # 每个主格划分为五小格，主刻度带时间单位，小刻度只画短线。
        minor_step = self.timebase_us / 5
        short_ticks = (index for index in _ruler_ticks(self.start, end, minor_step) if index % 5)
        for slot, index in enumerate(short_ticks):
            x = x_at(index * minor_step)
            self._paint(("minor", slot), "line", "scales", x, bottom, x, bottom + 3, fill="#8CA3B5")
        for slot, index in enumerate(_ruler_ticks(self.start, end, self.timebase_us)):
            tick = index * self.timebase_us
            x = x_at(tick)
            self._paint(("xgrid", slot), "line", "scales", x, top, x, bottom, fill="#DCE8EF")
            self._paint(("xtick", slot), "line", "scales", x, bottom, x, bottom + 5, fill=MUTED)
            value = tick // time_scale
            text = f"{value:+d} {time_unit}" if value else f"0 {time_unit}"
            # 轴线靠近右边时，较长的末端标签收进画布，避免被裁切。
            half = (self._axis_font.measure(text) + 2) / 2
            label_x = min(max(x, half), width - half)
            self._paint(("xtext", slot), "text", "scales", label_x, bottom + 7 + axis_line // 2,
                        text=text, fill=MUTED, font=self._axis_font)
        self._paint("axes", "line", "scales", left, top, left, bottom, right, bottom, fill="#9CB2C5")

        for index, curve in enumerate(curves):
            color = COLORS[index]
            visible = (points for segment in curve for points in
                       ((segment,) if self.y_view is None else _clip_curve(segment, y_min, y_max)))
            for slot, points in enumerate(visible):
                coords = []
                for instant, value in points:
                    x, y = round(x_at(instant)), round(y_at(value))
                    if len(coords) >= 4 and coords[-1] == coords[-3] == y:
                        # 小于单个像素的水平变化不重复发送给 Windows Canvas。
                        coords[-2] = x
                    elif not coords or coords[-2] != x or coords[-1] != y:
                        coords.extend((x, y))
                if len(coords) > 2:
                    self._paint(("wave", index, slot), "line", "waves", *coords,
                                fill=color, width=2, dash=LINE_DASHES[index])
                else:
                    x, dot_y = coords
                    self._paint(("dot", index, slot), "oval", "waves",
                                x - 2, dot_y - 2, x + 2, dot_y + 2, fill=color, outline="")

        if not any(curves):
            message = "当前时间范围内无有效样本" if bounds else "等待采样"
            item = self._paint("message", "text", "overlay", (left + right) / 2, (top + bottom) / 2,
                               text=message, fill=MUTED, font=("Microsoft YaHei UI", 10))
            # 保留空图网格，只在提示文字下方遮住网格线。
            x0, y0, x1, y1 = self.bbox(item)
            self._paint("message_bg", "rectangle", "message_bg",
                        x0 - 5, y0 - 2, x1 + 5, y1 + 2, fill="#F6FAFC", outline="")
        if selected and self.start <= selected.time_us <= end:
            x = x_at(selected.time_us)
            self._paint("cursor", "line", "overlay", x, top, x, bottom, fill=INK, dash=(4, 3), width=2)
            # 同一游标列标出各通道的原始采样值，便于和样本表逐项核对。
            for index, value in enumerate(selected.values):
                if value is not None and y_min <= value <= y_max:
                    y = y_at(value)
                    self._paint(("cursor_dot", index), "oval", "overlay",
                                x - 3, y - 3, x + 3, y + 3, fill=COLORS[index], outline="white")
        self._finish_frame()
