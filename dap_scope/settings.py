import json
import math
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from .acquisition import BUFFER_ROWS, MAX_CHANNELS, MAX_RTT_FIELDS, Channel, RTTField
from .firmware import FirmwareStamp
from .theme import DEFAULT_THEME, THEME_KEYS
from .trigger import TRIGGER_EDGES


@dataclass(frozen=True)
class RTTSettings:
    enabled: bool = False
    address: int | None = None
    channel: int = 0
    # None 表示旧配置没有单独保存 RTT 帧字段，由调用方从原共享通道列表迁移。
    fields: tuple[RTTField, ...] | None = None


@dataclass(frozen=True)
class TriggerSettings:
    enabled: bool = False
    channel: str = ""
    edge: str = "rising"
    threshold: float = 0.0


def _settings_path() -> Path:
    # 打包后 __file__ 位于临时解包目录，配置必须放在 exe 旁边才能跨次启动保留。
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / ".dap-scope.json"
    return Path(__file__).resolve().parent.parent / ".dap-scope.json"


# 地址随项目保存，VS Code 和终端从不同目录启动时也会读取同一份配置。
CHANNEL_SETTINGS = _settings_path()
# 实时采样环形缓冲容量档位；20 kHz 采样时分别约对应 2.5、5、10、25、50 秒历史。
BUFFER_ROW_OPTIONS = (50_000, 100_000, 200_000, 500_000, 1_000_000)
DEFAULT_BUFFER_ROWS = BUFFER_ROWS
DEFAULT_SWD_CLOCK_MHZ = "10"
SWD_CLOCK_MIN_MHZ, SWD_CLOCK_MAX_MHZ = 0.05, 20.0
DEFAULT_HISTORY_TIMEBASE_US = 50_000
_UNSET = object()


def _format_swd_clock(value) -> str | None:
    # 只接受 0.05–20 MHz 范围内的有限数值，保存时统一成紧凑文本。
    if isinstance(value, bool):
        return None
    try:
        mhz = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(mhz) or not SWD_CLOCK_MIN_MHZ <= mhz <= SWD_CLOCK_MAX_MHZ:
        return None
    return f"{mhz:g}"


def capture_dir() -> Path:
    # 保存的 CSV 默认放在程序旁，回放页按该目录列出文件。
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "captures"
    return Path(__file__).resolve().parent.parent / "captures"


CAPTURE_DIR = capture_dir()


def load_settings(path: Path) -> tuple[list[Channel], Path | None]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], None
    # 旧配置直接存放通道列表，迁移后可在同一个文件中记住固件路径。
    firmware = None
    if isinstance(raw, dict):
        firmware = raw.get("firmware")
        if firmware is not None and (not isinstance(firmware, str) or not firmware.strip()):
            raise ValueError("固件路径格式不正确。")
        raw = raw.get("channels")
    if not isinstance(raw, list) or len(raw) > MAX_CHANNELS:
        raise ValueError("通道配置格式不正确。")
    channels = []
    names = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("通道配置的每一项必须包含名称、类型和地址。")
        name, kind, address = item.get("name"), item.get("kind"), item.get("address")
        if not isinstance(name, str) or not isinstance(kind, str) or type(address) is not int:
            raise ValueError("通道配置包含无效的名称、类型或地址。")
        channel = Channel(name, address, kind)
        if channel.name in names:
            raise ValueError("通道配置包含重名变量。")
        names.add(channel.name)
        channels.append(channel)
    return channels, Path(firmware) if firmware else None


def load_firmware_stamp(path: Path) -> FirmwareStamp | None:
    # 记录上次解析通道地址时的固件指纹，用于判断重新编译或更换固件。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    stamp = raw.get("firmware_stamp")
    if not isinstance(stamp, dict):
        return None
    mtime_ns, size, sha256 = stamp.get("mtime_ns"), stamp.get("size"), stamp.get("sha256")
    if type(mtime_ns) is not int or type(size) is not int or not isinstance(sha256, str):
        return None
    return FirmwareStamp(mtime_ns, size, sha256)


def load_theme(path: Path) -> str:
    # 未配置或旧版本配置默认使用浅蓝白主题。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_THEME
    if not isinstance(raw, dict):
        return DEFAULT_THEME
    theme = raw.get("theme")
    if isinstance(theme, str) and theme in THEME_KEYS:
        return theme
    return DEFAULT_THEME


def load_skip_delete_confirm(path: Path) -> bool:
    # 默认删除历史数据前弹出确认；旧配置缺少该字段时保持确认行为。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    value = raw.get("skip_delete_confirm")
    return value if isinstance(value, bool) else False


