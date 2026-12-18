import bisect
import math
from collections import deque

from .acquisition import Capture, ColumnarCapture, Sample, Value


Point = tuple[int, int | float]


def _append_extremes(result, points):
    # 每个有效区间保留首尾和极值，按原始顺序连接以保留尖峰。
    if len(points) <= 4:
        result.extend(points)
        return
    low = min(range(len(points)), key=lambda index: points[index][1])
    high = max(range(len(points)), key=lambda index: points[index][1])
    result.extend(points[index] for index in sorted({0, low, high, len(points) - 1}))


def _valid_point(sample: Sample | None, channel_index: int) -> Point | None:
    if sample is None:
        return None
    value = sample.values[channel_index]
    if value is None or not math.isfinite(value):
        return None
    return sample.time_us, value


def _summarize(rows: list[Sample], channel_count: int) -> list[list[Point | None]]:
    channels = []
    for index in range(channel_count):
        result = []
        valid: list[Point] = []
        for row in rows:
            value: Value = row.values[index]
            if value is not None and math.isfinite(value):
                valid.append((row.time_us, value))
                continue
            # 仅实际无效值断线，调度漏点不再切割曲线。
            if valid:
                _append_extremes(result, valid)
                valid.clear()
            if not result or result[-1] is not None:
                result.append(None)
        if valid:
            _append_extremes(result, valid)
        channels.append(result)
    return channels


def _summarize_columnar(capture: ColumnarCapture, left: int, right: int,
                        channel_count: int) -> list[list[Point | None]]:
    # 与 _summarize 相同规则，直接读取列数组，不为每个样本创建 Sample 对象。
    times = capture._times
    channels = []
    for channel_index in range(channel_count):
        column = capture._columns[channel_index]
        valid = capture._valid[channel_index]
        result: list[Point | None] = []
        points: list[Point] = []
        for index in range(left, right):
            if valid[index]:
                value = column[index]
                if math.isfinite(value):
                    points.append((times[index], value))
                    continue
            if points:
                _append_extremes(result, points)
                points.clear()
            if not result or result[-1] is not None:
                result.append(None)
        if points:
            _append_extremes(result, points)
        channels.append(result)
    return channels


class _Column:
    def __init__(self, index: int, capture: ColumnarCapture | None = None):
        self.index = index
        self.rows: list[Sample] = []
        self.summary = None
        self._capture = capture
        self._start = 0
        self._end = 0

    def add_index(self, index: int):
        if self._end == self._start:
            self._start = index
        self._end = index + 1
        self.summary = None

    def first_time(self):
        if self._capture is not None:
            return self._capture._times[self._start]
        return self.rows[0].time_us

    def points(self, start_us: float, end_us: float, channel_count: int):
        if self._capture is not None:
            capture = self._capture
            times = capture._times
            if start_us > times[self._start] or end_us < times[self._end - 1]:
                left = bisect.bisect_left(times, start_us, self._start, self._end)
                right = bisect.bisect_right(times, end_us, left, self._end)
                return _summarize_columnar(capture, left, right, channel_count)
            if self.summary is None:
                self.summary = _summarize_columnar(capture, self._start, self._end, channel_count)
            return self.summary
        if start_us > self.rows[0].time_us or end_us < self.rows[-1].time_us:
            # 视窗两端按原始时间裁剪，避免屏外极值进入自动量程。
            rows = [row for row in self.rows if start_us <= row.time_us <= end_us]
            return _summarize(rows, channel_count)
        if self.summary is None:
            self.summary = _summarize(self.rows, channel_count)
        return self.summary


class Waveform:
    def __init__(self):
        self._capture: Capture | ColumnarCapture | None = None
        self._column_us = 0
        self._columns: deque[_Column] = deque()
        self._start_us: int | None = None
        self._through_us: float | None = None
        self._last_sequence = 0

    def curves(self, capture: Capture | ColumnarCapture, start_us: float, end_us: float,
               column_us: int) -> tuple[list[list[list[Point]]], float, float]:
        first_column = math.floor(start_us / column_us)
        first_us = first_column * column_us
        if (capture is not self._capture or column_us != self._column_us or
                first_us < self._start_us or first_us > self._through_us):
            self._capture = capture
            self._column_us = column_us
            self._columns.clear()
            self._last_sequence = 0
            self._through_us = first_us
        self._start_us = first_us

        # 时间列固定在采样时钟上。滚动时共享时间分桶，只追加新到样本并丢弃离屏列。
        while self._columns and self._columns[0].index < first_column:
            self._columns.popleft()
        if end_us >= self._through_us:
            if isinstance(capture, ColumnarCapture):
                times = capture._times
                sequences = capture._sequences
                count = capture._count
                left = max(bisect.bisect_right(sequences, self._last_sequence, 0, count),
                           bisect.bisect_left(times, first_us, 0, count))
                right = bisect.bisect_right(times, end_us, left, count)
                for position in range(left, right):
                    time_us = times[position]
                    index = time_us // column_us
                    if not self._columns or self._columns[-1].index != index:
                        self._columns.append(_Column(index, capture))
                    column = self._columns[-1]
                    column.add_index(position)
                    self._last_sequence = sequences[position]
            else:
                for row in capture.window(self._through_us, end_us):
                    if row.sequence <= self._last_sequence:
                        continue
                    index = row.time_us // column_us
                    if not self._columns or self._columns[-1].index != index:
                        self._columns.append(_Column(index))
                    column = self._columns[-1]
                    column.rows.append(row)
                    column.summary = None
                    self._last_sequence = row.sequence
            self._through_us = end_us

        count = len(capture.channels)
        curves: list[list[list[Point]]] = [[] for _ in range(count)]
        segments: list[list[Point]] = [[] for _ in range(count)]
        low, high = math.inf, -math.inf
        for column in self._columns:
            if column.first_time() > end_us:
                break
            for index, points in enumerate(column.points(start_us, end_us, count)):
                segment = segments[index]
                for point in points:
                    if point is None:
                        if segment:
                            curves[index].append(segment)
                            segment = segments[index] = []
                        continue
                    value = point[1]
                    if value < low:
                        low = value
                    if value > high:
                        high = value
                    if len(segment) >= 2 and segment[-1][1] == segment[-2][1] == value:
                        # 合并水平段的中间点，减少传给 Canvas 的坐标。
                        segment[-1] = point
                    else:
                        segment.append(point)
        for curve, segment in zip(curves, segments):
            if segment:
                curve.append(segment)
        self._extend_edges(capture, curves, start_us, end_us)
        return curves, low, high

    @staticmethod
    def _extend_edges(capture, curves, start_us: float, end_us: float):
        # 相邻样本可能落在视窗两侧；补上它们，折线才能从视窗边缘进出而不是凭空截断。
        before, first, last, after = capture.boundary_samples(start_us, end_us)
        for index, curve in enumerate(curves):
            before_point = _valid_point(before, index)
            after_point = _valid_point(after, index)
            if not curve:
                # 视窗落在两个相邻有效样本之间时仍画出穿过视窗的线段。
                if first is None and before_point is not None and after_point is not None:
                    curve.append([before_point, after_point])
                continue
            if (before_point is not None and first is not None
                    and curve[0][0][0] == first.time_us):
                curve[0].insert(0, before_point)
            if (after_point is not None and last is not None
                    and curve[-1][-1][0] == last.time_us):
                curve[-1].append(after_point)
