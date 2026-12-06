from __future__ import annotations

import os
import tkinter as tk
from typing import Any, Callable, Optional

import customtkinter as ctk

from ..models import MediaInfo, QueueItem, QueueItemStatus
from ..utils import (
    format_duration,
    format_size,
    format_size_delta,
    open_file_default_app,
    truncate_middle,
)
from .theme import COLORS, FONT_FAMILY
from .widgets import Tooltip


class QueuePanel(ctk.CTkFrame):
    """Left-column panel: interactive Drop Zone, Preview Card, and Queue List."""

    def __init__(
        self,
        master: Any,
        has_dnd: bool,
        on_choose_files: Callable[[], None],
        on_choose_folder: Callable[[], None],
        on_clear_queue: Callable[[], None],
        on_select_item: Callable[[str], None],
        on_remove_item: Callable[[str], None],
        on_open_item_output: Callable[[str], None],
        on_copy_path: Callable[[str], None],
    ) -> None:
        super().__init__(master, fg_color="transparent")
        self._has_dnd = has_dnd
        self._on_choose_files = on_choose_files
        self._on_choose_folder = on_choose_folder
        self._on_clear_queue = on_clear_queue
        self._on_select_item = on_select_item
        self._on_remove_item = on_remove_item
        self._on_open_item_output = on_open_item_output
        self._on_copy_path = on_copy_path

        self._rows: dict[str, dict[str, Any]] = {}
        self._selected_id: Optional[str] = None
        self._busy = False
        self._max_name_chars = 36

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        self._default_dnd_hint = (
            "или перетащите файлы / папку прямо в окно (Drag & Drop)"
            if has_dnd
            else "можно выбрать один или сразу несколько файлов в очередь"
        )

        self._build_drop_card()
        self._build_preview_card()
        self._build_queue_card()

        self.bind("<Configure>", self._on_resize, add="+")

    def _build_drop_card(self) -> None:
        self.drop_card = ctk.CTkFrame(
            self,
            fg_color=COLORS["bg_drop"],
            border_width=2,
            border_color=COLORS["border_accent"],
            corner_radius=14,
        )
        self.drop_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.drop_card.grid_columnconfigure(0, weight=1)

        btn_row = ctk.CTkFrame(self.drop_card, fg_color="transparent")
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
            command=self._on_choose_files,
        )
        self.btn_select_video.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        Tooltip(self.btn_select_video, "Добавить видео- или аудиофайлы (Ctrl+O)")

        self.btn_add_folder = ctk.CTkButton(
            btn_row,
            text="+ Папка",
            width=86,
            height=38,
            corner_radius=10,
            fg_color=COLORS["bg_card"],
            hover_color=COLORS["bg_subtle"],
            border_width=1,
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            command=self._on_choose_folder,
        )
        self.btn_add_folder.grid(row=0, column=1)
        Tooltip(self.btn_add_folder, "Добавить все медиафайлы из выбранной папки")

        self.lbl_dnd_hint = ctk.CTkLabel(
            self.drop_card,
            text=self._default_dnd_hint,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLORS["text_secondary"],
        )
        self.lbl_dnd_hint.grid(row=1, column=0, padx=14, pady=(0, 10))

    def _build_preview_card(self) -> None:
        preview_card = ctk.CTkFrame(
            self,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=14,
        )
        preview_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        preview_card.grid_columnconfigure(1, weight=1)

        thumb_wrap = ctk.CTkFrame(preview_card, fg_color="transparent")
        thumb_wrap.grid(row=0, column=0, padx=12, pady=12, sticky="w")

        self.thumb_label = ctk.CTkLabel(
            thumb_wrap,
            text="🎬\nПревью",
            width=184,
            height=108,
            corner_radius=10,
            fg_color=COLORS["bg_subtle"],
            text_color=COLORS["text_muted"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
        )
        self.thumb_label.pack()

        self.lbl_scrub_badge = ctk.CTkLabel(
            thumb_wrap,
            text="",
            fg_color=COLORS["accent"],
            text_color="#FFFFFF",
            corner_radius=6,
            padx=6,
            pady=1,
            font=ctk.CTkFont(family=FONT_FAMILY, size=10, weight="bold"),
        )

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
        self._preview_tooltip = Tooltip(self.meta_title, "")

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

    def _build_queue_card(self) -> None:
        queue_card = ctk.CTkFrame(
            self,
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
            command=self._on_clear_queue,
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

    def _on_resize(self, event: tk.Event) -> None:
        if event.widget is not self:
            return
        new_max = max(28, min(90, int((event.width - 115) / 7.2)))
        if abs(new_max - self._max_name_chars) >= 4:
            self._max_name_chars = new_max
            for row in self._rows.values():
                full_name = os.path.basename(row["input_path"])
                row["name_lbl"].configure(text=truncate_middle(full_name, self._max_name_chars))

    def set_drag_active(self, active: bool) -> None:
        if self._busy:
            return
        if active:
            self.drop_card.configure(
                fg_color=COLORS["bg_drop_active"],
                border_color=COLORS["border_drop_active"],
            )
            self.lbl_dnd_hint.configure(
                text="✨ Отпустите файлы или папку, чтобы добавить в очередь",
                text_color=COLORS["success"],
            )
        else:
            self.drop_card.configure(
                fg_color=COLORS["bg_drop"],
                border_color=COLORS["border_accent"],
            )
            self.lbl_dnd_hint.configure(
                text=self._default_dnd_hint,
                text_color=COLORS["text_secondary"],
            )

    def add_row(self, item: QueueItem) -> None:
        self.queue_empty_lbl.grid_forget()
        row_idx = len(self._rows)
        row_frame = ctk.CTkFrame(
            self.queue_scroll,
            fg_color=COLORS["bg_subtle"],
            corner_radius=10,
            border_width=1,
            border_color=COLORS["bg_subtle"],
            cursor="hand2",
        )
        row_frame.grid(row=row_idx, column=0, sticky="ew", pady=(0, 6))
        row_frame.grid_columnconfigure(0, weight=1)

        filename = os.path.basename(item.input_path)
        name_lbl = ctk.CTkLabel(
            row_frame,
            text=truncate_middle(filename, self._max_name_chars),
            anchor="w",
            cursor="hand2",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        )
        name_lbl.grid(row=0, column=0, padx=(10, 6), pady=(6, 0), sticky="ew")

        status_lbl = ctk.CTkLabel(
            row_frame,
            text="⏳ Анализ...",
            anchor="w",
            cursor="hand2",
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
            command=lambda iid=item.item_id: self._on_open_item_output(iid),
        )
        Tooltip(open_btn, "Показать готовый файл в Проводнике")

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
            command=lambda iid=item.item_id: self._on_remove_item(iid),
        )
        remove_btn.grid(row=0, column=2, rowspan=2, padx=(2, 6), pady=6)
        Tooltip(remove_btn, "Удалить из очереди (Delete)")

        Tooltip(name_lbl, f"{item.input_path}\n(Двойной клик — открыть плеер, ПКМ — меню)")

        for w in (row_frame, name_lbl, status_lbl):
            w.bind("<Button-1>", lambda _e, iid=item.item_id: self._on_select_item(iid))
            w.bind("<Double-Button-1>", lambda _e, iid=item.item_id: self._handle_double_click(iid))
            w.bind("<Button-3>", lambda e, iid=item.item_id: self._show_context_menu(e, iid))
            w.bind("<Enter>", lambda _e, iid=item.item_id: self._on_row_hover(iid, True), add="+")
            w.bind("<Leave>", lambda _e, iid=item.item_id: self._on_row_hover(iid, False), add="+")

        self._rows[item.item_id] = {
            "frame": row_frame,
            "name_lbl": name_lbl,
            "status_lbl": status_lbl,
            "open_btn": open_btn,
            "remove_btn": remove_btn,
            "input_path": item.input_path,
            "item_ref": item,
        }

    def _on_row_hover(self, item_id: str, hovered: bool) -> None:
        row = self._rows.get(item_id)
        if not row:
            return
        row["frame"].configure(fg_color=COLORS["bg_row_hover"] if hovered else COLORS["bg_subtle"])

    def _handle_double_click(self, item_id: str) -> None:
        row = self._rows.get(item_id)
        if not row:
            return
        item: QueueItem = row["item_ref"]
        target = item.output_path if (item.status == QueueItemStatus.DONE and item.output_path) else item.input_path
        open_file_default_app(target)

    def _show_context_menu(self, event: tk.Event, item_id: str) -> None:
        row = self._rows.get(item_id)
        if not row:
            return
        self._on_select_item(item_id)
        item: QueueItem = row["item_ref"]

        menu = tk.Menu(self, tearoff=0)
        menu.add_command(
            label="▶ Открыть исходный файл",
            command=lambda: open_file_default_app(item.input_path),
        )
        if item.output_path and os.path.exists(item.output_path):
            menu.add_command(
                label="▶ Воспроизвести результат",
                command=lambda p=item.output_path: open_file_default_app(p),
            )
            menu.add_command(
                label="📂 Показать результат в папке",
                command=lambda: self._on_open_item_output(item_id),
            )
        menu.add_separator()
        menu.add_command(
            label="📋 Скопировать путь исходника",
            command=lambda: self._on_copy_path(item.input_path),
        )
        if not self._busy:
            menu.add_command(
                label="🗑 Удалить из очереди",
                command=lambda: self._on_remove_item(item_id),
            )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def set_selected(self, item_id: Optional[str]) -> None:
        self._selected_id = item_id
        for iid, row in self._rows.items():
            is_sel = iid == item_id
            row["frame"].configure(
                border_color=COLORS["border_accent"] if is_sel else COLORS["bg_subtle"],
                border_width=2 if is_sel else 1,
            )

    def remove_row(self, item_id: str, remaining_items: list[QueueItem]) -> None:
        row = self._rows.pop(item_id, None)
        if row:
            row["frame"].destroy()
        for idx, it in enumerate(remaining_items):
            if it.item_id in self._rows:
                self._rows[it.item_id]["frame"].grid(row=idx, column=0, sticky="ew", pady=(0, 6))
        if not remaining_items:
            self.queue_empty_lbl.grid(row=0, column=0, pady=36)
        self.update_header_count(len(remaining_items))

    def clear_all_rows(self) -> None:
        for row in self._rows.values():
            row["frame"].destroy()
        self._rows.clear()
        self._selected_id = None
        self.queue_empty_lbl.grid(row=0, column=0, pady=36)
        self.update_header_count(0)

    def update_header_count(self, count: int) -> None:
        self.queue_header_lbl.configure(text=f"Очередь файлов ({count})")

    def update_row_probe(self, item_id: str, media: MediaInfo) -> None:
        row = self._rows.get(item_id)
        if not row:
            return
        if media.error:
            row["status_lbl"].configure(text=f"⚠ {media.error}", text_color=COLORS["warning"])
        else:
            chip = f"{media.resolution_str} • {format_duration(media.duration)} • {format_size(media.size_bytes)}"
            row["status_lbl"].configure(text=chip, text_color=COLORS["text_secondary"])

    def update_row_queued(self, item_id: str) -> None:
        row = self._rows.get(item_id)
        if row:
            row["status_lbl"].configure(text="⏳ В очереди", text_color=COLORS["text_secondary"])
            row["open_btn"].grid_forget()

    def update_row_running(self, item_id: str, pct: Optional[int] = None) -> None:
        row = self._rows.get(item_id)
        if row:
            txt = "🔄 Запуск..." if pct is None else f"🔄 {pct}%"
            row["status_lbl"].configure(text=txt, text_color=COLORS["accent"])

    def update_row_finished(
        self,
        item_id: str,
        success: bool,
        cancelled: bool,
        in_bytes: int,
        out_bytes: int,
        error_msg: Optional[str],
        used_cpu_fallback: bool = False,
    ) -> None:
        row = self._rows.get(item_id)
        if not row:
            return
        if success:
            delta = format_size_delta(in_bytes, out_bytes)
            fb = " (CPU)" if used_cpu_fallback else ""
            row["status_lbl"].configure(text=f"✅ {delta}{fb}", text_color=COLORS["success"])
            row["open_btn"].grid(row=0, column=1, rowspan=2, padx=(4, 2), pady=6)
        elif cancelled:
            row["status_lbl"].configure(text="⛔ Отменено", text_color=COLORS["warning"])
        else:
            first_err = (error_msg or "Ошибка").splitlines()[0][:52]
            row["status_lbl"].configure(text=f"❌ {first_err}", text_color=COLORS["danger"])

    def refresh_preview(
        self,
        item: Optional[QueueItem],
        thumb: Optional[ctk.CTkImage],
        scrub_sec: Optional[float] = None,
    ) -> None:
        if item is None:
            self.thumb_label.configure(image=None, text="🎬\nПревью")
            self.lbl_scrub_badge.place_forget()
            self.meta_title.configure(text="Файл не выбран")
            self._preview_tooltip.set_text("")
            self.meta_line1.configure(text="Добавьте видео — здесь появятся кодеки,")
            self.meta_line2.configure(text="разрешение, FPS, длительность и вес.")
            self.meta_line3.configure(text="")
            return

        fname = os.path.basename(item.input_path)
        self.meta_title.configure(text=truncate_middle(fname, max(28, self._max_name_chars - 4)))
        self._preview_tooltip.set_text(item.input_path)

        if thumb is not None:
            self.thumb_label.configure(image=thumb, text="")
        else:
            no_vid = item.media_info and not item.media_info.has_video
            self.thumb_label.configure(image=None, text="🎵\nАудио" if no_vid else "⏳\nПревью...")

        if scrub_sec is not None and thumb is not None:
            self.lbl_scrub_badge.configure(text=f"📍 {format_duration(scrub_sec)}")
            self.lbl_scrub_badge.place(relx=0.04, rely=0.06)
        else:
            self.lbl_scrub_badge.place_forget()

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

        rot_tag = f" ↻{info.rotation}°" if info.rotation else ""
        self.meta_line1.configure(
            text=f"{info.resolution_str}{rot_tag}  •  {info.fps_str}  •  {format_duration(info.duration)}"
        )
        v_str = info.video_codec.upper() if info.video_codec else "нет видео"
        a_str = info.audio_codec.upper() if info.audio_codec else "без звука"
        self.meta_line2.configure(text=f"Кодеки: {v_str} / {a_str}")

        br_str = f"  •  {info.bitrate // 1000} кбит/с" if info.bitrate > 0 else ""
        self.meta_line3.configure(text=f"Вес: {format_size(info.size_bytes)}{br_str}")

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.btn_select_video.configure(state=state)
        self.btn_add_folder.configure(state=state)
        self.btn_clear_queue.configure(state=state)
        for row in self._rows.values():
            row["remove_btn"].configure(state=state)
