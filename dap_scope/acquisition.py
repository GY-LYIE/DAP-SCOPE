import bisect
import csv
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from operator import attrgetter
from statistics import median
from typing import Protocol


# Cortex-M 目标使用小端字节序，显式类型也用于界面选项和地址对齐校验。
FORMATS = {
    "u8": struct.Struct("<B"), "i8": struct.Struct("<b"),
    "u16": struct.Struct("<H"), "i16": struct.Struct("<h"),
    "u32": struct.Struct("<I"), "i32": struct.Struct("<i"),
    "f32": struct.Struct("<f"),
}
# 保持 8 路常用配置，并允许直接测试 10 路采样。
MAX_CHANNELS = 10
BUFFER_ROWS = 50_000
HIGH_RATE_HZ = 2000  # 定速达到 2 kHz 时启用忙等和采样子进程优先级设置。
Value = int | float | None


@dataclass(frozen=True)
class Channel:
    name: str
    address: int
    kind: str

    def __post_init__(self):
        if not self.name.strip() or any(c in self.name for c in "\r\n\t"):
            raise ValueError("请输入单行通道名称。")
        if self.kind not in FORMATS:
            raise ValueError("请选择有效的数据类型。")
        size = FORMATS[self.kind].size
        # 紧凑结构体可以包含非对齐成员，地址仍需容纳完整的采样宽度。
        if not 0 <= self.address <= (1 << 32) - size:
            raise ValueError(f"请输入能容纳 {size} 字节的有效 32 位地址。")


@dataclass(frozen=True)
class Sample:
    sequence: int
    time_us: int
    read_us: int
    missed_before: int
    values: tuple[Value, ...]


class SampleSink(Protocol):
    # 原地记录和跨进程发批次共用采样设置，None 表示最大速率。
    rate_hz: int | None

    def append(self, sample: Sample) -> None: ...


@dataclass(frozen=True)
class Stats:
    count: int
    missed: int
    read_errors: int
    overwritten: int
    hz: float


class Capture:
    def __init__(self, channels: tuple[Channel, ...], rate_hz: int | None, source: str):
        self.channels = channels
        self.rate_hz = rate_hz
        self.source = source
        self._rows = deque(maxlen=BUFFER_ROWS)
        self._lock = threading.Lock()
        self._count = self._missed = self._read_errors = self._first_us = 0

    def append(self, sample: Sample):
        self.append_batch((sample,))

    def append_batch(self, samples: tuple[Sample, ...]):
        if not samples:
            return
        # 每批只持锁一次，时间线可以在批次间读取完整快照。
        with self._lock:
            if not self._count:
                self._first_us = samples[0].time_us
            self._rows.extend(samples)
            self._count += len(samples)
            self._missed += sum(sample.missed_before for sample in samples)
            self._read_errors += sum(sample.values.count(None) for sample in samples)

    def bounds(self) -> tuple[int, int] | None:
        with self._lock:
            if self._rows:
                return self._rows[0].time_us, self._rows[-1].time_us
        return None

    def window(self, start_us: float, end_us: float) -> list[Sample]:
        # 从最新一端扫描，实时窗口无需遍历完整的环形缓冲区。
        with self._lock:
            rows = []
            for sample in reversed(self._rows):
                if sample.time_us < start_us:
                    break
                if sample.time_us <= end_us:
                    rows.append(sample)
        rows.reverse()
        return rows

    def nearest(self, time_us: float, start_us: float, end_us: float) -> Sample | None:
        # 游标直接找缓冲区里的原始样本，避免依赖已抽稀的绘图数据。
        with self._lock:
            index = bisect.bisect_left(self._rows, time_us, key=attrgetter("time_us"))
            candidates = (self._rows[i] for i in range(max(0, index - 1), min(len(self._rows), index + 1)))
            visible = (sample for sample in candidates if start_us <= sample.time_us <= end_us)
            return min(visible, key=lambda sample: abs(sample.time_us - time_us), default=None)

    def around(self, sequence: int | None, count: int) -> list[Sample]:
        return self.page(count, sequence=sequence)[3]

    def page(self, count: int, *, start: int | None = None,
             sequence: int | None = None) -> tuple[int, int, int, list[Sample]]:
        # 滑块按实际写入行数计量，漏点序号不占行。绝对行号在环形缓冲覆盖时保持稳定。
        with self._lock:
            length = len(self._rows)
            first = self._count - length
            if sequence is not None:
                index = bisect.bisect_left(self._rows, sequence, key=attrgetter("sequence")) - count // 2
            else:
                index = length if start is None else start - first
            offset = max(0, min(length - count, index))
            rows = [self._rows[i] for i in range(offset, min(length, offset + count))]
            return first, first + offset, length, rows

    def snapshot(self) -> list[Sample]:
        with self._lock:
            return list(self._rows)

    def stats(self) -> Stats:
        with self._lock:
            elapsed = self._rows[-1].time_us - self._first_us if self._rows else 0
            hz = (self._count - 1) * 1_000_000 / elapsed if elapsed else 0.0
            return Stats(self._count, self._missed, self._read_errors,
                         self._count - len(self._rows), hz)

    def export(self, path):
        rows = self.snapshot()
        labels = [f"{c.name} [{c.kind} @ 0x{c.address:08X}]" for c in self.channels]
        with open(path, "w", newline="", encoding="utf-8-sig") as output:
            writer = csv.writer(output)
            writer.writerow(["sequence", "time_us", "read_us", "missed_before", "source", *labels])
            for sample in rows:
                writer.writerow([sample.sequence, sample.time_us, sample.read_us,
                                 sample.missed_before, self.source, *sample.values])


