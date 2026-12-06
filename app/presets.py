from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

from .models import (
    BitrateEstimate,
    ConversionMode,
    ConversionOptions,
    MediaInfo,
    QualityPreset,
    VideoCodecChoice,
)


VIDEO_FORMATS = ["mp4", "mkv", "avi", "mov", "webm", "flv"]
TARGET_SIZE_FORMATS = ["mp4", "webm"]
REMUX_FORMATS = ["mp4", "mkv", "mov"]
GIF_FORMATS = ["gif"]
AUDIO_FORMATS = ["mp3", "m4a", "wav", "flac", "ogg"]

HEVC_CAPABLE_FORMATS = {"mp4", "mkv", "mov"}

FORMATS_BY_MODE: dict[ConversionMode, list[str]] = {
    ConversionMode.VIDEO: VIDEO_FORMATS,
    ConversionMode.TARGET_SIZE: TARGET_SIZE_FORMATS,
    ConversionMode.REMUX: REMUX_FORMATS,
    ConversionMode.GIF: GIF_FORMATS,
    ConversionMode.AUDIO: AUDIO_FORMATS,
}

_REMUX_VIDEO_COMPAT: dict[str, set[str]] = {
    "mp4": {"h264", "hevc", "mpeg4", "av1", "vp9", "mpeg2video"},
    "mov": {"h264", "hevc", "mpeg4", "prores", "mjpeg", "dnxhd"},
    "mkv": set(),
}

_REMUX_AUDIO_COMPAT: dict[str, set[str]] = {
    "mp4": {"aac", "mp3", "ac3", "eac3", "opus", "alac", "flac", "mp2"},
    "mov": {"aac", "mp3", "ac3", "alac", "pcm_s16le", "pcm_s24le", "pcm_s16be"},
    "mkv": set(),
}

_X264_CRF = {
    QualityPreset.HIGH: 18,
    QualityPreset.BALANCED: 23,
    QualityPreset.COMPACT: 28,
}

_X265_CRF = {
    QualityPreset.HIGH: 21,
    QualityPreset.BALANCED: 26,
    QualityPreset.COMPACT: 31,
}

_GPU_H264_CQ = {
    QualityPreset.HIGH: 19,
    QualityPreset.BALANCED: 24,
    QualityPreset.COMPACT: 30,
}

_GPU_HEVC_CQ = {
    QualityPreset.HIGH: 21,
    QualityPreset.BALANCED: 26,
    QualityPreset.COMPACT: 31,
}

_VP9_CRF = {
    QualityPreset.HIGH: 24,
    QualityPreset.BALANCED: 31,
    QualityPreset.COMPACT: 36,
}

_MPEG4_Q = {
    QualityPreset.HIGH: 2,
    QualityPreset.BALANCED: 4,
    QualityPreset.COMPACT: 7,
}

_AUDIO_CODEC_MAP: dict[str, tuple[str, bool]] = {
    "mp3": ("libmp3lame", True),
    "m4a": ("aac", True),
    "wav": ("pcm_s16le", False),
    "flac": ("flac", False),
    "ogg": ("libvorbis", True),
}


@dataclass
class FFmpegPass:
    cmd: list[str]
    stage_label: str = ""
    progress_start: float = 0.0
    progress_end: float = 1.0


@dataclass
class ConversionPlan:
    passes: list[FFmpegPass]
    expected_duration: float = 0.0
    warnings: list[str] = field(default_factory=list)


def build_atempo_chain(speed: float) -> list[str]:
    """Build valid chained FFmpeg atempo filters (each step strictly in [0.5, 2.0])."""
    if abs(speed - 1.0) < 1e-4:
        return []
    filters: list[str] = []
    remaining = float(speed)
    while remaining > 2.0:
        filters.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        filters.append("atempo=0.5")
        remaining /= 0.5
    filters.append(f"atempo={remaining:.4f}")
    return filters


