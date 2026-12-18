import math
import tempfile
import unittest
from pathlib import Path

from dap_scope.acquisition import Capture, Sample, load_csv
from dap_scope.waveform import Waveform, _append_extremes, _summarize
from tests.helpers import make_channels


class SummarizeTests(unittest.TestCase):
    def test_append_extremes_keeps_edges_and_extrema_in_time_order(self):
        result = []
        points = [(0, 1), (1, 5), (2, -2), (3, 3), (4, 2)]
        _append_extremes(result, points)
        self.assertEqual(result, [points[0], points[1], points[2], points[4]])
        short = [(0, 1), (1, 2)]
        result = []
        _append_extremes(result, short)
        self.assertEqual(result, short)

    def test_summarize_breaks_on_missing_and_non_finite_values(self):
        rows = [
            Sample(1, 0, 0, 0, (1.0, None)),
            Sample(2, 10, 0, 0, (2.0, float("nan"))),
            Sample(3, 20, 0, 0, (None, 3.0)),
            Sample(4, 30, 0, 0, (4.0, float("inf"))),
            Sample(5, 40, 0, 0, (5.0, 6.0)),
        ]
        summary = _summarize(rows, 2)
        self.assertEqual(summary[0], [(0, 1.0), (10, 2.0), None, (30, 4.0), (40, 5.0)])
        self.assertEqual(summary[1], [None, (20, 3.0), None, (40, 6.0)])


class WaveformTests(unittest.TestCase):
    def test_curves_summarize_bucket_extrema_and_extents(self):
        channels = make_channels("f32", "f32")
        capture = Capture(channels, None, "test", maxlen=None)
        rows = []
        for index in range(20):
            value = 1.0 if index != 7 else 10.0
            rows.append(Sample(index + 1, index * 10, 1, 0, (value, -value)))
        capture.append_batch(tuple(rows))
        waveform = Waveform()
        curves, low, high = waveform.curves(capture, 0, 190, column_us=100)
        self.assertEqual(low, -10.0)
        self.assertEqual(high, 10.0)
        self.assertEqual(len(curves), 2)
        # 每列保留首尾与极值，首列应包含样本 0 的 1.0 和样本 7 的 10.0。
        self.assertIn((0, 1.0), curves[0][0])
        self.assertIn((70, 10.0), curves[0][0])
        self.assertEqual(curves[1][0][0], (0, -1.0))
        # 同一列缓存命中后结果保持一致。
        curves_again, low_again, high_again = waveform.curves(capture, 0, 190, column_us=100)
        self.assertEqual(curves_again, curves)
        self.assertEqual((low_again, high_again), (low, high))

    def test_boundary_samples_keep_lines_continuous_at_high_zoom(self):
        channels = make_channels("f32")
        capture = Capture(channels, None, "test", maxlen=None)
        capture.append_batch((
            Sample(1, 0, 1, 0, (0.0,)),
            Sample(2, 1000, 1, 0, (1.0,)),
            Sample(3, 2000, 1, 0, (2.0,)),
        ))
        waveform = Waveform()
        # 视窗落在样本间隙：补入前后样本连接线段。
        curves, low, high = waveform.curves(capture, 400, 550, column_us=1000)
        self.assertEqual(curves[0], [[(0, 0.0), (1000, 1.0)]])
        self.assertEqual((low, high), (math.inf, -math.inf))
        # 视窗只包含中间样本：左右各补一个相邻样本。
        curves, low, high = waveform.curves(capture, 950, 1050, column_us=1000)
        self.assertEqual(curves[0], [[(0, 0.0), (1000, 1.0), (2000, 2.0)]])
        self.assertEqual((low, high), (1.0, 1.0))

    def test_invalid_samples_split_segments_and_ignore_boundaries(self):
        channels = make_channels("f32")
        capture = Capture(channels, None, "test", maxlen=None)
        capture.append_batch((
            Sample(1, 0, 1, 0, (0.0,)),
            Sample(2, 100, 1, 0, (None,)),
            Sample(3, 200, 1, 0, (2.0,)),
            Sample(4, 300, 1, 0, (float("nan"),)),
            Sample(5, 400, 1, 0, (4.0,)),
        ))
        waveform = Waveform()
        curves, low, high = waveform.curves(capture, 100, 400, column_us=1000)
        self.assertEqual(curves[0], [[(200, 2.0)], [(400, 4.0)]])
        # 视窗外边界样本不参与自动量程。
        self.assertEqual((low, high), (2.0, 4.0))

    def test_columnar_history_matches_capture_path(self):
        channels = make_channels("f32", "i32")
        capture = Capture(channels, None, "test", maxlen=None)
        rows = []
        for index in range(60):
            time_us = index * 25
            values = (index % 7 * 0.25, index % 5 - 2)
            rows.append(Sample(index + 1, time_us, 1, 0, values))
        capture.append_batch(tuple(rows))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data.csv"
            capture.export(path)
            loaded = load_csv(path)
        for start, end, column_us in ((0, 1500, 100), (300, 900, 50), (1400, 1500, 1000)):
            with self.subTest(start=start, end=end, column_us=column_us):
                expected = Waveform().curves(capture, start, end, column_us)
                actual = Waveform().curves(loaded, start, end, column_us)
                self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
