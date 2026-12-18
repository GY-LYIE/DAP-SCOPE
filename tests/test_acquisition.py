import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

from dap_scope.acquisition import (
    Channel, RTTField, Sample, Capture, capture_filename, load_csv, record,
)
from tests.helpers import make_channels, make_samples, pack_columns


class ChannelValidationTests(unittest.TestCase):
    def test_channel_and_rtt_field_validation(self):
        channel = Channel("current", 0xFFFFFFFC, "f32")
        self.assertEqual(channel.kind, "f32")
        for args in (("", 0, "f32"), ("a\tb", 0, "f32"), ("x", 0, "u64"),
                     ("x", -4, "f32"), ("x", 0xFFFFFFFF, "f32")):
            with self.assertRaises(ValueError):
                Channel(*args)
        field = RTTField("ia", "f32")
        self.assertEqual(field.name, "ia")
        for name, kind in (("", "f32"), ("a\nb", "f32"), ("x", "bad")):
            with self.assertRaises(ValueError):
                RTTField(name, kind)

    def test_capture_filename_prefix_and_suffix(self):
        when = datetime(2026, 12, 18, 12, 30, 45)
        self.assertEqual(capture_filename("cmsis-dap", when), "SWD-20261218-123045.csv")
        self.assertEqual(capture_filename("cmsis-dap-rtt", when, 2),
                         "RTT-20261218-123045-2.csv")
        self.assertEqual(capture_filename("jlink-rtt", when), "RTT-20261218-123045.csv")


class CaptureTests(unittest.TestCase):
    def test_ring_buffer_queries_export_and_reload(self):
        channels = make_channels("f32", "i32", "u16")
        capture = Capture(channels, None, "cmsis-dap", maxlen=5)
        rows = [
            Sample(1, 0, 10, 0, (1.5, -2, 3)),
            Sample(2, 100, 11, 1, (None, 4, 5)),
            Sample(3, 200, 12, 0, (2.5, None, 6)),
            Sample(4, 300, 13, 0, (3.5, 7, 8)),
            Sample(5, 400, 14, 0, (4.5, 9, 10)),
            Sample(6, 500, 15, 2, (5.5, 11, 12)),
            Sample(7, 600, 16, 0, (6.5, 13, 14)),
        ]
        capture.append_batch(tuple(rows))
        self.assertEqual(capture.bounds(), (200, 600))
        self.assertEqual(capture.snapshot(), list(rows[2:]))
        self.assertEqual(capture.window(400, 600), list(rows[4:]))
        self.assertEqual(capture.window(301, 499), [rows[4]])
        self.assertEqual(capture.boundary_samples(400, 600), (rows[3], rows[4], rows[6], None))
        self.assertEqual(capture.nearest(520, 300, 600).sequence, 6)
        self.assertIsNone(capture.nearest(100, 300, 600))
        self.assertEqual([row.sequence for row in capture.around(5, 3)], [4, 5, 6])
        first, start, length, page = capture.page(2, sequence=6)
        self.assertEqual((first, start, length, [row.sequence for row in page]), (2, 4, 5, [5, 6]))
        stats = capture.stats()
        self.assertEqual((stats.count, stats.missed, stats.read_errors, stats.overwritten),
                         (7, 3, 2, 2))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.csv"
            capture.export(path)
            loaded = load_csv(path)
            self.assertEqual(loaded.channels, channels)
            self.assertEqual(loaded.source, "cmsis-dap")
            # CSV 只保存 sequence、time_us 与通道值，不保存逐行 read_us / missed_before。
            self.assertEqual(
                [(sample.sequence, sample.time_us, sample.values) for sample in loaded.snapshot()],
                [(sample.sequence, sample.time_us, sample.values) for sample in capture.snapshot()])
        # 容量 0 只保留统计，不保留样本行。
        empty = Capture(channels, None, "cmsis-dap", maxlen=0)
        empty.append_batch(tuple(rows))
        self.assertIsNone(empty.bounds())
        self.assertEqual(empty.stats().count, 7)
        self.assertEqual(empty.stats().overwritten, 7)


class AppendColumnsTests(unittest.TestCase):
    def test_append_columns_matches_append_batch(self):
        channels = make_channels("f32", "f32", "i32")
        rows = make_samples(12, channels=channels)
        for capacity in (0, 1, 5, 10, None):
            with self.subTest(capacity=capacity):
                by_rows = Capture(channels, 20_000, "rtt", maxlen=capacity)
                by_columns = Capture(channels, 20_000, "rtt", maxlen=capacity)
                by_rows.append_batch(rows)
                by_columns.append_columns(*pack_columns(rows, channels))
                self.assertEqual(by_columns.snapshot(), by_rows.snapshot())
                self.assertEqual(by_columns.bounds(), by_rows.bounds())
                self.assertEqual(by_columns.stats(), by_rows.stats())

    def test_append_columns_streaming_batches_and_wraparound(self):
        channels = make_channels("f32", "i32")
        rows = make_samples(9, channels=channels)
        capture = Capture(channels, None, "rtt", maxlen=4)
        for chunk in (rows[:2], rows[2:5], rows[5:]):
            capture.append_columns(*pack_columns(chunk, channels))
        self.assertEqual(capture.snapshot(), list(rows[-4:]))
        self.assertEqual(capture.stats().count, 9)
        self.assertEqual(capture.stats().overwritten, 5)

    def test_append_columns_length_mismatch_raises(self):
        channels = make_channels("f32")
        capture = Capture(channels, None, "rtt", maxlen=5)
        seq, times, read_us, missed, columns = pack_columns(
            make_samples(2, channels=channels), channels)
        with self.assertRaises(ValueError):
            capture.append_columns(seq, times, read_us, missed, (columns[0][:-8],))
        with self.assertRaises(ValueError):
            capture.append_columns(seq, times, read_us, missed, ())
        self.assertEqual(capture.stats().count, 0)


