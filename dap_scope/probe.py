import ctypes
import math
import os
import struct
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import cache

from .acquisition import Channel, FORMATS, Sample, record
from .rtt import RTTConfig, RTTReader, RTTStream


ReadRequest = tuple[int, int]
PROBE_NAMES = {"cmsis-dap": "CMSIS-DAP", "jlink": "J-Link"}


@dataclass(frozen=True)
class ProbeInfo:
    # 只把标识传给采样子进程，USB 会话由实际使用它的进程打开。
    backend: str
    uid: str
    description: str

    @property
    def key(self) -> tuple[str, str]:
        return self.backend, self.uid

    @property
    def backend_name(self) -> str:
        return PROBE_NAMES[self.backend]


def _in_sram(start: int, end: int) -> bool:
    # 通用 Cortex-M 只提供系统地址图。扩大读范围时避开位带别名和外设区。
    return (0x20000000 <= start <= end < 0x22000000
            or 0x24000000 <= start <= end < 0x40000000)


def _channel_requests(address: int, size: int) -> tuple[ReadRequest, ...]:
    if address % size == 0:
        return ((address, size),)

    # 紧凑结构体的成员拆成自然对齐的 8 或 16 位读，避免扩大读取范围。
    requests = []
    end = address + size
    while address < end:
        width = 2 if address % 2 == 0 and end - address >= 2 else 1
        requests.append((address, width))
        address += width
    return tuple(requests)


def _channel_layout(channel: Channel):
    decoder = FORMATS[channel.kind]
    exact = _channel_requests(channel.address, decoder.size)
    aligned = channel.address & ~3
    offset = channel.address - aligned
    # 非对齐的 32 位 SRAM 变量从两个对齐字中截取，原字节读取计划用于故障回退。
    if decoder.size == 4 and offset and _in_sram(aligned, aligned + 7):
        return decoder, ((aligned, 4), (aligned + 4, 4)), offset, exact
    return decoder, exact, 0, ()


