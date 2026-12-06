from __future__ import annotations

from tkinter import filedialog
from typing import Any, Callable, Optional

import customtkinter as ctk

from ..models import (
    ConversionMode,
    ConversionOptions,
    GpuCapability,
    MediaInfo,
    QualityPreset,
    VideoCodecChoice,
)
from ..presets import FORMATS_BY_MODE, HEVC_CAPABLE_FORMATS, estimate_target_bitrate
from ..settings import AppSettings
from ..utils import format_duration, parse_timecode, truncate_middle
from .theme import COLORS, FONT_FAMILY, ChoiceCatalog, ChoiceOption
from .widgets import Tooltip

MODE_CATALOG = ChoiceCatalog(
    [
        ChoiceOption("video", "Видео", ConversionMode.VIDEO),
        ChoiceOption("target_size", "Под размер", ConversionMode.TARGET_SIZE),
        ChoiceOption("remux", "Remux", ConversionMode.REMUX),
        ChoiceOption("gif", "GIF", ConversionMode.GIF),
        ChoiceOption("audio", "Аудио", ConversionMode.AUDIO),
    ],
    default_key="video",
)

CODEC_CATALOG = ChoiceCatalog(
    [
        ChoiceOption("h264", "H.264 (совместимость)", VideoCodecChoice.H264),
        ChoiceOption("hevc", "H.265 / HEVC (-40% веса)", VideoCodecChoice.HEVC),
    ],
    default_key="h264",
)

QUALITY_CATALOG = ChoiceCatalog(
    [
        ChoiceOption("high", "Макс. качество", QualityPreset.HIGH),
        ChoiceOption("balanced", "Баланс", QualityPreset.BALANCED),
        ChoiceOption("compact", "Экономия", QualityPreset.COMPACT),
    ],
    default_key="balanced",
)

RESOLUTION_CATALOG = ChoiceCatalog[Optional[int]](
    [
        ChoiceOption("orig", "Оригинал", None),
        ChoiceOption("2160", "2160p (4K)", 2160),
        ChoiceOption("1080", "1080p (Full HD)", 1080),
        ChoiceOption("720", "720p (HD)", 720),
        ChoiceOption("480", "480p", 480),
        ChoiceOption("360", "360p", 360),
    ],
    default_key="orig",
)

FPS_CATALOG = ChoiceCatalog[Optional[int]](
    [
        ChoiceOption("orig", "Оригинал", None),
        ChoiceOption("60", "60 fps", 60),
        ChoiceOption("30", "30 fps", 30),
        ChoiceOption("24", "24 fps", 24),
    ],
    default_key="orig",
)

ROTATE_CATALOG = ChoiceCatalog[int](
    [
        ChoiceOption("0", "0° (нет)", 0),
        ChoiceOption("90", "90° ↻", 90),
        ChoiceOption("180", "180°", 180),
        ChoiceOption("270", "90° ↺", 270),
    ],
    default_key="0",
)

SPEED_CATALOG = ChoiceCatalog[float](
    [
        ChoiceOption("0.5", "0.5x", 0.5),
        ChoiceOption("0.75", "0.75x", 0.75),
        ChoiceOption("1.0", "1.0x (норма)", 1.0),
        ChoiceOption("1.25", "1.25x", 1.25),
        ChoiceOption("1.5", "1.5x", 1.5),
        ChoiceOption("2.0", "2.0x", 2.0),
    ],
    default_key="1.0",
)

GIF_WIDTH_CATALOG = ChoiceCatalog[Optional[int]](
    [
        ChoiceOption("320", "320 px", 320),
        ChoiceOption("480", "480 px", 480),
        ChoiceOption("720", "720 px", 720),
        ChoiceOption("orig", "Оригинал", None),
    ],
    default_key="480",
)

GIF_DITHER_CATALOG = ChoiceCatalog[str](
    [
        ChoiceOption("bayer3", "Высокое (Bayer 3)", "bayer:bayer_scale=3"),
        ChoiceOption("bayer5", "Компактное (Bayer 5)", "bayer:bayer_scale=5"),
        ChoiceOption("floyd", "Плавное (Floyd-Steinberg)", "floyd_steinberg"),
    ],
    default_key="bayer3",
)

