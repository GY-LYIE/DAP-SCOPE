"""J-Link 批量内存读取、原生 RTT 终端与批量内存 RTT 流吞吐自测脚本。

用法示例：
    python tools/jlink_rtt_bench.py --clock-mhz 20
    python tools/jlink_rtt_bench.py --clock-mhz 20 --rtt-address 0x200023AC --frame-bytes 28
"""

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dap_scope.jlink import JLinkBulkMemory, JLinkNativeRTTStream, NativeJLinkProbe  # noqa: E402
from dap_scope.probe import ProbeInfo, probe_session  # noqa: E402
from dap_scope.rtt import RTTStream  # noqa: E402


def _bench_read(read, size: int, reps: int) -> tuple[float, float]:
    read()
    start = time.perf_counter()
    for _ in range(reps):
        read()
    elapsed_ms = (time.perf_counter() - start) * 1000 / reps
    return elapsed_ms, size / elapsed_ms  # kB/s，按 1000 字节计


def _bench_rtt(label: str, stream, frame_bytes: int, seconds: float) -> None:
    total_bytes = 0
    total_frames = 0
    reads = 0
    started = time.perf_counter()
    finish = started + seconds
    while time.perf_counter() < finish:
        data = stream.read()
        reads += 1
        if data:
            total_bytes += len(data)
            total_frames += len(data) // frame_bytes
        else:
            time.sleep(0.0005)
    elapsed = max(1e-9, time.perf_counter() - started)
    print(f"  {label}（{elapsed:.2f} s）：{total_bytes / elapsed / 1000:.1f} kB/s，"
          f"{total_frames / elapsed:.0f} 帧/s（帧长 {frame_bytes} B），"
          f"轮询 {reads / elapsed:.0f} 次/s")


def main() -> int:
    parser = argparse.ArgumentParser(description="测试 J-Link 批量内存读取和 RTT 上行吞吐")
    parser.add_argument("--clock-mhz", type=float, default=10.0, help="SWD 时钟（MHz），默认 10")
    parser.add_argument("--address", type=lambda value: int(value, 0), default=0x20000000,
                        help="原始批量读取测试地址，默认 0x20000000")
    parser.add_argument("--rtt-address", type=lambda value: int(value, 0), default=None,
                        help="RTT 控制块地址（可选）")
    parser.add_argument("--channel", type=int, default=0, help="RTT 上行通道号，默认 0")
    parser.add_argument("--frame-bytes", type=int, default=12, help="RTT 单帧字节数，默认 12")
    parser.add_argument("--seconds", type=float, default=2.0, help="RTT 吞吐测试时长（秒），默认 2")
    args = parser.parse_args()

    probes = NativeJLinkProbe.get_all_connected_probes()
    if not probes:
        print("未找到 J-Link 探针。")
        return 1
    selected = ProbeInfo("jlink", probes[0].unique_id, probes[0].description)
    print(f"探针：{probes[0].description}")
    with probe_session(selected, int(args.clock_mhz * 1_000_000)) as session:
        session.open()
        link = session.probe._link
        dll = link._dll
        cores = getattr(session.target, "cores", None)
        core = next(iter(cores.values())) if cores else None
        device = getattr(core, "name", "") if core else ""
        memory = JLinkBulkMemory(link, device or None)
        speed = dll.JLINKARM_GetSpeed() if hasattr(dll, "JLINKARM_GetSpeed") else None
        print(f"内核类型：{device or '未知'}，SWD 设置 {args.clock_mhz:g} MHz"
              + (f"，J-Link 报告 {speed} kHz" if speed else ""))

        # pyOCD 原生逐字 AP 路径仅测一次 1 KB 作为对照。
        try:
            start = time.perf_counter()
            session.target.read_memory_block8(args.address, 1024)
            old_ms = (time.perf_counter() - start) * 1000
            print(f"pyOCD 路径 1 KB：{old_ms:.2f} ms，{1024 / old_ms:.1f} kB/s")
        except Exception as exc:
            print(f"pyOCD 路径对照失败：{exc}")

        print("J-Link DLL 批量内存读取：")
        for size in (8, 64, 1024, 4096, 16384):
            reps = max(2, min(20, 100_000 // size))
            try:
                elapsed_ms, kbps = _bench_read(
                    lambda size=size: memory.read_memory_block8(args.address, size), size, reps)
                print(f"  {size:5d} B：{elapsed_ms:7.3f} ms，{kbps:7.1f} kB/s")
            except Exception as exc:
                print(f"  {size:5d} B：读取失败（{exc}）")

        if args.rtt_address is not None:
            frame_bytes = max(1, args.frame_bytes)
            print("RTT 上行吞吐：")
            try:
                native = JLinkNativeRTTStream(link, device or None, args.rtt_address, args.channel)
            except Exception as exc:
                print(f"  原生 RTT 终端启动失败：{exc}")
            else:
                try:
                    _bench_rtt("原生 RTT 终端", native, frame_bytes, args.seconds)
                finally:
                    native.close()
            try:
                stream = RTTStream(memory, args.rtt_address, args.channel)
            except Exception as exc:
                print(f"  批量内存 RTT 流启动失败：{exc}")
            else:
                _bench_rtt("批量内存 RTT 流", stream, frame_bytes, args.seconds)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())
