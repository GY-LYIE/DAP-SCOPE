import bisect
import math
import tkinter as tk
from tkinter import font as tk_font

from .acquisition import Capture, ColumnarCapture, Sample
from .theme import FONT, Theme, get_theme
from .waveform import Waveform


# 以微秒记录每格时间，按 1／2／5 三档递进到长时间记录所需的范围。
TIMEBASE_US = tuple(step * 10 ** power for power in range(11) for step in (1, 2, 5))
DEFAULT_TIMEBASE_US = 100_000  # 每格默认 100 ms，实时观测从较短窗口开始。
# 通道列表、实线、图例和游标读数共用同一通道颜色。
COLORS = ("#007D72", "#245DCE", "#9A5017", "#7B44AE",
          "#AA3A58", "#21698D", "#647315", "#666C9B", "#276442", "#A23286",
          "#C25E00", "#00798C", "#8A6F00", "#C43D2F", "#558B2F", "#9C4F96")


def display_value(value, precision=6) -> str:
    if value is None:
        return "—"
    return f"{value:.{precision}g}" if isinstance(value, float) else str(value)


def short_time(us: int, *, signed=False) -> str:
    # 游标时间保留微秒精度，时间差在正值前加正号。
    sign = "+" if signed and us > 0 else ""
    if abs(us) >= 1_000_000:
        return f"{sign}{us / 1_000_000:.6f} s"
    if abs(us) >= 1_000:
        return f"{sign}{us / 1_000:.3f} ms"
    return f"{sign}{us} µs"

def _signed_value(value, precision=6) -> str:
    if value is None:
        return "—"
    if value == 0:
        return display_value(value, precision)
    if isinstance(value, float):
        return f"{value:+.{precision}g}"
    if isinstance(value, int):
        return f"{value:+d}"
    return str(value)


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


def _clip_segment(x0, y0, x1, y1, x_min, x_max, y_min, y_max):
    # Liang-Barsky 线段裁剪，仅返回矩形内部分。
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, x0 - x_min), (dx, x_max - x0),
        (-dy, y0 - y_min), (dy, y_max - y0),
    ):
        if p == 0:
            if q < 0:
                return None
            continue
        ratio = q / p
        if p < 0:
            if ratio > t1:
                return None
            if ratio > t0:
                t0 = ratio
        else:
            if ratio < t0:
                return None
            if ratio < t1:
                t1 = ratio
    if t0 > t1:
        return None
    # 未裁剪的一端直接复用原始端点，避免浮点回算导致相邻点无法精确衔接。
    start = (x0, y0) if t0 == 0 else (x0 + dx * t0, y0 + dy * t0)
    end = (x1, y1) if t1 == 1 else (x0 + dx * t1, y0 + dy * t1)
    return start, end


def _same_point(a, b):
    return (math.isclose(a[0], b[0], rel_tol=1e-12, abs_tol=1e-9)
            and math.isclose(a[1], b[1], rel_tol=1e-12, abs_tol=1e-9))


