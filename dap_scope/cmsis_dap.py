import struct


# CMSIS-DAP / MEM-AP CSW 字段：32 位访问 + 单次地址递增由 pyOCD 的 AP._csw 提供其余位。
_CSW_SIZE_MASK = 0x00000007
_CSW_SIZE32 = 0x00000002


class CMSISDAPBulkMemory:
    """通过 CMSIS-DAP 后端直接批量读写目标内存，绕过 pyOCD 的逐次 AP 封装。

    连接时一次性选择目标 MEM-AP 并写入 32 位 CSW，之后每次读写只发 TAR 写和
    DRW 连续传输。读写请求沿用 pyOCD 的延迟传输队列，使上一轮的 `RdOff` 写回
    可以和下一轮的偏移读取合并在同一个 USB 数据包内；每 64 字节包仍按探针报告的
    包长由 pyOCD 拆分。
    """

    def __init__(self, session):
        from pyocd.probe.pydapaccess import DAPAccess

        probe = getattr(session, "probe", None)
        link = getattr(probe, "_link", None)
        if link is None:
            raise OSError("CMSIS-DAP 探针接口不可用。")
        for name in ("write_reg", "read_reg", "reg_write_repeat", "reg_read_repeat", "flush"):
            if not hasattr(link, name):
                raise OSError("当前 CMSIS-DAP 后端不支持直接寄存器访问接口。")
        cores = getattr(session.target, "cores", None)
        core = next(iter(cores.values())) if cores else None
        ap = getattr(core, "ap", None) if core is not None else None
        if ap is None:
            raise OSError("未找到目标 MEM-AP。")

        csw = getattr(ap, "_csw", None)
        if csw is None:
            raise OSError("无法取得目标 MEM-AP 的 CSW 配置。")
        page_size = int(getattr(ap, "auto_increment_page_size", 0x400) or 0x400)
        if page_size < 4 or page_size & (page_size - 1):
            page_size = 0x400

        self._link = link
        self._reg = DAPAccess.REG
        self._page_size = page_size
        self._csw = (int(csw) & ~_CSW_SIZE_MASK) | _CSW_SIZE32

        if hasattr(link, "set_deferred_transfer"):
            link.set_deferred_transfer(True)

        # 固定选择该 AP 的寄存器窗口；CSW 只在连接时写一次，后续读写不再重复写。
        dp = getattr(ap, "dp", None)
        address = int(ap.address.address)
        reg_offset = int(getattr(ap, "_reg_offset", 0))
        did_lock = False
        if dp is not None and hasattr(dp, "_select_ap"):
            did_lock = dp._select_ap(address + reg_offset + 0xC)
        try:
            link.write_reg(self._reg.AP_0x0, self._csw)
            link.flush()
        finally:
            if did_lock:
                dp.unlock()

    def _read_words(self, address: int, count: int) -> list[int]:
        link = self._link
        regs = self._reg
        callbacks = []
        while count > 0:
            page_left = self._page_size - (address & (self._page_size - 1))
            batch = min(count, page_left // 4)
            if batch <= 0:
                raise ValueError("CMSIS-DAP 块读地址必须 4 字节对齐。")
            link.write_reg(regs.AP_0x4, address & 0xFFFFFFFF)
            callbacks.append(link.reg_read_repeat(batch, regs.AP_0xC, now=False))
            address += batch * 4
            count -= batch
        words: list[int] = []
        for callback in callbacks:
            words.extend(callback())
        return words

    def _write_words(self, address: int, values) -> None:
        link = self._link
        regs = self._reg
        data = list(values)
        position = 0
        while position < len(data):
            page_left = self._page_size - (address & (self._page_size - 1))
            batch = min(len(data) - position, page_left // 4)
            if batch <= 0:
                raise ValueError("CMSIS-DAP 块写地址必须 4 字节对齐。")
            link.write_reg(regs.AP_0x4, address & 0xFFFFFFFF)
            link.reg_write_repeat(batch, regs.AP_0xC, data[position:position + batch])
            address += batch * 4
            position += batch

    def read_memory_block8(self, address: int, size: int) -> bytes:
        if size <= 0:
            return b""
        address &= 0xFFFFFFFF
        # RTT 缓冲区和描述符都在 SRAM 中，读取包含首尾字节的完整对齐字再截取，
        # 避免非对齐 RTT 帧造成大量 8 位访问。
        start = address & ~3
        end = (address + size + 3) & ~3
        count = (end - start) // 4
        words = self._read_words(start, count)
        data = struct.pack(f"<{count}I", *words)
        offset = address - start
        return data[offset:offset + size]

    def write_memory_block32(self, address: int, values) -> None:
        if address & 3:
            raise ValueError("CMSIS-DAP 32 位块写要求地址 4 字节对齐。")
        if not values:
            return
        # 延迟发送：RTT 的 RdOff 写回会和下一轮偏移读取合并到同一个 USB 包。
        self._write_words(address & 0xFFFFFFFF, values)

    def write_memory_block8(self, address: int, values) -> None:
        data = bytes(values)
        if not data:
            return
        address &= 0xFFFFFFFF
        start = address & ~3
        end = (address + len(data) + 3) & ~3
        count = (end - start) // 4
        words = self._read_words(start, count)
        buffer = bytearray(struct.pack(f"<{count}I", *words))
        offset = address - start
        buffer[offset:offset + len(data)] = data
        self._write_words(start, struct.unpack(f"<{count}I", buffer))
        self.flush()

    def flush(self) -> None:
        self._link.flush()


def make_rtt_memory(session):
    """为 RTT 创建 CMSIS-DAP 批量内存适配器，无法启用时返回 None 使用 pyOCD 路径。"""
    try:
        return CMSISDAPBulkMemory(session)
    except Exception:
        return None