def record(capture: SampleSink, stop,
           read: Callable[[float], tuple[Value, ...]]):
    # 最大速率没有目标周期，每轮读取并写入后直接开始下一轮。
    rate_hz = capture.rate_hz
    period = round(1_000_000_000 / rate_hz) if rate_hz is not None else None
    # 高频定速为最后 200 µs 留出忙等窗口，吸收部分 Windows sleep 过冲。
    spin_ns = 200_000 if rate_hz is not None and rate_hz >= HIGH_RATE_HZ else 0
    epoch = deadline = time.perf_counter_ns()
    # 用最近 15 个实际轮间隔的中位数抵抗偶发停顿，窗口填满后才估算漏点。
    intervals = deque(maxlen=15)
    previous_midpoint = None
    sequence = 0
    failures = 0
    while not stop.is_set():
        if period is not None:
            remaining_ns = deadline - time.perf_counter_ns()
            # 长等待可由停止事件唤醒，最后 20 ms 改用 Python 3.11+ 的高分辨率 sleep。
            if remaining_ns > 20_000_000:
                if stop.wait((remaining_ns - 20_000_000) / 1_000_000_000):
                    return
                remaining_ns = deadline - time.perf_counter_ns()
            sleep_ns = remaining_ns - spin_ns
            if sleep_ns > 0:
                time.sleep(sleep_ns / 1_000_000_000)
            if spin_ns:
                while time.perf_counter_ns() < deadline:
                    pass
            if stop.is_set():
                return
        started = time.perf_counter_ns()
        missed = 0
        if period is not None:
            # 定速模式跳过已过期周期，防止连续补采掩盖漏点。
            missed = max(0, (started - deadline) // period)
            deadline += (missed + 1) * period
        values = read((started - epoch) / 1_000_000_000)
        ended = time.perf_counter_ns()
        # 多通道依次读取，记录整轮起止的中点以及读取占用的时间。
        midpoint = (started + ended) // 2
        if period is None:
            if previous_midpoint is not None and midpoint > previous_midpoint:
                interval = midpoint - previous_midpoint
                if len(intervals) == intervals.maxlen:
                    # 当前间隔只进入下一轮的基线。本轮只计超过正常一轮的整段间隔。
                    missed = max(0, interval // median(intervals) - 1)
                intervals.append(interval)
            previous_midpoint = midpoint
        sequence += missed + 1
        capture.append(Sample(sequence, (midpoint - epoch) // 1_000,
                              (ended - started) // 1_000, missed, values))
        failures = failures + 1 if all(value is None for value in values) else 0
        if failures >= 5:  # 连续五轮全部读失败时结束采样，并保留已写入的样本。
            raise RuntimeError("连续 5 轮均无法读取。请检查探针连接、SRAM 地址和目标供电。")
