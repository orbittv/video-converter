from __future__ import annotations

import pytest

from app.models import (
    ConversionMode,
    ConversionOptions,
    MediaInfo,
    QualityPreset,
    VideoCodecChoice,
)
from app.presets import (
    build_atempo_chain,
    build_conversion_plan,
    compute_effective_duration,
    estimate_target_bitrate,
    validate_options_for_media,
)


def _sample_media(
    duration: float = 60.0,
    width: int = 1920,
    height: int = 1080,
    rotation: int = 0,
    size_bytes: int = 20_000_000,
    vcodec: str = "h264",
    acodec: str = "aac",
    has_video: bool = True,
    has_audio: bool = True,
) -> MediaInfo:
    return MediaInfo(
        path="input.mp4",
        size_bytes=size_bytes,
        duration=duration,
        width=width,
        height=height,
        rotation=rotation,
        fps=30.0,
        video_codec=vcodec,
        audio_codec=acodec,
        has_video=has_video,
        has_audio=has_audio,
    )


def test_smartphone_rotation_display_dimensions() -> None:
    portrait = _sample_media(width=1920, height=1080, rotation=270)
    assert portrait.display_width == 1080
    assert portrait.display_height == 1920
    assert portrait.resolution_str == "1080×1920"


def test_atempo_chain_within_and_beyond_limits() -> None:
    assert build_atempo_chain(1.0) == []
    assert build_atempo_chain(1.5) == ["atempo=1.5000"]
    assert build_atempo_chain(4.0) == ["atempo=2.0", "atempo=2.0000"]
    assert build_atempo_chain(0.25) == ["atempo=0.5", "atempo=0.5000"]


def test_effective_duration_trim_and_speed() -> None:
    media = _sample_media(duration=60.0)
    opts = ConversionOptions(trim_start=10.0, trim_end=30.0, speed=2.0)
    assert compute_effective_duration(media, opts) == pytest.approx(10.0)


def test_active_filter_count() -> None:
    opts = ConversionOptions(mode=ConversionMode.VIDEO)
    assert opts.active_filter_count() == 0
    opts.trim_start = 5.0
    opts.resolution_height = 720
    opts.mute_audio = True
    assert opts.active_filter_count() == 3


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


def test_build_plan_h264_hevc_and_gpu_resolution_bounds() -> None:
    media = _sample_media()
    hevc_gpu_opts = ConversionOptions(
        mode=ConversionMode.VIDEO,
        target_format="mp4",
        video_codec=VideoCodecChoice.HEVC,
        quality=QualityPreset.HIGH,
        use_gpu=True,
        gpu_hevc_encoder="hevc_nvenc",
    )
    plan_hevc = build_conversion_plan("ffmpeg", "in.mkv", "out.mp4", hevc_gpu_opts, media, "/tmp")
    cmd = plan_hevc.passes[0].cmd
    assert "hevc_nvenc" in cmd
    assert "hvc1" in cmd

    # 5K video (>4096px H.264 NVENC limit) must pre-emptively switch to CPU libx264 with warning!
    media_5k = _sample_media(width=5120, height=2880)
    h264_gpu_opts = ConversionOptions(
        mode=ConversionMode.VIDEO,
        target_format="mp4",
        video_codec=VideoCodecChoice.H264,
        use_gpu=True,
        gpu_encoder="h264_nvenc",
    )
    plan_5k = build_conversion_plan("ffmpeg", "in5k.mp4", "out.mp4", h264_gpu_opts, media_5k, "/tmp")
    assert "libx264" in plan_5k.passes[0].cmd
    assert any("4096" in w for w in plan_5k.warnings)


def test_remux_trim_adds_avoid_negative_ts_and_gif_uses_update_flag() -> None:
    media = _sample_media(duration=30.0)
    remux_opts = ConversionOptions(mode=ConversionMode.REMUX, target_format="mp4", trim_start=5.0, trim_end=15.0)
    plan_remux = build_conversion_plan("ffmpeg", "in.mkv", "out.mp4", remux_opts, media, "/tmp")
    assert "-avoid_negative_ts" in plan_remux.passes[0].cmd

    gif_opts = ConversionOptions(mode=ConversionMode.GIF, target_format="gif")
    plan_gif = build_conversion_plan("ffmpeg", "in.mp4", "out.gif", gif_opts, media, "/tmp")
    assert "-update" in plan_gif.passes[0].cmd
    assert any("stats_mode=full" in arg for arg in plan_gif.passes[0].cmd)


def test_target_size_ceiling_prevents_bloating_tiny_files() -> None:
    tiny_media = _sample_media(duration=5.0, width=320, height=240, size_bytes=200_000)
    opts = ConversionOptions(mode=ConversionMode.TARGET_SIZE, target_format="mp4", target_size_mb=50.0)
    est = estimate_target_bitrate(tiny_media, opts)
    assert est is not None
    assert est.capped_by_source is True
    assert est.video_kbps <= 4000
