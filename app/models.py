from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class ConversionMode(str, Enum):
    VIDEO = "video"
    TARGET_SIZE = "target_size"
    REMUX = "remux"
    GIF = "gif"
    AUDIO = "audio"


class QualityPreset(str, Enum):
    HIGH = "high"
    BALANCED = "balanced"
    COMPACT = "compact"


class VideoCodecChoice(str, Enum):
    H264 = "h264"
    HEVC = "hevc"


class QueueItemStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    CANCELLED = "cancelled"


@dataclass
class GpuCapability:
    encoder: Optional[str] = None           # Primary H.264 hardware encoder
    hevc_encoder: Optional[str] = None      # Optional HEVC hardware encoder
    vendor_label: str = "CPU (x264)"
    available: bool = False

    def encoder_for(self, codec: VideoCodecChoice) -> Optional[str]:
        if codec == VideoCodecChoice.HEVC:
            return self.hevc_encoder
        return self.encoder


@dataclass
class MediaInfo:
    path: str
    size_bytes: int = 0
    duration: float = 0.0
    width: int = 0
    height: int = 0
    rotation: int = 0                       # 0, 90, 180, 270 from stream tags / displaymatrix
    fps: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""
    has_video: bool = False
    has_audio: bool = False
    bitrate: int = 0
    format_name: str = ""
    error: Optional[str] = None

    @property
    def display_width(self) -> int:
        if abs(self.rotation) % 180 == 90:
            return self.height
        return self.width

    @property
    def display_height(self) -> int:
        if abs(self.rotation) % 180 == 90:
            return self.width
        return self.height

    @property
    def resolution_str(self) -> str:
        dw, dh = self.display_width, self.display_height
        if dw and dh:
            return f"{dw}×{dh}"
        return "—"

    @property
    def fps_str(self) -> str:
        if self.fps > 0:
            rounded = round(self.fps, 2)
            return f"{int(rounded) if rounded.is_integer() else rounded} fps"
        return "—"


@dataclass
class ConversionOptions:
    mode: ConversionMode = ConversionMode.VIDEO
    target_format: str = "mp4"
    video_codec: VideoCodecChoice = VideoCodecChoice.H264
    quality: QualityPreset = QualityPreset.BALANCED
    use_gpu: bool = False
    gpu_encoder: Optional[str] = None
    gpu_hevc_encoder: Optional[str] = None

    # Output directory (None = same directory as source file)
    output_dir: Optional[str] = None

    # Target size mode (MB)
    target_size_mb: float = 10.0

    # GIF mode options
    gif_fps: int = 15
    gif_width: Optional[int] = 480         # None = original
    gif_dither: str = "bayer:bayer_scale=3"

    # Audio extraction options
    audio_bitrate: str = "192k"

    # Trim (seconds; None = no trim)
    trim_start: Optional[float] = None
    trim_end: Optional[float] = None

    # Filters (applicable to VIDEO, TARGET_SIZE, GIF; audio respects speed)
    resolution_height: Optional[int] = None   # None = original, e.g. 1080, 720, 480
    target_fps: Optional[int] = None          # None = original, e.g. 60, 30, 24
    rotate_deg: int = 0                       # 0, 90, 180, 270
    speed: float = 1.0                        # 0.5 .. 2.0
    mute_audio: bool = False

    def active_filter_count(self) -> int:
        count = 0
        if self.trim_start is not None or self.trim_end is not None:
            count += 1
        if self.mode in (ConversionMode.VIDEO, ConversionMode.TARGET_SIZE):
            if self.resolution_height is not None:
                count += 1
            if self.target_fps is not None:
                count += 1
        if self.mode in (ConversionMode.VIDEO, ConversionMode.TARGET_SIZE, ConversionMode.GIF):
            if self.rotate_deg != 0:
                count += 1
        if self.mode != ConversionMode.REMUX and abs(self.speed - 1.0) > 1e-4:
            count += 1
        if self.mode in (ConversionMode.VIDEO, ConversionMode.TARGET_SIZE, ConversionMode.REMUX) and self.mute_audio:
            count += 1
        return count


@dataclass
class QueueItem:
    item_id: str
    input_path: str
    media_info: Optional[MediaInfo] = None
    status: QueueItemStatus = QueueItemStatus.PENDING
    output_path: Optional[str] = None
    output_size_bytes: int = 0
    error_message: Optional[str] = None
    progress: float = 0.0


@dataclass
class PreflightIssue:
    item_id: str
    filename: str
    message: str
    fatal: bool = True


@dataclass
class BitrateEstimate:
    video_kbps: int
    audio_kbps: int
    effective_duration: float
    capped_by_source: bool = False
    quality_hint: str = ""
    is_too_low: bool = False


@dataclass
class JobProgress:
    item_id: str
    fraction: float                 # 0.0 .. 1.0
    speed: Optional[float] = None   # e.g. 2.4x
    eta_seconds: Optional[float] = None
    stage_label: str = ""
    out_time_sec: float = 0.0


@dataclass
class JobResult:
    item_id: str
    success: bool
    cancelled: bool = False
    used_cpu_fallback: bool = False
    output_path: Optional[str] = None
    input_size_bytes: int = 0
    output_size_bytes: int = 0
    elapsed_seconds: float = 0.0
    error_message: Optional[str] = None
    log_tail: list[str] = field(default_factory=list)
