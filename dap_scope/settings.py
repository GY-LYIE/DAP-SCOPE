import json
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from .acquisition import MAX_CHANNELS, Channel


# 地址随项目保存，VS Code 和终端从不同目录启动时也会读取同一份配置。
CHANNEL_SETTINGS = Path(__file__).resolve().parent.parent / ".dap-scope.json"


def load_channels(path: Path) -> list[Channel]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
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
    return channels


def save_channels(path: Path, channels: list[Channel]):
    # 同目录临时文件写完后再替换，写入失败时保留上一次完整的配置。
    pending = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    pending_path = Path(pending.name)
    try:
        with pending:
            json.dump([asdict(channel) for channel in channels], pending, ensure_ascii=False, indent=2)
            pending.write("\n")
        pending_path.replace(path)
    finally:
        pending_path.unlink(missing_ok=True)
