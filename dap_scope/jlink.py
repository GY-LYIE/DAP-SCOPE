import os
import sys
from pathlib import Path

from pylink import JLink
from pylink.library import Library
from pyocd.probe.jlink_probe import JLinkProbe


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
