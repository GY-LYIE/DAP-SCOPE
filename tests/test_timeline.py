import math
import random
import tkinter as tk
import unittest

from dap_scope.acquisition import Capture, Sample
from dap_scope.timeline import (
    Timeline, _clamp_view, _clip_segment, _curve_coords, _ruler_ticks,
    _same_point, _scroll_start, _signed_value, _tick_step, _time_unit,
    display_value, short_time, timebase_label,
)
from tests.helpers import make_channels


def reference_coords(points, start_us, end_us, lower, upper,
                     left, bottom, x_scale, y_scale):
    """Previous point-list clipping + pixel mapping pipeline used as regression oracle."""
    if len(points) == 1:
        instant, value = points[0]
        if start_us <= instant <= end_us and lower <= value <= upper:
            return [[round(left + (instant - start_us) * x_scale),
                     round(bottom - (value - lower) * y_scale)]]
        return []
    visible = []
    segments = []
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        clipped = _clip_segment(x0, y0, x1, y1, start_us, end_us, lower, upper)
        if clipped is None:
            if visible:
                segments.append(visible)
                visible = []
            continue
        start, end = clipped
        if visible and _same_point(visible[-1], start):
            if not _same_point(visible[-1], end):
                visible.append(end)
            continue
        if visible:
            segments.append(visible)
            visible = []
        if not _same_point(start, end):
            visible = [start, end]
    if visible:
        segments.append(visible)
    result = []
    for segment in segments:
        coords = []
        for instant, value in segment:
            x = round(left + (instant - start_us) * x_scale)
            y = round(bottom - (value - lower) * y_scale)
            if len(coords) >= 4 and coords[-1] == coords[-3] == y:
                coords[-2] = x
            elif not coords or coords[-2] != x or coords[-1] != y:
                coords.extend((x, y))
        result.append(coords)
    return result


