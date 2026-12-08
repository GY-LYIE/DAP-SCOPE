from contextlib import suppress
from dataclasses import dataclass

from .probe import ProbeInfo, probe_session


DetailRows = tuple[tuple[str, str], ...]

# RM0440 表 1 和表 2。共享设备 ID 和 Flash 容量的型号留空，SRAM 只记录唯一的规格。
_STM32G4 = {
    0x468: ("32 KiB", {
        32: "STM32G431",
        64: "STM32G431",
        128: None,
    }),
    0x469: (None, {
        128: None,
        256: None,
        512: None,
    }),
    0x479: ("112 KiB", {
        256: "STM32G491",
        512: None,
    }),
}

# RM0440 电子签名的 PKG[4:0]。一个编码对应多种封装时只显示编码。
_G4_PACKAGES = {
    0x00: "LQFP64", 0x01: "WLCSP64", 0x02: "LQFP100", 0x03: "WLCSP81",
    0x08: "UFQFPN32", 0x09: "LQFP32",
    0x0A: "UFQFPN48", 0x0B: "LQFP48", 0x0C: "WLCSP49", 0x0D: "UFBGA64",
    0x0E: "TFBGA100", 0x11: "LQFP80",
}


@dataclass(frozen=True)
class DeviceDetails:
    probe: DetailRows
    target: DetailRows = ()
    error: str = ""

    def display_rows(self, *, detailed: bool) -> tuple[DetailRows, DetailRows]:
        # 详细模式直接使用已取得的属性。摘要选取常用属性，型号缺失时显示已识别的系列和设备 ID。
        if detailed:
            return self.target, self.probe
        target, probe = dict(self.target), dict(self.probe)
        # 多核目标在默认页显示第一个内核的数据，展开后可查看其余内核。
        first_core = next((key.removesuffix("处理器") for key in target
                           if key.startswith("内核 ") and key.endswith(" · 处理器")), "")
        target_summary = []
        identity = ("芯片型号",) if "芯片型号" in target else ("芯片系列", "STM32G4 设备 ID", "探针关联型号")
        for key in (*identity, "本次读取 SWD 设定", "SWD DPIDR", "处理器", "架构", "内核扩展", "CPUID",
                    "当前主频（HCLK）", "Flash 容量", "SRAM 规格"):
            value = target.get(key, target.get(first_core + key))
            if value:
                target_summary.append((key, value))
        probe_summary = []
        product = probe.get("产品") or probe.get("设备")
        if product:
            probe_summary.append(("产品", product))
        for key in ("厂商", "序列号 / ID", "USB VID:PID", "USB 传输", "CMSIS-DAP 协议版本", "产品固件版本"):
            if key in probe:
                probe_summary.append((key, probe[key]))
        if "SWD 能力" in probe:
            probe_summary.append(("调试接口", f"SWD {probe['SWD 能力']} · JTAG {probe['JTAG 能力']}"))
        for key in ("SWO 跟踪能力", "最大数据包"):
            if key in probe:
                probe_summary.append((key, probe[key]))
        return tuple(target_summary), tuple(probe_summary)


def _cmsis_dap_rows(probe) -> DetailRows:
    # 固件版本、USB 传输方式及 DAP_Info 由固定版本 pyOCD 的 CMSIS-DAP 后端提供。
    link = probe._link
    vid, pid = link.vidpid
    packet_bytes = link.identify(link.ID.MAX_PACKET_SIZE)
    packet_count = link.identify(link.ID.MAX_PACKET_COUNT)
    caps = link.identify(link.ID.CAPABILITIES)
    # DAP_Info 0xF0 中 SWD、JTAG 与两种 SWO 编码占低四位，清零表示当前固件未声明该能力。
    unsupported = "未声明支持"
    swo = " / ".join(name for bit, name in ((2, "UART"), (3, "Manchester")) if caps & (1 << bit))
    extras = " / ".join(name for bit, name in (
        (4, "原子命令"), (5, "时间戳"), (6, "SWO 流式传输"), (7, "DAP UART"), (8, "USB COM"),
    ) if caps & (1 << bit))
    # 固件空字符串和不可用的包规格不生成属性。能力位清零则是实际读到的状态。
    packets = []
    if packet_bytes:
        packets.append(f"{packet_bytes} 字节")
    if packet_count:
        packets.append(f"{packet_count} 包")
    rows = (
        ("产品", probe.product_name),
        ("厂商", probe.vendor_name),
        ("序列号 / ID", probe.unique_id),
        ("USB VID:PID", f"{vid:04X}:{pid:04X}"),
        ("USB 传输", "Bulk（v2）" if link._interface.is_bulk else "HID（v1）"),
        # 显示探针的版本报告，跳过 pyOCD 为兼容传输而使用的缺省版本。
        ("CMSIS-DAP 协议版本", link.identify(link.ID.CMSIS_DAP_PROTOCOL_VERSION)),
        ("产品固件版本", link.firmware_version),
        ("SWD 能力", "支持" if caps & 0x01 else unsupported),
        ("JTAG 能力", "支持" if caps & 0x02 else unsupported),
        ("SWO 跟踪能力", swo or unsupported),
        ("CMSIS-DAP 扩展", extras),
        ("CMSIS-DAP 能力位", f"0x{caps:02X}"),
        ("最大数据包", " × ".join(packets)),
    )
    # Bulk 后端可提供 USB 描述符修订号。该值与 DAP_Info 的产品固件版本独立。
    usb_revision = getattr(getattr(link._interface, "dev", None), "bcdDevice", None)
    if usb_revision is not None:
        rows += (("USB 设备修订号", f"0x{usb_revision:04X}"),)
    return tuple((key, value) for key, value in rows if value)


