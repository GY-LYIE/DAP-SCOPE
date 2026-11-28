# -*- mode: python ; coding: utf-8 -*-
# 打包命令：.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean DAP-Scope.spec
# 产物：dist\DAP-Scope\DAP-Scope.exe（整个 dist\DAP-Scope 文件夹需要一起分发）

from PyInstaller.utils.hooks import collect_all

# pyOCD 的探针后端、libusb/HID 原生库和 DWARF 解析大多是运行时动态导入，
# 静态分析找不到，需要按包整体收集。
datas = []
binaries = []
hiddenimports = []

for package in (
    "pyocd",
    "cmsis_pack_manager",
    "libusb_package",
    "hidapi",
    "usb",
    "capstone",
    "pylink",
    "elftools",
):
    package_datas, package_binaries, package_hiddenimports = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hiddenimports

a = Analysis(
    ["dap_scope_launcher.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["matplotlib", "numpy", "pandas", "PyQt5", "PySide6", "IPython", "pytest"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DAP-Scope",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # GUI 程序不弹控制台窗口。
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DAP-Scope",
)
