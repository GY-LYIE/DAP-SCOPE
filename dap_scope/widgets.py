import functools
import tkinter as tk
from tkinter import font as tk_font

from .theme import FONT, Theme


PARENT_BG = "@parent"


def _role_value(widget, theme: Theme, role: str):
    if role == PARENT_BG:
        # 标签和输入类控件跟随父容器背景，主框架切换主题后仍保持一致。
        try:
            return widget.master.cget("bg")
        except tk.TclError:
            return theme.card
    return getattr(theme, role)


def theme_widget(widget, theme: Theme, **roles):
    # 记录控件颜色对应的主题语义，切换配色时直接按角色重设，避免按颜色值猜测。
    for option, role in roles.items():
        widget.configure(**{option: _role_value(widget, theme, role)})
    root = widget._root()
    bindings = getattr(root, "_dap_theme_bindings", None)
    if bindings is None:
        bindings = []
        setattr(root, "_dap_theme_bindings", bindings)
    bindings.append((widget, dict(roles)))
    return widget


def themed_frame(parent, theme: Theme, role="card", *, highlight=None, **kwargs):
    if highlight is not None:
        kwargs.setdefault("highlightthickness", 1)
    widget = tk.Frame(parent, **kwargs)
    roles = {"background": role}
    if highlight is not None:
        roles["highlightbackground"] = highlight
        roles["highlightcolor"] = highlight
    return theme_widget(widget, theme, **roles)


