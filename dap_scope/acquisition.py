import bisect
import csv
import io
import re
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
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
BUFFER_ROWS = 200_000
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
class RTTField:
    """RTT 帧内字段定义，只包含名称和数据类型，不使用 RAM 地址。"""

    name: str
    kind: str

    def __post_init__(self):
        if not self.name.strip() or any(c in self.name for c in "\r\n\t"):
            raise ValueError("请输入单行字段名称。")
        if self.kind not in FORMATS:
            raise ValueError("请选择有效的数据类型。")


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


def capture_filename(source: str, when: datetime | None = None, index: int = 0) -> str:
    """生成带采样来源前缀的默认 CSV 文件名，RTT 与 SWD 通道读取分开命名。"""
    stamp = (when or datetime.now()).strftime("%Y%m%d-%H%M%S")
    prefix = "RTT" if source.endswith("-rtt") else "SWD"
    suffix = f"-{index}" if index else ""
    return f"{prefix}-{stamp}{suffix}.csv"


def _csv_labels(channels: tuple[Channel | RTTField, ...]) -> list[str]:
    return [f"{c.name} [{c.kind} @ 0x{c.address:08X}]" if isinstance(c, Channel)
            else f"{c.name} [{c.kind}]" for c in channels]


class Capture:
    def __init__(self, channels: tuple[Channel, ...], rate_hz: int | None, source: str,
                 maxlen: int | None = BUFFER_ROWS, *, archive_dir=None):
        self.channels = channels
        self.rate_hz = rate_hz
        self.source = source
        self._rows = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._count = self._missed = self._read_errors = self._first_us = 0
        # 启用后，环形缓冲将被挤出的旧样本按顺序追加到 captures/ 下的 CSV。
        self._archive_dir = archive_dir
        self._archive_file = None
        self._archive_writer = None
        self._archive_path = None
        self._archive_error = ""
        self._archive_last_sequence: int | None = None
        self._archive_closed = False

    def append(self, sample: Sample):
        self.append_batch((sample,))

    def append_batch(self, samples: tuple[Sample, ...]):
        if not samples:
            return
        count = len(samples)
        missed = sum(sample.missed_before for sample in samples)
        read_errors = sum(sample.values.count(None) for sample in samples)
        first_time = samples[0].time_us
        # 每批只持锁一次，时间线可以在批次间读取完整快照。
        with self._lock:
            if not self._count:
                self._first_us = first_time
            if self._archive_dir is not None and not self._archive_closed:
                maxlen = self._rows.maxlen
                if maxlen is not None and len(self._rows) + len(samples) > maxlen:
                    overflow = len(self._rows) + len(samples) - maxlen
                    evicted = []
                    from_rows = min(overflow, len(self._rows))
                    for _ in range(from_rows):
                        evicted.append(self._rows.popleft())
                    from_new = overflow - from_rows
                    if from_new:
                        evicted.extend(samples[:from_new])
                        samples = samples[from_new:]
                    self._archive_rows_locked(evicted)
            self._rows.extend(samples)
            self._count += count
            self._missed += missed
            self._read_errors += read_errors

    def _archive_rows_locked(self, rows):
        if not rows or self._archive_error or self._archive_closed:
            return
        if self._archive_last_sequence is not None:
            rows = [row for row in rows if row.sequence > self._archive_last_sequence]
        if not rows:
            return
        try:
            if self._archive_file is None:
                self._archive_dir.mkdir(parents=True, exist_ok=True)
                now = datetime.now()
                path = self._archive_dir / capture_filename(self.source, now)
                index = 1
                while path.exists():
                    path = self._archive_dir / capture_filename(self.source, now, index)
                    index += 1
                output = open(path, "w", newline="", encoding="utf-8-sig")
                writer = csv.writer(output)
                writer.writerow(["sequence", "time_us", "source", *_csv_labels(self.channels)])
                self._archive_file, self._archive_writer = output, writer
                self._archive_path = path.resolve()
            for sample in rows:
                self._archive_writer.writerow(
                    [sample.sequence, sample.time_us, self.source, *sample.values])
            self._archive_last_sequence = rows[-1].sequence
        except OSError as exc:
            self._archive_error = str(exc) or type(exc).__name__

    def archive_flush(self, *, final=False):
        # 暂停时把内存缓冲中尚未写入的行补齐并刷盘；停止时再关闭文件。
        if self._archive_dir is None:
            return
        with self._lock:
            if self._archive_closed:
                return
            if self._archive_last_sequence is None:
                pending = list(self._rows)
            else:
                pending = [row for row in self._rows
                           if row.sequence > self._archive_last_sequence]
            self._archive_rows_locked(pending)
            if self._archive_file is not None:
                try:
                    self._archive_file.flush()
                    if final:
                        self._archive_file.close()
                except OSError as exc:
                    self._archive_error = str(exc) or type(exc).__name__
            if final:
                self._archive_file = None
                self._archive_writer = None
                self._archive_closed = True

    @property
    def archive_path(self):
        with self._lock:
            return self._archive_path

    @property
    def archive_error(self):
        with self._lock:
            return self._archive_error

    @property
    def archive_enabled(self) -> bool:
        return self._archive_dir is not None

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
        labels = _csv_labels(self.channels)
        with open(path, "w", newline="", encoding="utf-8-sig") as output:
            writer = csv.writer(output)
            writer.writerow(["sequence", "time_us", "source", *labels])
            for sample in rows:
                writer.writerow([sample.sequence, sample.time_us, self.source, *sample.values])


