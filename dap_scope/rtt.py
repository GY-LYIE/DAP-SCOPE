import queue
import struct
import threading
import time
from array import array
from dataclasses import dataclass
from typing import NamedTuple

from .acquisition import Channel, FORMATS, Sample


RTT_ID = b"SEGGER RTT"
RTT_HEADER_SIZE = 24  # 16 字节标识 + 上行/下行通道数量各 4 字节。
RTT_DESCRIPTOR_SIZE = 24  # 名称、缓冲区地址、大小、WrOff、RdOff、Flags 各 4 字节。


@dataclass(frozen=True)
class RTTConfig:
    # 控制块地址在主机侧解析完成，采样子进程只负责连接和读取。
    address: int
    channel: int


class RTTError(RuntimeError):
    pass


def _read_bytes(target, address: int, size: int, description: str) -> bytes:
    try:
        data = bytes(target.read_memory_block8(address, size))
    except Exception as exc:
        raise RTTError(f"{description}失败（0x{address:08X}）：{str(exc) or type(exc).__name__}") from exc
    if len(data) != size:
        raise RTTError(f"{description}不完整（期望 {size} 字节，实际 {len(data)} 字节）。")
    return data


class RTTBufferLayout(NamedTuple):
    descriptor_addr: int
    buffer_addr: int
    size: int


def read_rtt_layout(target, control_block: int, channel: int) -> RTTBufferLayout:
    """读取并校验 SEGGER RTT 控制块及指定上行通道描述符。"""
    header = _read_bytes(target, control_block, RTT_HEADER_SIZE, "读取 RTT 控制块")
    if not header[:16].startswith(RTT_ID):
        raise RTTError(
            f"地址 0x{control_block:08X} 不是 SEGGER RTT 控制块（缺少 \"SEGGER RTT\" 标识）。")
    max_up, _max_down = struct.unpack_from("<ii", header, 16)
    if not 0 <= max_up <= 32:
        raise RTTError(f"RTT 控制块声明了无效的上行通道数量：{max_up}。")
    if not 0 <= channel < max_up:
        raise RTTError(f"RTT 上行通道 {channel} 不存在（控制块声明 {max_up} 个上行通道）。")
    descriptor_addr = control_block + RTT_HEADER_SIZE + channel * RTT_DESCRIPTOR_SIZE
    descriptor = _read_bytes(target, descriptor_addr, RTT_DESCRIPTOR_SIZE,
                             f"读取 RTT 上行通道 {channel} 描述符")
    _name, buffer_addr, size, wr, rd, _flags = struct.unpack("<6I", descriptor)
    if size == 0 or buffer_addr == 0:
        raise RTTError(f"RTT 上行通道 {channel} 尚未初始化（缓冲区地址或大小为 0）。")
    if wr >= size or rd >= size:
        raise RTTError(f"RTT 上行通道 {channel} 的读写偏移无效（大小 {size}，WrOff={wr}，RdOff={rd}）。")
    return RTTBufferLayout(descriptor_addr, buffer_addr, size)


class RTTStream:
    """通过目标内存访问读取 SEGGER RTT 上行缓冲区，适用于 CMSIS-DAP 和 J-Link。"""

    def __init__(self, target, control_block: int, channel: int):
        layout = read_rtt_layout(target, control_block, channel)
        self._target = target
        self.control_block = control_block
        self.channel = channel
        self._descriptor_addr = layout.descriptor_addr
        self.buffer_addr = layout.buffer_addr
        self.size = layout.size

    def read(self) -> bytes:
        # 先读取描述符中的 WrOff/RdOff，复制可读区间，再推进 RdOff。
        raw = _read_bytes(self._target, self._descriptor_addr + 12, 8, "读取 RTT 通道偏移")
        wr, rd = struct.unpack("<II", raw)
        if wr >= self.size or rd >= self.size:
            raise RTTError(f"RTT 上行通道偏移超出范围（大小 {self.size}，WrOff={wr}，RdOff={rd}）。")
        if wr == rd:
            return b""
        if wr > rd:
            data = _read_bytes(self._target, self.buffer_addr + rd, wr - rd, "读取 RTT 数据缓冲区")
        else:
            data = _read_bytes(self._target, self.buffer_addr + rd, self.size - rd, "读取 RTT 数据缓冲区")
            if wr:
                data += _read_bytes(self._target, self.buffer_addr, wr, "读取 RTT 数据缓冲区")
        try:
            self._target.write_memory_block32(self._descriptor_addr + 16, [wr])
        except Exception:
            # 非 4 字节对齐的描述符改用字节写，保证自定义控制块也能更新读指针。
            try:
                self._target.write_memory_block8(self._descriptor_addr + 16, list(struct.pack("<I", wr)))
            except Exception as exc:
                raise RTTError(
                    f"更新 RTT 读指针失败：{str(exc) or type(exc).__name__}") from exc
        return data


