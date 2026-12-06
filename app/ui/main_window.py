from __future__ import annotations

import os
import queue
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Any, Optional

import customtkinter as ctk
from PIL import Image

from ..models import (
    ConversionMode,
    ConversionOptions,
    GpuCapability,
    JobProgress,
    JobResult,
    MediaInfo,
    QualityPreset,
    QueueItem,
    QueueItemStatus,
)
from ..presets import FORMATS_BY_MODE
from ..probe import detect_gpu_capability, extract_thumbnail, find_ffmpeg, probe_media
from ..runner import FFmpegRunner
from ..settings import AppSettings, load_settings, save_settings
from ..utils import (
    ALL_MEDIA_EXTENSIONS,
    VIDEO_EXTENSIONS,
    enable_windows_dpi_awareness,
    format_duration,
    format_eta,
    format_size,
    format_size_delta,
    is_supported_media_file,
    normalize_path,
    parse_dnd_files,
    parse_timecode,
    reveal_in_explorer,
)
from .theme import COLORS, FONT_FAMILY, MONO_FONT

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except Exception:
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False


# --- Typed UI events pushed from background threads into queue.Queue ---

@dataclass
class _GpuEvent:
    cap: GpuCapability


@dataclass
class _ProbeEvent:
    item_id: str
    media: MediaInfo
    thumbnail: Optional[Image.Image]


@dataclass
class _ItemStartedEvent:
    item_id: str
    index: int
    total: int


@dataclass
class _ProgressEvent:
    progress: JobProgress
    index: int
    total: int


@dataclass
class _ItemFinishedEvent:
    result: JobResult
    index: int
    total: int


@dataclass
class _BatchFinishedEvent:
    results: list[JobResult]
    cancelled: bool
    elapsed_seconds: float


@dataclass
class _LogEvent:
    line: str


# --- Label mappings ---

MODE_LABELS: list[tuple[str, ConversionMode]] = [
    ("Видео", ConversionMode.VIDEO),
    ("Под размер", ConversionMode.TARGET_SIZE),
    ("Remux", ConversionMode.REMUX),
    ("GIF", ConversionMode.GIF),
    ("Аудио", ConversionMode.AUDIO),
]
LABEL_TO_MODE = {label: mode for label, mode in MODE_LABELS}
MODE_TO_LABEL = {mode: label for label, mode in MODE_LABELS}

QUALITY_LABELS: list[tuple[str, QualityPreset]] = [
    ("Макс. качество", QualityPreset.HIGH),
    ("Баланс", QualityPreset.BALANCED),
    ("Экономия", QualityPreset.COMPACT),
]
LABEL_TO_QUALITY = {label: q for label, q in QUALITY_LABELS}
QUALITY_TO_LABEL = {q: label for label, q in QUALITY_LABELS}

RESOLUTION_CHOICES: dict[str, Optional[int]] = {
    "Оригинал": None,
    "2160p (4K)": 2160,
    "1080p (Full HD)": 1080,
    "720p (HD)": 720,
    "480p": 480,
    "360p": 360,
}

FPS_CHOICES: dict[str, Optional[int]] = {
    "Оригинал": None,
    "60 fps": 60,
    "30 fps": 30,
    "24 fps": 24,
}

ROTATE_CHOICES: dict[str, int] = {
    "0° (нет)": 0,
    "90° ↻": 90,
    "180°": 180,
    "90° ↺": 270,
}

SPEED_CHOICES: dict[str, float] = {
    "0.5x": 0.5,
    "0.75x": 0.75,
    "1.0x (норма)": 1.0,
    "1.25x": 1.25,
    "1.5x": 1.5,
    "2.0x": 2.0,
}

GIF_WIDTH_CHOICES: dict[str, Optional[int]] = {
    "320 px": 320,
    "480 px": 480,
    "720 px": 720,
    "Оригинал": None,
}

GIF_DITHER_CHOICES: dict[str, str] = {
    "Высокое (Bayer 3)": "bayer:bayer_scale=3",
    "Компактное (Bayer 5)": "bayer:bayer_scale=5",
    "Плавное (Floyd-Steinberg)": "floyd_steinberg",
}

AUDIO_BITRATES = ["128k", "192k", "256k", "320k"]

_BaseCTk = type("_BaseCTk", (ctk.CTk, TkinterDnD.DnDWrapper), {}) if HAS_DND else ctk.CTk


