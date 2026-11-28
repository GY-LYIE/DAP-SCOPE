import bisect
import csv
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from operator import attrgetter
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
    # 原地记录和跨进程发批次使用同一采样节拍。
    rate_hz: int

    def append(self, sample: Sample) -> None: ...


@dataclass(frozen=True)
class Stats:
    count: int
    missed: int
    read_errors: int
    overwritten: int
    hz: float


class Capture:
    def __init__(self, channels: tuple[Channel, ...], rate_hz: int, source: str):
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
    # 每轮以主机单调时钟计时。超期后跳过过期周期，防止连续补采掩盖漏点。
    period = round(1_000_000_000 / capture.rate_hz)
    epoch = deadline = time.perf_counter_ns()
    sequence = 0
    failures = 0
    while not stop.is_set():
        wait = (deadline - time.perf_counter_ns()) / 1_000_000_000
        # 长等待可由停止事件唤醒。最后 20 ms 用 Python 3.11+ 的高分辨率 sleep，
        # 避免 Windows 上 Event.wait 的计时粒度压低实际频率。
        if wait > 0.020 and stop.wait(wait - 0.020):
            return
        remaining = (deadline - time.perf_counter_ns()) / 1_000_000_000
        if remaining > 0:
            time.sleep(remaining)
        if stop.is_set():
            return
        started = time.perf_counter_ns()
        missed = max(0, (started - deadline) // period)
        sequence += missed + 1
        deadline += (missed + 1) * period
        values = read((started - epoch) / 1_000_000_000)
        ended = time.perf_counter_ns()
        # 多通道依次读取，记录整轮起止的中点以及读取占用的时间。
        capture.append(Sample(sequence, (started + ended - 2 * epoch) // 2_000,
                              (ended - started) // 1_000, missed, values))
        failures = failures + 1 if all(value is None for value in values) else 0
        if failures >= 5:  # 连续五轮全部读失败时结束采样，并保留已写入的样本。
            raise RuntimeError("连续 5 轮均无法读取。请检查探针连接、SRAM 地址和目标供电。")
