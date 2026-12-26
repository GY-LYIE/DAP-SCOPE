import bisect
import csv
import queue
import re
import struct
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Protocol


# Cortex-M 目标使用小端字节序，显式类型也用于界面选项和地址对齐校验。
FORMATS = {
    "u8": struct.Struct("<B"), "i8": struct.Struct("<b"),
    "u16": struct.Struct("<H"), "i16": struct.Struct("<h"),
    "u32": struct.Struct("<I"), "i32": struct.Struct("<i"),
    "f32": struct.Struct("<f"),
}
# 变量采样通道与 RTT 帧字段各自独立支持最多 16 个。
MAX_CHANNELS = 16
MAX_RTT_FIELDS = 16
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
    """实时采样环形缓冲：按列保存数组，满容量后覆盖最旧行。"""

    def __init__(self, channels: tuple[Channel, ...], rate_hz: int | None, source: str,
                 maxlen: int | None = BUFFER_ROWS, *, archive_dir=None):
        if maxlen is not None and maxlen < 0:
            raise ValueError("maxlen 不能为负数。")
        self.channels = channels
        self.rate_hz = rate_hz
        self.source = source
        self._capacity = maxlen
        self._length = 0
        self._head = 0
        self._sequences = array("q")
        self._times = array("q")
        self._read_us = array("q")
        self._missed_before = array("q")
        self._value_columns = [array("d") if channel.kind == "f32" else array("q")
                               for channel in channels]
        self._valid_columns = [bytearray() for _ in channels]
        self._empty_values = [0.0 if channel.kind == "f32" else 0 for channel in channels]
        self._lock = threading.Lock()
        self._count = self._missed = self._read_errors = self._first_us = 0
        # 启用后，被挤出的旧样本经有界队列交给后台线程按顺序写入 CSV。
        self._archive_dir = archive_dir
        self._archive_file = None
        self._archive_writer = None
        self._archive_path = None
        self._archive_error = ""
        self._archive_last_sequence: int | None = None
        self._archive_closed = False
        self._archive_closing = False
        self._archive_queued_sequence: int | None = None
        self._archive_lock = threading.Lock()
        self._archive_queue = queue.Queue(maxsize=256) if archive_dir is not None else None
        self._archive_thread = None
        if archive_dir is not None:
            self._archive_thread = threading.Thread(
                target=self._archive_worker, name="DAP Scope 溢出转存", daemon=True)
            self._archive_thread.start()

    @property
    def maxlen(self) -> int | None:
        return self._capacity

    def append(self, sample: Sample):
        self.append_batch((sample,))

    def _physical(self, index: int) -> int:
        cap = self._capacity
        if cap is None:
            return index
        return (self._head + index) % cap

    def _store_row_locked(self, position: int, overwrite: bool, sample: Sample):
        values = sample.values
        if overwrite:
            self._sequences[position] = sample.sequence
            self._times[position] = sample.time_us
            self._read_us[position] = sample.read_us
            self._missed_before[position] = sample.missed_before
            for index in range(len(self._value_columns)):
                value = values[index]
                if value is None:
                    self._value_columns[index][position] = self._empty_values[index]
                    self._valid_columns[index][position] = 0
                else:
                    self._value_columns[index][position] = value
                    self._valid_columns[index][position] = 1
        else:
            self._sequences.append(sample.sequence)
            self._times.append(sample.time_us)
            self._read_us.append(sample.read_us)
            self._missed_before.append(sample.missed_before)
            for index in range(len(self._value_columns)):
                value = values[index]
                if value is None:
                    self._value_columns[index].append(self._empty_values[index])
                    self._valid_columns[index].append(0)
                else:
                    self._value_columns[index].append(value)
                    self._valid_columns[index].append(1)

    def _sample_locked(self, logical_index: int) -> Sample:
        position = self._physical(logical_index)
        values = tuple(column[position] if valid[position] else None
                       for column, valid in zip(self._value_columns, self._valid_columns))
        return Sample(
            self._sequences[position],
            self._times[position],
            self._read_us[position],
            self._missed_before[position],
            values,
        )

    def _iter_samples_locked(self, start: int, end: int):
        for logical_index in range(start, end):
            yield self._sample_locked(logical_index)

    def _lower_bound_time_locked(self, value: float, lo: int = 0) -> int:
        hi = self._length
        times = self._times
        capacity = self._capacity
        head = self._head
        while lo < hi:
            mid = (lo + hi) // 2
            position = mid if capacity is None else (head + mid) % capacity
            if times[position] < value:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def _upper_bound_time_locked(self, value: float, lo: int = 0) -> int:
        hi = self._length
        times = self._times
        capacity = self._capacity
        head = self._head
        while lo < hi:
            mid = (lo + hi) // 2
            position = mid if capacity is None else (head + mid) % capacity
            if times[position] <= value:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def _lower_bound_sequence_locked(self, value: int) -> int:
        lo, hi = 0, self._length
        sequences = self._sequences
        capacity = self._capacity
        head = self._head
        while lo < hi:
            mid = (lo + hi) // 2
            position = mid if capacity is None else (head + mid) % capacity
            if sequences[position] < value:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def _upper_bound_sequence_locked(self, value: int) -> int:
        lo, hi = 0, self._length
        sequences = self._sequences
        capacity = self._capacity
        head = self._head
        while lo < hi:
            mid = (lo + hi) // 2
            position = mid if capacity is None else (head + mid) % capacity
            if sequences[position] <= value:
                lo = mid + 1
            else:
                hi = mid
        return lo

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
            capacity = self._capacity
            with self._archive_lock:
                archive_active = (self._archive_dir is not None
                                  and not self._archive_closed
                                  and not self._archive_closing)
            evicted = [] if archive_active else None
            for sample in samples:
                if capacity == 0:
                    if evicted is not None:
                        evicted.append(sample)
                elif capacity is not None and self._length == capacity:
                    if evicted is not None:
                        evicted.append(self._sample_locked(0))
                    position = self._head
                    self._store_row_locked(position, True, sample)
                    self._head = (position + 1) % capacity
                else:
                    self._store_row_locked(len(self._times), False, sample)
                    self._length += 1
                if evicted is not None and len(evicted) >= 4096:
                    self._archive_enqueue_rows_locked(evicted)
                    evicted.clear()
            if evicted:
                self._archive_enqueue_rows_locked(evicted)
            self._count += count
            self._missed += missed
            self._read_errors += read_errors

    def append_columns(self, sequences: bytes, times: bytes, read_us: bytes,
                       missed_before: bytes, columns: tuple[bytes, ...]):
        # RTT 等连续帧流按列传输：接收端直接从整块字节重建数组并批量写入环形缓冲。
        values = [array("q") for _ in range(4)]
        for target, raw in zip(values, (sequences, times, read_us, missed_before)):
            target.frombytes(raw)
        count = len(values[1])
        if not count:
            return
        column_values = []
        for target, raw in zip(self._value_columns, columns):
            column = array(target.typecode)
            column.frombytes(raw)
            column_values.append(column)
        if (len(column_values) != len(self._value_columns)
                or any(len(value) != count for value in (*values, *column_values))):
            raise ValueError("列式样本批次长度不一致。")
        seq_column, time_column, read_column, missed_column = values
        missed = sum(missed_column)
        valid_data = b"\x01" * count
        with self._lock:
            if not self._count:
                self._first_us = time_column[0]
            capacity = self._capacity
            with self._archive_lock:
                archive_active = (self._archive_dir is not None
                                  and not self._archive_closed
                                  and not self._archive_closing)
            if archive_active and capacity is not None:
                final_length = min(capacity, self._length + count)
                evicted_total = self._length + count - final_length
                if evicted_total:
                    evicted = [self._sample_locked(index)
                               for index in range(min(evicted_total, self._length))]
                    for index in range(evicted_total - len(evicted)):
                        evicted.append(Sample(
                            seq_column[index], time_column[index], read_column[index],
                            missed_column[index],
                            tuple(column[index] for column in column_values)))
                    self._archive_enqueue_rows_locked(evicted)
            if capacity != 0:
                sources = [
                    (self._sequences, seq_column), (self._times, time_column),
                    (self._read_us, read_column), (self._missed_before, missed_column),
                    *zip(self._value_columns, column_values),
                    *((valid, valid_data) for valid in self._valid_columns),
                ]
                if capacity is None or self._length + count <= capacity:
                    for target, data in sources:
                        target.extend(data)
                    self._length += count
                else:
                    free = capacity - self._length
                    if free > 0:
                        for target, data in sources:
                            target.extend(data[:free])
                    remaining = count - free
                    head = self._head
                    if remaining >= capacity:
                        head = (head + remaining) % capacity
                        start = free + remaining - capacity
                        for target, data in sources:
                            self._write_ring_locked(target, data[start:count], head)
                    else:
                        for target, data in sources:
                            self._write_ring_locked(target, data[free:], head)
                        head = (head + remaining) % capacity
                    self._head = head
                    self._length = capacity
            self._count += count
            self._missed += missed

    def _write_ring_locked(self, column, data, start: int):
        # 按环形位置把整段数据写入固定容量列数组，跨末尾时拆成两段切片赋值。
        capacity = self._capacity
        total = len(data)
        position = 0
        cursor = start
        while position < total:
            take = min(total - position, capacity - cursor)
            column[cursor:cursor + take] = data[position:position + take]
            position += take
            cursor = (cursor + take) % capacity

    def _archive_enqueue_rows_locked(self, rows):
        # 仅入队，不持锁写盘；队列满时短暂等待后台线程消费。
        if not rows or self._archive_queue is None:
            return
        queued = self._archive_queued_sequence
        if queued is not None:
            rows = [row for row in rows if row.sequence > queued]
            if not rows:
                return
        self._archive_queued_sequence = rows[-1].sequence
        self._archive_queue.put(("rows", rows))

    def _archive_snapshot_locked(self, start):
        if start >= self._length:
            return None
        end = self._length
        cap = self._capacity
        def slice_column(column):
            if cap is None:
                return column[start:end]
            count = end - start
            physical = (self._head + start) % cap
            if physical + count <= cap:
                return column[physical:physical + count]
            return column[physical:] + column[:physical + count - cap]
        return (slice_column(self._sequences),
                slice_column(self._times),
                [slice_column(column) for column in self._value_columns],
                [slice_column(valid) for valid in self._valid_columns])

    def _archive_worker(self):
        last_sequence = None
        while True:
            item = self._archive_queue.get()
            if item[0] == "rows":
                try:
                    last_sequence = self._archive_write_samples(item[1], last_sequence)
                except Exception as exc:
                    self._archive_record_error(exc)
                    self._archive_publish_sequence(last_sequence)
                continue
            _, snapshot, final, done = item
            try:
                if snapshot is not None:
                    last_sequence = self._archive_write_snapshot(snapshot, last_sequence)
            except Exception as exc:
                self._archive_record_error(exc)
                self._archive_publish_sequence(last_sequence)
            try:
                self._archive_flush_file(final)
            except Exception as exc:
                self._archive_record_error(exc)
            finally:
                done.set()
            if final:
                return

    def _archive_ensure_file(self):
        if self._archive_file is not None:
            return
        self._archive_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        path = self._archive_dir / capture_filename(self.source, now)
        index = 1
        while path.exists():
            path = self._archive_dir / capture_filename(self.source, now, index)
            index += 1
        output = open(path, "w", newline="", encoding="utf-8-sig")
        try:
            writer = csv.writer(output)
            writer.writerow(["sequence", "time_us", "source", *_csv_labels(self.channels)])
        except Exception:
            output.close()
            raise
        self._archive_file, self._archive_writer = output, writer
        with self._archive_lock:
            self._archive_path = path.resolve()

    def _archive_write_samples(self, rows, last_sequence):
        if self._archive_error:
            return last_sequence
        try:
            for sample in rows:
                if last_sequence is not None and sample.sequence <= last_sequence:
                    continue
                self._archive_ensure_file()
                self._archive_writer.writerow(
                    [sample.sequence, sample.time_us, self.source, *sample.values])
                last_sequence = sample.sequence
        except OSError as exc:
            self._archive_record_error(exc)
        finally:
            self._archive_publish_sequence(last_sequence)
        return last_sequence

    def _archive_write_snapshot(self, snapshot, last_sequence):
        if self._archive_error:
            return last_sequence
        sequences, times, columns, valid_columns = snapshot
        column_count = len(columns)
        try:
            for index in range(len(times)):
                sequence = sequences[index]
                if last_sequence is not None and sequence <= last_sequence:
                    continue
                self._archive_ensure_file()
                values = [columns[column][index] if valid_columns[column][index] else None
                          for column in range(column_count)]
                self._archive_writer.writerow(
                    [sequence, times[index], self.source, *values])
                last_sequence = sequence
        except OSError as exc:
            self._archive_record_error(exc)
        finally:
            self._archive_publish_sequence(last_sequence)
        return last_sequence

    def _archive_publish_sequence(self, last_sequence):
        if last_sequence is not None:
            with self._archive_lock:
                self._archive_last_sequence = last_sequence

    def _archive_record_error(self, exc):
        with self._archive_lock:
            if not self._archive_error:
                self._archive_error = str(exc) or type(exc).__name__

    def _archive_flush_file(self, final):
        output = self._archive_file
        if output is not None:
            try:
                output.flush()
            except Exception as exc:
                self._archive_record_error(exc)
        if final:
            if output is not None:
                try:
                    output.close()
                except Exception as exc:
                    self._archive_record_error(exc)
            self._archive_file = None
            self._archive_writer = None
            with self._archive_lock:
                self._archive_closed = True

    def archive_flush(self, *, final=False):
        # 把队列中已有行及内存缓冲尚未转存的行补齐；停止时刷盘并关闭文件。
        if self._archive_dir is None:
            return
        with self._lock:
            with self._archive_lock:
                if self._archive_closed or self._archive_closing:
                    return
                if final:
                    self._archive_closing = True
            queued = self._archive_queued_sequence
            start = 0 if queued is None else self._upper_bound_sequence_locked(queued)
            snapshot = self._archive_snapshot_locked(start)
            if snapshot is not None and len(snapshot[0]):
                self._archive_queued_sequence = int(snapshot[0][-1])
            done = threading.Event()
            self._archive_queue.put(("flush", snapshot, final, done))
        done.wait()

    @property
    def archive_path(self):
        with self._archive_lock:
            return self._archive_path

    @property
    def archive_error(self):
        with self._archive_lock:
            return self._archive_error

    @property
    def archive_enabled(self) -> bool:
        return self._archive_dir is not None

    def bounds(self) -> tuple[int, int] | None:
        with self._lock:
            if self._length:
                first = self._physical(0)
                last = self._physical(self._length - 1)
                return self._times[first], self._times[last]
        return None

    def window(self, start_us: float, end_us: float) -> list[Sample]:
        with self._lock:
            if not self._length:
                return []
            left = self._lower_bound_time_locked(start_us)
            right = self._upper_bound_time_locked(end_us, left)
            if left >= right:
                return []
            return [self._sample_locked(index) for index in range(left, right)]

    def boundary_samples(self, start_us: float, end_us: float):
        with self._lock:
            if not self._length:
                return None, None, None, None
            first_index = self._lower_bound_time_locked(start_us)
            last_index = self._upper_bound_time_locked(end_us, first_index)
            before = self._sample_locked(first_index - 1) if first_index > 0 else None
            first = self._sample_locked(first_index) if first_index < last_index else None
            last = self._sample_locked(last_index - 1) if first_index < last_index else None
            after = self._sample_locked(last_index) if last_index < self._length else None
            return before, first, last, after

    def nearest(self, time_us: float, start_us: float, end_us: float) -> Sample | None:
        # 游标直接找缓冲区里的原始样本，避免依赖已抽稀的绘图数据。
        with self._lock:
            if not self._length:
                return None
            index = self._lower_bound_time_locked(time_us)
            candidates = []
            for logical_index in (index - 1, index):
                if 0 <= logical_index < self._length:
                    position = self._physical(logical_index)
                    instant = self._times[position]
                    if start_us <= instant <= end_us:
                        candidates.append(self._sample_locked(logical_index))
            return min(candidates, key=lambda sample: abs(sample.time_us - time_us), default=None)

    def around(self, sequence: int | None, count: int) -> list[Sample]:
        return self.page(count, sequence=sequence)[3]

    def page(self, count: int, *, start: int | None = None,
             sequence: int | None = None) -> tuple[int, int, int, list[Sample]]:
        # 滑块按实际写入行数计量，漏点序号不占行。绝对行号在环形缓冲覆盖时保持稳定。
        with self._lock:
            length = self._length
            first = self._count - length
            if sequence is not None:
                index = self._lower_bound_sequence_locked(sequence) - count // 2
            else:
                index = length if start is None else start - first
            offset = max(0, min(length - count, index))
            rows = [self._sample_locked(i) for i in range(offset, min(length, offset + count))]
            return first, first + offset, length, rows

    def snapshot(self) -> list[Sample]:
        with self._lock:
            return [self._sample_locked(index) for index in range(self._length)]

    def stats(self) -> Stats:
        with self._lock:
            if self._length:
                elapsed = self._times[self._physical(self._length - 1)] - self._first_us
            else:
                elapsed = 0
            hz = (self._count - 1) * 1_000_000 / elapsed if elapsed else 0.0
            return Stats(self._count, self._missed, self._read_errors,
                         self._count - self._length, hz)

    def export(self, path):
        # 在锁内复制列式数组，随后在锁外流式写出，避免阻塞采样接收。
        with self._lock:
            length = self._length
            head = self._head
            capacity = self._capacity
            sequences = self._sequences[:]
            times = self._times[:]
            columns = [column[:] for column in self._value_columns]
            valid_columns = [bytearray(valid) for valid in self._valid_columns]
        labels = _csv_labels(self.channels)
        with open(path, "w", newline="", encoding="utf-8-sig") as output:
            writer = csv.writer(output)
            writer.writerow(["sequence", "time_us", "source", *labels])
            for logical_index in range(length):
                position = (logical_index if capacity is None
                            else (head + logical_index) % capacity)
                values = [column[position] if valid[position] else None
                          for column, valid in zip(columns, valid_columns)]
                writer.writerow([sequences[position], times[position], self.source, *values])


