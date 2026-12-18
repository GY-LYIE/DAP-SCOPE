import unittest

from dap_scope.acquisition import Sample
from dap_scope.trigger import EdgeTrigger, TriggerConfig
from tests.helpers import make_channels, pack_columns


class TriggerConfigTests(unittest.TestCase):
    def test_rejects_unknown_edge_and_non_finite_threshold(self):
        with self.assertRaises(ValueError):
            TriggerConfig(0, "both", 1.0, "ch0")
        with self.assertRaises(ValueError):
            TriggerConfig(0, "rising", float("nan"), "ch0")
        with self.assertRaises(ValueError):
            TriggerConfig(0, "falling", float("inf"), "ch0")


class EdgeTriggerTests(unittest.TestCase):
    def test_rising_edge_triggers_once_and_respects_threshold_equality(self):
        trigger = EdgeTrigger(TriggerConfig(0, "rising", 5.0, "ch0"))
        # 首样本只建立基线；无效值不会打断前一有效样本的比较。
        self.assertIsNone(trigger.feed(1, 0, 4.0))
        self.assertIsNone(trigger.feed(2, 1000, None))
        self.assertIsNone(trigger.feed(3, 2000, 5.0 - 1e-9))
        self.assertIsNone(trigger.feed(4, 3000, float("nan")))
        event = trigger.feed(5, 4000, 5.0)
        self.assertIsNotNone(event)
        self.assertEqual((event.sequence, event.time_us, event.value), (5, 4000, 5.0))
        self.assertEqual((event.channel_name, event.edge, event.threshold),
                         ("ch0", "rising", 5.0))
        self.assertTrue(trigger.fired)
        # 单次触发后保持静默，直到显式复位。
        self.assertIsNone(trigger.feed(6, 5000, 1.0))
        self.assertIsNone(trigger.feed(7, 6000, 9.0))
        trigger.reset()
        self.assertFalse(trigger.fired)
        self.assertIsNone(trigger.feed(8, 7000, 4.0))
        self.assertIsNotNone(trigger.feed(9, 8000, 6.0))

    def test_falling_edge_and_no_trigger_without_crossing(self):
        trigger = EdgeTrigger(TriggerConfig(1, "falling", -2.0, "ch1"))
        self.assertIsNone(trigger.feed(1, 0, -2.0))
        self.assertIsNone(trigger.feed(2, 1000, -2.0))
        self.assertIsNone(trigger.feed(3, 2000, -3.0))
        event = trigger.feed(4, 3000, -2.0)
        self.assertIsNone(event)  # 上升不触发下降沿
        event = trigger.feed(5, 4000, -2.0)
        self.assertIsNone(event)
        event = trigger.feed(6, 5000, -2.5)
        self.assertIsNone(event)

        trigger = EdgeTrigger(TriggerConfig(0, "falling", 2.0, "ch0"))
        trigger.feed(1, 0, 3.0)
        event = trigger.feed(2, 1000, 2.0)
        self.assertIsNotNone(event)
        self.assertEqual((event.sequence, event.value), (2, 2.0))

    def test_feed_rows_and_columns_only_inspect_configured_channel(self):
        channels = make_channels("f32", "i32")
        rows = (
            Sample(1, 0, 1, 0, (0.0, 7)),
            Sample(2, 1000, 1, 0, (1.0, 7)),
            Sample(3, 2000, 1, 0, (3.0, 7)),
            Sample(4, 3000, 1, 0, (5.0, 7)),
        )
        row_trigger = EdgeTrigger(TriggerConfig(0, "rising", 2.0, "ch0"))
        event = row_trigger.feed_rows(rows)
        self.assertEqual((event.sequence, event.time_us, event.value), (3, 2000, 3.0))

        column_trigger = EdgeTrigger(TriggerConfig(1, "rising", 8.0, "ch1"))
        payload = pack_columns(rows, channels)
        sequences, times, _read, _missed, columns = payload
        event = column_trigger.feed_columns(sequences, times, columns[1], "q")
        # ch1 恒为 7，不跨越 8。
        self.assertIsNone(event)
        # 用 f32 通道列解码也能正确检测。
        float_trigger = EdgeTrigger(TriggerConfig(0, "rising", 2.0, "ch0"))
        event = float_trigger.feed_columns(sequences, times, columns[0], "d")
        self.assertEqual((event.sequence, event.value), (3, 3.0))


if __name__ == "__main__":
    unittest.main()
