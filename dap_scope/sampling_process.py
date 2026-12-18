import ctypes
import multiprocessing as mp
import queue
import sys
import threading
import time
from ctypes import wintypes

from .acquisition import HIGH_RATE_HZ, Capture, Channel, Sample
from .probe import ProbeInfo, open_sampler
from .rtt import RTTConfig
from .trigger import EdgeTrigger


BATCH_INTERVAL_US = 16_000  # 约 16 ms 封批，兼顾跨进程传输次数和界面延迟。
STOP_TIMEOUT_S = 8  # 允许 USB 读超时和断开，异常挂起时回收本程序创建的子进程。


class _BatchSink:
    def __init__(self, rate_hz: int | None, outbox):
        self.rate_hz = rate_hz
        self._outbox = outbox
        self._rows: list[Sample] = []
        # 定速按目标频率确定行数上限。最大速率靠时间封批，并用 64 行限制单批大小。
        self._batch_size = 64 if rate_hz is None else max(1, rate_hz * BATCH_INTERVAL_US // 1_000_000)

    def append(self, sample: Sample):
        self._rows.append(sample)
        if len(self._rows) >= self._batch_size or sample.time_us - self._rows[0].time_us >= BATCH_INTERVAL_US:
            self.flush(wait=False)

    def append_columns(self, sequences, times, read_us, missed, columns):
        # RTT 解析线程已按行数/时间跨度封批，直接以紧凑字节元组跨进程传输。
        self._outbox.put_nowait(("columns", (sequences, times, read_us, missed, columns)))

    def flush(self, *, wait):
        if self._rows:
            message = ("rows", tuple(self._rows))
            if wait:
                self._outbox.put(message, timeout=2)
            else:
                self._outbox.put_nowait(message)
            self._rows.clear()


def _raise_windows_sampling_priority():
    # 只提升采样子进程和当前线程，系统拒绝设置某项优先级时仍继续采样。
    try:
        kernel = ctypes.WinDLL("kernel32")
    except OSError:
        return
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetCurrentThread.restype = wintypes.HANDLE
    kernel.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.SetThreadPriority.argtypes = (wintypes.HANDLE, ctypes.c_int)
    kernel.SetPriorityClass(kernel.GetCurrentProcess(), 0x80)  # HIGH_PRIORITY_CLASS
    kernel.SetThreadPriority(kernel.GetCurrentThread(), 1)  # THREAD_PRIORITY_ABOVE_NORMAL


def _raise_windows_thread_priority():
    # 主进程接收线程只提升线程优先级，不改 Tk 主线程和整个进程的优先级。
    try:
        kernel = ctypes.WinDLL("kernel32")
    except OSError:
        return
    kernel.GetCurrentThread.restype = wintypes.HANDLE
    kernel.SetThreadPriority.argtypes = (wintypes.HANDLE, ctypes.c_int)
    kernel.SetThreadPriority(kernel.GetCurrentThread(), 1)  # THREAD_PRIORITY_ABOVE_NORMAL


def _run_worker(probe: ProbeInfo, clock_hz: int, channels: tuple[Channel, ...], rate_hz: int | None, stop, outbox,
                pause, rtt: RTTConfig | None = None):
    sink = _BatchSink(rate_hz, outbox)
    error = ""
    try:
        # 子进程按扫描时记录的后端打开探针，并在同一进程读取和断开。
        # 连接前已点击停止时直接收尾，避免等待一次无用的 SWD 附加。
        if not stop.is_set():
            with open_sampler(probe, clock_hz, channels, rate_hz, rtt) as run:
                if not stop.is_set():
                    # 在通知界面开始前设置优先级，采样进程退出时由 Windows 回收。
                    # RTT 与最大速率模式 rate_hz 为 None，同样需要高优先级以减少读取抖动。
                    if sys.platform == "win32" and (rate_hz is None or rate_hz >= HIGH_RATE_HZ):
                        _raise_windows_sampling_priority()
                    outbox.put(("connected", None), timeout=2)
                    run(sink, stop, pause)
    except queue.Full:
        error = "界面未及时接收样本，传输队列已满，采样已停止。"
    except Exception as exc:
        error = str(exc) or type(exc).__name__
    # 停采后允许等待传输剩余样本，再通知界面会话已经结束。
    try:
        sink.flush(wait=True)
    except queue.Full:
        error = "传输队列持续占满，采样已停止，最后一批样本未能送达。"
    outbox.put(("stopped", error), timeout=2)


class SamplingProcess:
    def __init__(self, probe: ProbeInfo, clock_hz: int, capture: Capture, messages: queue.SimpleQueue,
                 rtt: RTTConfig | None = None, trigger: EdgeTrigger | None = None):
        context = mp.get_context("spawn")
        self._capture = capture
        self._messages = messages
        self._trigger = trigger
        self._stop = context.Event()
        self._pause = context.Event()
        self._stop_at: float | None = None
        # 进程队列在后台发包。有界缓冲避免界面失去响应时内存无限增长。
        self._outbox = context.Queue(maxsize=128)
        self._process = context.Process(
            target=_run_worker,
            args=(probe, clock_hz, capture.channels, capture.rate_hz, self._stop, self._outbox, self._pause, rtt),
            name="DAP Scope 采样",
        )

    @property
    def stopping(self) -> bool:
        return self._stop_at is not None

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    def request_pause(self):
        if not self.stopping:
            self._pause.set()

    def request_resume(self):
        self._pause.clear()

    def start(self):
        try:
            if self._trigger is not None:
                self._trigger.reset()
            # Windows 的 spawn 会创建进程并写入启动数据，交给接收线程以免阻塞 Tk。
            threading.Thread(target=self._launch, name="DAP Scope 样本接收", daemon=True).start()
        except Exception:
            self._outbox.close()
            self._process.close()
            raise

    def _launch(self):
        try:
            self._process.start()
        except Exception as exc:
            self._outbox.close()
            self._process.close()
            self._messages.put(("stopped", f"启动采样进程失败 · {str(exc) or type(exc).__name__}"))
            return
        self._receive()

    def request_stop(self):
        if not self.stopping:
            self._stop_at = time.monotonic()
            self._stop.set()

    def _receive(self):
        if sys.platform == "win32":
            _raise_windows_thread_priority()
        error = ""
        trigger = getattr(self, "_trigger", None)
        trigger_fired = False
        try:
            while True:
                if self._stop_at is not None and time.monotonic() - self._stop_at >= STOP_TIMEOUT_S:
                    error = "等待探针断开超时，采样进程已回收。"
                    break
                try:
                    event, data = self._outbox.get(timeout=0.1)
                except queue.Empty:
                    if not self._process.is_alive():
                        error = f"采样进程提前退出（退出码 {self._process.exitcode}）。"
                        break
                    continue
                if event == "connected":
                    self._messages.put(("capture", self._capture))
                elif event == "rows":
                    # 接收线程直接写环形缓冲，Tk 主线程只读取可视窗口。
                    self._capture.append_batch(data)
                    if trigger is not None and not trigger_fired and not self.stopping:
                        hit = trigger.feed_rows(data)
                        if hit is not None:
                            trigger_fired = True
                            self._messages.put(("triggered", hit))
                            self.request_stop()
                elif event == "columns":
                    self._capture.append_columns(*data)
                    if trigger is not None and not trigger_fired and not self.stopping:
                        sequences, times, _read_us, _missed, columns = data
                        index = trigger.config.channel
                        channels = self._capture.channels
                        if 0 <= index < len(channels) and index < len(columns):
                            typecode = "d" if channels[index].kind == "f32" else "q"
                            hit = trigger.feed_columns(sequences, times, columns[index], typecode)
                            if hit is not None:
                                trigger_fired = True
                                self._messages.put(("triggered", hit))
                                self.request_stop()
                elif event == "stopped":
                    error = data
                    break
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            self.request_stop()
        finally:
            if self._reap() and not error:
                error = "采样进程未及时退出，已回收。"
            self._messages.put(("stopped", error))

    def _reap(self):
        self._process.join(timeout=2)
        forced = self._process.is_alive()
        if forced:
            self._process.terminate()
            self._process.join()
        self._process.close()
        self._outbox.close()
        return forced
