import json
import tempfile
import unittest
from pathlib import Path

from dap_scope.acquisition import MAX_CHANNELS, MAX_RTT_FIELDS, Channel, RTTField
from dap_scope.firmware import FirmwareStamp
from dap_scope.settings import (
    DEFAULT_BUFFER_ROWS, DEFAULT_HISTORY_TIMEBASE_US, DEFAULT_SWD_CLOCK_MHZ,
    RTTSettings, TriggerSettings, load_archive_overflow, load_buffer_rows,
    load_channel_scales, load_firmware_stamp, load_history_last_file,
    load_history_timebase, load_rtt_settings, load_settings,
    load_skip_delete_confirm, load_swd_clock, load_theme, load_trigger_settings,
    save_settings,
)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "settings.json"

    def tearDown(self):
        self.temp.cleanup()

    def test_missing_file_defaults(self):
        self.assertEqual(load_settings(self.path), ([], None))
        self.assertEqual(load_rtt_settings(self.path), RTTSettings())
        self.assertEqual(load_theme(self.path), "light")
        self.assertFalse(load_skip_delete_confirm(self.path))
        self.assertEqual(load_buffer_rows(self.path), DEFAULT_BUFFER_ROWS)
        self.assertFalse(load_archive_overflow(self.path))
        self.assertIsNone(load_history_last_file(self.path))
        self.assertEqual(load_history_timebase(self.path), DEFAULT_HISTORY_TIMEBASE_US)
        self.assertEqual(load_swd_clock(self.path), DEFAULT_SWD_CLOCK_MHZ)
        self.assertIsNone(load_firmware_stamp(self.path))
        self.assertEqual(load_trigger_settings(self.path), TriggerSettings())
        self.assertEqual(load_channel_scales(self.path), {"variable": {}, "rtt": {}})

    def test_roundtrip_and_history_preservation(self):
        channels = [Channel("ia", 0x20000000, "f32"), Channel("state", 0x20000004, "u32")]
        rtt = RTTSettings(enabled=True, address=0x200023AC, channel=2,
                          fields=(RTTField("vbus", "f32"), RTTField("mode", "i16")))
        stamp = FirmwareStamp(123456, 4096, "a" * 64)
        save_settings(
            self.path, channels, Path("C:/fw/app.elf"), rtt=rtt,
            firmware_stamp=stamp, theme="classic", skip_delete_confirm=True,
            buffer_rows=500_000, swd_clock_mhz="12.5", archive_overflow=True,
            history_last_file=Path("C:/captures/history.csv"), history_timebase_us=200_000)

        self.assertEqual(load_settings(self.path), (channels, Path("C:/fw/app.elf")))
        self.assertEqual(load_rtt_settings(self.path), rtt)
        self.assertEqual(load_firmware_stamp(self.path), stamp)
        self.assertEqual(load_theme(self.path), "classic")
        self.assertTrue(load_skip_delete_confirm(self.path))
        self.assertEqual(load_buffer_rows(self.path), 500_000)
        self.assertEqual(load_swd_clock(self.path), "12.5")
        self.assertTrue(load_archive_overflow(self.path))
        self.assertEqual(load_history_last_file(self.path), Path("C:/captures/history.csv"))
        self.assertEqual(load_history_timebase(self.path), 200_000)

        # 保存其他设置时未显式传入的历史页字段保持不变。
        save_settings(self.path, channels, None, theme="light")
        self.assertEqual(load_history_last_file(self.path), Path("C:/captures/history.csv"))
        self.assertEqual(load_history_timebase(self.path), 200_000)

        # 显式清除最近文件，时基仍可单独更新。
        save_settings(self.path, channels, None, history_last_file=None,
                      history_timebase_us=50_000)
        self.assertIsNone(load_history_last_file(self.path))
        self.assertEqual(load_history_timebase(self.path), 50_000)

    def test_legacy_config_and_invalid_values(self):
        self.path.write_text(json.dumps({
            "firmware": None,
            "channels": [{"name": "x", "kind": "f32", "address": 0x20000000}],
        }), encoding="utf-8")
        self.assertEqual(load_settings(self.path),
                         ([Channel("x", 0x20000000, "f32")], None))

        for bad in (
            {"channels": "bad"},
            {"channels": [{"name": "x", "kind": "f32", "address": True}]},
            {"channels": [{"name": "x", "kind": "f32", "address": 0},
                          {"name": "x", "kind": "f32", "address": 4}]},
            {"firmware": "", "channels": []},
        ):
            self.path.write_text(json.dumps(bad), encoding="utf-8")
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                load_settings(self.path)

        self.path.write_text(json.dumps({
            "theme": "unknown",
            "buffer_rows": 123,
            "swd_clock_mhz": "99",
            "rtt": {"enabled": True, "address": -1, "channel": 99,
                    "fields": [{"name": "x", "kind": "f32"},
                               {"name": "x", "kind": "f32"}]},
            "history_timebase_us": -5,
            "skip_delete_confirm": "yes",
            "archive_overflow": 1,
        }), encoding="utf-8")
        self.assertEqual(load_theme(self.path), "light")
        self.assertEqual(load_buffer_rows(self.path), DEFAULT_BUFFER_ROWS)
        self.assertEqual(load_swd_clock(self.path), DEFAULT_SWD_CLOCK_MHZ)
        rtt = load_rtt_settings(self.path)
        self.assertTrue(rtt.enabled)
        self.assertIsNone(rtt.address)
        self.assertEqual(rtt.channel, 0)
        self.assertEqual(rtt.fields, ())
        self.assertEqual(load_history_timebase(self.path), DEFAULT_HISTORY_TIMEBASE_US)
        self.assertFalse(load_skip_delete_confirm(self.path))
        self.assertFalse(load_archive_overflow(self.path))

    def test_channels_allow_up_to_sixteen(self):
        channels = [Channel(f"v{index}", 0x20000000 + index * 4, "f32")
                    for index in range(MAX_CHANNELS)]
        save_settings(self.path, channels, None)
        self.assertEqual(load_settings(self.path), (channels, None))

        self.path.write_text(json.dumps({
            "firmware": None,
            "channels": [{"name": f"v{index}", "kind": "f32", "address": 0x20000000 + index * 4}
                         for index in range(MAX_CHANNELS + 1)],
        }), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_settings(self.path)

    def test_rtt_fields_allow_up_to_sixteen(self):
        fields = tuple(RTTField(f"v{index}", "f32") for index in range(MAX_RTT_FIELDS))
        rtt = RTTSettings(True, None, 0, fields)
        save_settings(self.path, [], None, rtt=rtt)
        self.assertEqual(load_rtt_settings(self.path), rtt)

        self.path.write_text(json.dumps({
            "rtt": {"enabled": True, "fields": [
                {"name": f"v{index}", "kind": "f32"}
                for index in range(MAX_RTT_FIELDS + 1)
            ]},
        }), encoding="utf-8")
        self.assertEqual(load_rtt_settings(self.path).fields, ())

    def test_trigger_and_channel_scales_roundtrip_and_preservation(self):
        channels = [Channel("ia", 0x20000000, "f32")]
        trigger = TriggerSettings(True, "ia", "falling", 1.25)
        scales = {"variable": {"ia": (2.0, -0.5)}, "rtt": {"vbus": (0.001, 0.0)}}
        save_settings(self.path, channels, None, trigger=trigger, channel_scales=scales)
        self.assertEqual(load_trigger_settings(self.path), trigger)
        self.assertEqual(load_channel_scales(self.path), scales)

        # 其他设置保存时未显式传入触发与缩放，保留已保存值。
        save_settings(self.path, channels, None, theme="classic")
        self.assertEqual(load_trigger_settings(self.path), trigger)
        self.assertEqual(load_channel_scales(self.path), scales)

        # 显式关闭触发并清除恒等缩放。
        save_settings(self.path, channels, None, trigger=TriggerSettings(),
                      channel_scales={"variable": {"ia": (1.0, 0.0)}, "rtt": {}})
        self.assertEqual(load_trigger_settings(self.path), TriggerSettings())
        self.assertEqual(load_channel_scales(self.path), {"variable": {}, "rtt": {}})

    def test_invalid_trigger_and_scale_values_fall_back(self):
        self.path.write_text(json.dumps({
            "trigger": {"enabled": "yes", "channel": 7, "edge": "both", "threshold": "x"},
            "channel_scales": {
                "variable": {"ia": [float("nan"), 0], "bad": [1], "ok": [2, 3]},
                "rtt": "bad",
            },
        }), encoding="utf-8")
        self.assertEqual(load_trigger_settings(self.path), TriggerSettings())
        self.assertEqual(load_channel_scales(self.path),
                         {"variable": {"ok": (2.0, 3.0)}, "rtt": {}})

        for value, expected in (("0.05", "0.05"), ("20", "20"), ("6.0", "6"),
                                ("0", None), ("20.1", None), ("nan", None), (None, None)):
            self.path.write_text(json.dumps({"swd_clock_mhz": value}), encoding="utf-8")
            self.assertEqual(load_swd_clock(self.path), expected or DEFAULT_SWD_CLOCK_MHZ)
        self.path.write_text(json.dumps({"rtt": {"enabled": False, "fields": None}}),
                             encoding="utf-8")
        self.assertEqual(load_rtt_settings(self.path), RTTSettings())


if __name__ == "__main__":
    unittest.main()
