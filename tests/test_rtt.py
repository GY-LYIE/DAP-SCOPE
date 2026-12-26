import struct
import threading
import unittest
from array import array
from unittest import mock

from dap_scope import rtt
from dap_scope.acquisition import Capture, Channel, FORMATS
from dap_scope.rtt import (
    RTT_DESCRIPTOR_SIZE, RTT_HEADER_SIZE, RTT_ID, RTTBufferLayout, RTTError,
    RTTReader, RTTStream, read_rtt_layout,
)


BASE = 0x20000000


class FakeTarget:
    def __init__(self, memory: bytearray, base: int = BASE):
        self.memory = memory
        self.base = base

    def read_memory_block8(self, address: int, size: int):
        offset = address - self.base
        return bytes(self.memory[offset:offset + size])

    def write_memory_block32(self, address: int, values):
        for index, value in enumerate(values):
            offset = address - self.base + index * 4
            struct.pack_into("<I", self.memory, offset, value & 0xFFFFFFFF)

    def write_memory_block8(self, address: int, values):
        offset = address - self.base
        self.memory[offset:offset + len(values)] = bytes(values)


def build_rtt_memory(base=BASE, buffer_addr=0x20000100, size=16,
                     wr=0, rd=0, max_up=2, channel=0):
    memory = bytearray(0x300)
    memory[0:16] = RTT_ID.ljust(16, b"\0")
    struct.pack_into("<ii", memory, 16, max_up, 0)
    local_descriptor = RTT_HEADER_SIZE + channel * RTT_DESCRIPTOR_SIZE
    struct.pack_into("<6I", memory, local_descriptor, 0, buffer_addr, size, wr, rd, 0)
    return memory, base + local_descriptor


class RTTLayoutAndStreamTests(unittest.TestCase):
    def test_layout_and_stream_read_with_wrap_and_pointer_update(self):
        memory, descriptor = build_rtt_memory(wr=3, rd=12, size=16)
        memory[0x100:0x110] = bytes(range(16))
        target = FakeTarget(memory)
        layout = read_rtt_layout(target, 0x20000000, 0)
        self.assertEqual(layout, RTTBufferLayout(descriptor, 0x20000100, 16))

        stream = RTTStream(target, 0x20000000, 0)
        data = stream.read()
        self.assertEqual(data, bytes([12, 13, 14, 15, 0, 1, 2]))
        self.assertEqual(struct.unpack_from("<I", memory, descriptor - BASE + 16)[0], 3)
        self.assertEqual(stream.read(), b"")

    def test_layout_validation_errors(self):
        cases = []
        memory, _ = build_rtt_memory()
        memory[0] = ord("X")
        cases.append((memory, 0, "标识"))
        memory, _ = build_rtt_memory(max_up=33)
        cases.append((memory, 0, "上行通道数量"))
        memory, _ = build_rtt_memory(max_up=1)
        cases.append((memory, 1, "不存在"))
        memory, _ = build_rtt_memory(size=0)
        cases.append((memory, 0, "尚未初始化"))
        memory, _ = build_rtt_memory(size=16, wr=16)
        cases.append((memory, 0, "读写偏移无效"))
        for memory, channel, expected in cases:
            with self.subTest(expected=expected), self.assertRaises(RTTError) as ctx:
                read_rtt_layout(FakeTarget(memory), 0x20000000, channel)
            self.assertIn(expected, str(ctx.exception))

    def test_stream_falls_back_to_byte_write(self):
        memory, descriptor = build_rtt_memory(wr=4, rd=0, size=16)
        memory[0x100:0x110] = bytes(range(16))

        class ByteWriteTarget(FakeTarget):
            bytes_written = None

            def write_memory_block32(self, address, values):
                raise RuntimeError("unaligned")

            def write_memory_block8(self, address, values):
                super().write_memory_block8(address, values)
                self.bytes_written = (address, bytes(values))

        target = ByteWriteTarget(memory)
        stream = RTTStream(target, 0x20000000, 0)
        self.assertEqual(stream.read(), bytes(range(4)))
        self.assertEqual(target.bytes_written, (descriptor + 16, struct.pack("<I", 4)))


class ChunkStream:
    def __init__(self, chunks, *, size=256, drain_reads=False, stop=None):
        self._chunks = list(chunks)
        self.size = size
        self.drain_reads = drain_reads
        self._stop = stop
        self.reads = 0

    def read(self):
        self.reads += 1
        if self._chunks:
            return self._chunks.pop(0)
        if self._stop is not None:
            self._stop.set()
        return b""


class RowSink:
    def __init__(self):
        self.samples = []
        self.flushed = 0

    def append(self, sample):
        self.samples.append(sample)

    def flush(self, *, wait=False):
        self.flushed += 1


class ColumnSink:
    def __init__(self):
        self.batches = []
        self.flushed = 0

    def append_columns(self, sequences, times, read_us, missed, columns):
        self.batches.append((sequences, times, read_us, missed, columns))

    def flush(self, *, wait=False):
        self.flushed += 1