class RTTReader:
    """将 RTT 字节流按通道配置解析为样本并写入采样 sink。"""

    # 分块读取流在每次打时间戳前最多连续排空这么久，避免主机慢于目标时一直攒批。
    DRAIN_LIMIT_NS = 5_000_000
    # 解析线程按行数或时间跨度封批，减少跨进程消息和接收端加锁次数。
    PARSE_BATCH_ROWS = 128
    PARSE_BATCH_US = 16_000

    def __init__(self, stream: RTTStream, channels: tuple[Channel, ...]):
        if not channels:
            raise RTTError("RTT 模式至少需要一个通道来定义帧格式。")
        self.stream = stream
        self._channels = channels
        self._formats = tuple(FORMATS[channel.kind] for channel in channels)
        # 帧为小端、无填充的通道值依次拼接，宽度由各通道的数据类型决定。
        self._pattern = "".join(fmt.format[1:] for fmt in self._formats)
        self._frame = struct.Struct("<" + self._pattern)
        self._batch_structs: dict[int, struct.Struct] = {}
        if self._frame.size >= stream.size:
            raise RTTError(
                f"单帧 {self._frame.size} 字节不小于 RTT 上行缓冲区大小 {stream.size} 字节，"
                "请增大固件 RTT 缓冲区或减少通道。")

    def _batch_struct(self, count: int) -> struct.Struct:
        cached = self._batch_structs.get(count)
        if cached is None:
            cached = struct.Struct("<" + self._pattern * count)
            if len(self._batch_structs) >= 64:
                self._batch_structs.clear()
            self._batch_structs[count] = cached
        return cached

    def _parse_columns(self, raw: bytes, count: int) -> list[array]:
        # 整批一次解包为扁平元组，再按步长切成各通道列，避免逐帧 Python 循环。
        flat = self._batch_struct(count).unpack(raw)
        width = len(self._channels)
        columns = []
        for index, channel in enumerate(self._channels):
            values = flat[index::width]
            columns.append(array("d" if channel.kind == "f32" else "q", values))
        return columns

    def _parse_worker(self, messages, sink, errors):
        use_columns = callable(getattr(sink, "append_columns", None))
        pending_count = 0
        pending_sequences = pending_times = pending_read_us = None
        pending_columns: list[array] = []
        pending_first_us = pending_last_us = 0

        def emit():
            nonlocal pending_count, pending_sequences, pending_times
            nonlocal pending_read_us, pending_columns
            if not pending_count:
                return
            if use_columns:
                sink.append_columns(
                    pending_sequences.tobytes(),
                    pending_times.tobytes(),
                    pending_read_us.tobytes(),
                    bytes(8 * pending_count),
                    tuple(column.tobytes() for column in pending_columns),
                )
            else:
                # 兼容只实现逐行 append 的 sink。
                for row in range(pending_count):
                    values = tuple(column[row] for column in pending_columns)
                    sink.append(Sample(pending_sequences[row], pending_times[row],
                                       pending_read_us[row], 0, values))
            pending_count = 0
            pending_sequences = pending_times = pending_read_us = None
            pending_columns = []

        try:
            while True:
                item = messages.get()
                tag = item[0]
                if tag == "stop":
                    emit()
                    return
                if tag == "flush":
                    emit()
                    flush = getattr(sink, "flush", None)
                    if callable(flush):
                        try:
                            flush(wait=False)
                        except TypeError:
                            flush()
                    continue
                _, raw, count, seq_start, time_start, step, read_us = item
                if not use_columns:
                    for index, values in enumerate(self._frame.iter_unpack(raw)):
                        sink.append(Sample(seq_start + index, time_start + index * step,
                                           read_us, 0, values))
                    continue
                columns = self._parse_columns(raw, count)
                if not pending_count:
                    pending_sequences = array("q")
                    pending_times = array("q")
                    pending_read_us = array("q")
                    pending_columns = [array(column.typecode) for column in columns]
                    pending_first_us = time_start
                pending_sequences.extend(range(seq_start, seq_start + count))
                pending_times.extend(range(time_start, time_start + step * count, step))
                pending_read_us.extend(array("q", [read_us]) * count)
                for target, column in zip(pending_columns, columns):
                    target.extend(column)
                pending_count += count
                pending_last_us = time_start + step * (count - 1)
                if (pending_count >= self.PARSE_BATCH_ROWS
                        or pending_last_us - pending_first_us >= self.PARSE_BATCH_US):
                    emit()
        except BaseException as exc:
            errors.append(exc)

    def run(self, sink, stop, pause=None):
        epoch = time.perf_counter_ns()
        paused_total_ns = 0
        paused_at = None
        pending = bytearray()
        frame_size = self._frame.size
        sequence = 0
        base_us = None
        last_abs_us = 0
        # 读取线程只负责收字节、对齐帧和时间戳，解析与入队交给后台线程并发执行，
        # 避免处理耗时串入同步读取周期（CMSIS-DAP 每个读取周期约 4 ms）。
        messages = queue.SimpleQueue()
        errors: list[BaseException] = []
        parser = threading.Thread(target=self._parse_worker, args=(messages, sink, errors),
                                  name="DAP Scope RTT 解析", daemon=True)
        parser.start()
        try:
            while not stop.is_set():
                if errors:
                    break
                if pause is not None and pause.is_set():
                    if paused_at is None:
                        paused_at = time.perf_counter_ns()
                        messages.put(("flush",))
                    # 暂停期间继续清空上行缓冲并丢弃完整帧，避免目标 RTT 缓冲区溢出。
                    data = self.stream.read()
                    if data:
                        pending.extend(data)
                        count = len(pending) // frame_size
                        if count:
                            del pending[:count * frame_size]
                    else:
                        time.sleep(0.001)
                    continue
                if paused_at is not None:
                    paused_total_ns += time.perf_counter_ns() - paused_at
                    paused_at = None
                started = time.perf_counter_ns()
                data = self.stream.read()
                if data and getattr(self.stream, "drain_reads", False):
                    # J-Link 原生 RTT 每次只返回不超过请求上限的一块数据，积压时连续
                    # 读取多块才是一次完整的接收批次；合并后再分配时间戳，避免同一批
                    # 积压被拆成“前一块拉长、后一块压缩”的时间轴扭曲。
                    chunks = [data]
                    deadline = time.perf_counter_ns() + self.DRAIN_LIMIT_NS
                    while time.perf_counter_ns() < deadline:
                        more = self.stream.read()
                        if not more:
                            break
                        chunks.append(more)
                    if len(chunks) > 1:
                        data = b"".join(chunks)
                ended = time.perf_counter_ns()
                if not data:
                    # Windows 的 Event.wait 受系统定时器粒度影响（约 15 ms），此处用高分辨率 sleep 轮询。
                    time.sleep(0.001)
                    continue
                pending.extend(data)
                count = len(pending) // frame_size
                if not count:
                    time.sleep(0.001)
                    continue
                now_us = (ended - epoch - paused_total_ns) // 1000
                if base_us is None:
                    # RTT 没有逐样本目标时间戳，按本批帧数在到本次读取为止的时间间隔内均匀分布。
                    spacing = max(1, now_us // max(1, count))
                    first = max(0, now_us - spacing * (count - 1))
                    base_us = first
                    time_start = 0
                    last_abs_us = first + spacing * (count - 1)
                else:
                    available = max(0, now_us - last_abs_us)
                    spacing = max(1, available // count)
                    time_start = last_abs_us + spacing - base_us
                    last_abs_us += spacing * count
                read_us = (ended - started) // 1000
                raw = bytes(pending[:count * frame_size])
                del pending[:count * frame_size]
                messages.put(("chunk", raw, count, sequence, time_start, spacing, read_us))
                sequence += count
        finally:
            messages.put(("stop",))
            parser.join()
        if errors:
            raise errors[0]
