import queue
import threading
import unittest
from contextlib import contextmanager
from unittest import mock

from dap_scope.acquisition import Capture, Sample
from dap_scope.probe import ProbeInfo
from dap_scope import sampling_process
from dap_scope.sampling_process import SamplingProcess, _BatchSink, _run_worker
from dap_scope.trigger import EdgeTrigger, TriggerConfig
from tests.helpers import make_channels, pack_columns


class BatchSinkTests(unittest.TestCase):
    def test_rows_batch_by_count_and_time(self):
        outbox = queue.Queue()
        sink = _BatchSink(1000, outbox)
        for index in range(16):
            sink.append(Sample(index, index * 1000, 1, 0, (float(index),)))
        event, rows = outbox.get_nowait()
        self.assertEqual(event, "rows")
        self.assertEqual(len(rows), 16)
        self.assertTrue(outbox.empty())

        sink = _BatchSink(None, outbox)
        sink.append(Sample(0, 0, 1, 0, (1.0,)))
        sink.append(Sample(1, 16_000, 1, 0, (2.0,)))
        event, rows = outbox.get_nowait()
        self.assertEqual(event, "rows")
        self.assertEqual([sample.sequence for sample in rows], [0, 1])

        sink = _BatchSink(1000, outbox)
        sink.append(Sample(0, 0, 1, 0, (1.0,)))
        sink.flush(wait=True)
        event, rows = outbox.get_nowait()
        self.assertEqual((event, len(rows)), ("rows", 1))
        sink.flush(wait=True)
        self.assertTrue(outbox.empty())

    def test_columns_pass_through(self):
        outbox = queue.Queue()
        sink = _BatchSink(None, outbox)
        payload = (b"seq", b"times", b"read", b"missed", (b"col",))
        sink.append_columns(*payload)
        self.assertEqual(outbox.get_nowait(), ("columns", payload))


class WorkerTests(unittest.TestCase):
    def _events(self, outbox):
        events = []
        while True:
            try:
                events.append(outbox.get_nowait())
            except queue.Empty:
                return events

    def test_connected_rows_and_stopped_events(self):
        channels = make_channels("f32")
        sample = Sample(1, 0, 5, 0, (1.5,))

        @contextmanager
        def fake_open_sampler(probe, clock_hz, channels, rate_hz, rtt):
            def run(sink, stop, pause):
                sink.append(sample)
            yield run

        outbox = queue.Queue()
        with mock.patch.object(sampling_process, "open_sampler", fake_open_sampler):
            _run_worker(ProbeInfo("cmsis-dap", "uid", "desc"), 10_000_000,
                        channels, 1000, threading.Event(), outbox, threading.Event())
        events = self._events(outbox)
        self.assertEqual([event for event, _ in events], ["connected", "rows", "stopped"])
        self.assertEqual(events[1][1], (sample,))
        self.assertEqual(events[2][1], "")

    def test_columns_event_and_command_line_priority_condition(self):
        channels = make_channels("f32")
        payload = pack_columns((Sample(1, 0, 5, 0, (1.5,)),), channels)

        @contextmanager
        def fake_open_sampler(probe, clock_hz, channels, rate_hz, rtt):
            def run(sink, stop, pause):
                sink.append_columns(*payload)
            yield run

        for rate_hz, expected_priority in ((None, 1), (5000, 1), (1000, 0)):
            outbox = queue.Queue()
            with mock.patch.object(sampling_process, "open_sampler", fake_open_sampler), \
                    mock.patch.object(sampling_process.sys, "platform", "win32"), \
                    mock.patch.object(sampling_process, "_raise_windows_sampling_priority") as priority:
                _run_worker(ProbeInfo("cmsis-dap", "uid", "desc"), 10_000_000,
                            channels, rate_hz, threading.Event(), outbox, threading.Event())
            self.assertEqual(priority.call_count, expected_priority)
            events = self._events(outbox)
            self.assertEqual(events[0][0], "connected")
            self.assertEqual(events[1], ("columns", payload))
            self.assertEqual(events[2], ("stopped", ""))

    def test_worker_error_and_stop_before_open(self):
        @contextmanager
        def failing_open_sampler(*args, **kwargs):
            raise RuntimeError("probe missing")
            yield  # pragma: no cover

        outbox = queue.Queue()
        with mock.patch.object(sampling_process, "open_sampler", failing_open_sampler):
            _run_worker(ProbeInfo("cmsis-dap", "uid", "desc"), 10_000_000,
                        make_channels("f32"), 1000, threading.Event(), outbox, threading.Event())
        events = self._events(outbox)
        self.assertEqual(events, [("stopped", "probe missing")])

        stop = threading.Event()
        stop.set()
        outbox = queue.Queue()
        with mock.patch.object(sampling_process, "open_sampler") as opener:
            _run_worker(ProbeInfo("cmsis-dap", "uid", "desc"), 10_000_000,
                        make_channels("f32"), 1000, stop, outbox, threading.Event())
        opener.assert_not_called()
        self.assertEqual(self._events(outbox), [("stopped", "")])