def compute_effective_duration(media: Optional[MediaInfo], options: ConversionOptions) -> float:
    """Calculate expected output duration after trim and speed adjustments."""
    base = media.duration if (media and media.duration > 0) else 0.0
    start = options.trim_start if (options.trim_start is not None and options.trim_start > 0) else 0.0
    end = options.trim_end

    if end is not None:
        clip_duration = max(0.0, end - start)
        if base > 0:
            clip_duration = min(clip_duration, max(0.0, base - start))
    elif base > 0:
        clip_duration = max(0.0, base - start)
    else:
        clip_duration = 0.0

    if options.mode != ConversionMode.REMUX and options.speed > 0 and abs(options.speed - 1.0) > 1e-4:
        return clip_duration / options.speed
    return clip_duration


def _estimate_output_dimensions(
    media: Optional[MediaInfo],
    options: ConversionOptions,
) -> tuple[int, int]:
    """Predict final encoded frame dimensions (accounting for phone rotation + user filters)."""
    if media is None or not media.display_width or not media.display_height:
        return 0, 0
    w, h = media.display_width, media.display_height
    if options.rotate_deg in (90, 270):
        w, h = h, w
    if options.resolution_height and h > 0:
        scale_w = int(round((w * options.resolution_height / h) / 2.0)) * 2
        return max(2, scale_w), options.resolution_height
    return (w // 2) * 2, (h // 2) * 2


def estimate_target_bitrate(
    media: Optional[MediaInfo],
    options: ConversionOptions,
) -> Optional[BitrateEstimate]:
    """Compute target video/audio bitrates and human-readable quality guidance."""
    eff_dur = compute_effective_duration(media, options)
    if eff_dur <= 0 or options.target_size_mb <= 0:
        return None

    has_output_audio = (not options.mute_audio) and (media is None or media.has_audio)
    # Use conservative 93% budget on very short clips (<6s) and 95% on normal clips for mux overhead
    overhead_factor = 0.91 if eff_dur < 6.0 else 0.945
    total_kbps = (options.target_size_mb * 1024 * 1024 * 8 * overhead_factor) / eff_dur / 1000.0

    if has_output_audio:
        if total_kbps > 700:
            audio_kbps = 128
        elif total_kbps > 350:
            audio_kbps = 96
        else:
            audio_kbps = 64
    else:
        audio_kbps = 0

    raw_video_kbps = int(total_kbps - audio_kbps)
    video_kbps = max(64, raw_video_kbps)
    capped = False

    # Prevent artificially bloating small/low-bitrate files when user picks a huge MB limit
    if media and media.size_bytes > 0 and media.duration > 0:
        src_total_kbps = (media.bitrate / 1000.0) if media.bitrate > 0 else ((media.size_bytes * 8) / media.duration / 1000.0)
        sensible_ceiling = int(max(src_total_kbps * 1.35, 3500))
        if video_kbps > sensible_ceiling and options.target_size_mb > (media.size_bytes / (1024 * 1024)) * 1.4:
            video_kbps = sensible_ceiling
            capped = True

    _, out_h = _estimate_output_dimensions(media, options)
    eff_h = out_h or 720
    is_too_low = False

    if total_kbps < 80:
        hint = "Слишком малый лимит (< 80 кбит/с) — увеличьте МБ или обрежьте клип"
        is_too_low = True
    elif eff_h >= 1080 and video_kbps < 900:
        hint = f"~{video_kbps} кбит/с видео • маловато для 1080p, советуем снизить разрешение до 720p/480p"
        is_too_low = True
    elif eff_h >= 720 and video_kbps < 450:
        hint = f"~{video_kbps} кбит/с видео • плотное сжатие, для чёткости лучше выбрать 480p"
        is_too_low = True
    elif capped:
        hint = f"~{video_kbps} кбит/с (потолок оригинала — без искусственного раздувания файла)"
    else:
        aud_part = f" + {audio_kbps} кбит/с аудио" if audio_kbps else " (без звука)"
        hint = f"~{video_kbps} кбит/с видео{aud_part} • отличное качество"

    return BitrateEstimate(
        video_kbps=video_kbps,
        audio_kbps=audio_kbps,
        effective_duration=eff_dur,
        capped_by_source=capped,
        quality_hint=hint,
        is_too_low=is_too_low,
    )


def validate_options_for_media(media: Optional[MediaInfo], options: ConversionOptions) -> list[str]:
    """Validate conversion options against MediaInfo; raises ValueError on fatal mismatch."""
    warnings: list[str] = []

    if options.trim_start is not None and options.trim_start < 0:
        raise ValueError("Время начала обрезки не может быть отрицательным.")
    if options.trim_end is not None and options.trim_end <= 0:
        raise ValueError("Время конца обрезки должно быть больше 0.")
    if (
        options.trim_start is not None
        and options.trim_end is not None
        and options.trim_end <= options.trim_start
    ):
        raise ValueError("Время конца обрезки должно быть больше времени начала.")
    if (
        media
        and media.duration > 0
        and options.trim_start is not None
        and options.trim_start >= media.duration
    ):
        raise ValueError(
            f"Начало обрезки ({options.trim_start:.1f} с) превышает длительность файла ({media.duration:.1f} с)."
        )

    if options.speed <= 0 or options.speed > 8.0:
        raise ValueError("Скорость должна быть в пределах от 0.25x до 8.0x.")

    if options.mode == ConversionMode.AUDIO:
        if media and media.error is None and not media.has_audio:
            raise ValueError("В выбранном файле нет аудиодорожки для извлечения.")
    else:
        if media and media.error is None and not media.has_video:
            raise ValueError("В выбранном файле нет видеодорожки (переключитесь в режим «Аудио»).")

    if options.mode == ConversionMode.TARGET_SIZE:
        if options.target_size_mb < 0.2:
            raise ValueError("Целевой размер должен быть не менее 0.2 МБ.")
        est = estimate_target_bitrate(media, options)
        if est is None or est.effective_duration <= 0:
            raise ValueError(
                "Не удалось определить длительность видео для расчёта битрейта под целевой размер."
            )
        total_kbps = (options.target_size_mb * 1024 * 1024 * 8 * 0.945) / est.effective_duration / 1000.0
        if total_kbps < 80:
            raise ValueError(
                f"Целевой размер {options.target_size_mb:.1f} МБ слишком мал для ролика длительностью "
                f"{est.effective_duration:.0f} сек (< 80 кбит/с). Увеличьте лимит или обрежьте видео."
            )
        if est.capped_by_source:
            warnings.append(
                "Исходный файл уже компактнее выбранного лимита — битрейт ограничен, чтобы не раздувать размер."
            )

    if options.mode == ConversionMode.REMUX and media and media.error is None:
        ext = options.target_format.lower()
        allowed_v = _REMUX_VIDEO_COMPAT.get(ext, set())
        if allowed_v and media.video_codec and media.video_codec.lower() not in allowed_v:
            raise ValueError(
                f"Кодек «{media.video_codec}» несовместим с быстрым Remux в .{ext}. "
                f"Выберите режим «Видео» (перекодирование) или контейнер .mkv."
            )
        allowed_a = _REMUX_AUDIO_COMPAT.get(ext, set())
        if (
            not options.mute_audio
            and allowed_a
            and media.has_audio
            and media.audio_codec
            and media.audio_codec.lower() not in allowed_a
        ):
            warnings.append(
                f"Аудиокодек «{media.audio_codec}» несовместим с .{ext} — аудио будет перекодировано в AAC, видео останется без потерь."
            )

    return warnings


def _build_input_trim_args(options: ConversionOptions) -> list[str]:
    args: list[str] = []
    start = options.trim_start if (options.trim_start is not None and options.trim_start > 0) else None
    if start is not None:
        args.extend(["-ss", f"{start:.3f}"])
    if options.trim_end is not None:
        clip_len = options.trim_end - (start or 0.0)
        if clip_len > 0:
            args.extend(["-t", f"{clip_len:.3f}"])
    return args


def _build_video_filters(options: ConversionOptions, ensure_even: bool = True) -> list[str]:
    vf: list[str] = []

    if options.rotate_deg == 90:
        vf.append("transpose=1")
    elif options.rotate_deg == 180:
        vf.append("transpose=1,transpose=1")
    elif options.rotate_deg == 270:
        vf.append("transpose=2")

    if options.resolution_height:
        vf.append(f"scale=-2:{options.resolution_height}")
    elif ensure_even:
        vf.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

    if options.target_fps:
        vf.append(f"fps={options.target_fps}")

    if abs(options.speed - 1.0) > 1e-4:
        vf.append(f"setpts=PTS/{options.speed:.4f}")

    return vf


def _build_video_encoder_args(
    options: ConversionOptions,
    media: Optional[MediaInfo],
    ext: str,
    warnings: list[str],
) -> tuple[list[str], bool]:
    """Build H.264 or HEVC encoder args with automatic GPU resolution bounds checking."""
    want_hevc = (options.video_codec == VideoCodecChoice.HEVC) and (ext in HEVC_CAPABLE_FORMATS)
    out_w, out_h = _estimate_output_dimensions(media, options)

    hw_enc = options.gpu_hevc_encoder if want_hevc else options.gpu_encoder
    can_use_gpu = bool(options.use_gpu and hw_enc)

    if can_use_gpu and out_w > 0 and out_h > 0:
        max_dim = 8192 if want_hevc else 4096
        min_dim = 146
        if max(out_w, out_h) > max_dim or min(out_w, out_h) < min_dim:
            can_use_gpu = False
            warnings.append(
                f"Разрешение {out_w}×{out_h} выходит за аппаратные рамки GPU ({min_dim}..{max_dim} px) — переключено на CPU."
            )

    tag_args = ["-tag:v", "hvc1"] if (want_hevc and ext in ("mp4", "mov")) else []

    if can_use_gpu and hw_enc:
        cq = (_GPU_HEVC_CQ if want_hevc else _GPU_H264_CQ)[options.quality]
        if "nvenc" in hw_enc:
            return ["-c:v", hw_enc, "-preset", "p4", "-rc", "vbr", "-cq", str(cq), "-b:v", "0"] + tag_args, True
        if "amf" in hw_enc:
            return ["-c:v", hw_enc, "-quality", "balanced", "-rc", "cqp", "-qp_i", str(cq), "-qp_p", str(cq)] + tag_args, True
        if "qsv" in hw_enc:
            return ["-c:v", hw_enc, "-preset", "medium", "-global_quality", str(cq)] + tag_args, True

    if want_hevc:
        crf = _X265_CRF[options.quality]
        return ["-c:v", "libx265", "-preset", "medium", "-crf", str(crf)] + tag_args, False

    crf = _X264_CRF[options.quality]
    return ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf)], False


