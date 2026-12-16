import struct
import time
from dataclasses import dataclass

from .acquisition import Channel, FORMATS, Sample


RTT_ID = b"SEGGER RTT"
RTT_HEADER_SIZE = 24  # 16 字节标识 + 上行/下行通道数量各 4 字节。
RTT_DESCRIPTOR_SIZE = 24  # 名称、缓冲区地址、大小、WrOff、RdOff、Flags 各 4 字节。
# 高速 RTT 读取按缓冲区约 40% 分批，摊薄每次读取的偏移读和 RdOff 写回开销。
RTT_BATCH_FRACTION = 0.4
RTT_BATCH_MAX_BYTES = 4096
RTT_PACING_MIN_BPS = 20_000
RTT_PACING_MIN_BUFFER = 4096
RTT_BATCH_WAIT_MAX_S = 0.010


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


class RTTStream:
    """通过目标内存访问读取 SEGGER RTT 上行缓冲区，适用于 CMSIS-DAP 和 J-Link。"""

    def __init__(self, target, control_block: int, channel: int):
        self._target = target
        self.control_block = control_block
        self.channel = channel
        header = _read_bytes(target, control_block, RTT_HEADER_SIZE, "读取 RTT 控制块")
        if not header[:16].startswith(RTT_ID):
            raise RTTError(
                f"地址 0x{control_block:08X} 不是 SEGGER RTT 控制块（缺少 \"SEGGER RTT\" 标识）。")
        max_up, _max_down = struct.unpack_from("<ii", header, 16)
        if not 0 <= max_up <= 32:
            raise RTTError(f"RTT 控制块声明了无效的上行通道数量：{max_up}。")
        if not 0 <= channel < max_up:
            raise RTTError(f"RTT 上行通道 {channel} 不存在（控制块声明 {max_up} 个上行通道）。")
        self._descriptor_addr = control_block + RTT_HEADER_SIZE + channel * RTT_DESCRIPTOR_SIZE
        descriptor = _read_bytes(target, self._descriptor_addr, RTT_DESCRIPTOR_SIZE,
                                 f"读取 RTT 上行通道 {channel} 描述符")
        _name, self.buffer_addr, self.size, wr, rd, _flags = struct.unpack("<6I", descriptor)
        if self.size == 0 or self.buffer_addr == 0:
            raise RTTError(f"RTT 上行通道 {channel} 尚未初始化（缓冲区地址或大小为 0）。")
        if wr >= self.size or rd >= self.size:
            raise RTTError(f"RTT 上行通道 {channel} 的读写偏移无效（大小 {self.size}，WrOff={wr}，RdOff={rd}）。")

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

    def __init__(self, stream: RTTStream, channels: tuple[Channel, ...]):
        if not channels:
            raise RTTError("RTT 模式至少需要一个通道来定义帧格式。")
        self.stream = stream
        self._formats = tuple(FORMATS[channel.kind] for channel in channels)
        # 帧为小端、无填充的通道值依次拼接，宽度由各通道的数据类型决定。
        self._frame = struct.Struct("<" + "".join(fmt.format[1:] for fmt in self._formats))
        if self._frame.size >= stream.size:
            raise RTTError(
                f"单帧 {self._frame.size} 字节不小于 RTT 上行缓冲区大小 {stream.size} 字节，"
                "请增大固件 RTT 缓冲区或减少通道。")

    def run(self, sink, stop, pause=None):
        epoch = time.perf_counter_ns()
        paused_total_ns = 0
        paused_at = None
        pending = bytearray()
        frame_size = self._frame.size
        batch_target = max(frame_size, min(RTT_BATCH_MAX_BYTES,
                                            int(self.stream.size * RTT_BATCH_FRACTION)))
        sequence = 0
        base_us = None
        last_abs_us = 0
        rate_bps = 0.0
        last_snapshot_ns = None
        while not stop.is_set():
            if pause is not None and pause.is_set():
                if paused_at is None:
                    paused_at = time.perf_counter_ns()
                    last_snapshot_ns = None
                    rate_bps = 0.0
                    flush = getattr(sink, "flush", None)
                    if callable(flush):
                        try:
                            flush(wait=False)
                        except TypeError:
                            flush()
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
                last_snapshot_ns = None
                rate_bps = 0.0
            started = time.perf_counter_ns()
            data = self.stream.read()
            ended = time.perf_counter_ns()
            if not data:
                # Windows 的 Event.wait 受系统定时器粒度影响（约 15 ms），此处用高分辨率 sleep 轮询。
                time.sleep(0.001)
                continue
            if last_snapshot_ns is not None:
                # 本次读到的数据产生于上次采样 WrOff 至本次采样 WrOff 之间。
                elapsed_s = max(1, started - last_snapshot_ns) / 1_000_000_000
                sample_bps = len(data) / elapsed_s
                rate_bps = sample_bps if rate_bps == 0.0 else rate_bps * 0.5 + sample_bps * 0.5
            last_snapshot_ns = started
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
                times = [first + index * spacing for index in range(count)]
                base_us = first
            else:
                available = max(0, now_us - last_abs_us)
                spacing = max(1, available // count)
                times = [last_abs_us + (index + 1) * spacing for index in range(count)]
            read_us = (ended - started) // 1000
            raw = bytes(pending[:count * frame_size])
            del pending[:count * frame_size]
            for index, values in enumerate(self._frame.iter_unpack(raw)):
                sink.append(Sample(sequence, times[index] - base_us, read_us, 0, values))
                sequence += 1
            last_abs_us = times[-1]
            if (self.stream.size >= RTT_PACING_MIN_BUFFER
                    and rate_bps >= RTT_PACING_MIN_BPS
                    and len(data) < batch_target and batch_target > frame_size):
                # 读出期间目标仍在写入，这部分已计入下一批可用字节。
                produced_s = (ended - started) / 1_000_000_000
                wait_s = batch_target / rate_bps - produced_s
                if wait_s > 0:
                    self._wait_batch(min(wait_s, RTT_BATCH_WAIT_MAX_S), stop, pause)

    @staticmethod
    def _wait_batch(seconds: float, stop, pause) -> None:
        deadline = time.perf_counter_ns() + int(seconds * 1_000_000_000)
        while not stop.is_set():
            if pause is not None and pause.is_set():
                return
            remaining_ns = deadline - time.perf_counter_ns()
            if remaining_ns <= 0:
                return
            time.sleep(min(0.001, remaining_ns / 1_000_000_000))
