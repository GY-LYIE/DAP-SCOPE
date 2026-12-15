import ctypes
import os
import sys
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
