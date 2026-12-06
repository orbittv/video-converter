from __future__ import annotations

import collections
import os
import queue
import sys
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from tkinter import filedialog, messagebox
from typing import Any, Optional

import customtkinter as ctk
from PIL import Image

from ..batch import BatchQueueManager
from ..logger import get_logger
from ..models import (
    ConversionMode,
    ConversionOptions,
    GpuCapability,
    JobProgress,
    JobResult,
    MediaInfo,
    QueueItem,
    QueueItemStatus,
)
from ..probe import detect_gpu_capability, extract_thumbnail, find_ffmpeg, probe_media
from ..runner import FFmpegRunner
from ..settings import AppSettings, get_settings_path, load_settings, save_settings
from ..utils import (
    ALL_MEDIA_EXTENSIONS,
    VIDEO_EXTENSIONS,
    enable_windows_dpi_awareness,
    format_eta,
    format_size_delta,
    is_supported_media_file,
    parse_dnd_files,
    reveal_in_explorer,
)
from .footer_panel import FooterPanel
from .options_panel import OptionsPanel
from .queue_panel import QueuePanel
from .taskbar import TBPF_ERROR, WindowsTaskbarProgress
from .theme import COLORS, FONT_FAMILY
from .widgets import Tooltip, ensure_app_icon_ico

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except Exception:
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False

_LOG = get_logger("ui")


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
class _ScrubThumbEvent:
    item_id: str
    seek_sec: float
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


_BaseCTk = type("_BaseCTk", (ctk.CTk, TkinterDnD.DnDWrapper), {}) if HAS_DND else ctk.CTk


