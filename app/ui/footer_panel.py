from __future__ import annotations

from typing import Any, Callable

import customtkinter as ctk

from .theme import COLORS, FONT_FAMILY, MONO_FONT
from .widgets import Tooltip


def _plural_files_ru(n: int) -> str:
    rem100 = n % 100
    rem10 = n % 10
    if 11 <= rem100 <= 19:
        return f"{n} файлов"
    if rem10 == 1:
        return f"{n} файл"
    if 2 <= rem10 <= 4:
        return f"{n} файла"
    return f"{n} файлов"


class FooterPanel(ctk.CTkFrame):
    """Bottom dock: Result banner, Progress bar, dynamic Convert/Cancel bar, and batched FFmpeg Log."""

    MAX_LOG_DISPLAY_LINES = 500

    def __init__(
        self,
        master: Any,
        on_start: Callable[[], None],
        on_cancel: Callable[[], None],
        on_open_result: Callable[[], None],
        on_copy_log_feedback: Callable[[str], None],
    ) -> None:
        super().__init__(
            master,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=0,
        )
        self._on_start = on_start
        self._on_cancel = on_cancel
        self._on_open_result = on_open_result
        self._on_copy_log_feedback = on_copy_log_feedback

        self._log_visible = False
        self._log_lines_count = 0

        self.grid_columnconfigure(0, weight=1)
        self._build_widgets()

    def _build_widgets(self) -> None:
        # 1. Result Banner (hidden until batch completes)
        self.result_banner = ctk.CTkFrame(self, fg_color=COLORS["success_bg"], corner_radius=10)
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
            width=142,
            height=28,
            corner_radius=8,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            command=self._on_open_result,
        )
        self.btn_open_result.grid(row=0, column=1, padx=(8, 10), pady=6)

        # 2. Progress bar + telemetry status
        prog_box = ctk.CTkFrame(self, fg_color="transparent")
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

        # 3. Primary Action Bar ("Конверт" swaps cleanly with "Отмена" when active)
        self.action_bar = ctk.CTkFrame(self, fg_color="transparent")
        self.action_bar.grid(row=2, column=0, sticky="ew", padx=18, pady=(6, 12))
        self.action_bar.grid_columnconfigure(0, weight=1)

        self.btn_convert = ctk.CTkButton(
            self.action_bar,
            text="▶  Конверт",
            height=44,
            corner_radius=12,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=15, weight="bold"),
            command=self._on_start,
        )
        self.btn_convert.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        Tooltip(self.btn_convert, "Запустить конвертацию (Ctrl+Enter)")

        self.btn_cancel = ctk.CTkButton(
            self.action_bar,
            text="⏹  Отмена",
            width=140,
            height=44,
            corner_radius=12,
            fg_color=COLORS["danger"],
            hover_color=COLORS["danger_hover"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            command=self._on_cancel,
        )
        Tooltip(self.btn_cancel, "Остановить FFmpeg и удалить незавершённый файл (Esc)")
        # Hidden when idle for a cleaner layout!

        self.btn_toggle_log = ctk.CTkButton(
            self.action_bar,
            text="📋 Лог ▾",
            width=100,
            height=44,
            corner_radius=12,
            fg_color=COLORS["bg_subtle"],
            hover_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            command=self.toggle_log_drawer,
        )
        self.btn_toggle_log.grid(row=0, column=2)

        # 4. Collapsible Log Drawer
        self.log_frame = ctk.CTkFrame(self, fg_color=COLORS["bg_subtle"], corner_radius=10)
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
            command=self.clear_log,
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

    @property
    def log_visible(self) -> bool:
        return self._log_visible

    def update_convert_label(self, total_count: int, unfinished_count: int, target_ext: str) -> None:
        ext_up = target_ext.upper().lstrip(".")
        if total_count == 0:
            self.btn_convert.configure(text=f"▶  Конверт (в .{ext_up})")
        elif 0 < unfinished_count < total_count:
            self.btn_convert.configure(
                text=f"▶  Доконвертировать ({unfinished_count} из {total_count} → .{ext_up})"
            )
        else:
            self.btn_convert.configure(
                text=f"▶  Конверт ({_plural_files_ru(total_count)} → .{ext_up})"
            )

    def set_busy(self, busy: bool) -> None:
        if busy:
            self.btn_convert.configure(state="disabled")
            self.btn_cancel.configure(state="normal", text="⏹  Отмена")
            self.btn_cancel.grid(row=0, column=1, padx=(0, 10))
        else:
            self.btn_cancel.grid_forget()
            self.btn_convert.configure(state="normal")

    def set_cancelling(self) -> None:
        self.btn_cancel.configure(state="disabled", text="Остановка...")

    def hide_banner(self) -> None:
        self.result_banner.grid_forget()

    def show_banner(self, text: str, kind: str = "success", show_open_btn: bool = True) -> None:
        bg_map = {
            "success": COLORS["success_bg"],
            "warning": COLORS["warning_bg"],
            "danger": COLORS["danger_bg"],
        }
        self.result_banner.configure(fg_color=bg_map.get(kind, COLORS["success_bg"]))
        self.result_lbl.configure(text=text)
        if show_open_btn:
            self.btn_open_result.grid(row=0, column=1, padx=(8, 10), pady=6)
        else:
            self.btn_open_result.grid_forget()
        self.result_banner.grid(row=0, column=0, sticky="ew", padx=18, pady=(10, 0))

    def toggle_log_drawer(self) -> None:
        self._log_visible = not self._log_visible
        if self._log_visible:
            self.log_frame.grid(row=3, column=0, sticky="ew", padx=18, pady=(0, 12))
            self.btn_toggle_log.configure(text="📋 Лог ▴")
        else:
            self.log_frame.grid_forget()
            self.btn_toggle_log.configure(text="📋 Лог ▾")

    def append_log_lines(self, lines: list[str]) -> None:
        if not lines:
            return
        self.log_textbox.configure(state="normal")
        overflow = (self._log_lines_count + len(lines)) - self.MAX_LOG_DISPLAY_LINES
        if overflow > 0:
            drop_n = max(overflow, 60)
            self.log_textbox.delete("1.0", f"{drop_n + 1}.0")
            self._log_lines_count = max(0, self._log_lines_count - drop_n)
        self.log_textbox.insert("end", "\n".join(lines) + "\n")
        self.log_textbox.see("end")
        self.log_textbox.configure(state="disabled")
        self._log_lines_count += len(lines)

    def _copy_log(self) -> None:
        content = self.log_textbox.get("1.0", "end").strip()
        if content:
            self.clipboard_clear()
            self.clipboard_append(content)
            self._on_copy_log_feedback("Лог FFmpeg скопирован в буфер обмена.")

    def clear_log(self) -> None:
        self.log_textbox.configure(state="normal")
        self.log_textbox.delete("1.0", "end")
        self.log_textbox.configure(state="disabled")
        self._log_lines_count = 0