def _block_groups(requests: tuple[ReadRequest, ...]) -> list[tuple[ReadRequest, ...]]:
    words = tuple(sorted(request for request in requests if request[1] == 4))
    narrow = len(requests) - len(words)
    # 实测混合宽度从 8 个请求起分包，纯 32 位从 10 个起分包。切换宽度会增加 CSW 写。
    batch_capacity = 7 if narrow else 9

    @cache
    def best_from(index: int, deferred: int):
        if index == len(words):
            # WCH-Link 64 字节包的合批 P50 估算含启动、每请求处理和分包成本。
            cost = 150 + 75 * deferred + 150 * ((deferred - 1) // batch_capacity) if deferred else 0
            return cost, ()

        # 未选入块的字和窄位请求共用一批，避免为孤立的近邻再做一次 USB 往返。
        cost, blocks = best_from(index + 1, deferred + 1)
        start = words[index][0]
        for last in range(index + 1, len(words)):
            address = words[last][0]
            span = (address - start) // 4 + 1
            # 相邻变量最多相距 32 字节，WCH-Link 实测从 16 字起出现明显的分包台阶。
            if address - words[last - 1][0] > 32 or span > 15:
                break
            crosses_page = start // 1024 != address // 1024
            # 跨隙读只用于普通 SRAM，且不跨保守的 1 KiB MEM-AP 自增边界。
            if span > last - index + 1 and (crosses_page or not _in_sram(start, address + 3)):
                break
            rest_cost, rest = best_from(last + 1, deferred)
            # 由 2–15 字块读的 P50 估算每块启动和每字传输成本，跨页块再计一次启动。
            page_count = 2 if crosses_page else 1
            total = rest_cost + 220 * page_count + 19 * span
            if total < cost:
                cost, blocks = total, (words[index:last + 1], *rest)
        return cost, blocks

    return list(best_from(0, narrow)[1])


def _contiguous_word_groups(requests: tuple[ReadRequest, ...]) -> list[tuple[ReadRequest, ...]]:
    # 原生 J-Link 只合并相邻的 32 位字，分散地址不套用 CMSIS-DAP 的分包成本。
    runs: list[list[ReadRequest]] = []
    for request in sorted(requests):
        address, width = request
        if width != 4:
            continue
        if not runs or address != runs[-1][-1][0] + 4:
            runs.append([])
        runs[-1].append(request)
    return [tuple(run) for run in runs if len(run) > 1]


def _read_single(target, request: ReadRequest, transfer_fault) -> int | None:
    address, size = request
    try:
        return target.read_memory(address, transfer_size=size * 8)
    except transfer_fault:
        return None


def _read_group(target, requests: tuple[ReadRequest, ...], transfer_fault, block: bool):
    if len(requests) == 1:
        return (_read_single(target, requests[0], transfer_fault),)
    try:
        if block:
            start = requests[0][0]
            span = (requests[-1][0] - start) // 4 + 1
            values = target.read_memory_block32(start, span)
            # 块里的间隙字只用于合并传输，按原请求对应的下标取值。
            if span == len(requests):
                return values
            return tuple(values[(address - start) // 4] for address, _ in requests)
        # 先登记这一组所有请求，再取回结果，由 pyOCD 按探针包容量发送。
        callbacks = [target.read_memory(address, transfer_size=size * 8, now=False)
                     for address, size in requests]
        return tuple(callback() for callback in callbacks)
    except transfer_fault:
        # 一组传输出现 FAULT 时重新单读该组，保留仍能正常读取的通道。
        return tuple(_read_single(target, request, transfer_fault) for request in requests)


def _decode_channel(decoder, requests: tuple[ReadRequest, ...], words: dict[ReadRequest, int | None], offset=0):
    data = bytearray()
    for request in requests:
        word = words[request]
        if word is None:
            return None
        data.extend(word.to_bytes(request[1], "little"))
    return decoder.unpack_from(data, offset)[0]


def _make_reader(target, channels: tuple[Channel, ...], transfer_fault, *, deferred_transfers=True):
    # 每次连接只构建一次读取计划。相同地址和宽度只读一次，输出按原通道顺序还原。
    layouts = tuple(_channel_layout(channel) for channel in channels)
    requests = tuple(dict.fromkeys(request for _, parts, _, _ in layouts for request in parts))
    blocks = _block_groups(requests) if deferred_transfers else _contiguous_word_groups(requests)
    covered = {request for block in blocks for request in block}
    deferred = tuple(request for request in requests if request not in covered)
    groups = [(block, True) for block in blocks]
    if deferred:
        if deferred_transfers:
            groups.append((deferred, False))
        else:
            # J-Link 后端的 now=False 不会把分散的请求合成一个传输包。
            groups.extend(((request,), False) for request in deferred)

    def read(_elapsed):
        words: dict[ReadRequest, int | None] = {}
        for requests, block in groups:
            words.update(zip(requests, _read_group(target, requests, transfer_fault, block), strict=True))
        values = []
        for decoder, parts, offset, fallback in layouts:
            value = _decode_channel(decoder, parts, words, offset)
            if value is None and fallback:
                # 对齐字仍读失败时只读变量自身的字节，重复的回退请求也只读一次。
                for request in fallback:
                    if request not in words:
                        words[request] = _read_single(target, request, transfer_fault)
                value = _decode_channel(decoder, fallback, words)
            values.append(value)
        return tuple(values)

    return read


class _HSSReader:
    # J-Link 探针端按固定周期采样，主机只批量取走带时间戳的原始数据。
    BUFFER_BYTES = 8192

    def __init__(self, hss, period_us: int, timestamp_us: bool, blocks, channels, flags: int = 0):
        self.hss = hss
        self.period_us = period_us
        self.timestamp_us = timestamp_us
        self._blocks = tuple(blocks)
        self._flags = flags
        offsets = []
        position = 4  # 每条记录开头为 32 位时间戳。
        for _, num_bytes in blocks:
            offsets.append(position)
            position += num_bytes
        self.record_size = position
        self._specs = tuple((offsets[block_index], FORMATS[channel.kind])
                            for block_index, channel in channels)
        self._buffer = ctypes.create_string_buffer(
            self.record_size * max(1, self.BUFFER_BYTES // self.record_size))

    def run(self, sink, stop, pause=None):
        last_raw = None
        sequence = 0
        time_us = 0
        # 默认毫秒时间戳的精度为 1 ms，按不短于 1 ms 的周期统计漏点避免误报。
        miss_period = self.period_us if self.timestamp_us else max(self.period_us, 1000)
        while not stop.is_set():
            if pause is not None and pause.is_set():
                flush = getattr(sink, "flush", None)
                if callable(flush):
                    try:
                        flush(wait=False)
                    except TypeError:
                        flush()
                # 暂停时停止探针端 HSS，继续时以相同配置重启，并丢弃暂停期间的数据。
                with suppress(Exception):
                    self.hss.stop()
                while pause.is_set() and not stop.is_set():
                    time.sleep(0.01)
                if stop.is_set():
                    break
                status = self.hss.start(self._blocks, self.period_us, self._flags)
                if status < 0:
                    raise RuntimeError(f"J-Link HSS 恢复采样失败（错误码 {status}）。")
                if last_raw is not None:
                    # 重启后时间戳起点可能重置，续采首点延续一个采样周期。
                    time_us += miss_period
                last_raw = None
                continue
            count = self.hss.read(self._buffer)
            if count < 0:
                raise RuntimeError(f"J-Link HSS 读取失败（错误码 {count}）。")
            if count < self.record_size:
                if stop.wait(0.001):
                    break
                continue
            data = self._buffer.raw[:count]
            for position in range(0, count - self.record_size + 1, self.record_size):
                raw = struct.unpack_from("<I", data, position)[0]
                if last_raw is None:
                    missed = 0
                else:
                    delta_raw = (raw - last_raw) & 0xFFFFFFFF
                    delta_us = delta_raw if self.timestamp_us else delta_raw * 1000
                    steps = max(1, round(delta_us / miss_period))
                    missed = steps - 1
                    time_us += delta_us
                last_raw = raw
                sequence += missed + 1
                values = tuple(decoder.unpack_from(data, position + offset)[0]
                               for offset, decoder in self._specs)
                sink.append(Sample(sequence, time_us, 0, missed, values))
        self.close()

    def close(self):
        with suppress(Exception):
            self.hss.stop()


def _make_hss_reader(session, channels, rate_hz):
    from .jlink import JLinkHSS

    try:
        target = session.target
        cores = getattr(target, "cores", None)
        core = next(iter(cores.values())) if cores else None
        if core is None or not core.is_running():
            return None
        # HSS 需要 J-Link 知道目标内核类型；通用 CoreSight 附加默认未选择设备。
        device = getattr(core, "name", "")
        if not device.startswith("Cortex-M"):
            return None
        probe = session.probe
        probe._link.exec_command(f"Device = {device}")
        hss = JLinkHSS(probe)
        caps = hss.get_caps()
        if caps.max_blocks <= 0:
            return None
    except Exception:
        return None
    blocks: list[tuple[int, int]] = []
    block_index: dict[tuple[int, int], int] = {}
    assignments = []
    for channel in channels:
        size = FORMATS[channel.kind].size
        key = (channel.address, size)
        index = block_index.get(key)
        if index is None:
            index = len(blocks)
            block_index[key] = index
            blocks.append(key)
        assignments.append((index, channel))
    if not blocks or len(blocks) > caps.max_blocks:
        return None

    min_period_us = math.ceil(1_000_000 / caps.max_freq) if caps.max_freq > 0 else None
    if rate_hz is None:
        period_us = min_period_us or 1000
    else:
        period_us = round(1_000_000 / rate_hz)
        if min_period_us is not None:
            period_us = max(period_us, min_period_us)
    # 能力位 1 表示探针支持微秒时间戳标志；否则 DLL 返回毫秒时间戳。
    timestamp_us = bool(caps.caps & 2)
    flags = 1 if timestamp_us else 0
    try:
        status = hss.start(blocks, period_us, flags)
    except Exception:
        return None
    if status < 0:
        with suppress(Exception):
            hss.stop()
        return None
    return _HSSReader(hss, period_us, timestamp_us, blocks, assignments, flags)


def _reset_session(session, backend: str) -> str:
    """复位当前会话的目标，返回实际生效的复位方式。"""
    errors: list[str] = []
    core = None
    try:
        from pyocd.core.target import Target

        cores = getattr(session.target, "cores", None)
        core = next(iter(cores.values())) if cores else None
        if core is None:
            raise RuntimeError("未找到目标内核")
        # 通过 AIRCR.SYSRESETREQ 触发系统复位，不依赖 nRESET 接线；额外读一次
        # DHCSR 确认复位后调试访问仍然可用。
        core.reset(Target.ResetType.SYSRESETREQ)
        core.read32(core.DHCSR)
        return "AIRCR SYSRESETREQ"
    except Exception as exc:
        errors.append(f"AIRCR SYSRESETREQ：{str(exc) or type(exc).__name__}")

    if backend == "cmsis-dap":
        link = getattr(getattr(session, "probe", None), "_link", None)
        protocol = getattr(link, "_protocol", None)
        if link is not None and protocol is not None and hasattr(protocol, "reset_target"):
            try:
                # 先清空 pyOCD 的延迟传输队列，避免直接收发命令与待发数据交错。
                link.flush()
                protocol.reset_target()
                time.sleep(0.1)
                if core is not None:
                    core.read32(core.DHCSR)
                return "DAP_ResetTarget"
            except Exception as exc:
                errors.append(f"DAP_ResetTarget：{str(exc) or type(exc).__name__}")

    try:
        probe = getattr(session, "probe", None)
        if probe is None:
            raise RuntimeError("探针不可用")
        probe.reset()
        return "nRESET"
    except Exception as exc:
        errors.append(f"nRESET：{str(exc) or type(exc).__name__}")

    raise RuntimeError("；".join(errors))


def reset_target(selected: ProbeInfo, clock_hz: int) -> str:
    """打开一次会话并复位目标；供界面「复位」按钮在后台线程调用。"""
    with probe_session(selected, clock_hz) as session:
        session.open()
        return _reset_session(session, selected.backend)


@contextmanager
def open_sampler(probe_info: ProbeInfo, clock_hz: int, channels: tuple[Channel, ...], rate_hz: int | None,
                 rtt: RTTConfig | None = None):
    # J-Link 优先使用探针端 HSS；探针或目标不支持时回退到主机逐轮读取。
    with probe_session(probe_info, clock_hz) as session:
        session.open()
        if rtt is not None:
            if probe_info.backend == "jlink":
                from .jlink import make_native_rtt_stream, make_rtt_memory

                # J-Link 优先使用 DLL 原生 RTT 终端；仅在初始化失败时回退。
                # 运行中异常直接上报，不在两套读取路径之间切换以免 RdOff 和帧对齐错位。
                native = make_native_rtt_stream(session, rtt.address, rtt.channel)
                if native is not None:
                    try:
                        reader = RTTReader(native, channels)
                        yield reader.run
                    finally:
                        native.close()
                    return
            else:
                from .cmsis_dap import make_rtt_memory
            # 两类探针都优先走各自的批量内存接口；无法启用时退回 pyOCD 的 SWD 内存访问路径。
            target = session.target
            bulk = make_rtt_memory(session)
            if bulk is not None:
                target = bulk
            reader = RTTReader(RTTStream(target, rtt.address, rtt.channel), channels)
            yield reader.run
            return
        if probe_info.backend == "jlink" and session.probe is not None:
            hss_reader = _make_hss_reader(session, channels, rate_hz)
            if hss_reader is not None:
                try:
                    yield hss_reader.run
                finally:
                    hss_reader.close()
                return
        from pyocd.core.exceptions import TransferFaultError

        reader = _make_reader(session.target, channels, TransferFaultError,
                              deferred_transfers=probe_info.backend == "cmsis-dap")

        def run(sink, stop, pause=None):
            record(sink, stop, reader, pause)

        yield run


def _probe_type(backend: str):
    if backend == "cmsis-dap":
        from pyocd.probe.cmsis_dap_probe import CMSISDAPProbe

        return CMSISDAPProbe
    from .jlink import NativeJLinkProbe

    return NativeJLinkProbe


# CMSIS-DAP 协议没有档位查询接口，界面提供常用档位供选择。
CMSIS_DAP_SWD_SPEEDS_MHZ = (1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 20)


def probe_clock_options(probe: ProbeInfo, min_hz: int, max_hz: int) -> tuple[int, ...] | None:
    """返回探针的 SWD 时钟档位（Hz，从高到低）。"""
    if probe.backend == "jlink":
        from .jlink import available_swd_speeds

        return available_swd_speeds(probe.uid, min_hz, max_hz)
    if probe.backend == "cmsis-dap":
        speeds = tuple(mhz * 1_000_000 for mhz in reversed(CMSIS_DAP_SWD_SPEEDS_MHZ)
                       if min_hz <= mhz * 1_000_000 <= max_hz)
        return speeds or None
    return None


def list_probes() -> tuple[list[ProbeInfo], list[str]]:
    probes = []
    errors = []
    for backend, name in PROBE_NAMES.items():
        try:
            # 没有 SEGGER DLL 时 pyOCD 的 J-Link 后端返回空列表。单个后端异常仍保留另一方的结果。
            probes.extend(ProbeInfo(backend, probe.unique_id, probe.description)
                          for probe in _probe_type(backend).get_all_connected_probes())
        except Exception as exc:
            errors.append(f"{name} 扫描失败 · {str(exc) or type(exc).__name__}")
    return probes, errors


@contextmanager
def probe_session(selected: ProbeInfo, clock_hz: int):
    from pyocd.core.session import Session

    probe = _probe_type(selected.backend).get_probe_with_id(selected.uid)
    if probe is None:
        if selected.backend == "jlink":
            raise RuntimeError("找不到选中的 J-Link。请确认 USB 连接和 SEGGER J-Link 软件，再重新扫描。")
        raise RuntimeError("选中的探针已断开。请重新扫描并确认 USB 连接。")
    # 采样与设备详情共用通用 Cortex-M 附加设置，避免加载芯片相关的初始化脚本。
    # 关闭自动解锁、默认配置脚本和断开时恢复运行。
    # pyOCD 会切换项目目录并单独查找脚本，显式使用当前目录和空设备。
    options = {"cmsis_dap.deferred_transfers": True}
    if selected.backend == "jlink":
        # 目标使用外部供电。禁用 pyOCD 的探针供电控制，使用通用 CoreSight 附加。
        options = {"jlink.power": False, "jlink.non_interactive": True}
    session = Session(probe, target_override="cortex_m", dap_protocol="swd",
                      frequency=clock_hz, connect_mode="attach", no_config=True,
                      project_dir=os.getcwd(), user_script=os.devnull,
                      auto_unlock=False, resume_on_disconnect=False, options=options)
    try:
        yield session
    finally:
        # USB 拔出后关闭也可能失败，保留调用方遇到的原始异常。
        with suppress(Exception):
            session.close()
        # J-Link 已打开 DLL 但初始化中途失败时，Session 可能还未登记本次打开。
        if selected.backend == "jlink":
            with suppress(Exception):
                if probe.is_open:
                    probe.close()


@contextmanager
def open_reader(selected: ProbeInfo, clock_hz: int, channels: tuple[Channel, ...]):
    with probe_session(selected, clock_hz) as session:
        from pyocd.core.exceptions import TransferFaultError

        session.open()
        yield _make_reader(session.target, channels, TransferFaultError,
                           deferred_transfers=selected.backend == "cmsis-dap")