class VideoConverterWindow(_BaseCTk):
    """Modular FFmpeg Studio window orchestrating QueuePanel, OptionsPanel & FooterPanel."""

    BASE_TITLE = "FFmpeg Studio — Видео Конвертер"
    MAX_THUMBNAIL_CACHE = 32

    def __init__(self) -> None:
        enable_windows_dpi_awareness()
        self.settings: AppSettings = load_settings()

        ctk.set_appearance_mode(self.settings.appearance_mode)
        ctk.set_default_color_theme("blue")

        super().__init__()
        if HAS_DND:
            self.TkdndVersion = TkinterDnD._require(self)

        self.title(self.BASE_TITLE)
        self.geometry("1080x770")
        self.minsize(950, 680)
        self.configure(fg_color=COLORS["bg_root"])
        self._apply_window_icon()

        # Core managers & state
        self._event_queue: queue.Queue[Any] = queue.Queue()
        self._queue_mgr = BatchQueueManager()
        self._runner = FFmpegRunner(max_log_lines=250)
        self._probe_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="probe")
        self._taskbar = WindowsTaskbarProgress()
        self._worker_thread: Optional[threading.Thread] = None

        self._closing = False
        self._is_converting = False
        self._poll_after_id: Optional[str] = None
        self._selected_item_id: Optional[str] = None
        self._last_output_path: Optional[str] = None

        # Bounded LRU cache for thumbnails (never leaks even on 1000+ files!)
        self._thumbnails: collections.OrderedDict[str, ctk.CTkImage] = collections.OrderedDict()
        self._scrub_thumb: Optional[tuple[str, float, ctk.CTkImage]] = None
        self._scrub_request_token: int = 0

        self._build_ui()
        self._register_dnd()
        self._bind_shortcuts()
        self._sync_convert_button_text()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._start_gpu_detection()
        self._poll_after_id = self.after(50, self._poll_events)

        if not find_ffmpeg():
            self.after(200, self._warn_missing_ffmpeg)

    def _apply_window_icon(self) -> None:
        ico_path = ensure_app_icon_ico(get_settings_path().parent / "app_icon.ico")
        if ico_path and sys.platform == "win32":
            try:
                self.iconbitmap(ico_path)
            except Exception:
                pass

    def _hwnd(self) -> int:
        try:
            return int(self.winfo_id())
        except Exception:
            return 0

    def _warn_missing_ffmpeg(self) -> None:
        messagebox.showwarning(
            "FFmpeg не найден",
            "Исполняемый файл ffmpeg не найден в PATH.\n"
            "Установите FFmpeg и добавьте его в переменную окружения PATH, чтобы запускать конвертацию.",
        )

    # =========================================================================
    # UI LAYOUT
    # =========================================================================

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=16, pady=(12, 8))
        body.grid_columnconfigure(0, weight=45, uniform="col")
        body.grid_columnconfigure(1, weight=55, uniform="col")
        body.grid_rowconfigure(0, weight=1)

        self.queue_panel = QueuePanel(
            body,
            has_dnd=HAS_DND,
            on_choose_files=self._choose_files,
            on_choose_folder=self._choose_folder,
            on_clear_queue=self._clear_queue,
            on_select_item=self._select_queue_item,
            on_remove_item=self._remove_queue_item,
            on_open_item_output=self._open_item_output,
            on_copy_path=self._copy_text_to_clipboard,
        )
        self.queue_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        self.options_panel = OptionsPanel(
            body,
            settings=self.settings,
            on_options_changed=self._sync_convert_button_text,
            on_trim_scrub=self._request_trim_scrub,
            get_selected_media=self._get_selected_media,
        )
        self.options_panel.grid(row=0, column=1, sticky="nsew", padx=(8, 0))

        self.footer_panel = FooterPanel(
            self,
            on_start=self._start_batch_conversion,
            on_cancel=self._cancel_conversion,
            on_open_result=self._open_last_result,
            on_copy_log_feedback=lambda msg: self.footer_panel.status_lbl.configure(text=msg),
        )
        self.footer_panel.grid(row=2, column=0, sticky="ew")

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
        self.gpu_badge.pack(side="left", padx=(0, 8))
        self._gpu_tooltip = Tooltip(self.gpu_badge, "Проверка аппаратных кодировщиков видеокарты...")

        sound_icon = "🔔" if self.settings.sound_on_finish else "🔕"
        self.btn_sound = ctk.CTkButton(
            right_box,
            text=sound_icon,
            width=36,
            height=30,
            corner_radius=10,
            fg_color=COLORS["bg_subtle"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=13),
            command=self._toggle_sound,
        )
        self.btn_sound.pack(side="left", padx=(0, 8))
        Tooltip(self.btn_sound, "Звуковой сигнал по завершении конвертации")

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

    # =========================================================================
    # SHORTCUTS & DRAG-AND-DROP
    # =========================================================================

    def _bind_shortcuts(self) -> None:
        self.bind("<Control-o>", lambda _e: self._choose_files())
        self.bind("<Control-O>", lambda _e: self._choose_files())
        self.bind("<Control-Return>", lambda _e: self._start_batch_conversion())
        self.bind("<Delete>", self._on_delete_key)
        self.bind("<Escape>", self._on_escape_key)

    def _on_delete_key(self, event: tk.Event) -> None:
        if self._is_converting or self._selected_item_id is None:
            return
        # Do not intercept Delete when typing inside a text entry!
        widget_cls = event.widget.winfo_class() if event.widget else ""
        if widget_cls in ("Entry", "Text", "TEntry"):
            return
        self._remove_queue_item(self._selected_item_id)

    def _on_escape_key(self, _event: tk.Event) -> None:
        if self._is_converting:
            if messagebox.askyesno("Отмена", "Остановить текущую конвертацию?"):
                self._cancel_conversion()

    def _register_dnd(self) -> None:
        if not HAS_DND or DND_FILES is None:
            return
        try:
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<DragEnter>>", lambda _e: self.queue_panel.set_drag_active(True))
            self.dnd_bind("<<DragLeave>>", lambda _e: self.queue_panel.set_drag_active(False))
            self.dnd_bind("<<Drop>>", self._on_drop_files)
        except Exception:
            pass

    def _on_drop_files(self, event: Any) -> None:
        self.queue_panel.set_drag_active(False)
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

    # =========================================================================
    # QUEUE OPERATIONS & LRU THUMBNAILS
    # =========================================================================

    def _choose_files(self) -> None:
        if self._is_converting:
            return
        initial_dir = self.settings.last_input_dir if os.path.isdir(self.settings.last_input_dir) else None
        video_glob = " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTENSIONS))
        all_media_glob = " ".join(f"*{ext}" for ext in sorted(ALL_MEDIA_EXTENSIONS))
        paths = filedialog.askopenfilenames(
            title="Выберите видео- или аудиофайлы",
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
        folder = filedialog.askdirectory(title="Выберите папку с медиафайлами", initialdir=initial_dir)
        if not folder:
            return
        self.settings.last_input_dir = folder
        files = self._scan_folder_media(folder)
        if not files:
            messagebox.showinfo("Папка пуста", "В выбранной папке не найдено поддерживаемых медиафайлов.")
            return
        self._add_files(files)

    def _add_files(self, paths: list[str]) -> None:
        added = self._queue_mgr.add_files(paths)
        if not added:
            return

        for item in added:
            self.queue_panel.add_row(item)
            self._probe_executor.submit(self._probe_worker, item.item_id, item.input_path)

        self.queue_panel.update_header_count(len(self._queue_mgr))
        if self._selected_item_id is None:
            self._select_queue_item(added[0].item_id)
        self._sync_convert_button_text()
        self.footer_panel.status_lbl.configure(
            text=f"Добавлено файлов: {len(added)}. Готово к конвертации."
        )

    def _store_thumbnail_lru(self, item_id: str, pil_img: Image.Image) -> ctk.CTkImage:
        w, h = pil_img.size
        scale = min(180 / max(1, w), 104 / max(1, h))
        disp_size = (max(1, int(w * scale)), max(1, int(h * scale)))
        ctk_img = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=disp_size)

        if item_id in self._thumbnails:
            self._thumbnails.move_to_end(item_id)
        self._thumbnails[item_id] = ctk_img

        # Safe LRU eviction that skips _selected_item_id and proceeds to the next oldest entry!
        while len(self._thumbnails) > self.MAX_THUMBNAIL_CACHE:
            evicted = False
            for k in list(self._thumbnails.keys()):
                if k != self._selected_item_id:
                    self._thumbnails.pop(k, None)
                    evicted = True
                    break
            if not evicted:
                break
        return ctk_img

    def _select_queue_item(self, item_id: Optional[str]) -> None:
        self._selected_item_id = item_id
        if item_id and item_id in self._thumbnails:
            self._thumbnails.move_to_end(item_id)
        self._scrub_thumb = None
        self.queue_panel.set_selected(item_id)
        self._refresh_selected_preview()
        self.options_panel.refresh_calculated_hints()

    def _get_selected_media(self) -> Optional[MediaInfo]:
        if not self._selected_item_id:
            return None
        item = self._queue_mgr.get(self._selected_item_id)
        return item.media_info if item else None

    def _refresh_selected_preview(self) -> None:
        item = self._queue_mgr.get(self._selected_item_id or "")
        if item is None:
            self.queue_panel.refresh_preview(None, None)
            return
        if self._scrub_thumb and self._scrub_thumb[0] == item.item_id:
            self.queue_panel.refresh_preview(item, self._scrub_thumb[2], scrub_sec=self._scrub_thumb[1])
        else:
            self.queue_panel.refresh_preview(item, self._thumbnails.get(item.item_id))

    def _request_trim_scrub(self, seek_sec: Optional[float]) -> None:
        self._scrub_request_token += 1
        token = self._scrub_request_token
        if seek_sec is None or not self._selected_item_id:
            self._scrub_thumb = None
            self._refresh_selected_preview()
            return
        item = self._queue_mgr.get(self._selected_item_id)
        if item is None or (item.media_info and not item.media_info.has_video):
            return
        dur = item.media_info.duration if item.media_info else 0.0
        self._probe_executor.submit(self._scrub_worker, token, item.item_id, item.input_path, dur, seek_sec)

    def _remove_queue_item(self, item_id: str) -> None:
        if self._is_converting:
            return
        removed = self._queue_mgr.remove(item_id)
        if removed is None:
            return
        self._thumbnails.pop(item_id, None)
        if self._scrub_thumb and self._scrub_thumb[0] == item_id:
            self._scrub_thumb = None

        remaining = self._queue_mgr.items
        self.queue_panel.remove_row(item_id, remaining)

        if not remaining:
            self._select_queue_item(None)
        elif self._selected_item_id == item_id:
            self._select_queue_item(remaining[0].item_id)

        self._sync_convert_button_text()

    def _clear_queue(self) -> None:
        if self._is_converting:
            return
        self._queue_mgr.clear()
        self._thumbnails.clear()
        self._scrub_thumb = None
        self.queue_panel.clear_all_rows()
        self._select_queue_item(None)
        self.footer_panel.hide_banner()
        self._sync_convert_button_text()

    def _sync_convert_button_text(self) -> None:
        total = len(self._queue_mgr)
        unfinished = len(self._queue_mgr.unfinished_items())
        ext = self.options_panel.var_format.get()
        self.footer_panel.update_convert_label(total, unfinished, ext)

    # =========================================================================
    # HEADER TOGGLES & HELPERS
    # =========================================================================

    def _toggle_sound(self) -> None:
        self.settings.sound_on_finish = not self.settings.sound_on_finish
        self.btn_sound.configure(text="🔔" if self.settings.sound_on_finish else "🔕")

    def _toggle_theme(self) -> None:
        new_mode = "light" if self.settings.appearance_mode == "dark" else "dark"
        self.settings.appearance_mode = new_mode
        ctk.set_appearance_mode(new_mode)
        self.btn_theme.configure(text="☀️ Светлая" if new_mode == "dark" else "🌙 Тёмная")

    def _copy_text_to_clipboard(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)
        self.footer_panel.status_lbl.configure(text="Путь скопирован в буфер обмена.")

    def _open_last_result(self) -> None:
        if self._last_output_path:
            reveal_in_explorer(self._last_output_path)

    def _open_item_output(self, item_id: str) -> None:
        item = self._queue_mgr.get(item_id)
        if item and item.output_path:
            reveal_in_explorer(item.output_path)

    # =========================================================================
    # BACKGROUND WORKERS & BATCH EXECUTION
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

    def _scrub_worker(self, token: int, item_id: str, path: str, duration: float, seek_sec: float) -> None:
        if self._closing or token != self._scrub_request_token:
            return
        img = extract_thumbnail(path, duration=duration, seek_override=seek_sec, max_size=(360, 210))
        if not self._closing and token == self._scrub_request_token:
            self._event_queue.put(_ScrubThumbEvent(item_id=item_id, seek_sec=seek_sec, thumbnail=img))

    def _start_batch_conversion(self) -> None:
        if self._is_converting:
            return
        if len(self._queue_mgr) == 0:
            messagebox.showwarning("Нет файлов", "Сначала выберите хотя бы один файл.")
            return
        if not find_ffmpeg():
            self._warn_missing_ffmpeg()
            return

        try:
            options = self.options_panel.collect_options(strict=True)
        except ValueError as exc:
            messagebox.showwarning("Проверьте настройки", str(exc))
            return

        all_items = list(self._queue_mgr.items)
        unfinished = self._queue_mgr.unfinished_items()
        done_count = len(all_items) - len(unfinished)

        # Smart Resume prompt if queue is partially completed
        target_items = all_items
        if 0 < len(unfinished) < len(all_items):
            choice = messagebox.askyesnocancel(
                "Продолжение очереди",
                f"В очереди уже готово {done_count} из {len(all_items)} файлов.\n\n"
                f"• Да — сконвертировать только оставшиеся ({len(unfinished)})\n"
                f"• Нет — перезапустить всю очередь заново ({len(all_items)})\n"
                f"• Отмена — не запускать",
            )
            if choice is None:
                return
            target_items = unfinished if choice else all_items

        # Upfront Preflight Validation across target items!
        issues = self._queue_mgr.preflight_check(target_items, options)
        if issues:
            bad_ids = {iss.item_id for iss in issues}
            good_items = [it for it in target_items if it.item_id not in bad_ids]
            preview_lines = "\n".join(f"• {iss.filename}: {iss.message}" for iss in issues[:5])
            if len(issues) > 5:
                preview_lines += f"\n…и ещё {len(issues) - 5} файл(ов)"

            if not good_items:
                messagebox.showwarning(
                    "Невозможно запустить конвертацию",
                    f"Выбранные параметры не подходят для файлов в очереди:\n\n{preview_lines}",
                )
                return

            proceed = messagebox.askyesno(
                "Проверка перед запуском",
                f"Некоторые файлы ({len(issues)} шт.) не подходят под выбранный режим:\n\n"
                f"{preview_lines}\n\n"
                f"Пропустить их и сконвертировать остальные ({len(good_items)} шт.)?",
            )
            if not proceed:
                return
            for iss in issues:
                it = self._queue_mgr.get(iss.item_id)
                if it:
                    it.status = QueueItemStatus.ERROR
                    it.error_message = iss.message
                self.queue_panel.update_row_finished(
                    iss.item_id, False, False, 0, 0, iss.message
                )
            target_items = good_items

        # Prepare target items for run
        self.footer_panel.hide_banner()
        self._last_output_path = None
        self._queue_mgr.reset_for_run(target_items)
        for item in target_items:
            self.queue_panel.update_row_queued(item.item_id)

        self._set_busy(True)
        self.footer_panel.progress_bar.set(0.0)
        self.footer_panel.status_lbl.configure(text="Запуск конвертации...")
        self._taskbar.set_progress(self._hwnd(), 0.0)
        self._runner.reset_cancel()

        items_snapshot = [(it.item_id, it.input_path, it.media_info) for it in target_items]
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
        self.footer_panel.set_cancelling()
        self.footer_panel.status_lbl.configure(text="Остановка FFmpeg и очистка временных файлов...")
        threading.Thread(target=self._runner.cancel, daemon=True, name="ffmpeg-cancel").start()

    def _set_busy(self, busy: bool) -> None:
        self._is_converting = busy
        self.queue_panel.set_busy(busy)
        self.options_panel.set_busy(busy)
        self.footer_panel.set_busy(busy)
        if not busy:
            self.title(self.BASE_TITLE)
            self._sync_convert_button_text()

    # =========================================================================
    # THREAD-SAFE EVENT POLLING WITH BATCHED LOG FLUSHING
    # =========================================================================

    def _poll_events(self) -> None:
        if self._closing:
            return

        processed = 0
        pending_logs: list[str] = []
        try:
            while processed < 300:
                ev = self._event_queue.get_nowait()
                if isinstance(ev, _LogEvent):
                    pending_logs.append(ev.line)
                else:
                    if pending_logs:
                        self.footer_panel.append_log_lines(pending_logs)
                        pending_logs.clear()
                    self._handle_event(ev)
                processed += 1
        except queue.Empty:
            pass

        if pending_logs:
            self.footer_panel.append_log_lines(pending_logs)

        if not self._closing:
            self._poll_after_id = self.after(50, self._poll_events)

    def _handle_event(self, ev: Any) -> None:
        if isinstance(ev, _GpuEvent):
            cap = ev.cap
            if cap.available:
                codecs = "H.264 + HEVC" if cap.hevc_encoder else "H.264"
                self.gpu_badge.configure(
                    text=f"🟢 GPU: {cap.vendor_label}",
                    text_color=COLORS["success"],
                )
                self._gpu_tooltip.set_text(f"Доступно аппаратное ускорение: {cap.vendor_label} ({codecs})")
            else:
                self.gpu_badge.configure(
                    text="⚪ CPU (x264)",
                    text_color=COLORS["text_secondary"],
                )
                self._gpu_tooltip.set_text("Аппаратный кодировщик GPU не обнаружен — используется программный CPU")
            self.options_panel.set_gpu_capability(cap)

        elif isinstance(ev, _ProbeEvent):
            item = self._queue_mgr.get(ev.item_id)
            if item is None:
                return
            item.media_info = ev.media

            if ev.thumbnail is not None:
                self._store_thumbnail_lru(ev.item_id, ev.thumbnail)

            if item.status == QueueItemStatus.PENDING:
                self.queue_panel.update_row_probe(ev.item_id, ev.media)

            if self._selected_item_id == ev.item_id:
                self._refresh_selected_preview()
                self.options_panel.refresh_calculated_hints()

        elif isinstance(ev, _ScrubThumbEvent):
            if ev.item_id != self._selected_item_id or ev.thumbnail is None:
                return
            w, h = ev.thumbnail.size
            scale = min(180 / max(1, w), 104 / max(1, h))
            disp_size = (max(1, int(w * scale)), max(1, int(h * scale)))
            ctk_img = ctk.CTkImage(light_image=ev.thumbnail, dark_image=ev.thumbnail, size=disp_size)
            self._scrub_thumb = (ev.item_id, ev.seek_sec, ctk_img)
            self._refresh_selected_preview()

        elif isinstance(ev, _ItemStartedEvent):
            item = self._queue_mgr.get(ev.item_id)
            if item:
                item.status = QueueItemStatus.RUNNING
            self.queue_panel.update_row_running(ev.item_id)
            self._select_queue_item(ev.item_id)

        elif isinstance(ev, _ProgressEvent):
            p = ev.progress
            overall = min(1.0, max(0.0, ((ev.index - 1) + p.fraction) / max(1, ev.total)))
            self.footer_panel.progress_bar.set(overall)
            self._taskbar.set_progress(self._hwnd(), overall)

            pct_overall = int(round(overall * 100))
            pct_item = int(round(p.fraction * 100))
            self.title(f"[{pct_overall}%] {self.BASE_TITLE}")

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
            self.footer_panel.status_lbl.configure(text="  •  ".join(parts))
            self.queue_panel.update_row_running(p.item_id, pct=pct_item)

        elif isinstance(ev, _ItemFinishedEvent):
            res = ev.result
            item = self._queue_mgr.get(res.item_id)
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

            self.queue_panel.update_row_finished(
                item_id=res.item_id,
                success=res.success,
                cancelled=res.cancelled,
                in_bytes=res.input_size_bytes,
                out_bytes=res.output_size_bytes,
                error_msg=res.error_message,
                used_cpu_fallback=res.used_cpu_fallback,
            )

        elif isinstance(ev, _BatchFinishedEvent):
            self._set_busy(False)
            hwnd = self._hwnd()
            ok_results = [r for r in ev.results if r.success]
            err_results = [r for r in ev.results if not r.success and not r.cancelled]

            if ev.cancelled:
                self._taskbar.clear(hwnd)
                self.footer_panel.progress_bar.set(0.0)
                self.footer_panel.status_lbl.configure(text="Конвертация отменена. Незавершённые файлы удалены.")
                has_prev = bool(ok_results and ok_results[-1].output_path)
                if has_prev:
                    self._last_output_path = ok_results[-1].output_path
                self.footer_panel.show_banner(
                    f"⛔ Отменено пользователем (успешно до отмены: {len(ok_results)})",
                    kind="warning",
                    show_open_btn=has_prev,
                )
                return

            total_in = sum(r.input_size_bytes for r in ok_results)
            total_out = sum(r.output_size_bytes for r in ok_results)

            if ok_results and not err_results:
                self._taskbar.clear(hwnd)
                self.footer_panel.progress_bar.set(1.0)
                delta = format_size_delta(total_in, total_out)
                elapsed_s = f"{ev.elapsed_seconds:.1f} сек"
                if len(ok_results) == 1:
                    out_name = os.path.basename(ok_results[0].output_path or "")
                    banner_txt = f"✅ Готово: {out_name}  •  {delta}  •  {elapsed_s}"
                else:
                    banner_txt = f"✅ Готово ({len(ok_results)} файлов)  •  {delta}  •  {elapsed_s}"

                self.footer_panel.status_lbl.configure(text="Все задачи успешно завершены!")
                self.footer_panel.show_banner(banner_txt, kind="success", show_open_btn=True)
                self._play_finish_chime()
            elif ok_results and err_results:
                self._taskbar.set_state(hwnd, TBPF_ERROR)
                self.footer_panel.progress_bar.set(1.0)
                self.footer_panel.status_lbl.configure(
                    text=f"Завершено с ошибками: успешно {len(ok_results)}, ошибок {len(err_results)}."
                )
                self.footer_panel.show_banner(
                    f"⚠ Успешно: {len(ok_results)}, с ошибкой: {len(err_results)}. Подробности в «Лог».",
                    kind="warning",
                    show_open_btn=True,
                )
            else:
                self._taskbar.set_state(hwnd, TBPF_ERROR)
                self.footer_panel.progress_bar.set(0.0)
                err_msg = err_results[0].error_message if err_results else "Не удалось выполнить конвертацию."
                self.footer_panel.status_lbl.configure(text="Ошибка конвертации — подробности в журнале FFmpeg.")
                short_err = (err_msg or "").splitlines()[-1][:90] if err_msg else "Ошибка FFmpeg"
                self.footer_panel.show_banner(f"❌ {short_err}", kind="danger", show_open_btn=False)
                if not self.footer_panel.log_visible:
                    self.footer_panel.toggle_log_drawer()
                messagebox.showerror("Ошибка конвертации", err_msg or "Неизвестная ошибка FFmpeg")
                self._taskbar.clear(hwnd)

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
    # CLEAN SHUTDOWN (ZERO ORPHANS, ZERO LEAKS)
    # =========================================================================

    def _persist_settings(self) -> None:
        self.options_panel.sync_to_settings(self.settings)
        save_settings(self.settings)

    def _on_close(self) -> None:
        if self._is_converting:
            confirm = messagebox.askyesno(
                "Конвертация выполняется",
                "Сейчас идёт конвертация.\nОстановить процесс FFmpeg, удалить незавершённый файл и выйти?",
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

        self._taskbar.clear(self._hwnd())
        self._runner.cancel()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)

        self._probe_executor.shutdown(wait=False, cancel_futures=True)
        self._persist_settings()
        self.destroy()
