from __future__ import annotations

import os
import tkinter as tk
from pathlib import Path
from typing import Callable, Optional, Union

import customtkinter as ctk
from PIL import Image, ImageDraw

from .theme import COLORS, FONT_FAMILY


class Tooltip:
    """Lightweight delayed hover tooltip with clean Toplevel lifecycle (zero window leaks)."""

    def __init__(
        self,
        widget: tk.Widget,
        text: Union[str, Callable[[], str]],
        delay_ms: int = 450,
    ) -> None:
        self._widget = widget
        self._text_source = text
        self._delay_ms = delay_ms
        self._after_id: Optional[str] = None
        self._tip_win: Optional[tk.Toplevel] = None

        widget.bind("<Enter>", self._on_enter, add="+")
        widget.bind("<Leave>", self._on_leave, add="+")
        widget.bind("<ButtonPress>", self._on_leave, add="+")
        widget.bind("<Destroy>", self._on_destroy, add="+")

    def set_text(self, text: Union[str, Callable[[], str]]) -> None:
        self._text_source = text

    def _resolve_text(self) -> str:
        return self._text_source() if callable(self._text_source) else str(self._text_source)

    def _on_enter(self, _event: tk.Event) -> None:
        self._cancel_timer()
        self._after_id = self._widget.after(self._delay_ms, self._show)

    def _on_leave(self, _event: Optional[tk.Event] = None) -> None:
        self._cancel_timer()
        self._hide()

    def _on_destroy(self, _event: Optional[tk.Event] = None) -> None:
        self._cancel_timer()
        self._hide()

    def _cancel_timer(self) -> None:
        if self._after_id is not None:
            try:
                self._widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self) -> None:
        self._after_id = None
        txt = self._resolve_text().strip()
        if not txt or not self._widget.winfo_exists():
            return

        self._hide()
        try:
            x = self._widget.winfo_rootx() + 14
            y = self._widget.winfo_rooty() + self._widget.winfo_height() + 6

            win = tk.Toplevel(self._widget)
            win.wm_overrideredirect(True)
            win.wm_geometry(f"+{x}+{y}")
            try:
                win.attributes("-topmost", True)
            except Exception:
                pass

            is_dark = ctk.get_appearance_mode().lower() == "dark"
            bg = COLORS["tooltip_bg"][1 if is_dark else 0]
            fg = COLORS["tooltip_fg"][1 if is_dark else 0]

            lbl = tk.Label(
                win,
                text=txt,
                justify="left",
                bg=bg,
                fg=fg,
                relief="solid",
                borderwidth=1,
                padx=8,
                pady=4,
                font=(FONT_FAMILY, 9),
                wraplength=480,
            )
            lbl.pack()
            self._tip_win = win
        except Exception:
            self._hide()

    def _hide(self) -> None:
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except Exception:
                pass
            self._tip_win = None


def generate_app_icon_image(size: int = 256) -> Image.Image:
    """Render a crisp studio icon (indigo badge + emerald play/bolt mark) with Pillow."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = int(size * 0.06)
    radius = int(size * 0.24)
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        fill=(24, 32, 54, 255),
        outline=(91, 124, 250, 255),
        width=max(2, size // 32),
    )

    # Inner subtle accent ring
    inner = int(size * 0.14)
    draw.rounded_rectangle(
        [inner, inner, size - inner, size - inner],
        radius=int(radius * 0.72),
        fill=(31, 43, 72, 255),
    )

    # Emerald play triangle
    cx, cy = size * 0.48, size * 0.50
    r = size * 0.23
    tri = [
        (cx - r * 0.65, cy - r * 0.85),
        (cx - r * 0.65, cy + r * 0.85),
        (cx + r * 0.95, cy),
    ]
    draw.polygon(tri, fill=(16, 185, 129, 255))

    # Small golden lightning spark at top-right
    bx, by = size * 0.70, size * 0.27
    s = size * 0.11
    bolt = [
        (bx + s * 0.25, by - s * 0.9),
        (bx - s * 0.45, by + s * 0.05),
        (bx + s * 0.05, by + s * 0.05),
        (bx - s * 0.25, by + s * 0.95),
        (bx + s * 0.55, by - s * 0.10),
        (bx + s * 0.05, by - s * 0.10),
    ]
    draw.polygon(bolt, fill=(251, 191, 36, 255))
    return img


def ensure_app_icon_ico(target_path: Union[str, Path]) -> Optional[str]:
    """Create a multi-size Windows .ico file if missing and return its path."""
    p = Path(target_path)
    try:
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            img = generate_app_icon_image(256)
            img.save(
                str(p),
                format="ICO",
                sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
            )
        return str(p) if os.path.isfile(p) else None
    except Exception:
        return None
