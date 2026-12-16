import ctypes
import math
import os
import struct
import sys
from contextlib import suppress
from pathlib import Path

from pylink import JLink
from pylink.library import Library
from pyocd.probe.jlink_probe import JLinkProbe


class _HSSMemBlock(ctypes.Structure):
    _fields_ = [
        ("address", ctypes.c_uint32),
        ("num_bytes", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("dummy", ctypes.c_uint32),
    ]


class HSSCaps(ctypes.Structure):
    _fields_ = [
        ("max_blocks", ctypes.c_uint32),
        ("max_freq", ctypes.c_uint32),
        ("caps", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 5),
    ]


class JLinkHSS:
    """简化的 SEGGER J-Link 探针端高速采样（HSS）DLL 接口。"""

    FLAG_TIMESTAMP_US = 1 << 0

    def __init__(self, probe):
        library = probe._link._library
        lib = library.dll() if library is not None else None
        if lib is None or not all(hasattr(lib, name) for name in (
                "JLINK_HSS_GetCaps", "JLINK_HSS_Start", "JLINK_HSS_Stop", "JLINK_HSS_Read")):
            raise OSError("当前 SEGGER J-Link DLL 不支持 HSS。")
        self._lib = lib
        self._get_caps = lib.JLINK_HSS_GetCaps
        self._get_caps.argtypes = [ctypes.POINTER(HSSCaps)]
        self._get_caps.restype = ctypes.c_int
        self._start = lib.JLINK_HSS_Start
        self._start.argtypes = [ctypes.POINTER(_HSSMemBlock), ctypes.c_int,
                                ctypes.c_int, ctypes.c_int]
        self._start.restype = ctypes.c_int
        self._stop = lib.JLINK_HSS_Stop
        self._stop.argtypes = []
        self._stop.restype = ctypes.c_int
        self._read = lib.JLINK_HSS_Read
        self._read.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self._read.restype = ctypes.c_int

    def get_caps(self) -> HSSCaps:
        caps = HSSCaps()
        status = self._get_caps(ctypes.byref(caps))
        if status < 0:
            raise OSError(f"读取 J-Link HSS 能力失败（错误码 {status}）。")
        return caps

    def start(self, blocks, period_us: int, flags: int) -> int:
        array = (_HSSMemBlock * len(blocks))(*[
            _HSSMemBlock(address, num_bytes, 0, 0) for address, num_bytes in blocks])
        return self._start(array, len(blocks), int(period_us), int(flags))

    def stop(self) -> int:
        return self._stop()

    def read(self, buffer) -> int:
        return self._read(ctypes.cast(buffer, ctypes.c_void_p), len(buffer))


def _registered_dll() -> str | None:
    if sys.platform != "win32":
        return None

    import winreg

    # SEGGER 记录了实际安装目录，pylink 默认搜索可能找不到自定义路径。
    dll_name = Library.get_appropriate_windows_sdk_name() + ".dll"
    for view in (0, winreg.KEY_WOW64_64KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\SEGGER\J-Link",
                               access=winreg.KEY_READ | view) as key:
                directory, _ = winreg.QueryValueEx(key, "InstallPath")
        except OSError:
            continue
        dll = Path(os.path.expandvars(directory)) / dll_name
        if dll.is_file():
            return str(dll)
    return None


class JLinkBulkMemory:
    """通过 J-Link DLL 批量内存接口读写目标，绕过 pyOCD 的逐字 AP 访问。"""

    def __init__(self, link, device: str | None = None):
        dll = getattr(link, "_dll", None)
        if dll is None:
            raise OSError("J-Link DLL 不可用。")
        for name in ("JLINKARM_ReadMemEx", "JLINKARM_WriteMemEx"):
            if not hasattr(dll, name):
                raise OSError("当前 SEGGER J-Link DLL 不支持批量内存读写接口。")
        # J-Link 的批量内存接口需要先选择内核类型，否则会返回 -1 并提示未选择设备。
        if device:
            link.exec_command(f"Device = {device}")
        self._read_mem = dll.JLINKARM_ReadMemEx
        self._write_mem = dll.JLINKARM_WriteMemEx

    def _read_chunk(self, address: int, size: int, access: int) -> bytes:
        buffer = (ctypes.c_uint8 * size)()
        got = self._read_mem(ctypes.c_uint32(address), ctypes.c_uint32(size),
                             ctypes.cast(buffer, ctypes.c_void_p), ctypes.c_uint32(access))
        if got < 0:
            raise OSError(
                f"J-Link 读取内存失败（错误码 {got}，地址 0x{address:08X}，长度 {size}）。")
        if got != size:
            raise OSError(
                f"J-Link 读取内存不完整（期望 {size} 字节，实际 {got} 字节，地址 0x{address:08X}）。")
        return bytes(buffer)

    def read_memory_block8(self, address: int, size: int) -> bytes:
        if size <= 0:
            return b""
        address &= 0xFFFFFFFF
        data = bytearray()
        # 非对齐首尾按 8 位访问，中间对齐部分一次 32 位批量读。
        lead = (-address) & 3
        if lead:
            count = min(lead, size)
            data.extend(self._read_chunk(address, count, 1))
            address += count
            size -= count
        if size >= 4:
            count = size & ~3
            data.extend(self._read_chunk(address, count, 4))
            address += count
            size -= count
        if size:
            data.extend(self._read_chunk(address, size, 1))
        return bytes(data)

    def _write_chunk(self, address: int, data: bytes, access: int) -> None:
        if not data:
            return
        buffer = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
        written = self._write_mem(ctypes.c_uint32(address), ctypes.c_uint32(len(data)),
                                  ctypes.cast(buffer, ctypes.c_void_p), ctypes.c_uint32(access))
        if written < 0:
            raise OSError(
                f"J-Link 写入内存失败（错误码 {written}，地址 0x{address:08X}，长度 {len(data)}）。")
        if written != len(data):
            raise OSError(
                f"J-Link 写入内存不完整（期望 {len(data)} 字节，实际 {written} 字节，地址 0x{address:08X}）。")

    def write_memory_block32(self, address: int, values) -> None:
        if address & 3:
            raise ValueError("J-Link 32 位块写要求地址 4 字节对齐。")
        data = struct.pack(f"<{len(values)}I", *values)
        self._write_chunk(address, data, 4)

    def write_memory_block8(self, address: int, values) -> None:
        self._write_chunk(address & 0xFFFFFFFF, bytes(values), 1)


def make_rtt_memory(session):
    """为 RTT 创建 J-Link 批量内存适配器，无法启用时返回 None 使用 pyOCD 路径。"""
    probe = getattr(session, "probe", None)
    if probe is None:
        return None
    try:
        cores = getattr(session.target, "cores", None)
        core = next(iter(cores.values())) if cores else None
        device = getattr(core, "name", "") if core else ""
        if not device.startswith("Cortex-M"):
            return None
        return JLinkBulkMemory(probe._link, device)
    except Exception:
        return None


class _JLink(JLink):
    def _finalize(self):
        # pylink 1.7 回收已关闭的对象时仍查询 DLL，退出进程时 DLL 可能已卸载。
        if getattr(self, "_open_refcount", None) != 0:
            super()._finalize()


class NativeJLinkProbe(JLinkProbe):
    @classmethod
    def _get_jlink(cls):
        library = Library(_registered_dll())
        if library.dll() is None:
            return None
        return _JLink(lib=library)


def available_swd_speeds(probe_uid: str, min_hz: int, max_hz: int) -> tuple[int, ...] | None:
    """读取 J-Link 报告的可用 SWD 档位（Hz，从高到低）。

    J-Link 支持的速度为 BaseFreq / n（n >= MinDiv）。这里只保留 1 kHz 整数倍、
    且落在 [min_hz, max_hz] 内的档位，便于界面用 MHz 精确显示和回传。
    """
    try:
        link = _JLink(lib=Library(_registered_dll()))
        try:
            serial = int(str(probe_uid), 0)
            link.open(serial)
            with suppress(Exception):
                link.disable_dialog_boxes()
            info = link.speed_info
        finally:
            with suppress(Exception):
                link.close()
    except Exception:
        return None
    base_hz = int(info.BaseFreq)
    min_div = max(1, int(info.MinDiv))
    if base_hz <= 0 or base_hz % 1000:
        return None
    base_khz = base_hz // 1000
    low_khz = max(1, math.ceil(min_hz / 1000))
    high_khz = max(1, math.floor(max_hz / 1000))
    if low_khz > high_khz:
        return None
    speeds = []
    for divisor in range(min_div, base_khz // low_khz + 1):
        if base_khz % divisor:
            continue
        khz = base_khz // divisor
        if low_khz <= khz <= high_khz:
            speeds.append(khz * 1000)
    # 界面默认只列 1 MHz 及以上档位；探针最高档位本身低于 1 MHz 时才保留低速档位。
    usable = [speed for speed in speeds if speed >= 1_000_000]
    if usable:
        return tuple(usable)
    return tuple(speeds) or None