def load_buffer_rows(path: Path) -> int:
    # 实时采样保留的行数；旧配置或无效值使用默认容量。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_BUFFER_ROWS
    if not isinstance(raw, dict):
        return DEFAULT_BUFFER_ROWS
    value = raw.get("buffer_rows")
    if type(value) is int and value in BUFFER_ROW_OPTIONS:
        return value
    return DEFAULT_BUFFER_ROWS


def load_archive_overflow(path: Path) -> bool:
    # 默认关闭；开启后环形缓冲溢出的旧样本自动转存 CSV。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    value = raw.get("archive_overflow")
    return value if isinstance(value, bool) else False


def load_history_last_file(path: Path) -> Path | None:
    # 记住上次在曲线重绘页打开的历史 CSV；缺失或无效时不自动打开。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    value = raw.get("history_last_file")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return Path(value).expanduser()
    except (OSError, ValueError):
        return None


def load_history_timebase(path: Path) -> int:
    # 记住曲线重绘页上次使用的每格时间；无效值回退到默认 50 ms/Div。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_HISTORY_TIMEBASE_US
    if not isinstance(raw, dict):
        return DEFAULT_HISTORY_TIMEBASE_US
    value = raw.get("history_timebase_us")
    if type(value) is int and value > 0:
        return value
    return DEFAULT_HISTORY_TIMEBASE_US


def load_swd_clock(path: Path) -> str:
    # 记住上次实际选择的 SWD 时钟；旧配置或无效值回退到默认 10 MHz。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_SWD_CLOCK_MHZ
    if not isinstance(raw, dict):
        return DEFAULT_SWD_CLOCK_MHZ
    clock = _format_swd_clock(raw.get("swd_clock_mhz"))
    return clock if clock is not None else DEFAULT_SWD_CLOCK_MHZ


def load_rtt_settings(path: Path) -> RTTSettings:
    # RTT 选项存放在同一配置文件的 rtt 字段，旧配置没有该字段时使用默认值。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return RTTSettings()
    if not isinstance(raw, dict):
        return RTTSettings()
    rtt = raw.get("rtt")
    if not isinstance(rtt, dict):
        return RTTSettings()
    enabled = bool(rtt.get("enabled", False))
    address = rtt.get("address")
    if type(address) is not int or not 0 <= address <= 0xFFFFFFFF:
        address = None
    channel = rtt.get("channel", 0)
    if type(channel) is not int or not 0 <= channel <= 31:
        channel = 0
    fields = None
    raw_fields = rtt.get("fields")
    if raw_fields is not None:
        parsed = []
        try:
            if not isinstance(raw_fields, list) or len(raw_fields) > MAX_RTT_FIELDS:
                raise ValueError
            names = set()
            for item in raw_fields:
                if not isinstance(item, dict):
                    raise ValueError
                name, kind = item.get("name"), item.get("kind")
                if not isinstance(name, str) or not isinstance(kind, str):
                    raise ValueError
                field = RTTField(name, kind)
                if field.name in names:
                    raise ValueError
                names.add(field.name)
                parsed.append(field)
        except ValueError:
            parsed = []
        fields = tuple(parsed)
    return RTTSettings(enabled, address, channel, fields)


def load_trigger_settings(path: Path) -> TriggerSettings:
    # 简单触发配置；缺失或字段无效时回退为未启用。
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return TriggerSettings()
    if not isinstance(raw, dict) or not isinstance(raw.get("trigger"), dict):
        return TriggerSettings()
    trigger = raw["trigger"]
    enabled = trigger.get("enabled")
    enabled = enabled if isinstance(enabled, bool) else False
    channel = trigger.get("channel")
    channel = channel if isinstance(channel, str) else ""
    edge = trigger.get("edge")
    edge = edge if edge in TRIGGER_EDGES else "rising"
    threshold = trigger.get("threshold")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        threshold = 0.0
    else:
        threshold = float(threshold)
        if not math.isfinite(threshold):
            threshold = 0.0
    return TriggerSettings(enabled, channel, edge, threshold)


def load_channel_scales(path: Path) -> dict[str, dict[str, tuple[float, float]]]:
    # 每通道显示缩放按模式与通道名保存；只接受有限数值。
    result = {"variable": {}, "rtt": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    if not isinstance(raw, dict) or not isinstance(raw.get("channel_scales"), dict):
        return result
    for mode in ("variable", "rtt"):
        mapping = raw["channel_scales"].get(mode)
        if not isinstance(mapping, dict):
            continue
        for name, pair in mapping.items():
            if not isinstance(name, str) or not name or not isinstance(pair, (list, tuple)):
                continue
            if len(pair) != 2 or any(isinstance(item, bool) for item in pair):
                continue
            try:
                gain, offset = float(pair[0]), float(pair[1])
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(gain) and math.isfinite(offset)):
                continue
            if gain != 1.0 or offset != 0.0:
                result[mode][name] = (gain, offset)
    return result


