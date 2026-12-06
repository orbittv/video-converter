from __future__ import annotations

import pytest

from app.models import ConversionMode, ConversionOptions, MediaInfo, QualityPreset
from app.presets import (
    build_atempo_chain,
    build_conversion_plan,
    compute_effective_duration,
    validate_options_for_media,
)


def _sample_media(
    duration: float = 60.0,
    vcodec: str = "h264",
    acodec: str = "aac",
    has_video: bool = True,
    has_audio: bool = True,
) -> MediaInfo:
    return MediaInfo(
        path="input.mp4",
        size_bytes=20_000_000,
        duration=duration,
        width=1920,
        height=1080,
        fps=30.0,
        video_codec=vcodec,
        audio_codec=acodec,
        has_video=has_video,
        has_audio=has_audio,
    )


def test_atempo_chain_within_and_beyond_limits() -> None:
    assert build_atempo_chain(1.0) == []
    assert build_atempo_chain(1.5) == ["atempo=1.5000"]
    assert build_atempo_chain(4.0) == ["atempo=2.0", "atempo=2.0000"]
    assert build_atempo_chain(0.25) == ["atempo=0.5", "atempo=0.5000"]


def test_effective_duration_trim_and_speed() -> None:
    media = _sample_media(duration=60.0)
    opts = ConversionOptions(trim_start=10.0, trim_end=30.0, speed=2.0)
    assert compute_effective_duration(media, opts) == pytest.approx(10.0)


def test_validation_errors() -> None:
    media = _sample_media(duration=30.0, has_audio=False)
    with pytest.raises(ValueError, match="нет аудиодорожки"):
        validate_options_for_media(media, ConversionOptions(mode=ConversionMode.AUDIO))

    with pytest.raises(ValueError, match="больше времени начала"):
        validate_options_for_media(media, ConversionOptions(trim_start=20.0, trim_end=10.0))

    long_media = _sample_media(duration=3600.0)
    with pytest.raises(ValueError, match="слишком мал"):
        validate_options_for_media(
            long_media, ConversionOptions(mode=ConversionMode.TARGET_SIZE, target_size_mb=1.0)
        )

    vp9_media = _sample_media(vcodec="vp9", acodec="opus")
    with pytest.raises(ValueError, match="несовместим"):
        validate_options_for_media(
            vp9_media, ConversionOptions(mode=ConversionMode.REMUX, target_format="mov")
        )


def test_build_plan_video_gpu_and_cpu() -> None:
    media = _sample_media()
    gpu_opts = ConversionOptions(
        mode=ConversionMode.VIDEO,
        target_format="mp4",
        quality=QualityPreset.HIGH,
        use_gpu=True,
        gpu_encoder="h264_nvenc",
    )
    plan_gpu = build_conversion_plan("ffmpeg", "in.mkv", "out.mp4", gpu_opts, media, "/tmp")
    assert len(plan_gpu.passes) == 1
    cmd = plan_gpu.passes[0].cmd
    assert "-nostdin" in cmd
    assert "h264_nvenc" in cmd
    assert "yuv420p" in cmd
    assert "+faststart" in cmd

    webm_opts = ConversionOptions(mode=ConversionMode.VIDEO, target_format="webm")
    plan_webm = build_conversion_plan("ffmpeg", "in.mp4", "out.webm", webm_opts, media, "/tmp")
    cmd_w = plan_webm.passes[0].cmd
    assert "libvpx-vp9" in cmd_w
    assert "-b:v" in cmd_w and "0" in cmd_w

    flv_opts = ConversionOptions(mode=ConversionMode.VIDEO, target_format="flv")
    plan_flv = build_conversion_plan("ffmpeg", "in.mp4", "out.flv", flv_opts, media, "/tmp")
    assert "44100" in plan_flv.passes[0].cmd


def test_build_plan_two_pass_target_size_and_gif() -> None:
    media = _sample_media(duration=60.0)
    ts_opts = ConversionOptions(mode=ConversionMode.TARGET_SIZE, target_format="mp4", target_size_mb=10.0)
    plan_ts = build_conversion_plan("ffmpeg", "in.mp4", "out.mp4", ts_opts, media, "/tmp")
    assert len(plan_ts.passes) == 2
    assert "-pass" in plan_ts.passes[0].cmd and "1" in plan_ts.passes[0].cmd
    assert "null" in plan_ts.passes[0].cmd
    assert "-pass" in plan_ts.passes[1].cmd and "2" in plan_ts.passes[1].cmd

    gif_opts = ConversionOptions(mode=ConversionMode.GIF, target_format="gif", gif_fps=15, gif_width=480)
    plan_gif = build_conversion_plan("ffmpeg", "in.mp4", "out.gif", gif_opts, media, "/tmp")
    assert len(plan_gif.passes) == 2
    assert any("palettegen" in arg for arg in plan_gif.passes[0].cmd)
    assert any("paletteuse" in arg for arg in plan_gif.passes[1].cmd)
