from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from app.models import (
    ConversionMode,
    ConversionOptions,
    JobProgress,
    MediaInfo,
    QualityPreset,
    VideoCodecChoice,
)
from app.probe import detect_gpu_capability, extract_thumbnail, find_ffmpeg, probe_media
from app.runner import FFmpegRunner
from app.ui.main_window import VideoConverterWindow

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


def test_probe_and_scrub_thumbnail_with_unicode_filename(sample_video: Path) -> None:
    info = probe_media(str(sample_video))
    assert info.error is None
    assert info.has_video and info.has_audio
    assert info.width == 320 and info.height == 240
    assert 2.5 <= info.duration <= 3.5

    thumb_default = extract_thumbnail(str(sample_video), duration=info.duration)
    thumb_scrub = extract_thumbnail(str(sample_video), duration=info.duration, seek_override=1.8)
    assert thumb_default is not None and thumb_scrub is not None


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


def test_hevc_and_gpu_conversions(sample_video: Path, tmp_path: Path) -> None:
    runner = FFmpegRunner()
    cap = detect_gpu_capability()

    # CPU HEVC
    opts_cpu = ConversionOptions(
        mode=ConversionMode.VIDEO,
        target_format="mp4",
        video_codec=VideoCodecChoice.HEVC,
        quality=QualityPreset.COMPACT,
        use_gpu=False,
        output_dir=str(tmp_path),
    )
    res_cpu = runner.run_single("hevc-cpu", str(sample_video), opts_cpu)
    assert res_cpu.success, res_cpu.error_message
    assert probe_media(res_cpu.output_path).video_codec == "hevc"

    if cap.available and cap.hevc_encoder:
        opts_gpu = ConversionOptions(
            mode=ConversionMode.VIDEO,
            target_format="mp4",
            video_codec=VideoCodecChoice.HEVC,
            use_gpu=True,
            gpu_hevc_encoder=cap.hevc_encoder,
            output_dir=str(tmp_path),
        )
        res_gpu = runner.run_single("hevc-gpu", str(sample_video), opts_gpu)
        assert res_gpu.success, res_gpu.error_message


def test_runtime_gpu_to_cpu_automatic_fallback(tmp_path: Path) -> None:
    """Verify that if a GPU encoder fails at runtime (e.g. sub-minimum 64x64 frame), runner transparently falls back to CPU."""
    tiny = tmp_path / "tiny64.mp4"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y",
            "-f", "lavfi", "-i", "testsrc2=duration=1:size=64x64:rate=15",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(tiny),
        ],
        check=True,
        capture_output=True,
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    runner = FFmpegRunner()
    # Pass MediaInfo with width=0 so presets won't pre-filter, forcing real runtime failure in h264_nvenc/qsv/amf!
    blind_media = MediaInfo(path=str(tiny), duration=1.0, has_video=True, has_audio=False)
    opts = ConversionOptions(
        mode=ConversionMode.VIDEO,
        target_format="mp4",
        use_gpu=True,
        gpu_encoder="h264_nvenc",
        output_dir=str(out_dir),
    )
    res = runner.run_single("fallback-1", str(tiny), opts, media=blind_media)
    assert res.success, f"Fallback failed: {res.error_message}"
    assert res.used_cpu_fallback is True
    assert res.output_path and os.path.isfile(res.output_path)


def test_remux_target_size_gif_and_audio(sample_video: Path, tmp_path: Path) -> None:
    runner = FFmpegRunner()

    # Remux with trim (-avoid_negative_ts make_zero)
    r_remux = runner.run_single(
        "remux", str(sample_video),
        ConversionOptions(mode=ConversionMode.REMUX, target_format="mkv", trim_start=0.5, trim_end=2.5, output_dir=str(tmp_path)),
    )
    assert r_remux.success, r_remux.error_message

    # Target size 2-pass
    r_ts = runner.run_single(
        "ts", str(sample_video),
        ConversionOptions(mode=ConversionMode.TARGET_SIZE, target_format="mp4", target_size_mb=0.5, output_dir=str(tmp_path)),
    )
    assert r_ts.success and r_ts.output_size_bytes < 700_000

    # GIF 2-pass
    r_gif = runner.run_single(
        "gif", str(sample_video),
        ConversionOptions(mode=ConversionMode.GIF, target_format="gif", gif_fps=10, gif_width=160, output_dir=str(tmp_path)),
    )
    assert r_gif.success and r_gif.output_size_bytes > 1000

    # Audio MP3
    r_aud = runner.run_single(
        "mp3", str(sample_video),
        ConversionOptions(mode=ConversionMode.AUDIO, target_format="mp3", output_dir=str(tmp_path)),
    )
    assert r_aud.success and probe_media(r_aud.output_path).has_audio


def test_cancel_cleans_up_process_and_partial_file(tmp_path: Path) -> None:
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
    opts = ConversionOptions(mode=ConversionMode.VIDEO, target_format="webm", output_dir=str(out_dir))

    result_box: list = []
    t = threading.Thread(target=lambda: result_box.append(runner.run_single("cancel-1", str(heavy), opts)))
    t.start()
    time.sleep(0.5)
    runner.cancel()
    t.join(timeout=8.0)

    assert not t.is_alive()
    assert result_box and result_box[0].cancelled is True
    assert list(out_dir.iterdir()) == []
    assert runner._active_proc is None


def test_gui_lru_thumbnail_cache_eviction_when_first_item_selected() -> None:
    """Regression test: keeping item_0 selected must NOT defeat MAX_THUMBNAIL_CACHE eviction."""
    app = VideoConverterWindow()
    try:
        app._selected_item_id = "item_0"
        dummy = Image.new("RGB", (80, 45), "navy")
        for i in range(45):
            app._store_thumbnail_lru(f"item_{i}", dummy)
        assert len(app._thumbnails) == app.MAX_THUMBNAIL_CACHE
        assert "item_0" in app._thumbnails
        assert "item_1" not in app._thumbnails
    finally:
        app._on_close()