def _curve_coords(points, start_us, end_us, lower, upper,
                  left, bottom, x_scale, y_scale,
                  value_scale=1.0, value_offset=0.0):
    # 把一条折线裁剪到视窗并直接换算为整数像素坐标；全部在视窗内时走无裁剪快路径，
    # 只有跨越视窗边界的线段才调用 Liang-Barsky。通道缩放直接内联到 y 坐标变换，
    # 避免为每条曲线额外生成缩放后的点列表。
    count = len(points)
    if count == 0:
        return
    round_ = round
    scaled = value_scale != 1.0 or value_offset != 0.0

    if count == 1:
        instant, value = points[0]
        if scaled:
            value = value * value_scale + value_offset
        if start_us <= instant <= end_us and lower <= value <= upper:
            yield [round_(left + (instant - start_us) * x_scale),
                   round_(bottom - (value - lower) * y_scale)]
        return
    coords = []
    active = False
    last_float = None
    last_x = last_y = previous_y = None
    x0, y0 = points[0]
    if scaled:
        y0 = y0 * value_scale + value_offset
    inside_previous = start_us <= x0 <= end_us and lower <= y0 <= upper
    for point in points[1:]:
        x1, y1 = point
        if scaled:
            y1 = y1 * value_scale + value_offset
        inside = start_us <= x1 <= end_us and lower <= y1 <= upper
        if inside_previous and inside:
            if not active:
                coords = [round_(left + (x0 - start_us) * x_scale),
                          round_(bottom - (y0 - lower) * y_scale)]
                last_x, last_y = coords
                previous_y = None
                active = True
            x = round_(left + (x1 - start_us) * x_scale)
            y = round_(bottom - (y1 - lower) * y_scale)
            if previous_y is not None and previous_y == last_y == y:
                # 小于单个像素的水平变化不重复发送给 Windows Canvas。
                coords[-2] = x
                last_x = x
            elif x != last_x or y != last_y:
                coords.append(x)
                coords.append(y)
                previous_y, last_x, last_y = last_y, x, y
            last_float = (x1, y1) if scaled else point
        else:
            clipped = _clip_segment(x0, y0, x1, y1, start_us, end_us, lower, upper)
            if clipped is None:
                if active:
                    yield coords
                    coords = []
                    active = False
                    last_float = None
                    last_x = last_y = previous_y = None
            else:
                start, end = clipped
                if active and not _same_point(last_float, start):
                    yield coords
                    coords = []
                    active = False
                    last_x = last_y = previous_y = None
                if not active and _same_point(start, end):
                    pass
                else:
                    for fx, fy in (start, end):
                        x = round_(left + (fx - start_us) * x_scale)
                        y = round_(bottom - (fy - lower) * y_scale)
                        if not active:
                            coords = [x, y]
                            last_x, last_y = x, y
                            previous_y = None
                            active = True
                        elif previous_y is not None and previous_y == last_y == y:
                            coords[-2] = x
                            last_x = x
                        elif x != last_x or y != last_y:
                            coords.append(x)
                            coords.append(y)
                            previous_y, last_x, last_y = last_y, x, y
                last_float = end
        x0, y0 = x1, y1
        inside_previous = inside
    if active:
        yield coords