_CSV_CHANNEL = re.compile(r"^(.*?)\s*\[([A-Za-z0-9_]+)\s*@\s*0x([0-9A-Fa-f]+)\]\s*$")
_CSV_RTT_FIELD = re.compile(r"^(.*?)\s*\[([A-Za-z0-9_]+)\]\s*$")
_META_COLUMNS = {"sequence", "time_us", "read_us", "missed_before", "source"}


def _parse_channel_header(text: str, index: int):
    cleaned = " ".join(text.split())
    match = _CSV_CHANNEL.match(text)
    if match:
        name, kind, address = match.group(1).strip(), match.group(2), match.group(3)
        try:
            return Channel(name, int(address, 16), kind)
        except ValueError:
            pass
    match = _CSV_RTT_FIELD.match(text)
    if match:
        name, kind = match.group(1).strip(), match.group(2)
        try:
            return RTTField(name, kind)
        except ValueError:
            pass
    # 非本程序导出的列按通用浮点通道处理，仍可使用游标与样本表。
    return Channel(cleaned or f"变量{index + 1}", index, "f32")


def _parse_cell(text: str, kind: str):
    text = text.strip()
    if not text:
        return None
    if kind == "f32":
        try:
            return float(text)
        except ValueError:
            return None
    try:
        return int(text)
    except ValueError:
        try:
            return int(float(text))
        except (ValueError, OverflowError):
            return None