class ReceiveTests(unittest.TestCase):
    class FakeOutbox:
        def __init__(self, events):
            self.events = list(events)
            self.closed = False

        def get(self, timeout=None):
            if self.events:
                return self.events.pop(0)
            raise queue.Empty()

        def close(self):
            self.closed = True

    class FakeProcess:
        def __init__(self, exitcode=0):
            self.exitcode = exitcode
            self.joined = False
            self.closed = False

        def is_alive(self):
            return False

        def join(self, timeout=None):
            self.joined = True

        def close(self):
            self.closed = True

    def _make_process(self, capture, events, process, trigger=None):
        proc = object.__new__(SamplingProcess)
        proc._capture = capture
        proc._messages = queue.SimpleQueue()
        proc._outbox = self.FakeOutbox(events)
        proc._process = process
        proc._stop_at = None
        proc._stop = threading.Event()
        proc._trigger = trigger
        return proc

    def _messages(self, proc):
        messages = []
        while not proc._messages.empty():
            messages.append(proc._messages.get_nowait())
        return messages

    def test_receive_rows_columns_and_shutdown(self):
        channels = make_channels("f32")
        capture = Capture(channels, None, "rtt", maxlen=10)
        row = Sample(1, 1000, 5, 0, (1.5,))
        column_payload = pack_columns((Sample(2, 2000, 6, 0, (2.5,)),), channels)
        process = self.FakeProcess()
        proc = self._make_process(
            capture,
            [("connected", None), ("rows", (row,)), ("columns", column_payload),
             ("stopped", "")],
            process)
        with mock.patch.object(sampling_process, "_raise_windows_thread_priority"):
            proc._receive()
        messages = []
        while not proc._messages.empty():
            messages.append(proc._messages.get_nowait())
        self.assertEqual(messages[0], ("capture", capture))
        self.assertEqual(messages[-1], ("stopped", ""))
        self.assertEqual([sample.values for sample in capture.snapshot()],
                         [(1.5,), (2.5,)])
        self.assertTrue(process.joined and process.closed)
        self.assertTrue(proc._outbox.closed)

    def test_receive_rows_trigger_marks_event_and_requests_stop(self):
        channels = make_channels("f32")
        capture = Capture(channels, None, "test", maxlen=10)
        rows = (
            Sample(1, 0, 5, 0, (0.0,)),
            Sample(2, 1000, 5, 0, (1.0,)),
            Sample(3, 2000, 5, 0, (3.0,)),
            Sample(4, 3000, 5, 0, (4.0,)),
        )
        trigger = EdgeTrigger(TriggerConfig(0, "rising", 2.0, "ch0"))
        process = self.FakeProcess()
        proc = self._make_process(
            capture, [("connected", None), ("rows", rows), ("stopped", "")], process,
            trigger=trigger)
        with mock.patch.object(sampling_process, "_raise_windows_thread_priority"):
            proc._receive()
        messages = self._messages(proc)
        self.assertEqual([event for event, _ in messages], ["capture", "triggered", "stopped"])
        event = messages[1][1]
        self.assertEqual((event.sequence, event.time_us, event.value), (3, 2000, 3.0))
        # 触发所在批次完整保留，并已向子进程发出停止请求。
        self.assertEqual([sample.sequence for sample in capture.snapshot()], [1, 2, 3, 4])
        self.assertTrue(proc.stopping)
        self.assertTrue(proc._stop.is_set())

    def test_receive_columns_trigger_and_manual_stop_suppresses_trigger(self):
        channels = make_channels("f32", "i32")
        capture = Capture(channels, None, "rtt", maxlen=10)
        rows = (
            Sample(1, 0, 5, 0, (0.0, 4)),
            Sample(2, 1000, 5, 0, (1.0, 4)),
            Sample(3, 2000, 5, 0, (3.0, 4)),
        )
        payload = pack_columns(rows, channels)
        trigger = EdgeTrigger(TriggerConfig(0, "rising", 2.0, "ch0"))
        process = self.FakeProcess()
        proc = self._make_process(
            capture, [("connected", None), ("columns", payload), ("stopped", "")], process,
            trigger=trigger)
        with mock.patch.object(sampling_process, "_raise_windows_thread_priority"):
            proc._receive()
        messages = self._messages(proc)
        self.assertEqual([event for event, _ in messages], ["capture", "triggered", "stopped"])
        self.assertEqual(messages[1][1].sequence, 3)

        # 用户已手动请求停止时，剩余批次继续写入但不再触发。
        capture = Capture(channels, None, "rtt", maxlen=10)
        trigger = EdgeTrigger(TriggerConfig(0, "rising", 2.0, "ch0"))
        process = self.FakeProcess()
        proc = self._make_process(
            capture, [("connected", None), ("columns", payload), ("stopped", "")], process,
            trigger=trigger)
        proc.request_stop()
        with mock.patch.object(sampling_process, "_raise_windows_thread_priority"):
            proc._receive()
        messages = self._messages(proc)
        self.assertEqual([event for event, _ in messages], ["capture", "stopped"])
        self.assertEqual(len(capture.snapshot()), 3)

    def test_receive_reports_unexpected_process_exit(self):
        capture = Capture(make_channels("f32"), None, "rtt", maxlen=10)
        process = self.FakeProcess(exitcode=7)
        proc = self._make_process(capture, [], process)
        with mock.patch.object(sampling_process, "_raise_windows_thread_priority"):
            proc._receive()
        messages = []
        while not proc._messages.empty():
            messages.append(proc._messages.get_nowait())
        self.assertEqual(messages[-1][0], "stopped")
        self.assertIn("退出码 7", messages[-1][1])
        self.assertTrue(process.joined and process.closed)

    def test_pause_resume_and_stop_flags(self):
        proc = object.__new__(SamplingProcess)
        proc._stop = threading.Event()
        proc._pause = threading.Event()
        proc._stop_at = None
        self.assertFalse(proc.paused)
        self.assertFalse(proc.stopping)
        proc.request_pause()
        self.assertTrue(proc.paused)
        proc.request_resume()
        self.assertFalse(proc.paused)
        proc.request_stop()
        self.assertTrue(proc.stopping)
        self.assertTrue(proc._stop.is_set())
        first = proc._stop_at
        proc.request_stop()
        self.assertEqual(proc._stop_at, first)


if __name__ == "__main__":
    unittest.main()
