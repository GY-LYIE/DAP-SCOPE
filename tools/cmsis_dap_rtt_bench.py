"""CMSIS-DAP 批量内存读取与 RTT 流吞吐自测脚本。

默认先测 pyOCD 路径作为基线，再测直连 CMSIS-DAP 批量内存层，并在指定 RTT
控制块地址时分别统计两条路径的 RTT 流吞吐与每次读取字节数。

用法示例：
    python tools/cmsis_dap_rtt_bench.py --clock-mhz 10
    python tools/cmsis_dap_rtt_bench.py --clock-mhz 10 --rtt-address 0x20000A80 --frame-bytes 12
"""

import argparse
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dap_scope.cmsis_dap import CMSISDAPBulkMemory  # noqa: E402
from dap_scope.probe import ProbeInfo, probe_session  # noqa: E402
from dap_scope.rtt import RTTStream  # noqa: E402

DEFAULT_SIZES = (8, 64, 256, 1024, 4096)


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * fraction)))
    return ordered[index]


def _bench_read(read, size: int, reps: int) -> tuple[float, float, float]:
    read()
    durations = []
    started = time.perf_counter()
    for _ in range(reps):
        began = time.perf_counter()
        read()
        durations.append(time.perf_counter() - began)
    elapsed_ms = (time.perf_counter() - started) * 1000 / reps
    # 按 1000 字节计的 kB/s。
    return elapsed_ms, size / elapsed_ms, statistics.median(durations) * 1000


def _bench_memory(label: str, read, sizes) -> None:
    print(f"{label}：")
    for size in sizes:
        reps = max(2, min(20, 100_000 // size))
        try:
            elapsed_ms, kbps, median_ms = _bench_read(
                lambda size=size: read(size), size, reps)
            print(f"  {size:5d} B：{elapsed_ms:7.3f} ms，{kbps:7.1f} kB/s，P50 {median_ms:7.3f} ms")
        except Exception as exc:
            print(f"  {size:5d} B：读取失败（{exc}）")


def _bench_rtt(label: str, stream: RTTStream, frame_bytes: int, seconds: float) -> None:
    frame_bytes = max(1, frame_bytes)
    total_bytes = 0
    total_frames = 0
    reads = 0
    nonempty = 0
    sizes: list[int] = []
    nonempty_ms: list[float] = []
    started = time.perf_counter()
    finish = started + seconds
    while time.perf_counter() < finish:
        began = time.perf_counter()
        data = stream.read()
        duration_ms = (time.perf_counter() - began) * 1000
        reads += 1
        if data:
            nonempty += 1
            sizes.append(len(data))
            nonempty_ms.append(duration_ms)
            total_bytes += len(data)
            total_frames += len(data) // frame_bytes
        else:
            time.sleep(0.0005)
    elapsed = max(1e-9, time.perf_counter() - started)
    print(f"RTT 流读取（{label}，{elapsed:.2f} s，帧长 {frame_bytes} B）：")
    print(f"  吞吐 {total_bytes / elapsed / 1000:.1f} kB/s，{total_frames / elapsed:.0f} 帧/s；"
          f"轮询 {reads / elapsed:.0f} 次/s，非空读取 {nonempty / elapsed:.0f} 次/s")
    if sizes:
        print(f"  非空读取每次 {statistics.mean(sizes):.0f} B（P50 {statistics.median(sizes):.0f} B，"
              f"最大 {max(sizes)} B）；读取耗时 P50 {_percentile(nonempty_ms, 0.5):.3f} ms，"
              f"P99 {_percentile(nonempty_ms, 0.99):.3f} ms")
    else:
        print("  未读到数据：确认 RTT 控制块地址、通道和固件是否持续写入。")


def main() -> int:
    parser = argparse.ArgumentParser(description="测试 CMSIS-DAP 批量内存读取和 RTT 上行吞吐")
    parser.add_argument("--clock-mhz", type=float, default=10.0, help="SWD 时钟（MHz），默认 10")
    parser.add_argument("--address", type=lambda value: int(value, 0), default=0x20000000,
                        help="原始批量读取测试地址，默认 0x20000000")
    parser.add_argument("--rtt-address", type=lambda value: int(value, 0), default=None,
                        help="RTT 控制块地址（可选）")
    parser.add_argument("--channel", type=int, default=0, help="RTT 上行通道号，默认 0")
    parser.add_argument("--frame-bytes", type=int, default=12, help="RTT 单帧字节数，默认 12")
    parser.add_argument("--seconds", type=float, default=2.0, help="RTT 吞吐测试时长（秒），默认 2")
    parser.add_argument("--sizes", type=lambda value: tuple(
        int(item, 0) for item in value.split(",")), default=DEFAULT_SIZES,
        help="原始读取字节数列表，逗号分隔，默认 8,64,256,1024,4096")
    parser.add_argument("--skip-baseline", action="store_true",
                        help="跳过 pyOCD 路径基线，只测直连 CMSIS-DAP 批量路径")
    args = parser.parse_args()

    from pyocd.probe.cmsis_dap_probe import CMSISDAPProbe

    probes = CMSISDAPProbe.get_all_connected_probes()
    if not probes:
        print("未找到 CMSIS-DAP 探针。")
        return 1
    selected = ProbeInfo("cmsis-dap", probes[0].unique_id, probes[0].description)
    sizes = tuple(size for size in args.sizes if size > 0)
    print(f"探针：{probes[0].description}")
    with probe_session(selected, int(args.clock_mhz * 1_000_000)) as session:
        session.open()
        link = getattr(session.probe, "_link", None)
        packet_size = getattr(link, "_packet_size", None)
        packet_count = getattr(link, "_packet_count", None)
        print(f"SWD 请求 {args.clock_mhz:g} MHz（CMSIS-DAP 不返回实际频率）"
              + (f"，USB 包 {packet_size} B × {packet_count}" if packet_size else ""))

        baseline = not args.skip_baseline
        if baseline:
            _bench_memory("pyOCD 路径 read_memory_block8",
                          lambda size: session.target.read_memory_block8(args.address, size), sizes)

        try:
            memory = CMSISDAPBulkMemory(session)
        except Exception as exc:
            print(f"直连 CMSIS-DAP 批量内存层初始化失败：{exc}")
            return 1
        _bench_memory("直连 CMSIS-DAP 批量内存 read_memory_block8",
                      lambda size: memory.read_memory_block8(args.address, size), sizes)

        if args.rtt_address is not None:
            if baseline:
                try:
                    stream = RTTStream(session.target, args.rtt_address, args.channel)
                    _bench_rtt("pyOCD 路径", stream, args.frame_bytes, args.seconds)
                except Exception as exc:
                    print(f"pyOCD 路径 RTT 流测试失败：{exc}")
            try:
                stream = RTTStream(memory, args.rtt_address, args.channel)
                _bench_rtt("直连 CMSIS-DAP 批量内存", stream, args.frame_bytes, args.seconds)
            except Exception as exc:
                print(f"直连 CMSIS-DAP 批量内存 RTT 流测试失败：{exc}")
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())