def _color_rgb(canvas, color):
    try:
        r, g, b = canvas.winfo_rgb(color)
    except tk.TclError:
        return (255, 255, 255)
    return (r // 257, g // 257, b // 257)


def _rgb_hex(rgb):
    return "#%02x%02x%02x" % rgb


@functools.lru_cache(maxsize=None)
def _corner_pattern(radius, border_width, bg, border, fill, samples=8):
    # 对左上角圆角区域做超采样，逐像素混合背景、边框和填充色，得到平滑的抗锯齿圆角。
    sub = [(i + 0.5) / samples for i in range(samples)]
    total = samples * samples
    r2 = radius * radius
    inner_r = radius - border_width
    inner_r2 = max(0, inner_r) * inner_r
    has_inner = border_width > 0
    outer_color = border if has_inner else fill
    rows = []
    for py in range(radius):
        row = []
        for px in range(radius):
            cov_out = 0
            cov_in = 0
            for oy in sub:
                y = py + oy
                dy = radius - y
                for ox in sub:
                    x = px + ox
                    dx = radius - x
                    if dx * dx + dy * dy > r2:
                        continue
                    cov_out += 1
                    if not has_inner:
                        continue
                    if x < border_width or y < border_width:
                        continue
                    if inner_r <= 0 or x >= radius or y >= radius or dx * dx + dy * dy <= inner_r2:
                        cov_in += 1
            co = cov_out / total
            ci = cov_in / total
            border_cov = co - ci
            row.append((
                int(round(bg[0] * (1 - co) + outer_color[0] * border_cov + fill[0] * ci)),
                int(round(bg[1] * (1 - co) + outer_color[1] * border_cov + fill[1] * ci)),
                int(round(bg[2] * (1 - co) + outer_color[2] * border_cov + fill[2] * ci)),
            ))
        rows.append(tuple(row))
    return tuple(rows)


def draw_rounded_rect(canvas, x0, y0, x1, y1, radius, *, fill, outline="", width=1):
    # Tk Canvas 没有原生圆角矩形，矢量弧线在转角处会断线。这里直边用整块矩形，
    # 四角用超采样逐像素抗锯齿混合，实现平滑且左右、上下严格对称的圆角。
    left, top = int(round(x0)), int(round(y0))
    right, bottom = int(round(x1)), int(round(y1))
    width_px, height_px = right - left, bottom - top
    if width_px <= 0 or height_px <= 0:
        return
    radius = int(max(0, min(round(radius), width_px // 2, height_px // 2)))
    if radius <= 0:
        canvas.create_rectangle(left, top, right, bottom, fill=fill, outline=outline, width=width)
        return
    bg_rgb = _color_rgb(canvas, canvas.cget("bg"))
    fill_rgb = _color_rgb(canvas, fill)
    has_border = bool(outline) and width > 0
    border_rgb = _color_rgb(canvas, outline) if has_border else fill_rgb
    border_width = min(int(width), radius) if has_border else 0
    bg_hex = _rgb_hex(bg_rgb)
    fill_hex = _rgb_hex(fill_rgb)
    # 先画直边和内部：内部填充矩形覆盖四角区域中位于内轮廓内的部分，四角像素随后覆盖修正。
    if border_width > 0:
        if right - left > 2 * border_width and bottom - top > 2 * border_width:
            canvas.create_rectangle(left + border_width, top + border_width,
                                    right - border_width, bottom - border_width,
                                    fill=fill, outline="")
        if right - radius > left + radius:
            canvas.create_rectangle(left + radius, top, right - radius, top + border_width,
                                    fill=outline, outline="")
            canvas.create_rectangle(left + radius, bottom - border_width, right - radius, bottom,
                                    fill=outline, outline="")
        if bottom - radius > top + radius:
            canvas.create_rectangle(left, top + radius, left + border_width, bottom - radius,
                                    fill=outline, outline="")
            canvas.create_rectangle(right - border_width, top + radius, right, bottom - radius,
                                    fill=outline, outline="")
    else:
        canvas.create_rectangle(left, top, right, bottom, fill=fill, outline="")
    pattern = _corner_pattern(radius, border_width, bg_rgb, border_rgb, fill_rgb)
    for py, row in enumerate(pattern):
        for px, rgb in enumerate(row):
            # 与底层已有的颜色相同则不必重复绘制，减少画布对象数量。
            base_hex = fill_hex if (px >= border_width and py >= border_width) else bg_hex
            color = _rgb_hex(rgb)
            if color == base_hex:
                continue
            for x, y in (
                (left + px, top + py),
                (right - 1 - px, top + py),
                (left + px, bottom - 1 - py),
                (right - 1 - px, bottom - 1 - py),
            ):
                canvas.create_rectangle(x, y, x + 1, y + 1, fill=color, outline="")


class RoundedPanel(tk.Frame):
    """带圆角背景与细边框的卡片容器，子控件直接 pack/grid 到本框架即可。"""

    def __init__(self, parent, theme: Theme, radius=10, *, fill="card", outline="border"):
        # 框架自身使用卡片底色，直接放在卡片上的标签会继承白底；页面底色由下方画布绘制。
        # 标题栏等场景可指定其他主题角色（如经典主题的深色 banner_bg）作为卡片填充色。
        self.fill_role = fill
        self.outline_role = outline
        super().__init__(parent, bg=getattr(theme, fill), highlightthickness=0, bd=0)
        self.theme = theme
        self.radius = radius
        self._size = (0, 0)
        # 背景画布放在子控件下方，四周留白处露出圆角卡片与页面底色。
        self._canvas = tk.Canvas(self, bg=theme.page, highlightthickness=0, bd=0)
        self._canvas.place(x=0, y=0, relwidth=1, relheight=1)
        # Canvas.lower 是画布标签操作，这里需要窗口层叠顺序的 lower。
        self._canvas.tk.call("lower", self._canvas._w)
        self._canvas.bind("<Configure>", self._on_configure)
        self.after_idle(self._redraw)

    def _on_configure(self, event):
        if (event.width, event.height) != self._size:
            self._size = (event.width, event.height)
            self._redraw()

    def _redraw(self):
        width, height = self._size
        if width <= 1 or height <= 1:
            width, height = self.winfo_width(), self.winfo_height()
        if width <= 1 or height <= 1:
            return
        try:
            self._canvas.delete("all")
            # 使用像素边界坐标（0..width、0..height），奇偶尺寸下左右/上下边框都严格对称。
            draw_rounded_rect(self._canvas, 0, 0, width, height, self.radius,
                              fill=getattr(self.theme, self.fill_role),
                              outline=getattr(self.theme, self.outline_role))
        except tk.TclError:
            pass

    def apply_theme(self, theme: Theme):
        self.theme = theme
        self.configure(bg=getattr(theme, self.fill_role))
        self._canvas.configure(bg=theme.page)
        self._redraw()


def _hex_rgb(color):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


def _checkbox_pixels(theme: Theme):
    # 自绘勾选框：未选中为浅色描边空框，选中为强调色实底白色对勾。
    # 以 4x 超采样计算圆角与对勾笔画覆盖率，再与卡片底色混合，避免锯齿。
    width, height = 18, 16
    bg = _hex_rgb(theme.card)
    border = _hex_rgb(theme.input_border)
    fill = _hex_rgb(theme.input_bg)
    checked = _hex_rgb(theme.accent)
    mark = _hex_rgb(theme.on_accent)
    x0, y0, x1, y1 = 1.0, 1.0, 14.0, 14.0
    radius = 2.6
    stroke = 1.0
    segments = (((4.1, 8.0), (6.8, 10.7)), ((6.8, 10.7), (11.0, 5.6)))
    half_mark = 0.95
    samples = 4
    sub = [(i + 0.5) / samples for i in range(samples)]
    total = samples * samples

    def inside_box(x, y, inset):
        lo_x, lo_y = x0 + inset, y0 + inset
        hi_x, hi_y = x1 - inset, y1 - inset
        if not (lo_x <= x <= hi_x and lo_y <= y <= hi_y):
            return False
        r = max(0.0, radius - inset)
        if r <= 0:
            return True
        cx = min(max(x, lo_x + r), hi_x - r)
        cy = min(max(y, lo_y + r), hi_y - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r

    def near_mark(x, y):
        for (ax, ay), (bx, by) in segments:
            dx, dy = bx - ax, by - ay
            length2 = dx * dx + dy * dy
            if length2 == 0:
                continue
            t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / length2))
            px, py = ax + t * dx, ay + t * dy
            if (x - px) ** 2 + (y - py) ** 2 <= half_mark * half_mark:
                return True
        return False

    def blend(base, top, coverage):
        if coverage <= 0:
            return "#%02x%02x%02x" % base
        return "#%02x%02x%02x" % tuple(
            int(round(b * (1 - coverage) + t * coverage))
            for b, t in zip(base, top))

    off_rows = []
    on_rows = []
    for py in range(height):
        off_row = []
        on_row = []
        for px in range(width):
            off_counts = [0, 0, 0]  # 外部、边框、内部
            on_counts = [0, 0, 0]
            mark_count = 0
            for oy in sub:
                y = py + oy
                for ox in sub:
                    x = px + ox
                    outer = inside_box(x, y, 0.0)
                    inner = inside_box(x, y, stroke)
                    if not outer:
                        off_counts[0] += 1
                        on_counts[0] += 1
                    elif not inner:
                        off_counts[1] += 1
                        on_counts[1] += 1
                    else:
                        off_counts[2] += 1
                        on_counts[2] += 1
                        if near_mark(x, y):
                            mark_count += 1
            if off_counts[2]:
                off_color = blend(bg, fill, off_counts[2] / total)
            elif off_counts[1]:
                off_color = blend(bg, border, off_counts[1] / total)
            else:
                off_color = "#%02x%02x%02x" % bg
            # 选中框整体使用强调色，内部再按覆盖率把对勾混入。
            box_on = on_counts[1] + on_counts[2]
            if box_on:
                on_color = "#%02x%02x%02x" % tuple(
                    int(round((base * on_counts[0]
                               + checked[i] * (box_on - mark_count)
                               + mark[i] * mark_count) / total))
                    for i, base in enumerate(bg))
            else:
                on_color = "#%02x%02x%02x" % bg
            off_row.append(off_color)
            on_row.append(on_color)
        off_rows.append(tuple(off_row))
        on_rows.append(tuple(on_row))
    return tuple(off_rows), tuple(on_rows)


@functools.lru_cache(maxsize=8)
def _checkbox_rows(theme: Theme):
    return _checkbox_pixels(theme)


def checkbox_images(root, theme: Theme, images=None):
    if images is None:
        images = (tk.PhotoImage(master=root, width=18, height=16),
                  tk.PhotoImage(master=root, width=18, height=16))
    off, on = _checkbox_rows(theme)
    images[0].put(off)
    images[1].put(on)
    return images


def _parent_surface(parent, theme: Theme):
    try:
        return parent.cget("bg")
    except tk.TclError:
        return theme.card


class RoundedButton(tk.Canvas):
    """Canvas 绘制的圆角按钮，兼容常用 ttk.Button 的 configure(text/state/style)。"""

    def __init__(self, parent, *, theme: Theme, text="", command=None, style="TButton",
                 state="normal", takefocus=0, width=None, **kwargs):
        surface = _parent_surface(parent, theme)
        kwargs.setdefault("highlightthickness", 0)
        kwargs.setdefault("bd", 0)
        kwargs.setdefault("cursor", "hand2")
        super().__init__(parent, bg=surface, takefocus=takefocus, **kwargs)
        self._theme = theme
        self._text = str(text)
        self._command = command
        self._style = style
        self._state = state
        self._width_chars = width
        self._hover = False
        self._pressed = False
        self._fonts = {}
        self._last_size = (0, 0)
        self._req_size = (1, 1)
        self._ready = True
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Configure>", self._on_configure)
        self._sync_cursor()
        self._resize()
        self._redraw()

    def _spec(self):
        if self._style == "Primary.TButton":
            return 10, True, 12, 6, 6
        if self._style == "Selected.TButton":
            return 9, False, 10, 5, 6
        if self._style == "Small.TButton":
            return 9, False, 9, 4, 6
        if self._style in ("Header.TButton", "Header.Selected.TButton", "Header.Outline.TButton"):
            return 10, False, 12, 6, 7
        return 9, False, 10, 5, 6

    def _font(self, size, bold):
        key = size, bold
        font = self._fonts.get(key)
        if font is None:
            font = tk_font.Font(root=self, family=FONT, size=size,
                                weight="bold" if bold else "normal")
            self._fonts[key] = font
        return font

    def _resize(self):
        size, bold, padx, pady, _radius = self._spec()
        font = self._font(size, bold)
        width = font.measure(self._text) + 2 * padx
        if self._width_chars:
            width = max(width, font.measure("0") * int(self._width_chars) + 2 * padx)
        height = font.metrics("linespace") + 2 * pady
        self._req_size = (width, height)
        super().configure(width=width, height=height)

    def _colors(self):
        theme = self._theme
        style = self._style
        disabled = self._state == "disabled"
        if style == "Header.Selected.TButton":
            return theme.nav_selected_bg, theme.nav_selected_fg, theme.nav_selected_border
        if style == "Header.TButton":
            if disabled:
                return theme.banner_bg, theme.muted, theme.banner_bg
            if self._hover or self._pressed:
                return theme.nav_hover_bg, theme.nav_hover_fg, theme.nav_hover_bg
            return theme.banner_bg, theme.nav_fg, theme.banner_bg
        if style == "Header.Outline.TButton":
            if disabled:
                return theme.banner_bg, theme.muted, theme.header_button_border
            if self._hover or self._pressed:
                return theme.header_button_hover, theme.header_button_fg, theme.header_button_border
            return theme.header_button_bg, theme.header_button_fg, theme.header_button_border
        if style == "Primary.TButton":
            if disabled:
                return theme.accent_disabled, theme.accent_disabled_fg, theme.accent_disabled
            background = theme.accent_active if (self._hover or self._pressed) else theme.accent
            return background, theme.on_accent, background
        if style == "Selected.TButton":
            if disabled:
                return theme.button_disabled_bg, theme.button_disabled_fg, theme.button_border
            background = theme.toggle_hover if (self._hover or self._pressed) else theme.toggle_bg
            return background, theme.toggle_fg, theme.toggle_border
        if style == "Accent.TButton":
            if disabled:
                return theme.accent_disabled, theme.accent_disabled_fg, theme.accent_disabled
            background = theme.accent_active if (self._hover or self._pressed) else theme.accent
            return background, theme.on_accent, background
        if disabled:
            return theme.button_disabled_bg, theme.button_disabled_fg, theme.button_border
        background = theme.button_hover if (self._hover or self._pressed) else theme.button_bg
        return background, theme.button_fg, theme.button_border

    def _on_configure(self, event):
        self._last_size = (event.width, event.height)
        self._redraw()

    def _redraw(self):
        width, height = self._last_size
        if width <= 1 or height <= 1:
            width, height = self._req_size
        if width <= 1 or height <= 1:
            return
        try:
            self.delete("all")
            size, bold, _padx, _pady, radius = self._spec()
            background, foreground, border = self._colors()
            draw_rounded_rect(self, 0, 0, width, height, radius,
                              fill=background, outline=border)
            item = self.create_text(0, 0, text=self._text, fill=foreground,
                                    font=self._font(size, bold), anchor="nw")
            left, top, right, bottom = self.bbox(item)
            # 按文字实际像素包围盒居中，使左右留白差不超过 1 像素。
            self.coords(item, (width - (right - left)) // 2 - left,
                        (height - (bottom - top)) // 2 - top)
        except tk.TclError:
            pass

    def _sync_cursor(self):
        try:
            super().configure(cursor="hand2" if self._state == "normal" else "arrow")
        except tk.TclError:
            pass

    def _enter(self, _event):
        self._hover = True
        self._redraw()

    def _leave(self, _event):
        self._hover = False
        self._pressed = False
        self._redraw()

    def _press(self, _event):
        if self._state != "normal":
            return
        self._pressed = True
        self._redraw()

    def _release(self, event):
        if not self._pressed:
            return
        self._pressed = False
        inside = 0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height()
        self._redraw()
        if inside and self._state == "normal" and self._command is not None:
            self._command()

    def invoke(self):
        if self._state == "normal" and self._command is not None:
            self._command()

    def configure(self, cnf=None, **kwargs):
        if isinstance(cnf, dict):
            kwargs = {**cnf, **kwargs}
            cnf = None
        special = {key: kwargs.pop(key) for key in ("text", "state", "style") if key in kwargs}
        if cnf is not None:
            result = super().configure(cnf, **kwargs) if kwargs else super().configure(cnf)
        else:
            result = super().configure(**kwargs) if kwargs else super().configure()
        if special and getattr(self, "_ready", False):
            if "text" in special:
                self._text = str(special["text"])
            if "state" in special:
                self._state = special["state"]
            if "style" in special:
                self._style = special["style"]
            self._sync_cursor()
            self._resize()
            self._redraw()
        return result

    config = configure

    def cget(self, key):
        if key == "text":
            return self._text
        if key == "state":
            return self._state
        if key == "style":
            return self._style
        return super().cget(key)

    __getitem__ = cget

    def apply_theme(self, theme: Theme):
        self._theme = theme
        try:
            super().configure(bg=_parent_surface(self.master, theme))
        except tk.TclError:
            pass
        self._redraw()
