from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
from typing import Optional

from PIL import Image

from .models import GpuCapability, MediaInfo
from .utils import subprocess_no_window_flags


GPU_CANDIDATES: list[tuple[str, str]] = [
    ("h264_nvenc", "NVIDIA NVENC"),
    ("h264_amf", "AMD AMF"),
    ("h264_qsv", "Intel QuickSync"),
]


def find_ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg")


def find_ffprobe() -> Optional[str]:
    return shutil.which("ffprobe")


def _parse_fraction(raw: str) -> float:
    if not raw or raw in ("0/0", "N/A"):
        return 0.0
    if "/" in raw:
        num_s, den_s = raw.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            return num / den if den != 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0


def probe_media(path: str, timeout: float = 15.0) -> MediaInfo:
    """Inspect a media file using ffprobe with strict UTF-8 decoding and timeout."""
    info = MediaInfo(path=path)
    if not os.path.isfile(path):
        info.error = "Файл не найден"
        return info

    try:
        info.size_bytes = os.path.getsize(path)
    except OSError:
        info.size_bytes = 0

    ffprobe = find_ffprobe()
    if not ffprobe:
        info.error = "ffprobe не найден в PATH"
        return info

    cmd = [
        ffprobe,
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        path,
    ]
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=subprocess_no_window_flags(),
        )
    except subprocess.TimeoutExpired:
        info.error = "Таймаут чтения метаданных (ffprobe)"
        return info
    except OSError as exc:
        info.error = f"Ошибка запуска ffprobe: {exc}"
        return info

    if res.returncode != 0 or not res.stdout.strip():
        info.error = "Не удалось прочитать метаданные файла"
        return info

    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        info.error = "Повреждённый вывод ffprobe"
        return info

    fmt = data.get("format") or {}
    info.format_name = str(fmt.get("format_name") or "")
    try:
        info.duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        info.duration = 0.0
    try:
        info.bitrate = int(fmt.get("bit_rate") or 0)
    except (TypeError, ValueError):
        info.bitrate = 0

    for stream in data.get("streams") or []:
        codec_type = stream.get("codec_type")
        disposition = stream.get("disposition") or {}
        if codec_type == "video" and not info.has_video and not disposition.get("attached_pic"):
            info.has_video = True
            info.video_codec = str(stream.get("codec_name") or "")
            info.width = int(stream.get("width") or 0)
            info.height = int(stream.get("height") or 0)
            fps = _parse_fraction(str(stream.get("avg_frame_rate") or ""))
            if fps <= 0:
                fps = _parse_fraction(str(stream.get("r_frame_rate") or ""))
            info.fps = fps
            if info.duration <= 0:
                try:
                    info.duration = float(stream.get("duration") or 0.0)
                except (TypeError, ValueError):
                    pass
        elif codec_type == "audio" and not info.has_audio:
            info.has_audio = True
            info.audio_codec = str(stream.get("codec_name") or "")
            if info.duration <= 0:
                try:
                    info.duration = float(stream.get("duration") or 0.0)
                except (TypeError, ValueError):
                    pass

    return info


def extract_thumbnail(
    path: str,
    duration: float = 0.0,
    max_size: tuple[int, int] = (320, 180),
    timeout: float = 10.0,
) -> Optional[Image.Image]:
    """Extract a single preview frame into memory (zero temporary files)."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg or not os.path.isfile(path):
        return None

    seek_sec = 0.0
    if duration > 2.0:
        seek_sec = min(duration * 0.1, 5.0)

    cmd = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-loglevel", "error",
        "-ss", f"{seek_sec:.2f}",
        "-i", path,
        "-frames:v", "1",
        "-vf", f"scale={max_size[0]}:{max_size[1]}:force_original_aspect_ratio=decrease",
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "-q:v", "4",
        "pipe:1",
    ]
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            creationflags=subprocess_no_window_flags(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    if res.returncode != 0 or not res.stdout:
        return None

    try:
        with Image.open(io.BytesIO(res.stdout)) as img:
            return img.convert("RGB")
    except Exception:
        return None


def detect_gpu_capability(timeout_per_test: float = 4.0) -> GpuCapability:
    """Detect a genuinely working hardware H.264 encoder via a 1-frame live probe."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return GpuCapability(encoder=None, vendor_label="CPU (x264)", available=False)

    try:
        enc_res = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-encoders"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            creationflags=subprocess_no_window_flags(),
        )
        listed = enc_res.stdout or ""
    except (subprocess.TimeoutExpired, OSError):
        return GpuCapability(encoder=None, vendor_label="CPU (x264)", available=False)

    for encoder, label in GPU_CANDIDATES:
        if encoder not in listed:
            continue
        test_cmd = [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel", "error",
            "-f", "lavfi",
            "-i", "color=c=black:s=256x256:d=0.1",
            "-frames:v", "1",
            "-pix_fmt", "yuv420p",
            "-c:v", encoder,
            "-f", "null",
            "-",
        ]
        try:
            probe = subprocess.run(
                test_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout_per_test,
                creationflags=subprocess_no_window_flags(),
            )
            if probe.returncode == 0:
                return GpuCapability(encoder=encoder, vendor_label=label, available=True)
        except (subprocess.TimeoutExpired, OSError):
            continue

    return GpuCapability(encoder=None, vendor_label="CPU (x264)", available=False)
