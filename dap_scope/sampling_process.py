import multiprocessing as mp
import queue
import threading
import time

from .acquisition import Capture, Channel, Sample, record
from .probe import open_reader


BATCH_INTERVAL_US = 16_000  # 接近一帧的长度，批量传输同时保持屏幕延迟低。
STOP_TIMEOUT_S = 8  # 允许 USB 读超时和断开，异常挂起时回收本程序创建的子进程。


class _BatchSink:
    def __init__(self, rate_hz, outbox):
        self.rate_hz = rate_hz
        self._outbox = outbox
        self._rows: list[Sample] = []
        # 低频时一行即可发送，高频还要按时间封批，兼顾达不到设定速率的情况。
        self._batch_size = max(1, rate_hz * BATCH_INTERVAL_US // 1_000_000)

    def append(self, sample: Sample):
        self._rows.append(sample)
        if len(self._rows) >= self._batch_size or sample.time_us - self._rows[0].time_us >= BATCH_INTERVAL_US:
            self.flush(wait=False)

    def flush(self, *, wait):
        if self._rows:
            message = ("rows", tuple(self._rows))
            if wait:
                self._outbox.put(message, timeout=2)
            else:
                self._outbox.put_nowait(message)
            self._rows.clear()


def _run_worker(uid: str, clock_hz: int, channels: tuple[Channel, ...], rate_hz: int, stop, outbox):
    sink = _BatchSink(rate_hz, outbox)
    error = ""
    try:
        # 探针的打开、读取和断开都在同一子进程内进行。
        # 连接前已点击停止时直接收尾，避免等待一次无用的 SWD 附加。
        if not stop.is_set():
            with open_reader(uid, clock_hz, channels) as read:
                if not stop.is_set():
                    outbox.put(("connected", None), timeout=2)
                    record(sink, stop, read)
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
    def __init__(self, uid: str, clock_hz: int, capture: Capture, messages: queue.SimpleQueue):
        context = mp.get_context("spawn")
        self._capture = capture
        self._messages = messages
        self._stop = context.Event()
        self._stop_at: float | None = None
        # 进程队列在后台发包。有界缓冲避免界面失去响应时内存无限增长。
        self._outbox = context.Queue(maxsize=128)
        self._process = context.Process(
            target=_run_worker,
            args=(uid, clock_hz, capture.channels, capture.rate_hz, self._stop, self._outbox),
            name="DAP Scope 采样",
        )

    @property
    def stopping(self) -> bool:
        return self._stop_at is not None

    def start(self):
        try:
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
        error = ""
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
