from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional


@dataclass
class AppSettings:
    appearance_mode: str = "dark"       # "dark" | "light"
    last_input_dir: str = ""
    output_dir: str = ""                # "" = same folder as input
    default_mode: str = "video"
    default_format: str = "mp4"
    default_video_codec: str = "h264"   # "h264" | "hevc"
    default_quality: str = "balanced"
    use_gpu: bool = True
    sound_on_finish: bool = True


def get_settings_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
        return base / "VideoConverterFFmpeg" / "settings.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "video-converter-ffmpeg" / "settings.json"


def load_settings(path: Optional[Path] = None) -> AppSettings:
    target = path or get_settings_path()
    defaults = AppSettings()
    if not target.exists():
        return defaults
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return defaults
        valid_fields = asdict(defaults)
        merged = {k: raw.get(k, v) for k, v in valid_fields.items()}
        return AppSettings(**merged)
    except Exception:
        return defaults


def save_settings(settings: AppSettings, path: Optional[Path] = None) -> None:
    target = path or get_settings_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(asdict(settings), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, target)
    except OSError:
        pass