class VideoConverterWindow(_BaseCTk):
    """Modern FFmpeg Studio GUI with Drag & Drop, live preview, batch queue, GPU & modes."""

    MAX_THUMBNAIL_CACHE = 32
    MAX_LOG_DISPLAY_LINES = 400

    def __init__(self) -> None:
        enable_windows_dpi_awareness()
        self.settings: AppSettings = load_settings()

        ctk.set_appearance_mode(self.settings.appearance_mode)
        ctk.set_default_color_theme("blue")

        super().__init__()
        if HAS_DND:
            self.TkdndVersion = TkinterDnD._require(self)

        self.title("FFmpeg Studio — Видео Конвертер")
        self.geometry("1060x760")
        self.minsize(940, 680)
        self.configure(fg_color=COLORS["bg_root"])

        # Runtime state
        self._event_queue: queue.Queue[Any] = queue.Queue()
        self._runner = FFmpegRunner(max_log_lines=250)
        self._probe_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="probe")
        self._worker_thread: Optional[threading.Thread] = None
        self._closing = False
        self._is_converting = False
        self._poll_after_id: Optional[str] = None

        self._gpu_cap = GpuCapability(encoder=None, vendor_label="Поиск GPU...", available=False)
        self._queue_items: list[QueueItem] = []
        self._queue_by_id: dict[str, QueueItem] = {}
        self._queue_rows: dict[str, dict[str, Any]] = {}
        self._selected_item_id: Optional[str] = None
        self._thumbnails: dict[str, ctk.CTkImage] = {}
        self._last_output_path: Optional[str] = None
        self._log_visible = False
        self._log_lines_count = 0

        # Tk Variables
        initial_mode = self._parse_saved_mode(self.settings.default_mode)
        self.var_mode = ctk.StringVar(value=MODE_TO_LABEL[initial_mode])
        self.var_format = ctk.StringVar(value=self.settings.default_format or "mp4")
        self.var_quality = ctk.StringVar(
            value=QUALITY_TO_LABEL.get(self._parse_saved_quality(self.settings.default_quality), "Баланс")
        )
        self.var_use_gpu = ctk.BooleanVar(value=self.settings.use_gpu)
        self.var_target_mb = ctk.StringVar(value="10")
        self.var_gif_fps = ctk.StringVar(value="15")
        self.var_gif_width = ctk.StringVar(value="480 px")
        self.var_gif_dither = ctk.StringVar(value="Высокое (Bayer 3)")
        self.var_audio_bitrate = ctk.StringVar(value="192k")

        # Filters & Trim
        self.var_resolution = ctk.StringVar(value="Оригинал")
        self.var_fps = ctk.StringVar(value="Оригинал")
        self.var_rotate = ctk.StringVar(value="0° (нет)")
        self.var_speed = ctk.StringVar(value="1.0x (норма)")
        self.var_mute = ctk.BooleanVar(value=False)
        self.var_output_dir = ctk.StringVar(value=self.settings.output_dir or "")

        self._build_ui()
        self._register_dnd()
        self._apply_mode_ui()
        self._update_output_dir_label()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # Start async GPU probe & event polling loop
        self._start_gpu_detection()
        self._poll_after_id = self.after(50, self._poll_events)

        if not find_ffmpeg():
            self.after(200, self._warn_missing_ffmpeg)

    @staticmethod
    def _parse_saved_mode(raw: str) -> ConversionMode:
        try:
            return ConversionMode(raw)
        except ValueError:
            return ConversionMode.VIDEO

    @staticmethod
    def _parse_saved_quality(raw: str) -> QualityPreset:
        try:
            return QualityPreset(raw)
        except ValueError:
            return QualityPreset.BALANCED

    def _warn_missing_ffmpeg(self) -> None:
        messagebox.showwarning(
            "FFmpeg не найден",
            "Исполняемый файл ffmpeg не найден в PATH.\n"
            "Установите FFmpeg и добавьте его в переменную окружения PATH, чтобы запускать конвертацию.",
        )

    # =========================================================================
    # UI CONSTRUCTION
    # =========================================================================

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()
        self._build_body()
        self._build_footer()

    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, fg_color=COLORS["bg_card"], corner_radius=0, height=56)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(1, weight=1)
        header.grid_propagate(False)

        title_box = ctk.CTkFrame(header, fg_color="transparent")
        title_box.grid(row=0, column=0, padx=20, pady=10, sticky="w")

        ctk.CTkLabel(
            title_box,
            text="⚡ FFmpeg Studio",
            font=ctk.CTkFont(family=FONT_FAMILY, size=18, weight="bold"),
            text_color=COLORS["text_primary"],
        ).pack(side="left")

        ctk.CTkLabel(
            title_box,
            text="  •  Видеоконвертер",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            text_color=COLORS["text_secondary"],
        ).pack(side="left", pady=(2, 0))

        right_box = ctk.CTkFrame(header, fg_color="transparent")
        right_box.grid(row=0, column=2, padx=20, pady=10, sticky="e")

        self.gpu_badge = ctk.CTkLabel(
            right_box,
            text="⏳ Поиск GPU...",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLORS["text_secondary"],
            fg_color=COLORS["bg_subtle"],
            corner_radius=12,
            padx=12,
            pady=4,
        )
        self.gpu_badge.pack(side="left", padx=(0, 10))

        theme_text = "☀️ Светлая" if self.settings.appearance_mode == "dark" else "🌙 Тёмная"
        self.btn_theme = ctk.CTkButton(
            right_box,
            text=theme_text,
            width=96,
            height=30,
            corner_radius=10,
            fg_color=COLORS["bg_subtle"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=self._toggle_theme,
        )
        self.btn_theme.pack(side="left")

    def _build_body(self) -> None:
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=16, pady=(12, 8))
        body.grid_columnconfigure(0, weight=45, uniform="col")
        body.grid_columnconfigure(1, weight=55, uniform="col")
        body.grid_rowconfigure(0, weight=1)

        self._build_left_column(body)
        self._build_right_column(body)

    def _build_left_column(self, parent: ctk.CTkFrame) -> None:
        left = ctk.CTkFrame(parent, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(2, weight=1)

        # 1. Drop zone + Primary Action #1 ("Выбрать видео")
        drop_card = ctk.CTkFrame(
            left,
            fg_color=COLORS["bg_drop"],
            border_width=2,
            border_color=COLORS["border_accent"],
            corner_radius=14,
        )
        drop_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        drop_card.grid_columnconfigure(0, weight=1)
        self.drop_card = drop_card

        btn_row = ctk.CTkFrame(drop_card, fg_color="transparent")
        btn_row.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        btn_row.grid_columnconfigure(0, weight=1)

        self.btn_select_video = ctk.CTkButton(
            btn_row,
            text="📁 Выбрать видео",
            height=38,
            corner_radius=10,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            command=self._choose_files,
        )
        self.btn_select_video.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        self.btn_add_folder = ctk.CTkButton(
            btn_row,
            text="+ Папка",
            width=84,
            height=38,
            corner_radius=10,
            fg_color=COLORS["bg_card"],
            hover_color=COLORS["bg_subtle"],
            border_width=1,
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            command=self._choose_folder,
        )
        self.btn_add_folder.grid(row=0, column=1)

        dnd_hint = (
            "или перетащите файлы / папку прямо в окно (Drag & Drop)"
            if HAS_DND
            else "можно выбрать один или сразу несколько файлов в очередь"
        )
        ctk.CTkLabel(
            drop_card,
            text=dnd_hint,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLORS["text_secondary"],
        ).grid(row=1, column=0, padx=14, pady=(0, 10))

        # 2. Preview & Metadata Card
        preview_card = ctk.CTkFrame(
            left,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=14,
        )
        preview_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        preview_card.grid_columnconfigure(1, weight=1)

        self.thumb_label = ctk.CTkLabel(
            preview_card,
            text="🎬\nПревью",
            width=184,
            height=108,
            corner_radius=10,
            fg_color=COLORS["bg_subtle"],
            text_color=COLORS["text_muted"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
        )
        self.thumb_label.grid(row=0, column=0, padx=12, pady=12, sticky="w")

        meta_box = ctk.CTkFrame(preview_card, fg_color="transparent")
        meta_box.grid(row=0, column=1, padx=(0, 12), pady=12, sticky="nsew")
        meta_box.grid_columnconfigure(0, weight=1)

        self.meta_title = ctk.CTkLabel(
            meta_box,
            text="Файл не выбран",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            text_color=COLORS["text_primary"],
        )
        self.meta_title.grid(row=0, column=0, sticky="ew")

        self.meta_line1 = ctk.CTkLabel(
            meta_box,
            text="Добавьте видео — здесь появятся кодеки,",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        )
        self.meta_line1.grid(row=1, column=0, sticky="ew", pady=(4, 0))

        self.meta_line2 = ctk.CTkLabel(
            meta_box,
            text="разрешение, FPS, длительность и вес.",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        )
        self.meta_line2.grid(row=2, column=0, sticky="ew", pady=(2, 0))

        self.meta_line3 = ctk.CTkLabel(
            meta_box,
            text="",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLORS["text_muted"],
        )
        self.meta_line3.grid(row=3, column=0, sticky="ew", pady=(4, 0))

        # 3. Queue Card
        queue_card = ctk.CTkFrame(
            left,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=14,
        )
        queue_card.grid(row=2, column=0, sticky="nsew")
        queue_card.grid_columnconfigure(0, weight=1)
        queue_card.grid_rowconfigure(1, weight=1)

        q_header = ctk.CTkFrame(queue_card, fg_color="transparent")
        q_header.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        q_header.grid_columnconfigure(0, weight=1)

        self.queue_header_lbl = ctk.CTkLabel(
            q_header,
            text="Очередь файлов (0)",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            text_color=COLORS["text_primary"],
        )
        self.queue_header_lbl.grid(row=0, column=0, sticky="w")

        self.btn_clear_queue = ctk.CTkButton(
            q_header,
            text="Очистить",
            width=76,
            height=24,
            corner_radius=8,
            fg_color=COLORS["bg_subtle"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_secondary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            command=self._clear_queue,
        )
        self.btn_clear_queue.grid(row=0, column=1, sticky="e")

        self.queue_scroll = ctk.CTkScrollableFrame(
            queue_card,
            fg_color="transparent",
            corner_radius=10,
        )
        self.queue_scroll.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        self.queue_scroll.grid_columnconfigure(0, weight=1)

        self.queue_empty_lbl = ctk.CTkLabel(
            self.queue_scroll,
            text="Очередь пуста.\nНажмите «Выбрать видео» или перетащите файлы.",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_muted"],
            justify="center",
        )
        self.queue_empty_lbl.grid(row=0, column=0, pady=36)

    def _build_right_column(self, parent: ctk.CTkFrame) -> None:
        right = ctk.CTkScrollableFrame(parent, fg_color="transparent", corner_radius=0)
        right.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        right.grid_columnconfigure(0, weight=1)

        # 1. Mode Switcher Card
        mode_card = ctk.CTkFrame(
            right,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=14,
        )
        mode_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        mode_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            mode_card,
            text="Режим работы",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 6))

        self.mode_seg = ctk.CTkSegmentedButton(
            mode_card,
            values=[label for label, _ in MODE_LABELS],
            variable=self.var_mode,
            command=self._on_mode_changed,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            selected_color=COLORS["accent"],
            selected_hover_color=COLORS["accent_hover"],
            height=34,
        )
        self.mode_seg.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))

        # Primary Action #2: Format Selector ("Выбрать формат")
        fmt_row = ctk.CTkFrame(mode_card, fg_color="transparent")
        fmt_row.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 10))
        fmt_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            fmt_row,
            text="Выбрать формат:",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, sticky="w", padx=(0, 12))

        self.format_menu = ctk.CTkOptionMenu(
            fmt_row,
            variable=self.var_format,
            values=FORMATS_BY_MODE[ConversionMode.VIDEO],
            command=self._on_format_changed,
            height=34,
            corner_radius=10,
            fg_color=COLORS["bg_subtle"],
            button_color=COLORS["accent"],
            button_hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
        )
        self.format_menu.grid(row=0, column=1, sticky="ew")

        # Dynamic Mode-Specific Panel
        self.mode_panel = ctk.CTkFrame(mode_card, fg_color=COLORS["bg_subtle"], corner_radius=10)
        self.mode_panel.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 14))
        self.mode_panel.grid_columnconfigure(0, weight=1)

        self._build_mode_subpanels()

        # 2. Trim & Quick Filters Card
        self.filters_card = ctk.CTkFrame(
            right,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=14,
        )
        self.filters_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        self.filters_card.grid_columnconfigure(0, weight=1)
        self.filters_card.grid_columnconfigure(1, weight=1)

        f_hdr = ctk.CTkFrame(self.filters_card, fg_color="transparent")
        f_hdr.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(10, 6))
        f_hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            f_hdr,
            text="Обрезка и фильтры",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, sticky="w")

        self.btn_reset_filters = ctk.CTkButton(
            f_hdr,
            text="Сбросить",
            width=76,
            height=24,
            corner_radius=8,
            fg_color=COLORS["bg_subtle"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_secondary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            command=self._reset_filters,
        )
        self.btn_reset_filters.grid(row=0, column=1, sticky="e")

        # Trim row
        trim_frame = ctk.CTkFrame(self.filters_card, fg_color="transparent")
        trim_frame.grid(row=1, column=0, columnspan=2, sticky="ew", padx=14, pady=(2, 8))
        trim_frame.grid_columnconfigure(1, weight=1)
        trim_frame.grid_columnconfigure(3, weight=1)

        ctk.CTkLabel(
            trim_frame,
            text="Обрезка   От:",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=0, padx=(0, 8), sticky="w")

        self.entry_trim_start = ctk.CTkEntry(
            trim_frame,
            placeholder_text="00:00:00",
            height=30,
            corner_radius=8,
        )
        self.entry_trim_start.grid(row=0, column=1, sticky="ew", padx=(0, 12))

        ctk.CTkLabel(
            trim_frame,
            text="До:",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=2, padx=(0, 8), sticky="w")

        self.entry_trim_end = ctk.CTkEntry(
            trim_frame,
            placeholder_text="конец (напр. 01:30)",
            height=30,
            corner_radius=8,
        )
        self.entry_trim_end.grid(row=0, column=3, sticky="ew")

        # Filters 2x2 grid
        self.opt_resolution = self._make_labeled_option(
            self.filters_card, "Разрешение:", self.var_resolution, list(RESOLUTION_CHOICES.keys()), row=2, col=0
        )
        self.opt_fps = self._make_labeled_option(
            self.filters_card, "Частота (FPS):", self.var_fps, list(FPS_CHOICES.keys()), row=2, col=1
        )
        self.opt_rotate = self._make_labeled_option(
            self.filters_card, "Поворот:", self.var_rotate, list(ROTATE_CHOICES.keys()), row=3, col=0
        )
        self.opt_speed = self._make_labeled_option(
            self.filters_card, "Скорость:", self.var_speed, list(SPEED_CHOICES.keys()), row=3, col=1
        )

        self.chk_mute = ctk.CTkCheckBox(
            self.filters_card,
            text="🔇 Убрать звук из видео (Mute)",
            variable=self.var_mute,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_primary"],
            checkbox_width=20,
            checkbox_height=20,
        )
        self.chk_mute.grid(row=4, column=0, columnspan=2, sticky="w", padx=14, pady=(6, 12))

        # 3. Output Folder Card
        out_card = ctk.CTkFrame(
            right,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=14,
        )
        out_card.grid(row=2, column=0, sticky="ew", pady=(0, 4))
        out_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            out_card,
            text="Сохранять в:",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, padx=(14, 8), pady=10, sticky="w")

        self.lbl_output_dir = ctk.CTkLabel(
            out_card,
            text="Рядом с исходным файлом",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        )
        self.lbl_output_dir.grid(row=0, column=1, pady=10, sticky="ew")

        self.btn_choose_out = ctk.CTkButton(
            out_card,
            text="Папка...",
            width=74,
            height=28,
            corner_radius=8,
            fg_color=COLORS["bg_subtle"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            command=self._choose_output_dir,
        )
        self.btn_choose_out.grid(row=0, column=2, padx=(8, 4), pady=10)

        self.btn_reset_out = ctk.CTkButton(
            out_card,
            text="×",
            width=28,
            height=28,
            corner_radius=8,
            fg_color=COLORS["bg_subtle"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_secondary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            command=self._reset_output_dir,
        )
        self.btn_reset_out.grid(row=0, column=3, padx=(0, 12), pady=10)

    def _make_labeled_option(
        self,
        parent: ctk.CTkFrame,
        label: str,
        var: ctk.StringVar,
        values: list[str],
        row: int,
        col: int,
    ) -> ctk.CTkOptionMenu:
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        pad_l = 14 if col == 0 else 6
        pad_r = 6 if col == 0 else 14
        cell.grid(row=row, column=col, sticky="ew", padx=(pad_l, pad_r), pady=4)
        cell.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            cell,
            text=label,
            width=90,
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=0, sticky="w", padx=(0, 6))

        menu = ctk.CTkOptionMenu(
            cell,
            variable=var,
            values=values,
            height=30,
            corner_radius=8,
            fg_color=COLORS["bg_subtle"],
            button_color=COLORS["border"],
            button_hover_color=COLORS["accent"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
        )
        menu.grid(row=0, column=1, sticky="ew")
        return menu

    def _build_mode_subpanels(self) -> None:
        # Subpanel A: Standard Video
        self.panel_video = ctk.CTkFrame(self.mode_panel, fg_color="transparent")
        self.panel_video.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self.panel_video,
            text="Качество сжатия:",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 4))

        self.quality_seg = ctk.CTkSegmentedButton(
            self.panel_video,
            values=[label for label, _ in QUALITY_LABELS],
            variable=self.var_quality,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            height=30,
        )
        self.quality_seg.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 10))

        self.switch_gpu = ctk.CTkSwitch(
            self.panel_video,
            text="⚡ Аппаратное ускорение GPU (поиск...)",
            variable=self.var_use_gpu,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_primary"],
            progress_color=COLORS["success"],
        )
        self.switch_gpu.grid(row=2, column=0, sticky="w", padx=12, pady=(0, 10))

        # Subpanel B: Target Size
        self.panel_target = ctk.CTkFrame(self.mode_panel, fg_color="transparent")
        self.panel_target.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            self.panel_target,
            text="Целевой размер (МБ):",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, padx=(12, 8), pady=(10, 6), sticky="w")

        self.entry_target_mb = ctk.CTkEntry(
            self.panel_target,
            textvariable=self.var_target_mb,
            width=90,
            height=30,
            corner_radius=8,
        )
        self.entry_target_mb.grid(row=0, column=1, padx=(0, 12), pady=(10, 6), sticky="w")

        presets_row = ctk.CTkFrame(self.panel_target, fg_color="transparent")
        presets_row.grid(row=1, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 6))
        self._target_preset_buttons: list[ctk.CTkButton] = []
        for label, val in [("8 МБ (Discord)", "8"), ("10 МБ", "10"), ("25 МБ", "25"), ("50 МБ", "50"), ("100 МБ", "100")]:
            b = ctk.CTkButton(
                presets_row,
                text=label,
                height=26,
                width=60,
                corner_radius=8,
                fg_color=COLORS["bg_card"],
                hover_color=COLORS["accent"],
                text_color=COLORS["text_primary"],
                font=ctk.CTkFont(family=FONT_FAMILY, size=11),
                command=lambda v=val: self.var_target_mb.set(v),
            )
            b.pack(side="left", padx=(0, 6))
            self._target_preset_buttons.append(b)

        ctk.CTkLabel(
            self.panel_target,
            text="Точное 2-проходное кодирование: битрейт вычисляется автоматически под длительность.",
            anchor="w",
            wraplength=460,
            justify="left",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLORS["text_secondary"],
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=12, pady=(2, 10))

        # Subpanel C: Remux
        self.panel_remux = ctk.CTkFrame(self.mode_panel, fg_color="transparent")
        self.panel_remux.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            self.panel_remux,
            text="⚡ Мгновенная смена контейнера без потери качества (-c copy).\n"
                 "Видеопоток копируется 1-в-1 за секунды. Видеофильтры недоступны, но обрезка (От / До) и Mute работают!",
            anchor="w",
            justify="left",
            wraplength=470,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=0, sticky="w", padx=12, pady=12)

        # Subpanel D: GIF Master
        self.panel_gif = ctk.CTkFrame(self.mode_panel, fg_color="transparent")
        self.panel_gif.grid_columnconfigure((0, 1, 2), weight=1)

        ctk.CTkLabel(self.panel_gif, text="FPS:", font=ctk.CTkFont(family=FONT_FAMILY, size=11), text_color=COLORS["text_secondary"]).grid(
            row=0, column=0, sticky="w", padx=(12, 4), pady=(8, 2)
        )
        ctk.CTkLabel(self.panel_gif, text="Ширина:", font=ctk.CTkFont(family=FONT_FAMILY, size=11), text_color=COLORS["text_secondary"]).grid(
            row=0, column=1, sticky="w", padx=4, pady=(8, 2)
        )
        ctk.CTkLabel(self.panel_gif, text="Дизеринг:", font=ctk.CTkFont(family=FONT_FAMILY, size=11), text_color=COLORS["text_secondary"]).grid(
            row=0, column=2, sticky="w", padx=(4, 12), pady=(8, 2)
        )

        self.opt_gif_fps = ctk.CTkOptionMenu(
            self.panel_gif, variable=self.var_gif_fps, values=["10", "15", "20", "24"], height=30, corner_radius=8
        )
        self.opt_gif_fps.grid(row=1, column=0, sticky="ew", padx=(12, 4), pady=(0, 8))

        self.opt_gif_width = ctk.CTkOptionMenu(
            self.panel_gif, variable=self.var_gif_width, values=list(GIF_WIDTH_CHOICES.keys()), height=30, corner_radius=8
        )
        self.opt_gif_width.grid(row=1, column=1, sticky="ew", padx=4, pady=(0, 8))

        self.opt_gif_dither = ctk.CTkOptionMenu(
            self.panel_gif, variable=self.var_gif_dither, values=list(GIF_DITHER_CHOICES.keys()), height=30, corner_radius=8
        )
        self.opt_gif_dither.grid(row=1, column=2, sticky="ew", padx=(4, 12), pady=(0, 8))

        ctk.CTkLabel(
            self.panel_gif,
            text="Двухпроходная адаптивная палитра (palettegen + paletteuse) для чётких и лёгких GIF.",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLORS["text_secondary"],
        ).grid(row=2, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 10))

        # Subpanel E: Audio
        self.panel_audio = ctk.CTkFrame(self.mode_panel, fg_color="transparent")
        self.panel_audio.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            self.panel_audio,
            text="Битрейт аудио:",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, padx=(12, 10), pady=(10, 6), sticky="w")

        self.audio_bitrate_seg = ctk.CTkSegmentedButton(
            self.panel_audio,
            values=AUDIO_BITRATES,
            variable=self.var_audio_bitrate,
            height=30,
        )
        self.audio_bitrate_seg.grid(row=0, column=1, padx=(0, 12), pady=(10, 6), sticky="ew")

        self.lbl_audio_hint = ctk.CTkLabel(
            self.panel_audio,
            text="Извлечение звуковой дорожки из видео (поддерживаются обрезка и изменение скорости).",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLORS["text_secondary"],
        )
        self.lbl_audio_hint.grid(row=1, column=0, columnspan=2, sticky="w", padx=12, pady=(0, 10))

    def _build_footer(self) -> None:
        footer = ctk.CTkFrame(
            self,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=0,
        )
        footer.grid(row=2, column=0, sticky="ew")
        footer.grid_columnconfigure(0, weight=1)

        # Result Banner (hidden by default)
        self.result_banner = ctk.CTkFrame(footer, fg_color=COLORS["success_bg"], corner_radius=10)
        self.result_banner.grid_columnconfigure(0, weight=1)

        self.result_lbl = ctk.CTkLabel(
            self.result_banner,
            text="",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        )
        self.result_lbl.grid(row=0, column=0, padx=12, pady=8, sticky="ew")

        self.btn_open_result = ctk.CTkButton(
            self.result_banner,
            text="📂 Открыть в папке",
            width=138,
            height=28,
            corner_radius=8,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            command=self._open_last_result,
        )
        self.btn_open_result.grid(row=0, column=1, padx=(8, 10), pady=6)

        # Progress bar + telemetry text
        prog_box = ctk.CTkFrame(footer, fg_color="transparent")
        prog_box.grid(row=1, column=0, sticky="ew", padx=18, pady=(10, 6))
        prog_box.grid_columnconfigure(0, weight=1)

        self.status_lbl = ctk.CTkLabel(
            prog_box,
            text="Выберите видеофайл и нажмите «Конверт»",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        )
        self.status_lbl.grid(row=0, column=0, sticky="ew", pady=(0, 4))

        self.progress_bar = ctk.CTkProgressBar(
            prog_box,
            height=10,
            corner_radius=5,
            progress_color=COLORS["accent"],
            fg_color=COLORS["bg_subtle"],
        )
        self.progress_bar.set(0.0)
        self.progress_bar.grid(row=1, column=0, sticky="ew")

        # Action Buttons Bar (Primary Action #3: "Конверт")
        action_bar = ctk.CTkFrame(footer, fg_color="transparent")
        action_bar.grid(row=2, column=0, sticky="ew", padx=18, pady=(6, 12))
        action_bar.grid_columnconfigure(0, weight=1)

        self.btn_convert = ctk.CTkButton(
            action_bar,
            text="▶  Конверт",
            height=44,
            corner_radius=12,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=15, weight="bold"),
            command=self._start_batch_conversion,
        )
        self.btn_convert.grid(row=0, column=0, sticky="ew", padx=(0, 10))

        self.btn_cancel = ctk.CTkButton(
            action_bar,
            text="⏹ Отмена",
            width=116,
            height=44,
            corner_radius=12,
            fg_color=COLORS["danger"],
            hover_color=COLORS["danger_hover"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            state="disabled",
            command=self._cancel_conversion,
        )
        self.btn_cancel.grid(row=0, column=1, padx=(0, 10))

        self.btn_toggle_log = ctk.CTkButton(
            action_bar,
            text="📋 Лог ▾",
            width=96,
            height=44,
            corner_radius=12,
            fg_color=COLORS["bg_subtle"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            command=self._toggle_log_drawer,
        )
        self.btn_toggle_log.grid(row=0, column=2)

        # Collapsible Log Drawer
        self.log_frame = ctk.CTkFrame(footer, fg_color=COLORS["bg_subtle"], corner_radius=10)
        self.log_frame.grid_columnconfigure(0, weight=1)

        log_hdr = ctk.CTkFrame(self.log_frame, fg_color="transparent")
        log_hdr.grid(row=0, column=0, sticky="ew", padx=10, pady=(6, 2))
        log_hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            log_hdr,
            text="Журнал FFmpeg",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            log_hdr,
            text="Копировать",
            width=84,
            height=22,
            corner_radius=6,
            fg_color=COLORS["bg_card"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            command=self._copy_log,
        ).grid(row=0, column=1, padx=(0, 6))

        ctk.CTkButton(
            log_hdr,
            text="Очистить",
            width=72,
            height=22,
            corner_radius=6,
            fg_color=COLORS["bg_card"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_secondary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            command=self._clear_log,
        ).grid(row=0, column=2)

        self.log_textbox = ctk.CTkTextbox(
            self.log_frame,
            height=130,
            font=ctk.CTkFont(family=MONO_FONT, size=11),
            fg_color=COLORS["bg_root"],
            text_color=COLORS["text_secondary"],
            corner_radius=8,
            state="disabled",
        )
        self.log_textbox.grid(row=1, column=0, sticky="ew", padx=10, pady=(2, 8))

    # =========================================================================
    # DRAG & DROP AND QUEUE MANAGEMENT
    # =========================================================================

    def _register_dnd(self) -> None:
        if not HAS_DND or DND_FILES is None:
            return
        try:
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<Drop>>", self._on_drop_files)
        except Exception:
            pass

    def _on_drop_files(self, event: Any) -> None:
        if self._is_converting:
            return
        raw = getattr(event, "data", "")
        paths = parse_dnd_files(str(raw))
        collected: list[str] = []
        for p in paths:
            if os.path.isdir(p):
                collected.extend(self._scan_folder_media(p))
            elif os.path.isfile(p):
                collected.append(p)
        if collected:
            self._add_files(collected)

    @staticmethod
    def _scan_folder_media(folder: str) -> list[str]:
        found: list[str] = []
        try:
            for entry in sorted(os.scandir(folder), key=lambda e: e.name.lower()):
                if entry.is_file() and is_supported_media_file(entry.path):
                    found.append(entry.path)
        except OSError:
            pass
        return found

    def _choose_files(self) -> None:
        if self._is_converting:
            return
        initial_dir = self.settings.last_input_dir if os.path.isdir(self.settings.last_input_dir) else None
        video_glob = " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTENSIONS))
        all_media_glob = " ".join(f"*{ext}" for ext in sorted(ALL_MEDIA_EXTENSIONS))
        paths = filedialog.askopenfilenames(
            title="Выберите видеофайлы",
            initialdir=initial_dir,
            filetypes=[
                ("Видеофайлы", video_glob),
                ("Все медиафайлы", all_media_glob),
                ("Все файлы", "*.*"),
            ],
        )
        if paths:
            self.settings.last_input_dir = os.path.dirname(paths[0])
            self._add_files(list(paths))

    def _choose_folder(self) -> None:
        if self._is_converting:
            return
        initial_dir = self.settings.last_input_dir if os.path.isdir(self.settings.last_input_dir) else None
        folder = filedialog.askdirectory(title="Выберите папку с видеофайлами", initialdir=initial_dir)
        if not folder:
            return
        self.settings.last_input_dir = folder
        files = self._scan_folder_media(folder)
        if not files:
            messagebox.showinfo("Папка пуста", "В выбранной папке не найдено поддерживаемых медиафайлов.")
            return
        self._add_files(files)

    def _add_files(self, paths: list[str]) -> None:
        existing_norm = {normalize_path(item.input_path) for item in self._queue_items}
        added: list[QueueItem] = []

        for p in paths:
            if not os.path.isfile(p):
                continue
            norm = normalize_path(p)
            if norm in existing_norm:
                continue
            existing_norm.add(norm)

            item = QueueItem(item_id=uuid.uuid4().hex[:10], input_path=p)
            self._queue_items.append(item)
            self._queue_by_id[item.item_id] = item
            added.append(item)
            self._create_queue_row(item)

            # Queue background probe + thumbnail extraction (bounded pool!)
            self._probe_executor.submit(self._probe_worker, item.item_id, p)

        if added:
            self.queue_empty_lbl.grid_forget()
            self._update_queue_header()
            if self._selected_item_id is None:
                self._select_queue_item(added[0].item_id)
            else:
                self._select_queue_item(added[-1].item_id)
            self.status_lbl.configure(
                text=f"Добавлено файлов: {len(added)}. Готово к конвертации."
            )

    def _create_queue_row(self, item: QueueItem) -> None:
        row_idx = len(self._queue_rows)
        row_frame = ctk.CTkFrame(
            self.queue_scroll,
            fg_color=COLORS["bg_subtle"],
            corner_radius=10,
            border_width=1,
            border_color=COLORS["bg_subtle"],
        )
        row_frame.grid(row=row_idx, column=0, sticky="ew", pady=(0, 6))
        row_frame.grid_columnconfigure(0, weight=1)

        filename = os.path.basename(item.input_path)
        short_name = filename if len(filename) <= 34 else f"{filename[:22]}…{filename[-10:]}"

        name_lbl = ctk.CTkLabel(
            row_frame,
            text=short_name,
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        )
        name_lbl.grid(row=0, column=0, padx=(10, 6), pady=(6, 0), sticky="ew")

        status_lbl = ctk.CTkLabel(
            row_frame,
            text="⏳ Анализ...",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLORS["text_secondary"],
        )
        status_lbl.grid(row=1, column=0, padx=(10, 6), pady=(0, 6), sticky="ew")

        open_btn = ctk.CTkButton(
            row_frame,
            text="📂",
            width=28,
            height=28,
            corner_radius=8,
            fg_color=COLORS["bg_card"],
            hover_color=COLORS["success"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            command=lambda iid=item.item_id: self._open_item_output(iid),
        )

        remove_btn = ctk.CTkButton(
            row_frame,
            text="×",
            width=28,
            height=28,
            corner_radius=8,
            fg_color="transparent",
            hover_color=COLORS["danger"],
            text_color=COLORS["text_secondary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            command=lambda iid=item.item_id: self._remove_queue_item(iid),
        )
        remove_btn.grid(row=0, column=2, rowspan=2, padx=(2, 6), pady=6)

        # Clicking anywhere on the row selects it for preview
        for widget in (row_frame, name_lbl, status_lbl):
            widget.bind("<Button-1>", lambda _e, iid=item.item_id: self._select_queue_item(iid))

        self._queue_rows[item.item_id] = {
            "frame": row_frame,
            "name_lbl": name_lbl,
            "status_lbl": status_lbl,
            "open_btn": open_btn,
            "remove_btn": remove_btn,
        }

    def _select_queue_item(self, item_id: Optional[str]) -> None:
        self._selected_item_id = item_id
        for iid, row in self._queue_rows.items():
            is_sel = iid == item_id
            row["frame"].configure(
                border_color=COLORS["border_accent"] if is_sel else COLORS["bg_subtle"]
            )
        self._refresh_preview_card()

    def _remove_queue_item(self, item_id: str) -> None:
        if self._is_converting:
            return
        item = self._queue_by_id.pop(item_id, None)
        if item is None:
            return
        self._queue_items = [it for it in self._queue_items if it.item_id != item_id]
        row = self._queue_rows.pop(item_id, None)
        if row:
            row["frame"].destroy()
        self._thumbnails.pop(item_id, None)

        # Re-grid remaining rows cleanly
        for idx, it in enumerate(self._queue_items):
            if it.item_id in self._queue_rows:
                self._queue_rows[it.item_id]["frame"].grid(row=idx, column=0, sticky="ew", pady=(0, 6))

        if not self._queue_items:
            self._selected_item_id = None
            self.queue_empty_lbl.grid(row=0, column=0, pady=36)
        elif self._selected_item_id == item_id:
            self._select_queue_item(self._queue_items[0].item_id)

        self._update_queue_header()
        self._refresh_preview_card()

    def _clear_queue(self) -> None:
        if self._is_converting:
            return
        for row in self._queue_rows.values():
            row["frame"].destroy()
        self._queue_rows.clear()
        self._queue_items.clear()
        self._queue_by_id.clear()
        self._thumbnails.clear()
        self._selected_item_id = None
        self.queue_empty_lbl.grid(row=0, column=0, pady=36)
        self._update_queue_header()
        self._refresh_preview_card()
        self.result_banner.grid_forget()

    def _update_queue_header(self) -> None:
        self.queue_header_lbl.configure(text=f"Очередь файлов ({len(self._queue_items)})")

    def _refresh_preview_card(self) -> None:
        item = self._queue_by_id.get(self._selected_item_id or "")
        if item is None:
            self.thumb_label.configure(image=None, text="🎬\nПревью")
            self.meta_title.configure(text="Файл не выбран")
            self.meta_line1.configure(text="Добавьте видео — здесь появятся кодеки,")
            self.meta_line2.configure(text="разрешение, FPS, длительность и вес.")
            self.meta_line3.configure(text="")
            return

        fname = os.path.basename(item.input_path)
        short_fname = fname if len(fname) <= 32 else f"{fname[:20]}…{fname[-10:]}"
        self.meta_title.configure(text=short_fname)

        thumb = self._thumbnails.get(item.item_id)
        if thumb is not None:
            self.thumb_label.configure(image=thumb, text="")
        else:
            self.thumb_label.configure(image=None, text="🎵\nАудио" if (item.media_info and not item.media_info.has_video) else "⏳\nПревью...")

        info = item.media_info
        if info is None:
            self.meta_line1.configure(text="Чтение метаданных через ffprobe...")
            self.meta_line2.configure(text="")
            self.meta_line3.configure(text="")
            return

        if info.error:
            self.meta_line1.configure(text=f"⚠ {info.error}")
            self.meta_line2.configure(text=f"Размер: {format_size(info.size_bytes)}")
            self.meta_line3.configure(text="")
            return

        self.meta_line1.configure(
            text=f"{info.resolution_str}  •  {info.fps_str}  •  {format_duration(info.duration)}"
        )
        v_str = info.video_codec.upper() if info.video_codec else "нет видео"
        a_str = info.audio_codec.upper() if info.audio_codec else "без звука"
        self.meta_line2.configure(text=f"Кодеки: {v_str} / {a_str}")

        br_str = f"  •  {info.bitrate // 1000} кбит/с" if info.bitrate > 0 else ""
        self.meta_line3.configure(text=f"Вес: {format_size(info.size_bytes)}{br_str}")

    # =========================================================================
    # MODE & CONTROLS SYNC
    # =========================================================================

    def _current_mode(self) -> ConversionMode:
        return LABEL_TO_MODE.get(self.var_mode.get(), ConversionMode.VIDEO)

    def _on_mode_changed(self, _value: str) -> None:
        self._apply_mode_ui()

    def _on_format_changed(self, _value: str) -> None:
        self._update_format_dependent_controls()

    def _apply_mode_ui(self) -> None:
        mode = self._current_mode()
        formats = FORMATS_BY_MODE[mode]
        self.format_menu.configure(values=formats)
        if self.var_format.get() not in formats:
            self.var_format.set(formats[0])

        # Swap mode subpanel
        for panel in (
            self.panel_video,
            self.panel_target,
            self.panel_remux,
            self.panel_gif,
            self.panel_audio,
        ):
            panel.grid_forget()

        panel_map = {
            ConversionMode.VIDEO: self.panel_video,
            ConversionMode.TARGET_SIZE: self.panel_target,
            ConversionMode.REMUX: self.panel_remux,
            ConversionMode.GIF: self.panel_gif,
            ConversionMode.AUDIO: self.panel_audio,
        }
        panel_map[mode].grid(row=0, column=0, sticky="ew")

        # Enable/disable filter controls depending on mode
        if not self._is_converting:
            video_filters_active = mode in (ConversionMode.VIDEO, ConversionMode.TARGET_SIZE)
            gif_filters_active = mode == ConversionMode.GIF
            speed_active = mode != ConversionMode.REMUX
            mute_active = mode in (ConversionMode.VIDEO, ConversionMode.TARGET_SIZE, ConversionMode.REMUX)

            self.opt_resolution.configure(state="normal" if video_filters_active else "disabled")
            self.opt_fps.configure(state="normal" if video_filters_active else "disabled")
            self.opt_rotate.configure(state="normal" if (video_filters_active or gif_filters_active) else "disabled")
            self.opt_speed.configure(state="normal" if speed_active else "disabled")
            self.chk_mute.configure(state="normal" if mute_active else "disabled")

        self._update_format_dependent_controls()

    def _update_format_dependent_controls(self) -> None:
        if self._is_converting:
            return
        mode = self._current_mode()
        ext = self.var_format.get().lower()

        if mode == ConversionMode.VIDEO:
            gpu_format_ok = ext in ("mp4", "mkv", "mov", "flv")
            if self._gpu_cap.available and gpu_format_ok:
                self.switch_gpu.configure(
                    state="normal",
                    text=f"⚡ Аппаратное ускорение GPU ({self._gpu_cap.vendor_label})",
                )
            elif self._gpu_cap.available and not gpu_format_ok:
                self.switch_gpu.configure(
                    state="disabled",
                    text=f"⚡ GPU не используется для .{ext} (программное кодирование)",
                )
            else:
                self.switch_gpu.configure(
                    state="disabled",
                    text=f"⚡ GPU: {self._gpu_cap.vendor_label} (недоступно)",
                )
        elif mode == ConversionMode.AUDIO:
            lossless = ext in ("wav", "flac")
            self.audio_bitrate_seg.configure(state="disabled" if lossless else "normal")
            self.lbl_audio_hint.configure(
                text="Lossless-формат без сжатия с потерями (битрейт не ограничивается)."
                if lossless
                else "Извлечение звуковой дорожки из видео (поддерживаются обрезка и изменение скорости)."
            )

    def _reset_filters(self) -> None:
        if self._is_converting:
            return
        self.entry_trim_start.delete(0, "end")
        self.entry_trim_end.delete(0, "end")
        self.focus_set()
        self.var_resolution.set("Оригинал")
        self.var_fps.set("Оригинал")
        self.var_rotate.set("0° (нет)")
        self.var_speed.set("1.0x (норма)")
        self.var_mute.set(False)

    def _choose_output_dir(self) -> None:
        if self._is_converting:
            return
        folder = filedialog.askdirectory(
            title="Выберите папку для сохранения результатов",
            initialdir=self.var_output_dir.get() or self.settings.last_input_dir or None,
        )
        if folder:
            self.var_output_dir.set(folder)
            self._update_output_dir_label()

    def _reset_output_dir(self) -> None:
        if self._is_converting:
            return
        self.var_output_dir.set("")
        self._update_output_dir_label()

    def _update_output_dir_label(self) -> None:
        val = self.var_output_dir.get().strip()
        if not val:
            self.lbl_output_dir.configure(text="Рядом с исходным файлом")
        else:
            display = val if len(val) <= 38 else f"…{val[-36:]}"
            self.lbl_output_dir.configure(text=display)

    def _toggle_theme(self) -> None:
        new_mode = "light" if self.settings.appearance_mode == "dark" else "dark"
        self.settings.appearance_mode = new_mode
        ctk.set_appearance_mode(new_mode)
        self.btn_theme.configure(text="☀️ Светлая" if new_mode == "dark" else "🌙 Тёмная")

    def _toggle_log_drawer(self) -> None:
        self._log_visible = not self._log_visible
        if self._log_visible:
            self.log_frame.grid(row=3, column=0, sticky="ew", padx=18, pady=(0, 12))
            self.btn_toggle_log.configure(text="📋 Лог ▴")
        else:
            self.log_frame.grid_forget()
            self.btn_toggle_log.configure(text="📋 Лог ▾")

    def _append_log(self, line: str) -> None:
        self.log_textbox.configure(state="normal")
        if self._log_lines_count >= self.MAX_LOG_DISPLAY_LINES:
            self.log_textbox.delete("1.0", "51.0")
            self._log_lines_count -= 50
        self.log_textbox.insert("end", line + "\n")
        self.log_textbox.see("end")
        self.log_textbox.configure(state="disabled")
        self._log_lines_count += 1

    def _copy_log(self) -> None:
        content = self.log_textbox.get("1.0", "end").strip()
        if content:
            self.clipboard_clear()
            self.clipboard_append(content)
            self.status_lbl.configure(text="Лог FFmpeg скопирован в буфер обмена.")

    def _clear_log(self) -> None:
        self.log_textbox.configure(state="normal")
        self.log_textbox.delete("1.0", "end")
        self.log_textbox.configure(state="disabled")
        self._log_lines_count = 0

    def _open_last_result(self) -> None:
        if self._last_output_path:
            reveal_in_explorer(self._last_output_path)

    def _open_item_output(self, item_id: str) -> None:
        item = self._queue_by_id.get(item_id)
        if item and item.output_path:
            reveal_in_explorer(item.output_path)

    # =========================================================================
    # BACKGROUND WORKERS & CONVERSION EXECUTION
    # =========================================================================

    def _start_gpu_detection(self) -> None:
        def _worker() -> None:
            cap = detect_gpu_capability()
            if not self._closing:
                self._event_queue.put(_GpuEvent(cap=cap))

        threading.Thread(target=_worker, daemon=True, name="gpu-probe").start()

    def _probe_worker(self, item_id: str, path: str) -> None:
        if self._closing:
            return
        media = probe_media(path)
        thumb_img: Optional[Image.Image] = None
        if media.has_video and media.error is None and not self._closing:
            thumb_img = extract_thumbnail(path, duration=media.duration, max_size=(360, 210))
        if not self._closing:
            self._event_queue.put(_ProbeEvent(item_id=item_id, media=media, thumbnail=thumb_img))

    def _collect_options(self) -> ConversionOptions:
        mode = self._current_mode()
        trim_start = parse_timecode(self.entry_trim_start.get())
        trim_end = parse_timecode(self.entry_trim_end.get())

        target_mb = 10.0
        if mode == ConversionMode.TARGET_SIZE:
            raw_mb = self.var_target_mb.get().strip().replace(",", ".")
            try:
                target_mb = float(raw_mb)
            except ValueError as exc:
                raise ValueError(f"Некорректный целевой размер «{raw_mb}». Укажите число в МБ.") from exc

        use_gpu = (
            mode == ConversionMode.VIDEO
            and self.var_use_gpu.get()
            and self._gpu_cap.available
            and self.var_format.get().lower() in ("mp4", "mkv", "mov", "flv")
        )

        out_dir = self.var_output_dir.get().strip() or None

        return ConversionOptions(
            mode=mode,
            target_format=self.var_format.get().lower(),
            quality=LABEL_TO_QUALITY.get(self.var_quality.get(), QualityPreset.BALANCED),
            use_gpu=use_gpu,
            gpu_encoder=self._gpu_cap.encoder if use_gpu else None,
            output_dir=out_dir,
            target_size_mb=target_mb,
            gif_fps=int(self.var_gif_fps.get()),
            gif_width=GIF_WIDTH_CHOICES.get(self.var_gif_width.get(), 480),
            gif_dither=GIF_DITHER_CHOICES.get(self.var_gif_dither.get(), "bayer:bayer_scale=3"),
            audio_bitrate=self.var_audio_bitrate.get(),
            trim_start=trim_start,
            trim_end=trim_end,
            resolution_height=RESOLUTION_CHOICES.get(self.var_resolution.get()),
            target_fps=FPS_CHOICES.get(self.var_fps.get()),
            rotate_deg=ROTATE_CHOICES.get(self.var_rotate.get(), 0),
            speed=SPEED_CHOICES.get(self.var_speed.get(), 1.0),
            mute_audio=self.var_mute.get(),
        )

    def _start_batch_conversion(self) -> None:
        if self._is_converting:
            return
        if not self._queue_items:
            messagebox.showwarning("Нет файлов", "Сначала выберите хотя бы один видеофайл.")
            return
        if not find_ffmpeg():
            self._warn_missing_ffmpeg()
            return

        try:
            options = self._collect_options()
        except ValueError as exc:
            messagebox.showwarning("Проверьте настройки", str(exc))
            return

        # Reset statuses for this batch run
        self.result_banner.grid_forget()
        self._last_output_path = None
        for item in self._queue_items:
            item.status = QueueItemStatus.PENDING
            item.output_path = None
            item.output_size_bytes = 0
            item.error_message = None
            item.progress = 0.0
            row = self._queue_rows.get(item.item_id)
            if row:
                row["status_lbl"].configure(text="⏳ В очереди", text_color=COLORS["text_secondary"])
                row["open_btn"].grid_forget()

        self._set_busy(True)
        self.progress_bar.set(0.0)
        self.status_lbl.configure(text="Запуск конвертации...")
        self._runner.reset_cancel()

        items_snapshot = [(it.item_id, it.input_path, it.media_info) for it in self._queue_items]
        self._worker_thread = threading.Thread(
            target=self._batch_worker,
            args=(items_snapshot, options),
            daemon=True,
            name="ffmpeg-batch",
        )
        self._worker_thread.start()

    def _batch_worker(
        self,
        items_snapshot: list[tuple[str, str, Optional[MediaInfo]]],
        options: ConversionOptions,
    ) -> None:
        started_at = time.monotonic()
        total = len(items_snapshot)
        results: list[JobResult] = []
        reserved_outputs: set[str] = set()

        for idx, (item_id, input_path, media_info) in enumerate(items_snapshot, start=1):
            if self._runner.is_cancelled or self._closing:
                break

            self._event_queue.put(_ItemStartedEvent(item_id=item_id, index=idx, total=total))

            result = self._runner.run_single(
                item_id=item_id,
                input_path=input_path,
                options=options,
                media=media_info,
                reserved_output_paths=reserved_outputs,
                on_progress=lambda p, i=idx, t=total: self._event_queue.put(_ProgressEvent(p, i, t)),
                on_log=lambda ln: self._event_queue.put(_LogEvent(ln)),
            )
            results.append(result)
            self._event_queue.put(_ItemFinishedEvent(result=result, index=idx, total=total))

            if result.cancelled:
                break

        if not self._closing:
            self._event_queue.put(
                _BatchFinishedEvent(
                    results=results,
                    cancelled=self._runner.is_cancelled,
                    elapsed_seconds=time.monotonic() - started_at,
                )
            )

    def _cancel_conversion(self) -> None:
        if not self._is_converting:
            return
        self.btn_cancel.configure(state="disabled", text="Остановка...")
        self.status_lbl.configure(text="Остановка FFmpeg и очистка временных файлов...")
        threading.Thread(target=self._runner.cancel, daemon=True, name="ffmpeg-cancel").start()

    def _set_busy(self, busy: bool) -> None:
        self._is_converting = busy
        ctrl_state = "disabled" if busy else "normal"

        for w in (
            self.btn_select_video,
            self.btn_add_folder,
            self.btn_clear_queue,
            self.mode_seg,
            self.format_menu,
            self.quality_seg,
            self.entry_target_mb,
            self.opt_gif_fps,
            self.opt_gif_width,
            self.opt_gif_dither,
            self.audio_bitrate_seg,
            self.btn_reset_filters,
            self.entry_trim_start,
            self.entry_trim_end,
            self.opt_resolution,
            self.opt_fps,
            self.opt_rotate,
            self.opt_speed,
            self.chk_mute,
            self.btn_choose_out,
            self.btn_reset_out,
            self.switch_gpu,
        ):
            try:
                w.configure(state=ctrl_state)
            except Exception:
                pass

        for b in self._target_preset_buttons:
            b.configure(state=ctrl_state)

        for row in self._queue_rows.values():
            row["remove_btn"].configure(state=ctrl_state)

        self.btn_convert.configure(state="disabled" if busy else "normal")
        self.btn_cancel.configure(
            state="normal" if busy else "disabled",
            text="⏹ Отмена",
        )

        if not busy:
            self._apply_mode_ui()

    # =========================================================================
    # MAIN-THREAD EVENT POLLING (100% THREAD-SAFE)
    # =========================================================================

    def _poll_events(self) -> None:
        if self._closing:
            return

        processed = 0
        try:
            while processed < 80:
                ev = self._event_queue.get_nowait()
                self._handle_event(ev)
                processed += 1
        except queue.Empty:
            pass

        if not self._closing:
            self._poll_after_id = self.after(50, self._poll_events)

    def _handle_event(self, ev: Any) -> None:
        if isinstance(ev, _GpuEvent):
            self._gpu_cap = ev.cap
            if ev.cap.available:
                self.gpu_badge.configure(
                    text=f"🟢 GPU: {ev.cap.vendor_label}",
                    text_color=COLORS["success"],
                )
            else:
                self.gpu_badge.configure(
                    text="⚪ CPU (x264)",
                    text_color=COLORS["text_secondary"],
                )
            self._update_format_dependent_controls()

        elif isinstance(ev, _ProbeEvent):
            item = self._queue_by_id.get(ev.item_id)
            if item is None:
                return
            item.media_info = ev.media

            if ev.thumbnail is not None:
                # Keep thumbnail cache bounded
                if len(self._thumbnails) >= self.MAX_THUMBNAIL_CACHE:
                    oldest_key = next(iter(self._thumbnails))
                    if oldest_key != self._selected_item_id:
                        self._thumbnails.pop(oldest_key, None)
                w, h = ev.thumbnail.size
                scale = min(180 / max(1, w), 104 / max(1, h))
                disp_size = (max(1, int(w * scale)), max(1, int(h * scale)))
                self._thumbnails[ev.item_id] = ctk.CTkImage(
                    light_image=ev.thumbnail,
                    dark_image=ev.thumbnail,
                    size=disp_size,
                )

            row = self._queue_rows.get(ev.item_id)
            if row and item.status == QueueItemStatus.PENDING:
                if ev.media.error:
                    row["status_lbl"].configure(text=f"⚠ {ev.media.error}", text_color=COLORS["warning"])
                else:
                    info_chip = f"{ev.media.resolution_str} • {format_duration(ev.media.duration)} • {format_size(ev.media.size_bytes)}"
                    row["status_lbl"].configure(text=info_chip, text_color=COLORS["text_secondary"])

            if self._selected_item_id == ev.item_id:
                self._refresh_preview_card()

        elif isinstance(ev, _LogEvent):
            self._append_log(ev.line)

        elif isinstance(ev, _ItemStartedEvent):
            item = self._queue_by_id.get(ev.item_id)
            if item:
                item.status = QueueItemStatus.RUNNING
            row = self._queue_rows.get(ev.item_id)
            if row:
                row["status_lbl"].configure(text="🔄 Запуск...", text_color=COLORS["accent"])
            self._select_queue_item(ev.item_id)

        elif isinstance(ev, _ProgressEvent):
            p = ev.progress
            overall = ((ev.index - 1) + p.fraction) / max(1, ev.total)
            self.progress_bar.set(min(1.0, max(0.0, overall)))

            pct_item = int(round(p.fraction * 100))
            parts: list[str] = []
            if ev.total > 1:
                parts.append(f"Файл {ev.index}/{ev.total}")
            if p.stage_label:
                parts.append(p.stage_label)
            parts.append(f"{pct_item}%")
            if p.eta_seconds is not None:
                parts.append(f"осталось {format_eta(p.eta_seconds)}")
            if p.speed is not None and p.speed > 0:
                parts.append(f"{p.speed:.1f}x")
            self.status_lbl.configure(text="  •  ".join(parts))

            row = self._queue_rows.get(p.item_id)
            if row:
                row["status_lbl"].configure(text=f"🔄 {pct_item}%", text_color=COLORS["accent"])

        elif isinstance(ev, _ItemFinishedEvent):
            res = ev.result
            item = self._queue_by_id.get(res.item_id)
            row = self._queue_rows.get(res.item_id)
            if item:
                item.output_path = res.output_path
                item.output_size_bytes = res.output_size_bytes
                item.error_message = res.error_message
                if res.success:
                    item.status = QueueItemStatus.DONE
                    item.progress = 1.0
                    self._last_output_path = res.output_path
                elif res.cancelled:
                    item.status = QueueItemStatus.CANCELLED
                else:
                    item.status = QueueItemStatus.ERROR

            if row:
                if res.success:
                    delta = format_size_delta(res.input_size_bytes, res.output_size_bytes)
                    row["status_lbl"].configure(text=f"✅ {delta}", text_color=COLORS["success"])
                    row["open_btn"].grid(row=0, column=1, rowspan=2, padx=(4, 2), pady=6)
                elif res.cancelled:
                    row["status_lbl"].configure(text="⛔ Отменено", text_color=COLORS["warning"])
                else:
                    first_err = (res.error_message or "Ошибка").splitlines()[0][:48]
                    row["status_lbl"].configure(text=f"❌ {first_err}", text_color=COLORS["danger"])

        elif isinstance(ev, _BatchFinishedEvent):
            self._set_busy(False)
            ok_results = [r for r in ev.results if r.success]
            err_results = [r for r in ev.results if not r.success and not r.cancelled]

            if ev.cancelled:
                self.progress_bar.set(0.0)
                self.status_lbl.configure(text="Конвертация отменена. Незавершённые файлы удалены.")
                self.result_banner.configure(fg_color=COLORS["warning_bg"])
                self.result_lbl.configure(text=f"⛔ Отменено пользователем (успешно до отмены: {len(ok_results)})")
                if ok_results and ok_results[-1].output_path:
                    self._last_output_path = ok_results[-1].output_path
                    self.btn_open_result.grid(row=0, column=1, padx=(8, 10), pady=6)
                else:
                    self.btn_open_result.grid_forget()
                self.result_banner.grid(row=0, column=0, sticky="ew", padx=18, pady=(10, 0))
                return

            total_in = sum(r.input_size_bytes for r in ok_results)
            total_out = sum(r.output_size_bytes for r in ok_results)

            if ok_results and not err_results:
                self.progress_bar.set(1.0)
                delta = format_size_delta(total_in, total_out)
                elapsed_s = f"{ev.elapsed_seconds:.1f} сек"
                if len(ok_results) == 1:
                    out_name = os.path.basename(ok_results[0].output_path or "")
                    banner_txt = f"✅ Готово: {out_name}  •  {delta}  •  {elapsed_s}"
                else:
                    banner_txt = f"✅ Готово ({len(ok_results)} файлов)  •  {delta}  •  {elapsed_s}"

                self.status_lbl.configure(text="Все задачи успешно завершены!")
                self.result_banner.configure(fg_color=COLORS["success_bg"])
                self.result_lbl.configure(text=banner_txt)
                self.btn_open_result.grid(row=0, column=1, padx=(8, 10), pady=6)
                self.result_banner.grid(row=0, column=0, sticky="ew", padx=18, pady=(10, 0))
                self._play_finish_chime()
            elif ok_results and err_results:
                self.progress_bar.set(1.0)
                self.status_lbl.configure(
                    text=f"Завершено с ошибками: успешно {len(ok_results)}, ошибок {len(err_results)}."
                )
                self.result_banner.configure(fg_color=COLORS["warning_bg"])
                self.result_lbl.configure(
                    text=f"⚠ Успешно: {len(ok_results)}, с ошибкой: {len(err_results)}. Откройте «Лог» для подробностей."
                )
                self.btn_open_result.grid(row=0, column=1, padx=(8, 10), pady=6)
                self.result_banner.grid(row=0, column=0, sticky="ew", padx=18, pady=(10, 0))
            else:
                self.progress_bar.set(0.0)
                err_msg = err_results[0].error_message if err_results else "Не удалось выполнить конвертацию."
                self.status_lbl.configure(text="Ошибка конвертации — подробности в журнале FFmpeg.")
                self.result_banner.configure(fg_color=COLORS["danger_bg"])
                short_err = (err_msg or "").splitlines()[-1][:90] if err_msg else "Ошибка FFmpeg"
                self.result_lbl.configure(text=f"❌ {short_err}")
                self.btn_open_result.grid_forget()
                self.result_banner.grid(row=0, column=0, sticky="ew", padx=18, pady=(10, 0))
                if not self._log_visible:
                    self._toggle_log_drawer()
                messagebox.showerror("Ошибка конвертации", err_msg or "Неизвестная ошибка FFmpeg")

    def _play_finish_chime(self) -> None:
        if not self.settings.sound_on_finish:
            return
        if sys.platform == "win32":
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass

    # =========================================================================
    # CLEAN SHUTDOWN (ZERO ORPHAN PROCESSES, ZERO LEAKS)
    # =========================================================================

    def _persist_settings(self) -> None:
        self.settings.output_dir = self.var_output_dir.get().strip()
        self.settings.default_mode = self._current_mode().value
        self.settings.default_format = self.var_format.get().lower()
        self.settings.default_quality = LABEL_TO_QUALITY.get(
            self.var_quality.get(), QualityPreset.BALANCED
        ).value
        self.settings.use_gpu = bool(self.var_use_gpu.get())
        save_settings(self.settings)

    def _on_close(self) -> None:
        if self._is_converting:
            confirm = messagebox.askyesno(
                "Конвертация выполняется",
                "Сейчас идёт конвертация видео.\nОстановить процесс FFmpeg, удалить незавершённый файл и выйти?",
            )
            if not confirm:
                return

        self._closing = True
        if self._poll_after_id is not None:
            try:
                self.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None

        # Synchronously terminate any active ffmpeg process before destroying window
        self._runner.cancel()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)

        self._probe_executor.shutdown(wait=False, cancel_futures=True)
        self._persist_settings()
        self.destroy()