def _jlink_rows(probe) -> DetailRows:
    # 原生后端没有 DAP_Info。SWD／JTAG 能力从 J-Link 打开探针时的报告取得。
    rows = (
        ("产品", probe.product_name),
        ("厂商", probe.vendor_name),
        ("序列号 / ID", probe.unique_id),
        ("USB 传输", "原生 J-Link"),
    )
    protocols = probe.supported_wire_protocols
    if protocols is not None:
        rows += (
            ("SWD 能力", "支持" if probe.Protocol.SWD in protocols else "未声明支持"),
            ("JTAG 能力", "支持" if probe.Protocol.JTAG in protocols else "未声明支持"),
        )
    return tuple((key, value) for key, value in rows if value)


def _g4_clock_rows(core, hse_mhz: float | None, transfer_error) -> DetailRows:
    # RCC_CFGR 与 RCC_PLLCFGR 相邻。按实际时钟状态 SWS、PLL 和 AHB/APB 分频计算。
    try:
        cfgr, pllcfgr = core.read_memory_block32(0x40021008, 2)
    except transfer_error:
        return ()

    sws = (cfgr >> 2) & 3
    source = sws
    ratio = 1.0
    if sws == 3:
        # PLLSRC 的 HSI16/HSE 编码分别为 2/3，PLLM 和 PLLR 存放的是分频编码。
        source = (pllcfgr & 3) - 1
        pllm = ((pllcfgr >> 4) & 0xF) + 1
        plln = (pllcfgr >> 8) & 0x7F
        pllr = 2 * (((pllcfgr >> 25) & 3) + 1)
        if source not in (1, 2) or not 8 <= plln <= 127 or not pllcfgr & (1 << 24):
            return ()
        ratio = plln / (pllm * pllr)
    if source not in (1, 2):
        return ()

    hpre = (cfgr >> 4) & 0xF
    ahb_div = (1, 1, 1, 1, 1, 1, 1, 1, 2, 4, 8, 16, 64, 128, 256, 512)[hpre]
    source_name = "HSI16" if source == 1 else "HSE"
    if sws == 3:
        source_name += f" → PLL（÷{pllm} ×{plln} ÷{pllr}）"
    rows = (("系统时钟来源", source_name), ("AHB 分频", f"÷{ahb_div}"))
    input_mhz = 16.0 if source == 1 else hse_mhz  # HSI16 使用标称值，HSE 由板上晶振或外部信号决定。
    if input_mhz is None:
        # 没有 HSE 频率就只显示从寄存器解出的时钟来源和换算比例。
        return rows + (("HSE 到 HCLK 倍数", f"×{ratio / ahb_div:g}"),)

    hclk = input_mhz * ratio / ahb_div
    apb_dividers = (1, 1, 1, 1, 2, 4, 8, 16)
    pclk1 = hclk / apb_dividers[(cfgr >> 8) & 7]
    pclk2 = hclk / apb_dividers[(cfgr >> 11) & 7]
    basis = "按 HSI16 标称值计算" if source == 1 else f"按 HSE {input_mhz:g} MHz 计算"
    return (("当前主频（HCLK）", f"{hclk:g} MHz（{basis}）"),) + rows + (
        ("APB 时钟", f"PCLK1 {pclk1:g} MHz / PCLK2 {pclk2:g} MHz"),
    )


