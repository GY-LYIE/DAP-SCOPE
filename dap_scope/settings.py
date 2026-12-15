import json
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from .acquisition import MAX_CHANNELS, Channel


def _settings_path() -> Path:
    # 打包后 __file__ 位于临时解包目录，配置必须放在 exe 旁边才能跨次启动保留。
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / ".dap-scope.json"
    return Path(__file__).resolve().parent.parent / ".dap-scope.json"


# 地址随项目保存，VS Code 和终端从不同目录启动时也会读取同一份配置。
CHANNEL_SETTINGS = _settings_path()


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


def save_settings(path: Path, channels: list[Channel], firmware: Path | None):
    # 同目录临时文件写完后再替换，写入失败时保留上一次完整的配置。
    pending = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    pending_path = Path(pending.name)
    try:
        with pending:
            data = {"firmware": str(firmware) if firmware else None,
                    "channels": [asdict(channel) for channel in channels]}
            json.dump(data, pending, ensure_ascii=False, indent=2)
            pending.write("\n")
        pending_path.replace(path)
    finally:
        pending_path.unlink(missing_ok=True)
