from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from app.models import ConversionMode, ConversionOptions, JobProgress, QualityPreset
from app.probe import detect_gpu_capability, extract_thumbnail, find_ffmpeg, probe_media
from app.runner import FFmpegRunner

pytestmark = pytest.mark.skipif(find_ffmpeg() is None, reason="ffmpeg is not installed")


@pytest.fixture(scope="module")
def sample_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Create a synthetic 3-second H.264+AAC video with Cyrillic & emoji in its filename."""
    base = tmp_path_factory.mktemp("media")
    video_path = base / "тест видео 🎬.mp4"
    cmd = [
        "ffmpeg", "-nostdin", "-y",
        "-f", "lavfi", "-i", "testsrc2=duration=3:size=320x240:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", "-b:a", "128k",
        str(video_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return video_path


def test_probe_and_thumbnail_with_unicode_filename(sample_video: Path) -> None:
    info = probe_media(str(sample_video))
    assert info.error is None
    assert info.has_video and info.has_audio
    assert info.width == 320 and info.height == 240
    assert 2.5 <= info.duration <= 3.5
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"

    thumb = extract_thumbnail(str(sample_video), duration=info.duration)
    assert thumb is not None
    assert thumb.width > 0 and thumb.height > 0


@pytest.mark.parametrize("target_fmt", ["mp4", "mkv", "avi", "flv", "webm"])
def test_standard_video_formats_end_to_end(sample_video: Path, tmp_path: Path, target_fmt: str) -> None:
    runner = FFmpegRunner()
    progress_events: list[JobProgress] = []

    opts = ConversionOptions(
        mode=ConversionMode.VIDEO,
        target_format=target_fmt,
        quality=QualityPreset.COMPACT,
        output_dir=str(tmp_path),
    )
    res = runner.run_single(
        item_id=f"vid-{target_fmt}",
        input_path=str(sample_video),
        options=opts,
        on_progress=progress_events.append,
    )
    assert res.success, f"Failed for {target_fmt}: {res.error_message}"
    assert res.output_path and os.path.isfile(res.output_path)
    assert res.output_size_bytes > 0
    assert progress_events and progress_events[-1].fraction == pytest.approx(1.0)

    out_info = probe_media(res.output_path)
    assert out_info.has_video and out_info.has_audio


def test_gpu_video_conversion_if_available(sample_video: Path, tmp_path: Path) -> None:
    cap = detect_gpu_capability()
    if not cap.available:
        pytest.skip("No working hardware GPU encoder available on this host")

    runner = FFmpegRunner()
    opts = ConversionOptions(
        mode=ConversionMode.VIDEO,
        target_format="mp4",
        use_gpu=True,
        gpu_encoder=cap.encoder,
        output_dir=str(tmp_path),
    )
    res = runner.run_single("gpu-1", str(sample_video), opts)
    assert res.success, f"GPU encode ({cap.encoder}) failed: {res.error_message}"
    assert res.output_path and os.path.isfile(res.output_path)


def test_remux_mode_stream_copy(sample_video: Path, tmp_path: Path) -> None:
    runner = FFmpegRunner()
    opts = ConversionOptions(mode=ConversionMode.REMUX, target_format="mkv", output_dir=str(tmp_path))
    res = runner.run_single("remux-1", str(sample_video), opts)
    assert res.success, res.error_message
    assert res.output_path and res.output_path.endswith(".mkv")
    info = probe_media(res.output_path)
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"


def test_target_size_two_pass_mode(sample_video: Path, tmp_path: Path) -> None:
    runner = FFmpegRunner()
    opts = ConversionOptions(
        mode=ConversionMode.TARGET_SIZE,
        target_format="mp4",
        target_size_mb=0.5,
        output_dir=str(tmp_path),
    )
    res = runner.run_single("ts-1", str(sample_video), opts)
    assert res.success, res.error_message
    assert res.output_path and os.path.isfile(res.output_path)
    # 0.5 MB limit (+ tiny mux tolerance for a 3-second clip)
    assert res.output_size_bytes < 700_000


def test_gif_master_two_pass_palette(sample_video: Path, tmp_path: Path) -> None:
    runner = FFmpegRunner()
    opts = ConversionOptions(
        mode=ConversionMode.GIF,
        target_format="gif",
        gif_fps=10,
        gif_width=160,
        output_dir=str(tmp_path),
    )
    res = runner.run_single("gif-1", str(sample_video), opts)
    assert res.success, res.error_message
    assert res.output_path and res.output_path.endswith(".gif")
    assert res.output_size_bytes > 1000


@pytest.mark.parametrize("audio_fmt", ["mp3", "m4a", "wav", "flac"])
def test_audio_extraction_modes(sample_video: Path, tmp_path: Path, audio_fmt: str) -> None:
    runner = FFmpegRunner()
    opts = ConversionOptions(
        mode=ConversionMode.AUDIO,
        target_format=audio_fmt,
        audio_bitrate="192k",
        output_dir=str(tmp_path),
    )
    res = runner.run_single(f"aud-{audio_fmt}", str(sample_video), opts)
    assert res.success, res.error_message
    assert res.output_path and os.path.isfile(res.output_path)
    out_info = probe_media(res.output_path)
    assert out_info.has_audio and not out_info.has_video


def test_trim_speed_rotate_and_resize_combined(sample_video: Path, tmp_path: Path) -> None:
    runner = FFmpegRunner()
    opts = ConversionOptions(
        mode=ConversionMode.VIDEO,
        target_format="mp4",
        trim_start=0.5,
        trim_end=2.5,       # 2.0s source clip
        speed=2.0,          # -> ~1.0s output
        rotate_deg=90,      # 320x240 -> 240x320, then scale=-2:160 -> 120x160
        resolution_height=160,
        output_dir=str(tmp_path),
    )
    res = runner.run_single("combo-1", str(sample_video), opts)
    assert res.success, res.error_message
    assert res.output_path
    out_info = probe_media(res.output_path)
    assert 0.7 <= out_info.duration <= 1.4
    assert out_info.height == 160
    assert out_info.width == 120


def test_cancel_cleans_up_process_and_partial_file(tmp_path: Path) -> None:
    # Create a heavier 12-second 720p video so VP9 encoding runs long enough to cancel cleanly
    heavy = tmp_path / "heavy.mp4"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y",
            "-f", "lavfi", "-i", "testsrc2=duration=12:size=1280x720:rate=30",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(heavy),
        ],
        check=True,
        capture_output=True,
    )

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    runner = FFmpegRunner()
    opts = ConversionOptions(
        mode=ConversionMode.VIDEO,
        target_format="webm",  # VP9 is intentionally slower so we reliably hit mid-encode cancel
        output_dir=str(out_dir),
    )

    result_box: list = []

    def _run() -> None:
        result_box.append(runner.run_single("cancel-1", str(heavy), opts))

    t = threading.Thread(target=_run)
    t.start()
    time.sleep(0.5)
    runner.cancel()
    t.join(timeout=8.0)

    assert not t.is_alive(), "Worker thread hung after cancel!"
    assert result_box and result_box[0].cancelled is True
    assert not result_box[0].success
    # Partial output file must have been removed (zero disk leak!)
    assert list(out_dir.iterdir()) == [], f"Leftover partial files: {list(out_dir.iterdir())}"
    assert runner._active_proc is None