class TimelineHelperTests(unittest.TestCase):
    def test_clip_segment_inside_crossing_and_outside(self):
        self.assertEqual(_clip_segment(0, 0, 10, 10, 0, 10, 0, 10), ((0, 0), (10, 10)))
        start, end = _clip_segment(-5, 0, 5, 0, 0, 10, -10, 10)
        self.assertAlmostEqual(start[0], 0.0)
        self.assertEqual(end, (5, 0))
        # 进入视窗的线段未裁剪端复用原始端点。
        clipped = _clip_segment(-5, 1, 2, 1, 0, 10, -10, 10)
        self.assertEqual(clipped[1], (2, 1))
        start, end = _clip_segment(0, 0, 10, 20, 0, 10, -10, 10)
        self.assertEqual(start, (0, 0))
        self.assertAlmostEqual(end[0], 5.0)
        self.assertAlmostEqual(end[1], 10.0)
        self.assertIsNone(_clip_segment(-5, 20, -1, 20, 0, 10, 0, 10))
        self.assertIsNone(_clip_segment(-1, 0, -2, 1, 0, 10, -10, 10))

    def test_curve_coords_basic_and_horizontal_merge(self):
        # 全部在视窗内：直接换算像素坐标。
        self.assertEqual(
            list(_curve_coords([(0, 0), (10, 10)], 0, 10, -5, 15, 20, 100, 5.0, 2.5)),
            [[20, 88, 70, 62]])
        # 水平段合并为两端点。
        coords = list(_curve_coords(
            [(0, 0), (1, 0), (2, 0), (3, 0)], 0, 3, -1, 1, 0, 10, 10.0, 2.0))
        self.assertEqual(coords, [[0, 8, 30, 8]])
        # 单点、重复点和视窗外单点。
        self.assertEqual(
            list(_curve_coords([(5, 1)], 0, 10, 0, 2, 0, 10, 10.0, 5.0)),
            [[50, 5]])
        self.assertEqual(
            list(_curve_coords([(5, 5)], 0, 10, 0, 2, 0, 10, 10.0, 5.0)), [])
        self.assertEqual(
            list(_curve_coords([(2, 1), (2, 1)], 0, 10, 0, 2, 0, 10, 10.0, 5.0)),
            [[20, 5]])
        # 折线穿出视窗后重新进入，应输出两段独立折线。
        points = [(0, 0), (5, 1), (8, 5), (10, 1), (15, 0)]
        lines = list(_curve_coords(points, 0, 15, 0, 2, 0, 10, 10.0, 5.0))
        self.assertEqual(len(lines), 2)
        self.assertGreaterEqual(len(lines[0]), 4)
        self.assertGreaterEqual(len(lines[1]), 4)
        self.assertEqual(len(lines[0]) % 2, 0)
        self.assertEqual(len(lines[1]) % 2, 0)

    def test_curve_coords_matches_reference_pipeline(self):
        rng = random.Random(20261218)
        for _ in range(300):
            points = []
            t = rng.uniform(-10, 10)
            for _ in range(rng.randint(0, 50)):
                t += rng.choice((0, rng.uniform(0, 2)))
                value = rng.choice((rng.uniform(-5, 5), rng.randint(-2, 2)))
                points.append((round(t, 3), round(value, 3)))
            start, end = sorted((rng.uniform(-5, 10), rng.uniform(-5, 10)))
            lower, upper = sorted((rng.uniform(-3, 3), rng.uniform(-3, 3)))
            x_scale = (1578 - 46) / (end - start)
            y_scale = (520 - 4) / (upper - lower)
            expected = reference_coords(points, start, end, lower, upper,
                                        46, 520, x_scale, y_scale)
            actual = list(_curve_coords(points, start, end, lower, upper,
                                        46, 520, x_scale, y_scale))
            self.assertEqual(actual, expected, msg=f"points={points}")

    def test_curve_coords_applies_channel_scale_and_offset(self):
        points = [(0, -1.0), (1, 0.5), (2, 4.0), (3, 1.0), (4, -3.0)]
        scaled_points = [(t, value * 2.5 + 4.0) for t, value in points]
        for start, end in ((0, 4), (0.5, 3.2), (-1, 5)):
            expected = reference_coords(scaled_points, start, end, 0.0, 10.0,
                                        20, 120, 30.0, 10.0)
            actual = list(_curve_coords(points, start, end, 0.0, 10.0,
                                        20, 120, 30.0, 10.0, 2.5, 4.0))
            self.assertEqual(actual, expected)
        # 单点缩放后按变换值判断是否在纵轴范围内。
        self.assertEqual(
            list(_curve_coords([(5, 2.0)], 0, 10, 0.0, 5.0, 0, 10, 1.0, 1.0, 2.0, 0.0)),
            [[5, 6]])
        self.assertEqual(
            list(_curve_coords([(5, 2.0)], 0, 10, 0.0, 5.0, 0, 10, 1.0, 1.0, 3.0, 0.0)),
            [])
        self.assertEqual(_signed_value(0.0), "0")
        self.assertEqual(_signed_value(2.5), "+2.5")
        self.assertEqual(_signed_value(-3), "-3")

    def test_display_and_scale_helpers(self):
        self.assertEqual(display_value(None), "—")
        self.assertEqual(display_value(1.23456789, 4), "1.235")
        self.assertEqual(display_value(7), "7")
        self.assertEqual(short_time(0), "0 µs")
        self.assertEqual(short_time(1500), "1.500 ms")
        self.assertEqual(short_time(1_250_000), "1.250000 s")
        self.assertEqual(short_time(5, signed=True), "+5 µs")
        self.assertEqual(timebase_label(1000), "1 ms / Div")
        self.assertEqual(timebase_label(100_000), "100 ms / Div")
        self.assertEqual(_time_unit(1_000_000), (1_000_000, "s"))
        self.assertEqual(_tick_step(10, 5), 2)
        self.assertEqual(_tick_step(0.3, 5), 0.1)
        self.assertEqual(list(_ruler_ticks(0, 10, 2)), [0, 1, 2, 3, 4, 5])
        self.assertEqual(_clamp_view(-5, 2, 0, 10), 0)
        self.assertEqual(_clamp_view(20, 2, 0, 10), 8)
        self.assertEqual(_scroll_start(("moveto", "0.5"), 0, 20, 0, 100), 50)
        self.assertEqual(_scroll_start(("scroll", "1", "units"), 10, 20, 0, 100), 12)


