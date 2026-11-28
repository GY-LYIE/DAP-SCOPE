import math
from collections import deque

from .acquisition import Capture, Sample, Value


Point = tuple[int, int | float]


def _append_extremes(result, points):
    # 每个有效区间保留首尾和极值，按原始顺序连接以保留尖峰。
    if len(points) <= 4:
        result.extend(points)
        return
    low = min(range(len(points)), key=lambda index: points[index][1])
    high = max(range(len(points)), key=lambda index: points[index][1])
    result.extend(points[index] for index in sorted({0, low, high, len(points) - 1}))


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


class _Column:
    def __init__(self, index: int):
        self.index = index
        self.rows: list[Sample] = []
        self.summary = None

    def points(self, start_us: float, end_us: float, channel_count: int):
        if start_us > self.rows[0].time_us or end_us < self.rows[-1].time_us:
            # 视窗两端按原始时间裁剪，避免屏外极值进入自动量程。
            rows = [row for row in self.rows if start_us <= row.time_us <= end_us]
            return _summarize(rows, channel_count)
        if self.summary is None:
            self.summary = _summarize(self.rows, channel_count)
        return self.summary


class Waveform:
    def __init__(self):
        self._capture: Capture | None = None
        self._column_us = 0
        self._columns: deque[_Column] = deque()
        self._start_us: int | None = None
        self._through_us: float | None = None
        self._last_sequence = 0

    def curves(self, capture: Capture, start_us: float, end_us: float,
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
            if column.rows[0].time_us > end_us:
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
        return curves, low, high