def pack_frames(rows, channels):
    pattern = "<" + "".join(FORMATS[channel.kind].format[1:] for channel in channels)
    return b"".join(struct.pack(pattern, *row) for row in rows)


class RTTReaderTests(unittest.TestCase):
    def test_constructor_validation(self):
        channels = (Channel("a", 0, "f32"), Channel("b", 0, "f32"))
        with self.assertRaises(RTTError):
            RTTReader(ChunkStream([], size=8), channels)
        with self.assertRaises(RTTError):
            RTTReader(ChunkStream([], size=64), ())

    def test_row_and_column_sinks(self):
        channels = (Channel("a", 0, "f32"), Channel("b", 0, "f32"), Channel("c", 0, "i32"))
        rows = [(index * 0.5, -index, index * 10) for index in range(6)]
        raw = pack_frames(rows, channels)

        stop = threading.Event()
        stream = ChunkStream([raw[:5], raw[5:]], size=256, stop=stop)
        row_sink = RowSink()
        RTTReader(stream, channels).run(row_sink, stop)
        self.assertEqual([sample.sequence for sample in row_sink.samples], list(range(6)))
        self.assertEqual([sample.values for sample in row_sink.samples], rows)
        self.assertTrue(all(a.time_us <= b.time_us for a, b in
                            zip(row_sink.samples, row_sink.samples[1:])))

        stop = threading.Event()
        stream = ChunkStream([raw], size=256, stop=stop)
        capture = Capture(channels, None, "cmsis-dap-rtt", maxlen=10)
        RTTReader(stream, channels).run(capture, stop)
        self.assertEqual(capture.stats().count, 6)
        self.assertEqual([sample.sequence for sample in capture.snapshot()], list(range(6)))
        self.assertEqual([sample.values for sample in capture.snapshot()],
                         [(float(a), float(b), c) for a, b, c in rows])

    def test_sixteen_field_frame_decodes(self):
        channels = tuple(Channel(f"v{index}", 0, "f32") for index in range(16))
        rows = [tuple(float(index + offset) for index in range(16)) for offset in range(2)]
        raw = pack_frames(rows, channels)
        stop = threading.Event()
        stream = ChunkStream([raw], size=256, stop=stop)
        capture = Capture(channels, None, "cmsis-dap-rtt", maxlen=10)
        RTTReader(stream, channels).run(capture, stop)
        self.assertEqual(capture.stats().count, 2)
        self.assertEqual([sample.values for sample in capture.snapshot()], rows)

    def test_drain_reads_merges_chunks_before_timestamping(self):
        channels = (Channel("a", 0, "f32"),)
        first = pack_frames([(1.0,)] * 4, channels)
        second = pack_frames([(2.0,)] * 4, channels)
        stop = threading.Event()
        stream = ChunkStream([first, second], size=256, drain_reads=True, stop=stop)
        sink = ColumnSink()
        # epoch、started、deadline、两次 while 检查、ended
        clock = iter((0, 1_000_000, 2_000_000, 2_100_000, 2_200_000, 20_000_000))
        with mock.patch.object(rtt.time, "perf_counter_ns", side_effect=lambda: next(clock)):
            RTTReader(stream, channels).run(sink, stop)
        self.assertEqual(stream.reads, 3)
        self.assertEqual(len(sink.batches), 1)
        sequences, times, read_us, missed, columns = sink.batches[0]
        self.assertEqual(list(array("q", sequences)), list(range(8)))
        self.assertEqual(list(array("q", times)), [i * 2500 for i in range(8)])
        self.assertEqual(read_us, array("q", [19_000] * 8).tobytes())
        self.assertEqual(len(missed), 8 * 8)
        self.assertEqual(list(array("d", columns[0])), [1.0] * 4 + [2.0] * 4)

    def test_pause_flushes_pending_frames_and_drops_paused_data(self):
        channels = (Channel("a", 0, "f32"),)
        stop = threading.Event()
        pause = threading.Event()
        raw = pack_frames([(1.0,), (2.0,)], channels)
        discarded = pack_frames([(9.0,)], channels)

        class PauseStream:
            size = 64
            calls = 0

            def read(self):
                self.calls += 1
                if self.calls == 1:
                    pause.set()
                    return raw
                if self.calls == 2:
                    return discarded
                stop.set()
                return b""

        sink = ColumnSink()
        RTTReader(PauseStream(), channels).run(sink, stop, pause)
        self.assertEqual(len(sink.batches), 1)
        columns = sink.batches[0][4]
        self.assertEqual(list(array("d", columns[0])), [1.0, 2.0])
        self.assertGreaterEqual(sink.flushed, 1)

    def test_stream_error_propagates(self):
        channels = (Channel("a", 0, "f32"),)
        stop = threading.Event()

        class ErrorStream:
            size = 64

            def read(self):
                raise RuntimeError("read failed")

        with self.assertRaisesRegex(RuntimeError, "read failed"):
            RTTReader(ErrorStream(), channels).run(RowSink(), stop)


if __name__ == "__main__":
    unittest.main()