def save_settings(path: Path, channels: list[Channel], firmware: Path | None,
                  rtt: RTTSettings | None = None, firmware_stamp: FirmwareStamp | None = None,
                  theme: str | None = None, skip_delete_confirm: bool | None = None,
                  buffer_rows: int | None = None, swd_clock_mhz: str | None = None,
                  archive_overflow: bool | None = None, *,
                  history_last_file=_UNSET, history_timebase_us=_UNSET,
                  trigger=_UNSET, channel_scales=_UNSET):
    # 同目录临时文件写完后再替换，写入失败时保留上一次完整的配置。
    previous = None
    if (history_last_file is _UNSET or history_timebase_us is _UNSET
            or trigger is _UNSET or channel_scales is _UNSET):
        # 其他设置保存时未显式提供历史页字段，保留已保存的值。
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = None
    pending = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    pending_path = Path(pending.name)
    try:
        with pending:
            data = {"firmware": str(firmware) if firmware else None,
                    "channels": [asdict(channel) for channel in channels]}
            if firmware_stamp is not None:
                data["firmware_stamp"] = {"mtime_ns": firmware_stamp.mtime_ns,
                                          "size": firmware_stamp.size,
                                          "sha256": firmware_stamp.sha256}
            if rtt is not None:
                data["rtt"] = {"enabled": rtt.enabled, "address": rtt.address, "channel": rtt.channel}
                if rtt.fields is not None:
                    data["rtt"]["fields"] = [{"name": field.name, "kind": field.kind}
                                             for field in rtt.fields]
            if theme is not None and theme in THEME_KEYS:
                data["theme"] = theme
            if skip_delete_confirm is not None:
                data["skip_delete_confirm"] = bool(skip_delete_confirm)
            if buffer_rows in BUFFER_ROW_OPTIONS:
                data["buffer_rows"] = buffer_rows
            clock = _format_swd_clock(swd_clock_mhz)
            if clock is not None:
                data["swd_clock_mhz"] = clock
            if archive_overflow is not None:
                data["archive_overflow"] = bool(archive_overflow)
            if history_last_file is _UNSET:
                if isinstance(previous, dict) and isinstance(previous.get("history_last_file"), str):
                    saved_file = previous["history_last_file"].strip()
                    if saved_file:
                        data["history_last_file"] = saved_file
            else:
                data["history_last_file"] = str(history_last_file) if history_last_file else None
            if history_timebase_us is _UNSET:
                saved_timebase = previous.get("history_timebase_us") if isinstance(previous, dict) else None
                if type(saved_timebase) is int and saved_timebase > 0:
                    data["history_timebase_us"] = saved_timebase
            elif type(history_timebase_us) is int and history_timebase_us > 0:
                data["history_timebase_us"] = history_timebase_us
            if trigger is _UNSET:
                saved_trigger = previous.get("trigger") if isinstance(previous, dict) else None
                if isinstance(saved_trigger, dict):
                    data["trigger"] = saved_trigger
            elif trigger is not None:
                edge = trigger.edge if trigger.edge in TRIGGER_EDGES else "rising"
                threshold = float(trigger.threshold)
                if not math.isfinite(threshold):
                    threshold = 0.0
                data["trigger"] = {"enabled": bool(trigger.enabled),
                                   "channel": str(trigger.channel),
                                   "edge": edge, "threshold": threshold}
            if channel_scales is _UNSET:
                saved_scales = previous.get("channel_scales") if isinstance(previous, dict) else None
                if isinstance(saved_scales, dict):
                    data["channel_scales"] = saved_scales
            elif isinstance(channel_scales, dict):
                encoded = {}
                for mode in ("variable", "rtt"):
                    mapping = channel_scales.get(mode)
                    if not isinstance(mapping, dict):
                        continue
                    kept = {}
                    for name, pair in mapping.items():
                        if not isinstance(name, str) or not name:
                            continue
                        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                            continue
                        try:
                            gain, offset = float(pair[0]), float(pair[1])
                        except (TypeError, ValueError):
                            continue
                        if not (math.isfinite(gain) and math.isfinite(offset)):
                            continue
                        if gain != 1.0 or offset != 0.0:
                            kept[name] = [gain, offset]
                    if kept:
                        encoded[mode] = kept
                if encoded:
                    data["channel_scales"] = encoded
            json.dump(data, pending, ensure_ascii=False, indent=2)
            pending.write("\n")
        pending_path.replace(path)
    finally:
        pending_path.unlink(missing_ok=True)
