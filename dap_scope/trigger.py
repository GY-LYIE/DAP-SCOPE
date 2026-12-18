from array import array
from dataclasses import dataclass
import math


TRIGGER_EDGES = ("rising", "falling")
TRIGGER_EDGE_LABELS = {"rising": "上升沿", "falling": "下降沿"}


@dataclass(frozen=True)
class TriggerConfig:
    channel: int
    edge: str = "rising"
    threshold: float = 0.0
    channel_name: str = ""

    def __post_init__(self):
        if self.edge not in TRIGGER_EDGES:
            raise ValueError(f"不支持的触发边沿：{self.edge}")
        if not math.isfinite(self.threshold):
            raise ValueError("触发阈值必须是有限数值。")


@dataclass(frozen=True)
class TriggerEvent:
    sequence: int
    time_us: int
    value: float
    channel_name: str
    edge: str
    threshold: float


class EdgeTrigger:
    """单通道边沿触发：相邻两个有效样本跨越阈值时触发一次。"""

    def __init__(self, config: TriggerConfig):
        self.config = config
        self._previous: float | None = None
        self._fired = False

    @property
    def fired(self) -> bool:
        return self._fired

    def reset(self):
        self._previous = None
        self._fired = False

    def feed(self, sequence: int, time_us: int, value) -> TriggerEvent | None:
        if self._fired or value is None or isinstance(value, bool):
            return None
        try:
            current = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(current):
            return None
        previous = self._previous
        self._previous = current
        if previous is None:
            return None
        threshold = self.config.threshold
        if self.config.edge == "rising":
            crossed = previous < threshold <= current
        else:
            crossed = previous > threshold >= current
        if not crossed:
            return None
        self._fired = True
        return TriggerEvent(sequence, time_us, current, self.config.channel_name,
                            self.config.edge, threshold)

    def feed_rows(self, samples) -> TriggerEvent | None:
        if self._fired:
            return None
        index = self.config.channel
        for sample in samples:
            values = sample.values
            if index >= len(values):
                return None
            event = self.feed(sample.sequence, sample.time_us, values[index])
            if event is not None:
                return event
        return None

    def feed_columns(self, sequences: bytes, times: bytes, column: bytes,
                     typecode: str) -> TriggerEvent | None:
        # RTT 列式批次按原始字节从接收线程解码，只还原触发通道这一列。
        if self._fired:
            return None
        seq_values = array("q")
        seq_values.frombytes(sequences)
        time_values = array("q")
        time_values.frombytes(times)
        column_values = array(typecode)
        column_values.frombytes(column)
        count = min(len(seq_values), len(time_values), len(column_values))
        for position in range(count):
            event = self.feed(seq_values[position], time_values[position],
                              column_values[position])
            if event is not None:
                return event
        return None