class ColumnarCapture:
    """只读列式历史记录：按列保存数组，按需生成 Sample，降低大 CSV 内存占用。"""

    def __init__(self, channels, source, *, sequences, times, read_us, missed_before,
                 columns, valid, missed=0, read_errors=0):
        self.channels = tuple(channels)
        self.rate_hz = None
        self.source = source
        self._sequences = sequences
        self._times = times
        self._read_us = read_us
        self._missed_before = missed_before
        self._columns = tuple(columns)
        self._valid = tuple(valid)
        self._count = len(times)
        self._missed = missed
        self._read_errors = read_errors
        elapsed = times[-1] - times[0] if self._count else 0
        hz = (self._count - 1) * 1_000_000 / elapsed if elapsed else 0.0
        self._stats = Stats(self._count, missed, read_errors, 0, hz)

    def _publish_progress(self, missed: int, read_errors: int, source: str | None = None):
        # 后台加载每完成一批行后发布当前已写入的行数，界面只读取已发布范围。
        if source is not None:
            self.source = source
        count = len(self._times)
        elapsed = self._times[-1] - self._times[0] if count else 0
        hz = (count - 1) * 1_000_000 / elapsed if elapsed else 0.0
        self._missed = missed
        self._read_errors = read_errors
        self._stats = Stats(count, missed, read_errors, 0, hz)
        self._count = count

    @property
    def archive_enabled(self) -> bool:
        return False

    @property
    def archive_path(self):
        return None

    @property
    def archive_error(self) -> str:
        return ""

    def _row(self, index: int) -> Sample:
        values = tuple(column[index] if valid[index] else None
                       for column, valid in zip(self._columns, self._valid))
        return Sample(
            self._sequences[index],
            self._times[index],
            self._read_us[index] if self._read_us is not None else 0,
            self._missed_before[index] if self._missed_before is not None else 0,
            values,
        )

    def bounds(self) -> tuple[int, int] | None:
        count = self._count
        if not count:
            return None
        return self._times[0], self._times[count - 1]

    def window(self, start_us: float, end_us: float) -> list[Sample]:
        count = self._count
        if not count:
            return []
        left = bisect.bisect_left(self._times, start_us, 0, count)
        right = bisect.bisect_right(self._times, end_us, left, count)
        if left >= right:
            return []
        return [self._row(index) for index in range(left, right)]

    def boundary_samples(self, start_us: float, end_us: float):
        count = self._count
        if not count:
            return None, None, None, None
        times = self._times
        first_index = bisect.bisect_left(times, start_us, 0, count)
        last_index = bisect.bisect_right(times, end_us, first_index, count)
        before = self._row(first_index - 1) if first_index > 0 else None
        first = self._row(first_index) if first_index < last_index else None
        last = self._row(last_index - 1) if first_index < last_index else None
        after = self._row(last_index) if last_index < count else None
        return before, first, last, after

    def nearest(self, time_us: float, start_us: float, end_us: float) -> Sample | None:
        count = self._count
        if not count:
            return None
        index = bisect.bisect_left(self._times, time_us, 0, count)
        candidates = []
        for position in (index - 1, index):
            if 0 <= position < count:
                instant = self._times[position]
                if start_us <= instant <= end_us:
                    candidates.append(self._row(position))
        return min(candidates, key=lambda sample: abs(sample.time_us - time_us), default=None)

    def around(self, sequence: int | None, count: int) -> list[Sample]:
        return self.page(count, sequence=sequence)[3]

    def page(self, count: int, *, start: int | None = None,
             sequence: int | None = None) -> tuple[int, int, int, list[Sample]]:
        length = self._count
        first = 0
        if sequence is not None:
            index = bisect.bisect_left(self._sequences, sequence, 0, length) - count // 2
        else:
            index = length if start is None else start - first
        offset = max(0, min(length - count, index))
        end = min(length, offset + count)
        return first, offset, length, [self._row(i) for i in range(offset, end)]

    def snapshot(self) -> list[Sample]:
        return [self._row(index) for index in range(self._count)]

    def stats(self) -> Stats:
        return self._stats

    def export(self, path):
        labels = _csv_labels(self.channels)
        with open(path, "w", newline="", encoding="utf-8-sig") as output:
            writer = csv.writer(output)
            writer.writerow(["sequence", "time_us", "source", *labels])
            for index in range(self._count):
                values = [column[index] if valid[index] else None
                          for column, valid in zip(self._columns, self._valid)]
                writer.writerow([self._sequences[index], self._times[index], self.source, *values])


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