def _common_prefix(ffmpeg_bin: str) -> list[str]:
    return [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-y",
        "-progress", "pipe:1",
        "-nostats",
    ]


def build_conversion_plan(
    ffmpeg_bin: str,
    input_path: str,
    output_path: str,
    options: ConversionOptions,
    media: Optional[MediaInfo],
    temp_dir: str,
) -> ConversionPlan:
    """Build a complete single-pass or multi-pass FFmpeg execution plan."""
    warnings = validate_options_for_media(media, options)
    expected_duration = compute_effective_duration(media, options)
    trim_args = _build_input_trim_args(options)
    ext = options.target_format.lower()

    # 1. AUDIO EXTRACTION MODE
    if options.mode == ConversionMode.AUDIO:
        codec, uses_bitrate = _AUDIO_CODEC_MAP.get(ext, ("libmp3lame", True))
        cmd = _common_prefix(ffmpeg_bin) + trim_args + ["-i", input_path, "-vn", "-map", "0:a:0"]
        af = build_atempo_chain(options.speed)
        if af:
            cmd.extend(["-af", ",".join(af)])
        cmd.extend(["-c:a", codec])
        if uses_bitrate:
            cmd.extend(["-b:a", options.audio_bitrate])
        cmd.append(output_path)
        return ConversionPlan(
            passes=[FFmpegPass(cmd=cmd, stage_label="Извлечение аудио")],
            expected_duration=expected_duration,
            warnings=warnings,
        )

    # 2. REMUX MODE (stream copy)
    if options.mode == ConversionMode.REMUX:
        cmd = _common_prefix(ffmpeg_bin) + trim_args + ["-i", input_path, "-map", "0:v:0"]
        if options.mute_audio:
            cmd.append("-an")
        else:
            cmd.extend(["-map", "0:a?"])
            if ext == "mkv":
                cmd.extend(["-map", "0:s?"])

        cmd.extend(["-c:v", "copy"])
        if not options.mute_audio:
            allowed_a = _REMUX_AUDIO_COMPAT.get(ext, set())
            audio_incompatible = (
                bool(allowed_a)
                and media is not None
                and media.has_audio
                and bool(media.audio_codec)
                and media.audio_codec.lower() not in allowed_a
            )
            if audio_incompatible:
                cmd.extend(["-c:a", "aac", "-b:a", "192k"])
            else:
                cmd.extend(["-c:a", "copy"])
            if ext == "mkv":
                cmd.extend(["-c:s", "copy"])

        if trim_args:
            cmd.extend(["-avoid_negative_ts", "make_zero"])
        if ext in ("mp4", "mov"):
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(output_path)
        return ConversionPlan(
            passes=[FFmpegPass(cmd=cmd, stage_label="Быстрая перепаковка (Remux)")],
            expected_duration=expected_duration,
            warnings=warnings,
        )

    # 3. GIF MASTER MODE (2-pass optimal palette)
    if options.mode == ConversionMode.GIF:
        palette_path = os.path.join(temp_dir, "palette.png")
        base_vf = _build_video_filters(options, ensure_even=False)
        base_vf = [f for f in base_vf if not f.startswith(("fps=", "scale="))]
        gif_chain = list(base_vf)
        gif_chain.append(f"fps={options.gif_fps}")
        if options.gif_width:
            gif_chain.append(f"scale={options.gif_width}:-1:flags=lanczos")
        else:
            gif_chain.append("scale=iw:ih:flags=lanczos")
        core_filter = ",".join(gif_chain)

        pass1 = (
            _common_prefix(ffmpeg_bin)
            + trim_args
            + [
                "-i", input_path,
                "-vf", f"{core_filter},palettegen=stats_mode=full",
                "-frames:v", "1",
                "-update", "1",
                palette_path,
            ]
        )
        pass2 = (
            _common_prefix(ffmpeg_bin)
            + trim_args
            + [
                "-i", input_path,
                "-i", palette_path,
                "-lavfi", f"[0:v]{core_filter}[x];[x][1:v]paletteuse=dither={options.gif_dither}",
                "-loop", "0",
                output_path,
            ]
        )
        return ConversionPlan(
            passes=[
                FFmpegPass(cmd=pass1, stage_label="GIF 1/2: подбор палитры", progress_start=0.0, progress_end=0.15),
                FFmpegPass(cmd=pass2, stage_label="GIF 2/2: сборка анимации", progress_start=0.15, progress_end=1.0),
            ],
            expected_duration=expected_duration,
            warnings=warnings,
        )

    # 4. TARGET SIZE MODE (2-pass bitrate calculation with ceiling & VBV buffer)
    if options.mode == ConversionMode.TARGET_SIZE:
        est = estimate_target_bitrate(media, options)
        assert est is not None
        has_output_audio = est.audio_kbps > 0
        video_kbps = est.video_kbps
        audio_kbps = est.audio_kbps
        maxrate_kbps = int(video_kbps * 1.35)
        bufsize_kbps = int(video_kbps * 2.0)

        passlog = os.path.join(temp_dir, "ffmpeg2pass")
        vf = _build_video_filters(options, ensure_even=True)
        af = build_atempo_chain(options.speed) if has_output_audio else []

        if ext == "webm":
            v_enc = [
                "-c:v", "libvpx-vp9",
                "-b:v", f"{video_kbps}k",
                "-maxrate", f"{maxrate_kbps}k",
                "-bufsize", f"{bufsize_kbps}k",
                "-row-mt", "1", "-deadline", "good", "-cpu-used", "2",
            ]
            a_enc = ["-c:a", "libopus", "-b:a", f"{audio_kbps}k"]
        else:
            v_enc = [
                "-c:v", "libx264",
                "-preset", "medium",
                "-b:v", f"{video_kbps}k",
                "-maxrate", f"{maxrate_kbps}k",
                "-bufsize", f"{bufsize_kbps}k",
            ]
            a_enc = ["-c:a", "aac", "-b:a", f"{audio_kbps}k"]

        pass1 = _common_prefix(ffmpeg_bin) + trim_args + ["-i", input_path, "-map", "0:v:0"]
        if vf:
            pass1.extend(["-vf", ",".join(vf)])
        pass1.extend(["-pix_fmt", "yuv420p"] + v_enc + ["-pass", "1", "-passlogfile", passlog, "-an", "-f", "null", os.devnull])

        pass2 = _common_prefix(ffmpeg_bin) + trim_args + ["-i", input_path, "-map", "0:v:0"]
        if has_output_audio:
            pass2.extend(["-map", "0:a:0?"])
        if vf:
            pass2.extend(["-vf", ",".join(vf)])
        if af:
            pass2.extend(["-af", ",".join(af)])
        pass2.extend(["-pix_fmt", "yuv420p"] + v_enc + ["-pass", "2", "-passlogfile", passlog])
        if has_output_audio:
            pass2.extend(a_enc)
        else:
            pass2.append("-an")
        if ext == "mp4":
            pass2.extend(["-movflags", "+faststart"])
        pass2.append(output_path)

        return ConversionPlan(
            passes=[
                FFmpegPass(
                    cmd=pass1,
                    stage_label=f"Под {options.target_size_mb:g} МБ • проход 1/2 (~{video_kbps} кбит/с)",
                    progress_start=0.0,
                    progress_end=0.45,
                ),
                FFmpegPass(
                    cmd=pass2,
                    stage_label=f"Под {options.target_size_mb:g} МБ • проход 2/2",
                    progress_start=0.45,
                    progress_end=1.0,
                ),
            ],
            expected_duration=expected_duration,
            warnings=warnings,
        )

    # 5. STANDARD VIDEO CONVERSION MODE
    has_output_audio = (not options.mute_audio) and (media is None or media.has_audio)
    vf = _build_video_filters(options, ensure_even=True)
    af = build_atempo_chain(options.speed) if has_output_audio else []

    cmd = _common_prefix(ffmpeg_bin) + trim_args + ["-i", input_path, "-map", "0:v:0"]
    if has_output_audio:
        cmd.extend(["-map", "0:a:0?"])
    if vf:
        cmd.extend(["-vf", ",".join(vf)])
    if af:
        cmd.extend(["-af", ",".join(af)])

    cmd.extend(["-pix_fmt", "yuv420p"])
    used_gpu = False

    if ext == "webm":
        crf = _VP9_CRF[options.quality]
        cmd.extend(["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", str(crf), "-row-mt", "1", "-deadline", "good", "-cpu-used", "2"])
        if has_output_audio:
            cmd.extend(["-c:a", "libopus", "-b:a", "128k"])
        else:
            cmd.append("-an")
    elif ext == "avi":
        q_val = _MPEG4_Q[options.quality]
        cmd.extend(["-c:v", "mpeg4", "-q:v", str(q_val)])
        if has_output_audio:
            cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k"])
        else:
            cmd.append("-an")
    elif ext == "flv":
        # Classic FLV muxer expects H.264
        flv_opts = ConversionOptions(**{**options.__dict__, "video_codec": VideoCodecChoice.H264})
        v_args, used_gpu = _build_video_encoder_args(flv_opts, media, ext, warnings)
        cmd.extend(v_args)
        if has_output_audio:
            cmd.extend(["-c:a", "aac", "-ar", "44100", "-b:a", "128k"])
        else:
            cmd.append("-an")
    else:
        # mp4, mkv, mov
        v_args, used_gpu = _build_video_encoder_args(options, media, ext, warnings)
        cmd.extend(v_args)
        if has_output_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        else:
            cmd.append("-an")
        if ext in ("mp4", "mov"):
            cmd.extend(["-movflags", "+faststart"])

    cmd.append(output_path)
    codec_tag = "HEVC" if (options.video_codec == VideoCodecChoice.HEVC and ext in HEVC_CAPABLE_FORMATS) else ""
    stage_parts = [f"Конвертация в .{ext}"]
    if codec_tag:
        stage_parts.append(codec_tag)
    if used_gpu:
        stage_parts.append("GPU")
    stage_label = " • ".join(stage_parts)

    return ConversionPlan(
        passes=[FFmpegPass(cmd=cmd, stage_label=stage_label)],
        expected_duration=expected_duration,
        warnings=warnings,
    )