def _stm32g4_rows(core, transfer_error, hse_mhz: float | None) -> DetailRows:
    if core.name != "Cortex-M4" or not core.has_fpu:
        return ()
    try:
        idcode = core.read32(0xE0042000)
    except transfer_error:
        return ()

    # RM0440 规定识别只看低 12 位，实机的保留位 15:12 可以非零。
    device_id = idcode & 0xFFF
    profile = _STM32G4.get(device_id)
    if profile is None:
        return ()

    sram, models = profile
    flash = package = None
    with suppress(transfer_error):
        flash = core.read16(0x1FFF75E0)  # 工厂 Flash 容量，单位为 KiB。
    with suppress(transfer_error):
        package = core.read16(0x1FFF7500) & 0x1F  # 封装字段仅占低 5 位。
    rows = [
        ("芯片系列", "STM32G4"),
        ("芯片厂商", "STMicroelectronics"),
        ("STM32G4 设备 ID", f"0x{device_id:03X}"),
        ("DBGMCU_IDCODE", f"0x{idcode:08X}"),
        ("硅片修订", f"0x{idcode >> 16:04X}"),
    ]
    model = models.get(flash)
    if model:
        rows.insert(0, ("芯片型号", model))
    if flash in models:
        rows.append(("Flash 容量", f"{flash} KiB（工厂寄存器）"))
    if sram:
        rows.append(("SRAM 规格", sram))
    if package is not None:
        # 部分封装编码与设备类别组合仍不唯一，保留工厂编码供核对。
        package_name = _G4_PACKAGES.get(package)
        if (package, device_id) in ((0x02, 0x468), (0x03, 0x469)):
            package_name = None
        if package_name:
            rows.append(("封装", f"{package_name}（0x{package:02X}）"))
        else:
            rows.append(("封装代码", f"0x{package:02X}"))
    rows.extend((("额定最高主频", "170 MHz（规格）"), ("运算加速器", "CORDIC / FMAC（规格）")))
    rows.extend(_g4_clock_rows(core, hse_mhz, transfer_error))
    with suppress(transfer_error):
        # 工厂 UID 共三个 32 位字，按高字在前显示。
        uid_words = core.read_memory_block32(0x1FFF7590, 3)
        if any(uid_words) and not all(word == 0xFFFFFFFF for word in uid_words):
            rows.append(("芯片 UID", "".join(f"{word:08X}" for word in reversed(uid_words))))
    return tuple(rows)


def _target_rows(target, clock_hz: int, transfer_error, hse_mhz: float | None = None) -> DetailRows:
    cores = tuple(target.cores.values())
    if not cores:
        raise RuntimeError("SWD 已连接，但未发现可访问的 Cortex-M 内核。")
    rows = list(_stm32g4_rows(cores[0], transfer_error, hse_mhz))
    dp = target.dp
    rows.extend((
        ("本次读取 SWD 设定", f"{clock_hz / 1_000_000:g} MHz"),
        ("SWD DPIDR", f"0x{dp.dpidr.idr:08X}（DP v{dp.dpidr.version}）"),
    ))
    # 复用 pyOCD 已发现的调试端口和比较器数量，显示能力而无需读取额外的寄存器。
    for ap in dp.aps.values():
        rows.append(("CoreSight 访问端口", f"{ap.short_description}（IDR 0x{ap.idr:08X}）"))
    for core in cores:
        prefix = f"内核 {core.core_number} · " if len(cores) > 1 else ""
        # pyOCD 未匹配内核时仍可读取 CPUID，省略不确定的处理器和架构名称。
        if not core.name.startswith("Unknown"):
            rows.extend((
                (f"{prefix}处理器", f"{core.name} r{core.cpu_revision}p{core.cpu_patch}"),
                (f"{prefix}架构", "Armv%d.%d-M" % core.architecture_version),
            ))
        if core.extensions:
            rows.append((f"{prefix}内核扩展", " / ".join(ext.value for ext in core.extensions)))
        with suppress(transfer_error):
            rows.append((f"{prefix}CPUID", f"0x{core.read32(core.CPUID):08X}"))
        if core.fpb is not None:
            rows.append((f"{prefix}硬件断点数", str(core.fpb.nb_code)))
        if core.dwt is not None:
            rows.append((f"{prefix}硬件数据观察点数", str(core.dwt.watchpoint_count)))
    return tuple(rows)


def read_device_details(selected: ProbeInfo, clock_hz: int, hse_mhz: float | None = None) -> DeviceDetails:
    # SWD 失败时保留扫描时的探针标识，以及已取得的能力或板卡资料。
    probe_rows = (("设备", selected.description), ("序列号 / ID", selected.uid))
    board_rows = ()
    stage = "调试器读取失败"
    try:
        with probe_session(selected, clock_hz) as session:
            from pyocd.core.exceptions import Error, TransferError

            probe = session.probe
            if selected.backend == "cmsis-dap":
                session.open(init_board=False)
                probe_rows = _cmsis_dap_rows(probe)
            # 板卡信息是可选报告，失败时仍尝试用 SWD 识别实际目标。
            with suppress(Error):
                board = probe.associated_board_info
                if board:
                    board_rows = (("探针关联板卡", board.name),)
                    if board.target:
                        board_rows += (("探针关联型号", board.target),)
            stage = "J-Link 连接或目标读取失败" if selected.backend == "jlink" else "目标读取失败"
            try:
                session.open()
            finally:
                if selected.backend == "jlink":
                    # pylink 重复打开会增加引用计数。只打开一次，失败时也读取已缓存的探针资料。
                    probe_rows = _jlink_rows(probe)
            return DeviceDetails(probe_rows, _target_rows(session.target, clock_hz, TransferError, hse_mhz) + board_rows)
    except Exception as exc:
        return DeviceDetails(probe_rows, board_rows, f"{stage} · {str(exc) or type(exc).__name__}")