class ArchiveTests(unittest.TestCase):
    def test_archive_overflow_from_rows_and_columns(self):
        channels = make_channels("f32", "i32")
        rows = make_samples(8, channels=channels)
        for use_columns in (False, True):
            with self.subTest(use_columns=use_columns), tempfile.TemporaryDirectory() as tmp:
                capture = Capture(channels, None, "cmsis-dap", maxlen=5,
                                  archive_dir=Path(tmp))
                if use_columns:
                    capture.append_columns(*pack_columns(rows, channels))
                else:
                    capture.append_batch(rows)
                capture.archive_flush(final=True)
                self.assertEqual(capture.archive_error, "")
                self.assertTrue(capture.archive_enabled)
                archive = load_csv(capture.archive_path)
                self.assertEqual([sample.sequence for sample in archive.snapshot()],
                                 [1, 2, 3, 4, 5, 6, 7, 8])
                self.assertEqual([sample.values for sample in archive.snapshot()],
                                 [sample.values for sample in rows])
                self.assertEqual([sample.sequence for sample in capture.snapshot()],
                                 [4, 5, 6, 7, 8])
                # 关闭后再次 flush 不应改变结果。
                capture.archive_flush(final=True)


class RecordLoopTests(unittest.TestCase):
    def test_free_running_record_and_failure_abort(self):
        channels = make_channels("f32")
        capture = Capture(channels, None, "max", maxlen=None)
        stop = threading.Event()
        reads = 0

        def read(_elapsed):
            nonlocal reads
            reads += 1
            if reads >= 3:
                stop.set()
            return (float(reads),)

        record(capture, stop, read)
        self.assertEqual(capture.stats().count, 3)
        self.assertEqual([sample.values for sample in capture.snapshot()],
                         [(1.0,), (2.0,), (3.0,)])
        self.assertEqual([sample.sequence for sample in capture.snapshot()], [1, 2, 3])
        self.assertEqual(capture.stats().missed, 0)

        failing = Capture(channels, None, "max", maxlen=None)
        with self.assertRaisesRegex(RuntimeError, "连续 5 轮"):
            record(failing, threading.Event(), lambda _elapsed: (None,))
        self.assertEqual(failing.stats().count, 5)
        self.assertEqual(failing.stats().read_errors, 5)


class LoadCsvTests(unittest.TestCase):
    def test_quoted_csv_and_legacy_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quoted.csv"
            path.write_text(
                'sequence,time_us,source,"a,b [f32]"\n'
                '1,0,"cmsis-dap","1.5"\n'
                '2,1000,"cmsis-dap",""\n'
                '3,2000,"cmsis-dap","3.25"\n',
                encoding="utf-8-sig")
            loaded = load_csv(path)
            self.assertEqual(loaded.snapshot()[0].values, (1.5,))
            self.assertIsNone(loaded.snapshot()[1].values[0])
            self.assertEqual(loaded.snapshot()[2].values, (3.25,))
            self.assertEqual(loaded.stats().read_errors, 1)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "external.csv"
            path.write_text("time_us,x,y\n0,1.5,2\n100,3.5,4\n", encoding="utf-8")
            loaded = load_csv(path)
            self.assertEqual([sample.time_us for sample in loaded.snapshot()], [0, 100])
            self.assertEqual(loaded.snapshot()[1].values, (3.5, 4.0))
            self.assertEqual([channel.name for channel in loaded.channels], ["x", "y"])

    def test_invalid_csv_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cases = {
                "empty.csv": "",
                "no_time.csv": "value\n1\n",
                "no_channel.csv": "time_us\n0\n",
                "bad_time.csv": "time_us,value\nabc,1\n",
                "no_rows.csv": "time_us,value\n",
            }
            for name, text in cases.items():
                path = tmp / name
                path.write_text(text, encoding="utf-8")
                with self.subTest(name=name), self.assertRaises(ValueError):
                    load_csv(path)
            path = tmp / "valid.csv"
            path.write_text("time_us,value\n0,1\n", encoding="utf-8")
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(InterruptedError):
                load_csv(path, cancel=cancel)

    def test_progress_callback_publishes_partial_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "many.csv"
            lines = ["time_us,v"] + [f"{i},{i * 0.5}" for i in range(16_400)]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            seen = []
            loaded = load_csv(path, progress=lambda capture: seen.append(capture.stats().count))
            self.assertEqual(seen, [16_384])
            self.assertEqual(loaded.stats().count, 16_400)


if __name__ == "__main__":
    unittest.main()
