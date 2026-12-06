from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Optional

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv",
    ".wmv", ".m4v", ".ts", ".mts", ".m2ts", ".3gp",
    ".ogv", ".mpg", ".mpeg", ".vob", ".f4v",
}

AUDIO_EXTENSIONS = {
    ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma",
}

ALL_MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS


def subprocess_no_window_flags() -> int:
    if sys.platform == "win32":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def normalize_path(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def is_supported_media_file(path: str | Path) -> bool:
    return Path(path).suffix.lower() in ALL_MEDIA_EXTENSIONS


def check_directory_writable(directory: str | Path) -> tuple[bool, Optional[str]]:
    dir_path = Path(directory)
    if not dir_path.exists():
        try:
            dir_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return False, f"Не удалось создать папку назначения: {exc}"
    if not dir_path.is_dir():
        return False, "Указанный путь назначения не является папкой."
    try:
        with tempfile.NamedTemporaryFile(dir=str(dir_path), prefix=".vc_write_test_", delete=True):
            pass
        return True, None
    except OSError as exc:
        return False, f"Нет прав на запись в папку «{dir_path}»: {exc}"


def build_unique_output_path(
    input_path: str | Path,
    target_ext: str,
    output_dir: Optional[str | Path] = None,
    suffix: str = "",
    reserved_paths: Optional[Iterable[str]] = None,
) -> str:
    """Build a collision-free output path that never overwrites existing or input files."""
    src = Path(input_path)
    ext = target_ext.lstrip(".").lower()
    dest_dir = Path(output_dir) if output_dir else src.parent
    stem = src.stem

    reserved = {normalize_path(input_path)}
    if reserved_paths:
        reserved.update(normalize_path(p) for p in reserved_paths)

    def _is_taken(candidate: Path) -> bool:
        norm = normalize_path(candidate)
        return norm in reserved or candidate.exists()

    base_name = f"{stem}{suffix}" if suffix else stem
    first_candidate = dest_dir / f"{base_name}.{ext}"
    if not _is_taken(first_candidate):
        return str(first_candidate)

    converted_stem = f"{base_name}_converted" if not base_name.endswith("_converted") else base_name
    second_candidate = dest_dir / f"{converted_stem}.{ext}"
    if not _is_taken(second_candidate):
        return str(second_candidate)

    counter = 2
    while True:
        numbered = dest_dir / f"{converted_stem}_{counter}.{ext}"
        if not _is_taken(numbered):
            return str(numbered)
        counter += 1


def parse_timecode(value: str) -> Optional[float]:
    """Parse empty string -> None, or SS / MM:SS / HH:MM:SS(.ms) -> seconds."""
    text = value.strip()
    if not text:
        return None

    text = text.replace(",", ".")
    parts = text.split(":")
    if len(parts) > 3:
        raise ValueError(f"Неверный формат времени «{value}». Используйте ЧЧ:ММ:СС или ММ:СС.")

    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"Неверный формат времени «{value}». Допустимы цифры и двоеточия.") from exc

    if any(n < 0 for n in nums):
        raise ValueError("Время не может быть отрицательным.")

    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        minutes, seconds = nums
        if seconds >= 60:
            raise ValueError(f"Секунды должны быть меньше 60 в «{value}».")
        return minutes * 60.0 + seconds
    hours, minutes, seconds = nums
    if minutes >= 60 or seconds >= 60:
        raise ValueError(f"Минуты и секунды должны быть меньше 60 в «{value}».")
    return hours * 3600.0 + minutes * 60.0 + seconds


def format_duration(seconds: float) -> str:
    if seconds is None or seconds < 0:
        return "00:00"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_eta(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return "расчёт..."
    if seconds < 1:
        return "<1 сек"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"~{h} ч {m} мин"
    if m > 0:
        return f"~{m} мин {s:02d} сек"
    return f"~{s} сек"


def format_size(num_bytes: int) -> str:
    if num_bytes < 0:
        return "0 Б"
    units = ["Б", "КБ", "МБ", "ГБ", "ТБ"]
    val = float(num_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            if unit == "Б":
                return f"{int(val)} {unit}"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} ТБ"


def format_size_delta(before_bytes: int, after_bytes: int) -> str:
    before_s = format_size(before_bytes)
    after_s = format_size(after_bytes)
    if before_bytes <= 0:
        return f"{after_s}"
    pct = ((after_bytes - before_bytes) / before_bytes) * 100.0
    sign = "+" if pct > 0 else ""
    return f"{before_s} → {after_s} ({sign}{pct:.0f}%)"


def parse_dnd_files(raw_data: str) -> list[str]:
    """Parse tkinterdnd2 DND_FILES payload into a clean list of file paths."""
    if not raw_data:
        return []
    pattern = re.compile(r"\{([^}]+)\}|(\S+)")
    results: list[str] = []
    for match in pattern.finditer(raw_data):
        item = match.group(1) if match.group(1) is not None else match.group(2)
        item = item.strip()
        if item:
            results.append(item)
    return results


def reveal_in_explorer(path: str | Path) -> None:
    target = Path(path)
    if not target.exists():
        target = target.parent
    if not target.exists():
        return

    norm = os.path.normpath(str(target))
    try:
        if sys.platform == "win32":
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", norm])
            else:
                os.startfile(norm)
        elif sys.platform == "darwin":
            if target.is_file():
                subprocess.Popen(["open", "-R", norm])
            else:
                subprocess.Popen(["open", norm])
        else:
            folder = norm if target.is_dir() else os.path.dirname(norm)
            subprocess.Popen(["xdg-open", folder])
    except Exception:
        pass
