import os
from contextlib import contextmanager, suppress

from .acquisition import Channel, FORMATS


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
                           auto_unlock=False, resume_on_disconnect=False)
    try:
        session.open()
        target = session.target
        reads = [(channel.address, FORMATS[channel.kind]) for channel in channels]

        def read(_elapsed):
            values = []
            for address, decoder in reads:
                try:
                    # 以变量实际宽度直接读目标内存，避开调试缓存和相邻地址。
                    if address % decoder.size:
                        # 紧凑结构体成员的非对齐地址按精确字节范围拆读。
                        data = bytes(target.read_memory_block8(address, decoder.size))
                    else:
                        raw = target.read_memory(address, transfer_size=decoder.size * 8)
                        data = raw.to_bytes(decoder.size, "little")
                    values.append(decoder.unpack(data)[0])
                except transfer_fault:
                    values.append(None)
            return tuple(values)

        yield read
    finally:
        # USB 拔出后关闭也可能失败，保留引发本次停止的原始异常。
        with suppress(Exception):
            session.close()