AUDIO_BITRATES = ["128k", "192k", "256k", "320k"]
TARGET_MB_PRESETS = [("8 МБ (Discord)", "8"), ("10 МБ", "10"), ("25 МБ", "25"), ("50 МБ", "50"), ("100 МБ", "100")]


class OptionsPanel(ctk.CTkScrollableFrame):
    """Right-column panel: Mode switcher, Format, Codec, Target-size calculator, Filters & Output dir."""

    def __init__(
        self,
        master: Any,
        settings: AppSettings,
        on_options_changed: Callable[[], None],
        on_trim_scrub: Callable[[Optional[float]], None],
        get_selected_media: Callable[[], Optional[MediaInfo]],
    ) -> None:
        super().__init__(master, fg_color="transparent", corner_radius=0)
        self.settings = settings
        self._on_options_changed = on_options_changed
        self._on_trim_scrub = on_trim_scrub
        self._get_selected_media = get_selected_media

        self._gpu_cap = GpuCapability()
        self._busy = False
        self._scrub_after_id: Optional[str] = None

        self.grid_columnconfigure(0, weight=1)

        # Tk Variables backed by ChoiceCatalog
        self.var_mode = ctk.StringVar(value=MODE_CATALOG.label_for_key(settings.default_mode))
        self.var_format = ctk.StringVar(value=settings.default_format or "mp4")
        self.var_codec = ctk.StringVar(value=CODEC_CATALOG.label_for_key(settings.default_video_codec))
        self.var_quality = ctk.StringVar(value=QUALITY_CATALOG.label_for_key(settings.default_quality))
        self.var_use_gpu = ctk.BooleanVar(value=settings.use_gpu)
        self.var_target_mb = ctk.StringVar(value="10")
        self.var_gif_fps = ctk.StringVar(value="15")
        self.var_gif_width = ctk.StringVar(value=GIF_WIDTH_CATALOG.default_label)
        self.var_gif_dither = ctk.StringVar(value=GIF_DITHER_CATALOG.default_label)
        self.var_audio_bitrate = ctk.StringVar(value="192k")

        self.var_resolution = ctk.StringVar(value=RESOLUTION_CATALOG.default_label)
        self.var_fps = ctk.StringVar(value=FPS_CATALOG.default_label)
        self.var_rotate = ctk.StringVar(value=ROTATE_CATALOG.default_label)
        self.var_speed = ctk.StringVar(value=SPEED_CATALOG.default_label)
        self.var_mute = ctk.BooleanVar(value=False)
        self.var_output_dir = ctk.StringVar(value=settings.output_dir or "")

        self._build_mode_card()
        self._build_filters_card()
        self._build_output_card()

        self.var_target_mb.trace_add("write", lambda *_: self._on_target_mb_edited())

        self.apply_mode_ui()
        self._update_output_dir_label()

    # =========================================================================
    # CONSTRUCTION
    # =========================================================================

    def _build_mode_card(self) -> None:
        mode_card = ctk.CTkFrame(
            self,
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
            values=MODE_CATALOG.labels,
            variable=self.var_mode,
            command=lambda _: self._handle_any_change(mode_switched=True),
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            selected_color=COLORS["accent"],
            selected_hover_color=COLORS["accent_hover"],
            height=34,
        )
        self.mode_seg.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))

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
            command=lambda _: self._handle_any_change(),
            height=34,
            corner_radius=10,
            fg_color=COLORS["bg_subtle"],
            button_color=COLORS["accent"],
            button_hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
        )
        self.format_menu.grid(row=0, column=1, sticky="ew")

        self.mode_panel = ctk.CTkFrame(mode_card, fg_color=COLORS["bg_subtle"], corner_radius=10)
        self.mode_panel.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 14))
        self.mode_panel.grid_columnconfigure(0, weight=1)

        self._build_subpanels()

    def _build_subpanels(self) -> None:
        # 1. Video Subpanel (Codec + Quality + GPU)
        self.panel_video = ctk.CTkFrame(self.mode_panel, fg_color="transparent")
        self.panel_video.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self.panel_video,
            text="Видеокодек:",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(8, 3))

        self.codec_seg = ctk.CTkSegmentedButton(
            self.panel_video,
            values=CODEC_CATALOG.labels,
            variable=self.var_codec,
            command=lambda _: self._handle_any_change(),
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            height=29,
        )
        self.codec_seg.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 6))

        ctk.CTkLabel(
            self.panel_video,
            text="Качество сжатия:",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=2, column=0, sticky="w", padx=12, pady=(2, 3))

        self.quality_seg = ctk.CTkSegmentedButton(
            self.panel_video,
            values=QUALITY_CATALOG.labels,
            variable=self.var_quality,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            height=29,
        )
        self.quality_seg.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 8))

        self.switch_gpu = ctk.CTkSwitch(
            self.panel_video,
            text="⚡ Аппаратное ускорение GPU (поиск...)",
            variable=self.var_use_gpu,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_primary"],
            progress_color=COLORS["success"],
            command=self._handle_any_change,
        )
        self.switch_gpu.grid(row=4, column=0, sticky="w", padx=12, pady=(0, 10))

        # 2. Target Size Subpanel (Highlighted presets + Live Bitrate Calculator)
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
            width=96,
            height=30,
            corner_radius=8,
        )
        self.entry_target_mb.grid(row=0, column=1, padx=(0, 12), pady=(10, 6), sticky="w")

        presets_row = ctk.CTkFrame(self.panel_target, fg_color="transparent")
        presets_row.grid(row=1, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 6))
        self._target_preset_buttons: dict[str, ctk.CTkButton] = {}
        for label, val in TARGET_MB_PRESETS:
            b = ctk.CTkButton(
                presets_row,
                text=label,
                height=26,
                width=60,
                corner_radius=8,
                fg_color=COLORS["bg_card"],
                hover_color=COLORS["accent"],
                text_color=COLORS["text_primary"],
                font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
                command=lambda v=val: self.var_target_mb.set(v),
            )
            b.pack(side="left", padx=(0, 6))
            self._target_preset_buttons[val] = b

        self.lbl_bitrate_calc = ctk.CTkLabel(
            self.panel_target,
            text="Выберите видео для расчёта битрейта (2-проходное кодирование).",
            anchor="w",
            wraplength=470,
            justify="left",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLORS["text_secondary"],
        )
        self.lbl_bitrate_calc.grid(row=2, column=0, columnspan=2, sticky="w", padx=12, pady=(2, 10))

        # 3. Remux Subpanel
        self.panel_remux = ctk.CTkFrame(self.mode_panel, fg_color="transparent")
        self.panel_remux.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            self.panel_remux,
            text="⚡ Мгновенная смена контейнера без потери качества (-c copy).\n"
                 "Видео копируется 1-в-1 за секунды. Фильтры отключены; обрезка (по ключевым кадрам) и Mute работают.",
            anchor="w",
            justify="left",
            wraplength=470,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=0, sticky="w", padx=12, pady=12)

        # 4. GIF Master Subpanel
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
            self.panel_gif, variable=self.var_gif_width, values=GIF_WIDTH_CATALOG.labels, height=30, corner_radius=8
        )
        self.opt_gif_width.grid(row=1, column=1, sticky="ew", padx=4, pady=(0, 8))

        self.opt_gif_dither = ctk.CTkOptionMenu(
            self.panel_gif, variable=self.var_gif_dither, values=GIF_DITHER_CATALOG.labels, height=30, corner_radius=8
        )
        self.opt_gif_dither.grid(row=1, column=2, sticky="ew", padx=(4, 12), pady=(0, 8))

        ctk.CTkLabel(
            self.panel_gif,
            text="Двухпроходная адаптивная палитра (palettegen + paletteuse) для чётких и лёгких GIF.",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLORS["text_secondary"],
        ).grid(row=2, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 10))

        # 5. Audio Subpanel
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

    def _build_filters_card(self) -> None:
        self.filters_card = ctk.CTkFrame(
            self,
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
        f_hdr.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            f_hdr,
            text="Обрезка и фильтры",
            anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, sticky="w")

        self.lbl_active_filters = ctk.CTkLabel(
            f_hdr,
            text="",
            fg_color=COLORS["accent"],
            text_color="#FFFFFF",
            corner_radius=8,
            padx=8,
            pady=1,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
        )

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
            command=self.reset_filters,
        )
        self.btn_reset_filters.grid(row=0, column=2, sticky="e")

        # Trim row with "В конец" quick button & live scrub binding
        trim_frame = ctk.CTkFrame(self.filters_card, fg_color="transparent")
        trim_frame.grid(row=1, column=0, columnspan=2, sticky="ew", padx=14, pady=(2, 8))
        trim_frame.grid_columnconfigure(1, weight=1)
        trim_frame.grid_columnconfigure(3, weight=1)

        ctk.CTkLabel(
            trim_frame,
            text="От:",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=0, padx=(0, 6), sticky="w")

        self.entry_trim_start = ctk.CTkEntry(
            trim_frame,
            placeholder_text="00:00:00",
            height=30,
            corner_radius=8,
        )
        self.entry_trim_start.grid(row=0, column=1, sticky="ew", padx=(0, 10))
        self.entry_trim_start.bind("<KeyRelease>", self._on_trim_start_key, add="+")
        Tooltip(self.entry_trim_start, "Начало фрагмента (СС, ММ:СС или ЧЧ:ММ:СС) — обновляет кадр превью!")

        ctk.CTkLabel(
            trim_frame,
            text="До:",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_secondary"],
        ).grid(row=0, column=2, padx=(0, 6), sticky="w")

        self.entry_trim_end = ctk.CTkEntry(
            trim_frame,
            placeholder_text="конец (напр. 01:30)",
            height=30,
            corner_radius=8,
        )
        self.entry_trim_end.grid(row=0, column=3, sticky="ew", padx=(0, 6))
        self.entry_trim_end.bind("<KeyRelease>", lambda _e: self._handle_any_change(), add="+")

        self.btn_fill_end = ctk.CTkButton(
            trim_frame,
            text="В конец",
            width=64,
            height=30,
            corner_radius=8,
            fg_color=COLORS["bg_subtle"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            command=self._fill_trim_end_from_media,
        )
        self.btn_fill_end.grid(row=0, column=4)
        Tooltip(self.btn_fill_end, "Подставить полную длительность выбранного файла")

        self.opt_resolution = self._make_labeled_option(
            self.filters_card, "Разрешение:", self.var_resolution, RESOLUTION_CATALOG.labels, row=2, col=0
        )
        self.opt_fps = self._make_labeled_option(
            self.filters_card, "Частота (FPS):", self.var_fps, FPS_CATALOG.labels, row=2, col=1
        )
        self.opt_rotate = self._make_labeled_option(
            self.filters_card, "Поворот:", self.var_rotate, ROTATE_CATALOG.labels, row=3, col=0
        )
        self.opt_speed = self._make_labeled_option(
            self.filters_card, "Скорость:", self.var_speed, SPEED_CATALOG.labels, row=3, col=1
        )

        self.chk_mute = ctk.CTkCheckBox(
            self.filters_card,
            text="🔇 Убрать звук из видео (Mute)",
            variable=self.var_mute,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            text_color=COLORS["text_primary"],
            checkbox_width=20,
            checkbox_height=20,
            command=self._handle_any_change,
        )
        self.chk_mute.grid(row=4, column=0, columnspan=2, sticky="w", padx=14, pady=(6, 12))

    def _build_output_card(self) -> None:
        out_card = ctk.CTkFrame(
            self,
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
        self._out_dir_tooltip = Tooltip(self.lbl_output_dir, "Файлы будут сохранены в ту же папку, где лежат исходники")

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
        Tooltip(self.btn_reset_out, "Вернуть сохранение рядом с исходным файлом")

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
            command=lambda _: self._handle_any_change(),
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

    # =========================================================================
    # INTERACTIONS & REACTIVE SYNC
    # =========================================================================

    def current_mode(self) -> ConversionMode:
        return MODE_CATALOG.value_for_label(self.var_mode.get())

    def set_gpu_capability(self, cap: GpuCapability) -> None:
        self._gpu_cap = cap
        self._update_format_dependent_controls()

    def _handle_any_change(self, mode_switched: bool = False) -> None:
        if mode_switched:
            self.apply_mode_ui()
        else:
            self._update_format_dependent_controls()
        self.refresh_calculated_hints()
        self._on_options_changed()

    def _on_target_mb_edited(self) -> None:
        self._highlight_target_preset_pills()
        self.refresh_calculated_hints()
        self._on_options_changed()

    def _highlight_target_preset_pills(self) -> None:
        cur = self.var_target_mb.get().strip()
        for val, btn in self._target_preset_buttons.items():
            is_match = cur == val
            btn.configure(
                fg_color=COLORS["accent"] if is_match else COLORS["bg_card"],
                text_color="#FFFFFF" if is_match else COLORS["text_primary"],
            )

    def _on_trim_start_key(self, _event: Any) -> None:
        self._handle_any_change()
        if self._scrub_after_id is not None:
            try:
                self.after_cancel(self._scrub_after_id)
            except Exception:
                pass
        self._scrub_after_id = self.after(320, self._emit_trim_scrub)

    def _emit_trim_scrub(self) -> None:
        self._scrub_after_id = None
        raw = self.entry_trim_start.get().strip()
        if not raw:
            self._on_trim_scrub(None)
            return
        try:
            sec = parse_timecode(raw)
            self._on_trim_scrub(sec)
        except ValueError:
            pass

    def _fill_trim_end_from_media(self) -> None:
        if self._busy:
            return
        media = self._get_selected_media()
        if media and media.duration > 0:
            self.entry_trim_end.delete(0, "end")
            self.entry_trim_end.insert(0, format_duration(media.duration))
            self._handle_any_change()

    def apply_mode_ui(self) -> None:
        mode = self.current_mode()
        formats = FORMATS_BY_MODE[mode]
        self.format_menu.configure(values=formats)
        if self.var_format.get() not in formats:
            self.var_format.set(formats[0])

        for p in (self.panel_video, self.panel_target, self.panel_remux, self.panel_gif, self.panel_audio):
            p.grid_forget()

        panel_map = {
            ConversionMode.VIDEO: self.panel_video,
            ConversionMode.TARGET_SIZE: self.panel_target,
            ConversionMode.REMUX: self.panel_remux,
            ConversionMode.GIF: self.panel_gif,
            ConversionMode.AUDIO: self.panel_audio,
        }
        panel_map[mode].grid(row=0, column=0, sticky="ew")

        if not self._busy:
            video_filters_active = mode in (ConversionMode.VIDEO, ConversionMode.TARGET_SIZE)
            gif_filters_active = mode == ConversionMode.GIF
            speed_active = mode != ConversionMode.REMUX
            mute_active = mode in (ConversionMode.VIDEO, ConversionMode.TARGET_SIZE, ConversionMode.REMUX)

            self.opt_resolution.configure(state="normal" if video_filters_active else "disabled")
            self.opt_fps.configure(state="normal" if video_filters_active else "disabled")
            self.opt_rotate.configure(state="normal" if (video_filters_active or gif_filters_active) else "disabled")
            self.opt_speed.configure(state="normal" if speed_active else "disabled")
            self.chk_mute.configure(state="normal" if mute_active else "disabled")

        self._highlight_target_preset_pills()
        self._update_format_dependent_controls()
        self.refresh_calculated_hints()

    def _update_format_dependent_controls(self) -> None:
        if self._busy:
            return
        mode = self.current_mode()
        ext = self.var_format.get().lower()

        if mode == ConversionMode.VIDEO:
            hevc_supported = ext in HEVC_CAPABLE_FORMATS
            self.codec_seg.configure(state="normal" if hevc_supported else "disabled")
            if not hevc_supported and CODEC_CATALOG.value_for_label(self.var_codec.get()) == VideoCodecChoice.HEVC:
                self.var_codec.set(CODEC_CATALOG.default_label)

            chosen_codec = CODEC_CATALOG.value_for_label(self.var_codec.get())
            hw_enc = self._gpu_cap.encoder_for(chosen_codec)
            gpu_format_ok = ext in ("mp4", "mkv", "mov", "flv")

            if hw_enc and gpu_format_ok:
                codec_short = "HEVC" if chosen_codec == VideoCodecChoice.HEVC else "H.264"
                self.switch_gpu.configure(
                    state="normal",
                    text=f"⚡ Ускорение GPU ({self._gpu_cap.vendor_label} • {codec_short})",
                )
            elif self._gpu_cap.available and not gpu_format_ok:
                self.switch_gpu.configure(
                    state="disabled",
                    text=f"⚡ GPU не используется для .{ext} (программное кодирование)",
                )
            else:
                self.switch_gpu.configure(
                    state="disabled",
                    text=f"⚡ GPU недоступно для выбранного кодека ({self._gpu_cap.vendor_label})",
                )
        elif mode == ConversionMode.AUDIO:
            lossless = ext in ("wav", "flac")
            self.audio_bitrate_seg.configure(state="disabled" if lossless else "normal")
            self.lbl_audio_hint.configure(
                text="Lossless-формат без потерь (битрейт не ограничивается)."
                if lossless
                else "Извлечение звуковой дорожки из видео (поддерживаются обрезка и изменение скорости)."
            )

    def refresh_calculated_hints(self) -> None:
        """Update Active Filters badge and Target-Size live bitrate calculator."""
        try:
            opts = self.collect_options(strict=False)
        except ValueError:
            opts = None

        if opts is not None:
            active_n = opts.active_filter_count()
            if active_n > 0:
                self.lbl_active_filters.configure(text=f"Активно: {active_n}")
                self.lbl_active_filters.grid(row=0, column=1, sticky="w", padx=10)
            else:
                self.lbl_active_filters.grid_forget()

        if self.current_mode() == ConversionMode.TARGET_SIZE:
            media = self._get_selected_media()
            if opts is None:
                self.lbl_bitrate_calc.configure(
                    text="⚠ Проверьте корректность числа МБ или таймкодов обрезки.",
                    text_color=COLORS["warning"],
                )
                return
            if media is None or media.duration <= 0:
                self.lbl_bitrate_calc.configure(
                    text="Точное 2-проходное кодирование: выберите видео слева, чтобы увидеть расчёт битрейта.",
                    text_color=COLORS["text_secondary"],
                )
                return
            est = estimate_target_bitrate(media, opts)
            if est is None:
                self.lbl_bitrate_calc.configure(
                    text="⚠ Проверьте таймкоды обрезки (длительность фрагмента должна быть > 0).",
                    text_color=COLORS["warning"],
                )
            else:
                color = COLORS["warning"] if est.is_too_low else COLORS["success"]
                self.lbl_bitrate_calc.configure(text=est.quality_hint, text_color=color)

    def collect_options(self, strict: bool = True) -> ConversionOptions:
        mode = self.current_mode()
        try:
            trim_start = parse_timecode(self.entry_trim_start.get())
            trim_end = parse_timecode(self.entry_trim_end.get())
        except ValueError:
            if strict:
                raise
            trim_start, trim_end = None, None

        target_mb = 10.0
        if mode == ConversionMode.TARGET_SIZE:
            raw_mb = self.var_target_mb.get().strip().replace(",", ".")
            try:
                target_mb = float(raw_mb)
            except ValueError as exc:
                if strict:
                    raise ValueError(f"Некорректный целевой размер «{raw_mb}». Укажите число в МБ.") from exc
                target_mb = 0.0

        ext = self.var_format.get().lower()
        codec_choice = CODEC_CATALOG.value_for_label(self.var_codec.get())
        if ext not in HEVC_CAPABLE_FORMATS:
            codec_choice = VideoCodecChoice.H264

        hw_for_codec = self._gpu_cap.encoder_for(codec_choice)
        use_gpu = (
            mode == ConversionMode.VIDEO
            and bool(self.var_use_gpu.get())
            and bool(hw_for_codec)
            and ext in ("mp4", "mkv", "mov", "flv")
        )

        out_dir = self.var_output_dir.get().strip() or None

        return ConversionOptions(
            mode=mode,
            target_format=ext,
            video_codec=codec_choice,
            quality=QUALITY_CATALOG.value_for_label(self.var_quality.get()),
            use_gpu=use_gpu,
            gpu_encoder=self._gpu_cap.encoder if use_gpu else None,
            gpu_hevc_encoder=self._gpu_cap.hevc_encoder if use_gpu else None,
            output_dir=out_dir,
            target_size_mb=target_mb,
            gif_fps=int(self.var_gif_fps.get()),
            gif_width=GIF_WIDTH_CATALOG.value_for_label(self.var_gif_width.get()),
            gif_dither=GIF_DITHER_CATALOG.value_for_label(self.var_gif_dither.get()),
            audio_bitrate=self.var_audio_bitrate.get(),
            trim_start=trim_start,
            trim_end=trim_end,
            resolution_height=RESOLUTION_CATALOG.value_for_label(self.var_resolution.get()),
            target_fps=FPS_CATALOG.value_for_label(self.var_fps.get()),
            rotate_deg=ROTATE_CATALOG.value_for_label(self.var_rotate.get()),
            speed=SPEED_CATALOG.value_for_label(self.var_speed.get()),
            mute_audio=bool(self.var_mute.get()),
        )

    def reset_filters(self) -> None:
        if self._busy:
            return
        self.entry_trim_start.delete(0, "end")
        self.entry_trim_end.delete(0, "end")
        self.winfo_toplevel().focus_set()
        self.var_resolution.set(RESOLUTION_CATALOG.default_label)
        self.var_fps.set(FPS_CATALOG.default_label)
        self.var_rotate.set(ROTATE_CATALOG.default_label)
        self.var_speed.set(SPEED_CATALOG.default_label)
        self.var_mute.set(False)
        self._on_trim_scrub(None)
        self._handle_any_change()

    def _choose_output_dir(self) -> None:
        if self._busy:
            return
        folder = filedialog.askdirectory(
            title="Выберите папку для сохранения результатов",
            initialdir=self.var_output_dir.get() or self.settings.last_input_dir or None,
        )
        if folder:
            self.var_output_dir.set(folder)
            self._update_output_dir_label()
            self._on_options_changed()

    def _reset_output_dir(self) -> None:
        if self._busy:
            return
        self.var_output_dir.set("")
        self._update_output_dir_label()
        self._on_options_changed()

    def _update_output_dir_label(self) -> None:
        val = self.var_output_dir.get().strip()
        if not val:
            self.lbl_output_dir.configure(text="Рядом с исходным файлом")
            self._out_dir_tooltip.set_text("Файлы будут сохранены в ту же папку, где лежат исходники")
        else:
            self.lbl_output_dir.configure(text=truncate_middle(val, 42))
            self._out_dir_tooltip.set_text(val)

    def sync_to_settings(self, settings: AppSettings) -> None:
        settings.output_dir = self.var_output_dir.get().strip()
        settings.default_mode = MODE_CATALOG.key_for_label(self.var_mode.get())
        settings.default_format = self.var_format.get().lower()
        settings.default_video_codec = CODEC_CATALOG.key_for_label(self.var_codec.get())
        settings.default_quality = QUALITY_CATALOG.key_for_label(self.var_quality.get())
        settings.use_gpu = bool(self.var_use_gpu.get())

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        for w in (
            self.mode_seg,
            self.format_menu,
            self.codec_seg,
            self.quality_seg,
            self.switch_gpu,
            self.entry_target_mb,
            self.opt_gif_fps,
            self.opt_gif_width,
            self.opt_gif_dither,
            self.audio_bitrate_seg,
            self.btn_reset_filters,
            self.entry_trim_start,
            self.entry_trim_end,
            self.btn_fill_end,
            self.opt_resolution,
            self.opt_fps,
            self.opt_rotate,
            self.opt_speed,
            self.chk_mute,
            self.btn_choose_out,
            self.btn_reset_out,
        ):
            try:
                w.configure(state=state)
            except Exception:
                pass
        for b in self._target_preset_buttons.values():
            b.configure(state=state)

        if not busy:
            self.apply_mode_ui()