def load_csv(path) -> Capture:
    # 读取本程序导出的 CSV，也兼容含时间列与数值列的其他 CSV 文件。
    with open(path, newline="", encoding="utf-8-sig") as source:
        text = source.read()
    if not text.strip():
        raise ValueError("CSV 文件为空。")
    if '"' in text:
        reader = csv.reader(io.StringIO(text, newline=""))
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError("CSV 文件为空。")
        row_iter = enumerate(reader, start=2)
    else:
        # 程序导出的数值 CSV 不含引号，按行拆分可显著加快大文件加载。
        lines = text.splitlines()
        header = lines[0].split(",")
        row_iter = ((line_number, line.split(","))
                    for line_number, line in enumerate(lines[1:], start=2)
                    if line.strip())
    names = [name.strip() for name in header]
    lowered = [name.lower() for name in names]
    if "time_us" not in lowered:
        raise ValueError("CSV 缺少 time_us 列。")
    indices = {name: lowered.index(name) if name in lowered else None
               for name in ("sequence", "time_us", "read_us", "missed_before", "source")}
    channel_columns = [(i, name) for i, name in enumerate(names)
                       if lowered[i] not in _META_COLUMNS]
    if not channel_columns:
        raise ValueError("CSV 中没有可绘制的数值列。")
    channels = tuple(_parse_channel_header(name, slot)
                     for slot, (_, name) in enumerate(channel_columns))
    channel_indices = [i for i, _ in channel_columns]
    f32_only = all(channel.kind == "f32" for channel in channels)
    time_index = indices["time_us"]
    sequence_index = indices["sequence"]
    read_index = indices["read_us"]
    missed_index = indices["missed_before"]
    source_index = indices["source"]
    samples = []
    export_source = None
    sequence_fallback = 0
    last_sequence = 0

    for line_number, row in row_iter:
        if not row or all(not value.strip() for value in row):
            continue
        row_len = len(row)
        time_text = row[time_index].strip() if time_index < row_len else ""
        try:
            time_us = int(time_text)
        except ValueError:
            raise ValueError(f"第 {line_number} 行的 time_us 无效。")
        sequence_fallback += 1
        if sequence_index is not None and sequence_index < row_len:
            try:
                sequence = int(row[sequence_index].strip())
            except ValueError:
                sequence = sequence_fallback
        else:
            sequence = sequence_fallback
        if sequence <= last_sequence:
            sequence = last_sequence + 1
        last_sequence = sequence
        if read_index is None:
            read_us = 0
        else:
            read_text = row[read_index].strip() if read_index < row_len else ""
            try:
                read_us = int(read_text) if read_text else 0
            except ValueError:
                read_us = 0
        if missed_index is None:
            missed_before = 0
        else:
            missed_text = row[missed_index].strip() if missed_index < row_len else ""
            try:
                missed_before = int(missed_text) if missed_text else 0
            except ValueError:
                missed_before = 0
        if export_source is None and source_index is not None:
            source_text = row[source_index].strip() if source_index < row_len else ""
            export_source = source_text or None
        if f32_only:
            try:
                values = tuple(float(row[index]) for index in channel_indices)
            except (IndexError, ValueError):
                values = tuple(_parse_cell(row[index] if index < row_len else "", "f32")
                               for index in channel_indices)
        else:
            values = tuple(
                _parse_cell(row[index] if index < row_len else "", channel.kind)
                for index, channel in zip(channel_indices, channels))
        samples.append(Sample(sequence, time_us, read_us, missed_before, values))
    if not samples:
        raise ValueError("CSV 中没有样本行。")
    capture = Capture(channels, None, export_source or str(path), maxlen=None)
    capture.append_batch(tuple(samples))
    return capture


def record(capture: SampleSink, stop,
           read: Callable[[float], tuple[Value, ...]], pause=None):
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

    def wait_while_paused():
        nonlocal epoch, deadline, previous_midpoint
        flush = getattr(capture, "flush", None)
        if callable(flush):
            try:
                flush(wait=False)
            except TypeError:
                flush()
        paused_at = time.perf_counter_ns()
        while pause.is_set() and not stop.is_set():
            time.sleep(0.01)
        if stop.is_set():
            return True
        paused_ns = time.perf_counter_ns() - paused_at
        # 暂停时段不写入时间轴，恢复后不把停顿统计为漏点。
        epoch += paused_ns
        if period is not None:
            deadline += paused_ns
        elif previous_midpoint is not None:
            previous_midpoint += paused_ns
        return False

    while not stop.is_set():
        if pause is not None and pause.is_set():
            if wait_while_paused():
                return
            continue
        if period is not None:
            remaining_ns = deadline - time.perf_counter_ns()
            # 长等待可由停止事件唤醒，最后 20 ms 改用 Python 3.11+ 的高分辨率 sleep。
            if remaining_ns > 20_000_000:
                while remaining_ns > 20_000_000 and not stop.is_set():
                    if pause is not None and pause.is_set():
                        break
                    if stop.wait(min((remaining_ns - 20_000_000) / 1_000_000_000, 0.05)):
                        return
                    remaining_ns = deadline - time.perf_counter_ns()
                if pause is not None and pause.is_set():
                    continue
                if stop.is_set():
                    return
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