def _file_has_quotes(path, cancel=None) -> bool:
    with open(path, "rb") as source:
        while True:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("已取消 CSV 加载。")
            chunk = source.read(1 << 20)
            if not chunk:
                return False
            if b'"' in chunk:
                return True


def load_csv(path, *, cancel=None, progress=None) -> ColumnarCapture:
    # 读取本程序导出的 CSV，也兼容含时间列与数值列的其他 CSV 文件。
    if cancel is not None and cancel.is_set():
        raise InterruptedError("已取消 CSV 加载。")
    quoted = _file_has_quotes(path, cancel)
    with open(path, newline="", encoding="utf-8-sig") as source:
        if quoted:
            reader = csv.reader(source)
            try:
                header = next(reader)
            except StopIteration:
                raise ValueError("CSV 文件为空。")
        else:
            # 程序导出的数值 CSV 不含引号，逐行流式读取并直接写入列数组。
            header_line = source.readline()
            if not header_line.strip():
                raise ValueError("CSV 文件为空。")
            header = header_line.rstrip("\r\n").split(",")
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
    sequences = array("q")
    times = array("q")
    read_column = array("q") if read_index is not None else None
    missed_column = array("q") if missed_index is not None else None
    value_columns = [array("d") if channel.kind == "f32" else array("q")
                     for channel in channels]
    valid_columns = [bytearray() for _ in channels]
    empty_values = [0.0 if channel.kind == "f32" else 0 for channel in channels]
    missed_total = 0
    read_errors = 0
    export_source = None
    sequence_fallback = 0
    last_sequence = 0
    capture = ColumnarCapture(
        channels, str(path),
        sequences=sequences, times=times,
        read_us=read_column, missed_before=missed_column,
        columns=value_columns, valid=valid_columns)

    if quoted:
        def iter_rows():
            with open(path, newline="", encoding="utf-8-sig") as source:
                reader = csv.reader(source)
                next(reader, None)
                for index, row in enumerate(reader, start=2):
                    yield index, row
    else:
        def iter_rows():
            with open(path, newline="", encoding="utf-8-sig") as source:
                source.readline()
                for index, line in enumerate(source, start=2):
                    if line.strip():
                        yield index, line.rstrip("\r\n").split(",")

    for line_number, row in iter_rows():
        # 每 2048 行检查一次取消事件，切换文件时可及时停止旧的大文件解析。
        if cancel is not None and not (line_number & 0x7FF) and cancel.is_set():
            raise InterruptedError("已取消 CSV 加载。")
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
        sequences.append(sequence)
        times.append(time_us)
        if read_index is None:
            read_us = 0
        else:
            read_text = row[read_index].strip() if read_index < row_len else ""
            try:
                read_us = int(read_text) if read_text else 0
            except ValueError:
                read_us = 0
            read_column.append(read_us)
        if missed_index is None:
            missed_before = 0
        else:
            missed_text = row[missed_index].strip() if missed_index < row_len else ""
            try:
                missed_before = int(missed_text) if missed_text else 0
            except ValueError:
                missed_before = 0
            missed_column.append(missed_before)
        missed_total += missed_before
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
        for column, valid, empty, value in zip(value_columns, valid_columns,
                                               empty_values, values):
            if value is None:
                column.append(empty)
                valid.append(0)
                read_errors += 1
            else:
                column.append(value)
                valid.append(1)
        if progress is not None and not (len(times) & 0x3FFF):
            # 每 16384 行发布一次已写入的数据，界面可先显示当前可见区间。
            capture._publish_progress(missed_total, read_errors, export_source or str(path))
            progress(capture)
    if not times:
        raise ValueError("CSV 中没有样本行。")
    capture._publish_progress(missed_total, read_errors, export_source or str(path))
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