class TimelineTkTests(unittest.TestCase):
    def test_cursor_menu_deletes_a_b_or_all_cursors(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:  # pragma: no cover - headless environments
            self.skipTest(f"Tk unavailable: {exc}")
        try:
            try:
                root.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            root.geometry("700x400")
            changed = []
            timeline = Timeline(root, lambda: changed.append(True))
            timeline.pack(fill="both", expand=True)
            root.update()
            rows = (Sample(1, 0, 1, 0, (1.0,)), Sample(2, 1000, 1, 0, (2.0,)))
            timeline.select(rows[0])
            timeline.select_b(rows[1])
            self.assertEqual(timeline.selected, rows[0])
            self.assertEqual(timeline.selected_b, rows[1])

            menu = timeline._cursor_menu()
            try:
                self.assertEqual(menu.entrycget(0, "label"), "删除 A 游标")
                self.assertEqual(menu.entrycget(1, "label"), "删除 B 游标")
                self.assertEqual(menu.entrycget(3, "label"), "删除全部游标")
                self.assertEqual(menu.entrycget(0, "state"), "normal")
                self.assertEqual(menu.entrycget(1, "state"), "normal")
                self.assertEqual(menu.entrycget(3, "state"), "normal")
                before = len(changed)
                menu.invoke(0)
                self.assertIsNone(timeline.selected)
                self.assertEqual(timeline.selected_b, rows[1])
                self.assertGreater(len(changed), before)
            finally:
                menu.destroy()

            menu = timeline._cursor_menu()
            try:
                self.assertEqual(menu.entrycget(0, "state"), "disabled")
                self.assertEqual(menu.entrycget(1, "state"), "normal")
                self.assertEqual(menu.entrycget(3, "state"), "normal")
                menu.invoke(1)
                self.assertIsNone(timeline.selected_b)
            finally:
                menu.destroy()

            menu = timeline._cursor_menu()
            try:
                self.assertEqual(menu.entrycget(0, "state"), "disabled")
                self.assertEqual(menu.entrycget(1, "state"), "disabled")
                self.assertEqual(menu.entrycget(3, "state"), "disabled")
            finally:
                menu.destroy()

            # 清除全部游标同时结束悬停预览并通知重绘。
            timeline.select(rows[0])
            timeline.select_b(rows[1])
            timeline._hover = (120, 120)
            before = len(changed)
            timeline.clear_cursors()
            self.assertIsNone(timeline.selected)
            self.assertIsNone(timeline.selected_b)
            self.assertIsNone(timeline._hover)
            self.assertGreater(len(changed), before)
            # 已无游标时再次清除不触发额外重绘。
            before = len(changed)
            timeline.clear_cursors()
            self.assertEqual(len(changed), before)
        finally:
            root.destroy()

    def test_timeline_draw_smoke(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:  # pragma: no cover - headless environments
            self.skipTest(f"Tk unavailable: {exc}")
        try:
            try:
                root.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            root.geometry("900x500")
            timeline = Timeline(root, lambda: None)
            timeline.pack(fill="both", expand=True)
            root.update()
            channels = make_channels("f32", "f32")
            capture = Capture(channels, None, "test", maxlen=None)
            rows = tuple(
                Sample(index + 1, index * 1000, 1, 0,
                       (math.sin(index / 10), math.cos(index / 10)))
                for index in range(300)
            )
            capture.append_batch(rows)
            timeline.timebase_us = 50_000
            timeline.span = timeline.timebase_us * timeline._time_divisions
            timeline.set_capture(capture)
            root.update()
            timeline.draw()
            root.update()
            wave_keys = [key for key in timeline._items if key[0] in ("wave", "dot")]
            self.assertGreaterEqual(len(wave_keys), 2)

            # 隐藏通道后不再保留该通道的波形对象。
            timeline.set_hidden({0})
            timeline.draw()
            hidden_waves = [key for key in timeline._items if key[0] in ("wave", "dot")]
            self.assertTrue(all(key[1] != 0 for key in hidden_waves))
            self.assertGreaterEqual(len(hidden_waves), 1)

            # 游标、缩放和适应操作。
            timeline.set_hidden(set())
            timeline.select(rows[150])
            timeline.draw()
            timeline.fit_x(50_000)
            timeline.draw()
            timeline.zoom_x(1)
            timeline.fit_y()
            timeline.draw()
            root.update()
            self.assertIsNotNone(timeline.selected)

            # 双游标与每通道显示缩放：A 为主游标，B 不改变样本表选中项。
            timeline.select(rows[100])
            timeline.select_b(rows[220])
            timeline.set_scales({0: (2.0, 10.0)})
            self.assertEqual(timeline.selected.sequence, rows[100].sequence)
            self.assertEqual(timeline.selected_b.sequence, rows[220].sequence)
            self.assertEqual(timeline.scales, {0: (2.0, 10.0)})
            timeline.fit_x(50_000)
            timeline.draw()
            root.update()
            keys = set(timeline._cursor_items)
            self.assertIn("pinned", keys)
            self.assertIn("pinned_b", keys)
            texts = [timeline.itemcget(ident, "text")
                     for ident, _, _ in timeline._cursor_items.values()
                     if timeline.type(ident) == "text"]
            self.assertTrue(any(text.startswith("A ") and "Δt" in text for text in texts))
            self.assertTrue(any(text.startswith("B ") for text in texts))
            self.assertTrue(any("Δ" in text for text in texts))
            timeline.set_scales({0: (1.0, 0.0)})
            self.assertEqual(timeline.scales, {})
            timeline.set_follow()
            self.assertIsNone(timeline.selected)
            self.assertIsNone(timeline.selected_b)
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