class Timeline(tk.Canvas):
    def __init__(self, parent, changed, theme: Theme | None = None):
        self.theme = theme or get_theme()
        super().__init__(parent, bg=self.theme.canvas_bg, highlightthickness=0, cursor="crosshair")
        self.changed = changed
        self.capture: Capture | ColumnarCapture | None = None
        self.channels = ()
        self.hidden: frozenset[int] = frozenset()  # 隐藏的通道仍保留在样本表中。
        self.scales: dict[int, tuple[float, float]] = {}  # 每通道显示变换：(增益, 偏移)。
        self.selected: Sample | None = None
        self.selected_b: Sample | None = None
        self.follow = True
        self.timebase_us = DEFAULT_TIMEBASE_US
        self._time_divisions = 8
        self.span = self.timebase_us * self._time_divisions
        self.start = 0.0
        self.y_view: tuple[float, float] | None = None
        self._auto_y = (-1.0, 1.0)
        # 自动量程只累积扩大，手动适应纵轴时才按当前画面重新取范围。
        self._auto_extents: tuple[float, float] | None = None
        self._drag = None
        self._hover = None
        self._cursor_key = None
        self._cursor_items = {}
        self._drawn = None
        self._waveform = Waveform()
        self._items = {}
        self._seen_items = set()
        self._stack_changed = False
        self._plot_time = (0, 0)
        self._plot_x = (0, 1)
        self._plot_y: tuple[int, int] | None = None
        self._time_scroll = self._value_scroll = None
        self._axis_font = tk_font.Font(self, family="Consolas", size=9)
        self.bind("<Configure>", lambda _event: self.changed())
        self.bind("<Motion>", self._hover_cursor)
        self.bind("<Leave>", self._leave_cursor)
        self.bind("<Control-MouseWheel>", self._wheel_x)
        self.bind("<Shift-MouseWheel>", self._wheel_y)
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._move)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Button-3>", self._show_cursor_menu)

    def attach_scrollbars(self, time_scroll, value_scroll):
        self._time_scroll = time_scroll
        self._value_scroll = value_scroll

    def apply_theme(self, theme: Theme):
        if theme.key == self.theme.key:
            return
        self.theme = theme
        self.configure(bg=theme.canvas_bg)
        # 坐标、网格和游标缓存都带旧配色，清空后按新主题完整重绘。
        self.delete("all")
        self._items.clear()
        self._seen_items.clear()
        self._cursor_items.clear()
        self._drawn = None
        self._cursor_key = None
        self._stack_changed = False
        self.changed()

    def set_capture(self, capture: Capture | ColumnarCapture):
        self.capture = capture
        self.selected = None
        self.selected_b = None
        self.follow = True
        self.start = 0.0
        self.y_view = None
        self._auto_extents = None
        self._waveform = Waveform()
        self.changed()

    def set_follow(self):
        self.follow = True
        self.selected = None
        self.selected_b = None
        self.changed()

    def clear_cursor_a(self):
        if self.selected is not None:
            self.selected = None
            self._hover = None
            self.changed()

    def clear_cursor_b(self):
        if self.selected_b is not None:
            self.selected_b = None
            self._hover = None
            self.changed()

    def clear_cursors(self):
        changed = self.selected is not None or self.selected_b is not None or self._hover is not None
        self.selected = None
        self.selected_b = None
        self._hover = None
        if changed:
            self.changed()

    def set_hidden(self, indices):
        hidden = frozenset(indices)
        if hidden != self.hidden:
            self.hidden = hidden
            self.changed()

    def set_scales(self, scales):
        # 只保存非恒等变换，全部为默认时走原有的原始值快路径。
        normalized = {}
        for index, pair in (scales.items() if hasattr(scales, "items") else enumerate(scales)):
            try:
                gain, offset = float(pair[0]), float(pair[1])
            except (TypeError, ValueError, IndexError):
                continue
            if not (math.isfinite(gain) and math.isfinite(offset)):
                continue
            if gain != 1.0 or offset != 0.0:
                normalized[int(index)] = (gain, offset)
        if normalized != self.scales:
            self.scales = normalized
            # 缩放改变显示坐标系，重新按当前窗口自动适应纵轴。
            self.y_view = None
            self._auto_extents = None
            self._drawn = None
            self.changed()

    def _scaled_value(self, index, value):
        if value is None:
            return None
        gain, offset = self.scales.get(index, (1.0, 0.0))
        if gain == 1.0 and offset == 0.0:
            return value
        try:
            scaled = value * gain + offset
        except (TypeError, ValueError):
            return None
        return scaled if math.isfinite(scaled) else None

    def fit_x(self, timebase_us=None):
        bounds = self.capture.bounds() if self.capture else None
        self.follow = False
        self.start = bounds[0] if bounds else 0
        if timebase_us is not None:
            # 指定档位时从首样本开始显示，不按全程时长另选时基。
            self.timebase_us = timebase_us
        else:
            self.timebase_us = DEFAULT_TIMEBASE_US
            if bounds and bounds[1] > bounds[0]:
                # 只调整横轴，向上取时基档位以容纳缓冲中首尾样本。
                required = (bounds[1] - bounds[0]) / self._time_divisions
                index = min(bisect.bisect_left(TIMEBASE_US, required), len(TIMEBASE_US) - 1)
                self.timebase_us = TIMEBASE_US[index]
        self.span = self.timebase_us * self._time_divisions
        self.changed()

    def fit_y(self):
        # 按当前时间窗口重新适应纵轴，清除此前累积的自动量程。
        self.y_view = None
        self._auto_extents = None
        self._drawn = None
        self.changed()

    def select(self, row: Sample):
        self.selected = row
        self.follow = False
        if not self.start <= row.time_us <= self.start + self.span:
            self.start = row.time_us - self.span / 2
        self.changed()

    def select_b(self, row: Sample):
        # 第二个固定游标不改变样本表选中项，只用于与 A 游标比较 Δt/Δv。
        self.selected_b = row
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

    def _hover_cursor(self, event):
        # 悬停预览与选中样本分开，移动鼠标不会暂停跟随或切换样本表。
        if self.capture is not None:
            self._hover = event.x, event.y
            self.changed()

    def _leave_cursor(self, _event):
        if self._hover is not None:
            self._hover = None
            self.changed()

    def _cursor_menu(self):
        menu = tk.Menu(self, tearoff=0, bg=self.theme.card, fg=self.theme.ink,
                       activebackground=self.theme.select_bg, activeforeground=self.theme.ink,
                       disabledforeground=self.theme.muted, bd=0, relief="flat",
                       font=(FONT, 9))
        has_a = self.selected is not None
        has_b = self.selected_b is not None
        menu.add_command(label="删除 A 游标", state="normal" if has_a else "disabled",
                         command=self.clear_cursor_a)
        menu.add_command(label="删除 B 游标", state="normal" if has_b else "disabled",
                         command=self.clear_cursor_b)
        menu.add_separator()
        menu.add_command(label="删除全部游标", state="normal" if has_a or has_b else "disabled",
                         command=self.clear_cursors)
        return menu

    def _show_cursor_menu(self, event):
        # 右键打开菜单前结束悬停预览，避免删除游标后残留悬停线。
        self._hover = None
        self.changed()
        menu = self._cursor_menu()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _pick_sample(self, x, y):
        left, right = self._plot_limits()
        if not self.capture or not self._plot_y or not left <= x <= right:
            return None
        top, bottom = self._plot_y
        if not top <= y <= bottom:
            return None
        start, end = self._plot_time
        instant = start + (x - left) * (end - start) / (right - left)
        return self.capture.nearest(instant, start, end)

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
        self._hover = None
        if drag and abs(event.x - drag[0]) <= 4:
            sample = self._pick_sample(event.x, event.y)
            if sample is not None:
                # Ctrl+单击放置 B 游标，普通单击继续作为 A 游标并同步样本表。
                if event.state & 0x0004:
                    self.select_b(sample)
                else:
                    self.select(sample)
                return
        self.changed()

    def _paint(self, key, kind, layer, *coords, cache=None, **style):
        # 波形和游标分别复用 Canvas 对象，游标移动时只更新自己的图层。
        if cache is None:
            cache = self._items
            self._seen_items.add(key)
        saved = cache.get(key)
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
        cache[key] = item, coords, style
        return item

    def _finish_frame(self):
        for key in self._items.keys() - self._seen_items:
            item, _, _ = self._items.pop(key)
            self.delete(item)
        if self._stack_changed:
            for layer in ("background", "scales", "legend", "waves", "message_bg", "overlay", "cursor_readout"):
                self.tag_raise(layer)
            self._stack_changed = False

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
        if bounds and self.selected_b and self.selected_b.time_us < first:
            self.selected_b = None
        self.start = _clamp_view(self.start, self.span, first, rightmost)
        end = self.start + self.span
        if self._time_scroll is not None:
            # 采样继续写入但视窗停在历史时，只更新滑块，无需重绘未改变的曲线。
            self._time_scroll.set((self.start - first) / (rightmost - first),
                                  (end - first) / (rightmost - first))
        visible_end = min(bounds[1], end) if bounds else None
        channels = capture.channels if capture else self.channels
        state = (width, height, visible_end, id(capture), channels, self.start, self.span,
                 self.timebase_us, self.y_view, self.hidden, tuple(sorted(self.scales.items())))
        if state == self._drawn:
            # 只有鼠标在移动时单独更新读数，免去重画坐标和波形。
            self._draw_cursor()
            return
        self._drawn = state
        self._seen_items.clear()
        last_plot_y, self._plot_y = self._plot_y, None
        # 空图也绘制坐标、刻度和网格，控件布局从启动时就与采样状态一致。
        if height < 90 or width < 200:
            self._finish_frame()
            self._draw_cursor()
            return

        curves = []
        low, high = math.inf, -math.inf
        if bounds:
            # 约 4 个屏幕像素为一列，各通道在该列共用时间分桶并保留峰值。
            column_us = max(1, math.ceil(self.span / (width // 4)))
            curves, data_low, data_high = self._waveform.curves(
                capture, self.start, min(last, end), column_us)
            transformed = any(
                self.scales.get(index, (1.0, 0.0)) != (1.0, 0.0)
                for index in range(len(curves)))
            if self.hidden or transformed:
                for index, curve in enumerate(curves):
                    if index in self.hidden:
                        continue
                    gain, offset = self.scales.get(index, (1.0, 0.0))
                    scale_values = gain != 1.0 or offset != 0.0
                    for segment in curve:
                        for instant, value in segment:
                            # 视窗外的相邻样本只用于连接线段，不参与纵轴自动量程。
                            if not self.start <= instant <= end:
                                continue
                            if scale_values:
                                value = value * gain + offset
                                if not math.isfinite(value):
                                    continue
                            if value < low:
                                low = value
                            if value > high:
                                high = value
            else:
                # Waveform 已算出所有可见通道的极值，无缩放且隐藏集合为空时无需再遍历点。
                low, high = data_low, data_high
        axis_line = self._axis_font.metrics("linespace")
        bottom = height - axis_line - 11
        divisions = max(2, (bottom - axis_line) // 48)
        if math.isfinite(low):
            # 自动量程只扩大不缩小，窗口滑过历史峰值时保持当前纵轴范围。
            if self._auto_extents is None:
                self._auto_extents = (low, high)
            else:
                ext_low, ext_high = self._auto_extents
                if low < ext_low or high > ext_high:
                    self._auto_extents = (min(low, ext_low), max(high, ext_high))
            low, high = self._auto_extents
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
        label_width = max((self._axis_font.measure(text) for _, text in ticks), default=0)
        left, right = max(46, label_width + 12), width - 9
        if right - left <= 37:
            self._finish_frame()
            self._draw_cursor()
            return
        visible_channels = [index for index in range(len(channels)) if index not in self.hidden]
        top = 4
        if bottom <= top:
            self._finish_frame()
            self._draw_cursor()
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

        theme = self.theme
        self._paint("plot", "rectangle", "background", left, top, right, bottom,
                    fill=theme.plot_bg, outline=theme.border)
        self._paint("ruler", "rectangle", "background", left, bottom, right, height,
                    fill=theme.ruler_bg, outline="")
        for slot, (value, text) in enumerate(ticks):
            y = y_at(value)
            self._paint(("ygrid", slot), "line", "scales", left, y, right, y,
                        fill=theme.zero_grid if value == 0 else theme.grid)
            self._paint(("ytick", slot), "text", "scales", left - 7, y,
                        text=text, fill=theme.tick_text, font=self._axis_font, anchor="e")

        time_scale, time_unit = _time_unit(self.timebase_us)
        # 每个主格划分为五小格，主刻度带时间单位，小刻度只画短线。
        minor_step = self.timebase_us / 5
        short_ticks = (index for index in _ruler_ticks(self.start, end, minor_step) if index % 5)
        for slot, index in enumerate(short_ticks):
            x = x_at(index * minor_step)
            self._paint(("minor", slot), "line", "scales", x, bottom, x, bottom + 3, fill=theme.minor_tick)
        for slot, index in enumerate(_ruler_ticks(self.start, end, self.timebase_us)):
            tick = index * self.timebase_us
            x = x_at(tick)
            self._paint(("xgrid", slot), "line", "scales", x, top, x, bottom, fill=theme.grid)
            self._paint(("xtick", slot), "line", "scales", x, bottom, x, bottom + 5, fill=theme.tick_text)
            value = tick // time_scale
            text = f"{value:+d} {time_unit}" if value else f"0 {time_unit}"
            # 轴线靠近右边时，较长的末端标签收进画布，避免被裁切。
            half = (self._axis_font.measure(text) + 2) / 2
            label_x = min(max(x, half), width - half)
            self._paint(("xtext", slot), "text", "scales", label_x, bottom + 7 + axis_line // 2,
                        text=text, fill=theme.tick_text, font=self._axis_font)
        self._paint("axes", "line", "scales", left, top, left, bottom, right, bottom, fill=theme.axis)

        x_scale = (right - left) / self.span
        y_scale = (bottom - top) / (y_max - y_min)
        for index, curve in enumerate(curves):
            if index in self.hidden:
                continue
            color = COLORS[index % len(COLORS)]
            gain, offset = self.scales.get(index, (1.0, 0.0))
            slot = 0
            for segment in curve:
                for coords in _curve_coords(
                        segment, self.start, end, y_min, y_max,
                        left, bottom, x_scale, y_scale, gain, offset):
                    if len(coords) > 2:
                        self._paint(("wave", index, slot), "line", "waves", *coords,
                                    fill=color, width=1)
                    else:
                        x, dot_y = coords
                        self._paint(("dot", index, slot), "oval", "waves",
                                    x - 2, dot_y - 2, x + 2, dot_y + 2, fill=color, outline="")
                    slot += 1

        visible_curves = [curve for index, curve in enumerate(curves) if index not in self.hidden]
        if not any(visible_curves):
            if bounds and channels and not visible_channels:
                message = "未选择显示变量"
            else:
                message = "当前时间范围内无有效样本" if bounds else "等待采样"
            item = self._paint("message", "text", "overlay", (left + right) / 2, (top + bottom) / 2,
                               text=message, fill=theme.tick_text, font=(FONT, 10))
            # 保留空图网格，只在提示文字下方遮住网格线。
            x0, y0, x1, y1 = self.bbox(item)
            self._paint("message_bg", "rectangle", "message_bg",
                        x0 - 5, y0 - 2, x1 + 5, y1 + 2, fill=theme.plot_bg, outline="")
        self._finish_frame()
        self._draw_cursor()

    def _draw_cursor(self):
        pinned = self.selected
        pinned_b = self.selected_b
        hovered = self._pick_sample(*self._hover) if self._hover and not self._drag else None
        start, end = self._plot_time
        shown = pinned if pinned and start <= pinned.time_us <= end else None
        shown_b = pinned_b if pinned_b and start <= pinned_b.time_us <= end else None
        row = hovered or shown or shown_b
        limits = self.y_view or self._auto_y
        key = ((row, pinned, pinned_b, hovered, self._plot_x, self._plot_y, self._plot_time,
                limits, self.hidden, tuple(sorted(self.scales.items())))
               if row and self._plot_y else None)
        if key == self._cursor_key:
            return
        self._cursor_key = key
        used = set()

        def paint(item, kind, *coords, **style):
            used.add(item)
            self._paint(item, kind, "cursor_readout", *coords, cache=self._cursor_items, **style)

        if key is not None:
            self._draw_cursor_items(paint, row, pinned, shown, hovered, limits, pinned_b, shown_b)
        for item in self._cursor_items.keys() - used:
            ident, _, _ = self._cursor_items.pop(item)
            self.delete(ident)

    def _draw_cursor_items(self, paint, row, pinned, shown, hovered, limits, pinned_b, shown_b):
        left, right = self._plot_x
        top, bottom = self._plot_y
        start, end = self._plot_time
        low, high = limits
        pixels_per_us = (right - left) / (end - start)
        x = left + (row.time_us - start) * pixels_per_us
        font = self._axis_font
        height = font.metrics("linespace") + 2
        b_x = None
        if shown:
            # A 游标用深色双像素线，悬停时保留位置供时间差对照。
            fixed_x = left + (shown.time_us - start) * pixels_per_us
            paint("pinned", "line", fixed_x, top, fixed_x, bottom,
                  fill=self.theme.cursor_pinned, width=2)
            paint("label_a", "text", fixed_x + (4 if fixed_x + 14 <= right else -4), bottom - 2,
                  text="A", anchor="sw" if fixed_x + 14 <= right else "se",
                  fill=self.theme.cursor_pinned, font=font)
        if shown_b:
            # B 游标与 A 区分颜色，两者同时固定时提供 Δt 与每通道 Δv。
            b_x = left + (shown_b.time_us - start) * pixels_per_us
            paint("pinned_b", "line", b_x, top, b_x, bottom, fill=self.theme.accent, width=2)
            paint("label_b", "text", b_x + (4 if b_x + 14 <= right else -4), bottom - 2,
                  text="B", anchor="sw" if b_x + 14 <= right else "se",
                  fill=self.theme.accent, font=font)
        if hovered and hovered is not shown and hovered is not shown_b:
            paint("hover", "line", x, top, x, bottom, fill=self.theme.muted)
        stamp = short_time(row.time_us)
        if pinned is not None and hovered is not None:
            diff = hovered.time_us - pinned.time_us
            stamp = f"{stamp}  ·  Δt {short_time(diff, signed=True)}"
        elif row is shown and pinned_b is not None:
            diff = pinned_b.time_us - pinned.time_us
            stamp = f"A {short_time(row.time_us)}  ·  Δt {short_time(diff, signed=True)}"
        elif row is shown_b:
            stamp = f"B {short_time(row.time_us)}"
        scaled_values = [self._scaled_value(index, value) for index, value in enumerate(row.values)]
        compare_b = pinned_b if (pinned is not None and pinned_b is not None and row is shown) else None
        values = []
        for index, value in enumerate(scaled_values):
            text = display_value(value, precision=9)
            if compare_b is not None and index < len(compare_b.values):
                other = self._scaled_value(index, compare_b.values[index])
                if (value is not None and other is not None
                        and math.isfinite(value) and math.isfinite(other)):
                    text = f"{text}  Δ {_signed_value(other - value)}"
            values.append(text)
        # 时间差标签单独取宽，避免悬停数值框被较长的时间标签撑宽。
        pad = 8
        stamp_width = font.measure(stamp) + pad
        value_width = max(map(font.measure, values), default=0) + pad
        gap = 11
        on_right = x + gap + value_width <= right
        x0 = x + gap if on_right else max(left, x - gap - value_width)
        x1 = x0 + value_width
        stamp_x = min(max(left, x0), max(left, right - stamp_width))
        stamp_y = top + height / 2 + 3
        self._cursor_badge(paint, "time", stamp_x, stamp_x + stamp_width,
                           stamp_y, height, stamp, self.theme.muted)
        if shown_b and row is not shown_b and b_x is not None:
            b_stamp = f"B {short_time(shown_b.time_us)}"
            b_width = font.measure(b_stamp) + pad
            b_right = b_x + gap + b_width <= right
            b_text_x = b_x + gap if b_right else max(left, b_x - gap - b_width)
            b_stamp_x = min(max(left, b_text_x), max(left, right - b_width))
            b_stamp_y = stamp_y
            if not (b_stamp_x + b_width + 4 <= stamp_x or stamp_x + stamp_width + 4 <= b_stamp_x):
                b_stamp_y += height + 3
            self._cursor_badge(paint, "time_b", b_stamp_x, b_stamp_x + b_width,
                               b_stamp_y, height, b_stamp, self.theme.accent)

        marks = []
        for index, value in enumerate(scaled_values):
            if index in self.hidden:
                continue
            usable = value is not None and math.isfinite(value)
            y = None if not usable or not low <= value <= high else (
                bottom - (value - low) * (bottom - top) / (high - low))
            # 手动缩放后仍显示超出纵轴范围的数值，实际落点只在图内绘制。
            wanted = y
            if wanted is None:
                wanted = top if usable and value > high else bottom
            marks.append((wanted, index, y))
        marks.sort()
        # 量程相近时标签按纵向顺序让位，避免多路零值或重合波形盖住彼此。
        pitch = height + 2
        previous = top + height + 5
        for slot, (wanted, index, y) in enumerate(marks):
            remaining = len(marks) - slot - 1
            last = bottom - height / 2 - remaining * pitch
            center = min(last, max(wanted, previous + pitch))
            previous = center
            color = COLORS[index % len(COLORS)]
            if y is not None:
                paint(("leader", index), "line", x, y, x0 if on_right else x1, center, fill=color)
                paint(("dot", index), "oval", x - 3, y - 3, x + 3, y + 3, fill=color, outline=self.theme.badge_bg)
            self._cursor_badge(paint, index, x0, x1, center, height, values[index], color)

    def _cursor_badge(self, paint, key, x0, x1, y, height, text, color):
        paint(("badge", key), "rectangle", x0, y - height / 2, x1, y + height / 2,
              fill=self.theme.badge_bg, outline=color, width=2)
        paint(("readout", key), "text", x0 + 4, y, text=text, anchor="w", fill=self.theme.ink, font=self._axis_font)
