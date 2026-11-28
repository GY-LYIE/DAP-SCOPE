import os
from contextlib import contextmanager, suppress

from .acquisition import Channel, FORMATS


ReadRequest = tuple[int, int]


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


def _block_groups(requests: tuple[ReadRequest, ...]) -> list[tuple[ReadRequest, ...]]:
    runs: list[list[ReadRequest]] = []
    for address, size in sorted(requests):
        if size != 4:
            continue
        if not runs or address != runs[-1][-1][0] + 4:
            runs.append([])
        runs[-1].append((address, size))

    # 纯连续字直接块读。混合布局只拆出至少四字的连续段，避免为短段多做 USB 往返。
    return [tuple(run) for run in runs if len(run) >= 4 or len(run) == len(requests) > 1]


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
            return target.read_memory_block32(requests[0][0], len(requests))
        # 先登记这一组所有请求，再取回结果，由 pyOCD 按探针包容量发送。
        callbacks = [target.read_memory(address, transfer_size=size * 8, now=False)
                     for address, size in requests]
        return tuple(callback() for callback in callbacks)
    except transfer_fault:
        # 一组传输出现 FAULT 时重新单读该组，保留仍能正常读取的通道。
        return tuple(_read_single(target, request, transfer_fault) for request in requests)


def _decode_channel(decoder, requests: tuple[ReadRequest, ...], words: dict[ReadRequest, int | None]):
    data = bytearray()
    for request in requests:
        word = words[request]
        if word is None:
            return None
        data.extend(word.to_bytes(request[1], "little"))
    return decoder.unpack(data)[0]


def _make_reader(target, channels: tuple[Channel, ...], transfer_fault):
    # 每次连接只构建一次读取计划。相同地址和宽度只读一次，输出按原通道顺序还原。
    layouts = tuple((FORMATS[channel.kind], _channel_requests(channel.address, FORMATS[channel.kind].size))
                    for channel in channels)
    requests = tuple(dict.fromkeys(request for _, parts in layouts for request in parts))
    blocks = _block_groups(requests)
    covered = {request for block in blocks for request in block}
    deferred = tuple(request for request in requests if request not in covered)
    groups = [(block, True) for block in blocks]
    if deferred:
        groups.append((deferred, False))

    def read(_elapsed):
        words: dict[ReadRequest, int | None] = {}
        for requests, block in groups:
            words.update(zip(requests, _read_group(target, requests, transfer_fault, block), strict=True))
        return tuple(_decode_channel(decoder, parts, words) for decoder, parts in layouts)

    return read


def _api():
    try:
        from pyocd.core import exceptions
        from pyocd.core.session import Session
        from pyocd.probe.cmsis_dap_probe import CMSISDAPProbe
    except ImportError as exc:
        raise RuntimeError("无法加载 pyOCD。请使用运行本程序的 Python 安装 requirements.txt。") from exc
    return CMSISDAPProbe, Session, exceptions.TransferFaultError


def list_probes() -> list[tuple[str, str]]:
    probe_type, _, _ = _api()
    # 仅枚举 CMSIS-DAP，pyOCD 会按固件接口选择 HID 或 Bulk。
    return [(probe.unique_id, probe.description) for probe in probe_type.get_all_connected_probes()]


@contextmanager
def open_reader(uid: str, clock_hz: int, channels: tuple[Channel, ...]):
    probe_type, session_type, transfer_fault = _api()
    probe = probe_type.get_probe_with_id(uid)
    if probe is None:
        raise RuntimeError("选中的探针已断开。请重新扫描并确认 USB 连接。")
    # 以通用 Cortex-M 接入。关闭自动解锁、默认配置脚本和断开时恢复运行。
    # pyOCD 会切换项目目录并单独查找脚本，显式使用当前目录和空设备。
    session = session_type(probe, target_override="cortex_m", dap_protocol="swd",
                           frequency=clock_hz, connect_mode="attach", no_config=True,
                           project_dir=os.getcwd(), user_script=os.devnull,
                           auto_unlock=False, resume_on_disconnect=False,
                           options={"cmsis_dap.deferred_transfers": True})
    try:
        session.open()
        yield _make_reader(session.target, channels, transfer_fault)
    finally:
        # USB 拔出后关闭也可能失败，保留引发本次停止的原始异常。
        with suppress(Exception):
            session.close()
