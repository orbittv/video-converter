from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, Optional, TypeVar

T = TypeVar("T")

# Dual-mode (Light, Dark) color tuples for CustomTkinter
COLORS = {
    "bg_root": ("#F2F4F8", "#0F1219"),
    "bg_card": ("#FFFFFF", "#171C26"),
    "bg_subtle": ("#E9EEF5", "#1F2634"),
    "bg_row_hover": ("#DCE5F2", "#273145"),
    "bg_drop": ("#EEF3FF", "#161E31"),
    "bg_drop_active": ("#DCFCE7", "#112E24"),
    "border": ("#D5DCE6", "#283144"),
    "border_accent": ("#4F6EF7", "#5B7CFA"),
    "border_drop_active": ("#10B981", "#10B981"),

    "text_primary": ("#111827", "#F3F6FC"),
    "text_secondary": ("#526074", "#94A3B8"),
    "text_muted": ("#7C899E", "#64748B"),

    "accent": ("#4F6EF7", "#5B7CFA"),
    "accent_hover": ("#3D5AE0", "#4968E6"),
    "accent_soft": ("#E0E7FF", "#1E2A4A"),

    "success": ("#10B981", "#10B981"),
    "success_hover": ("#059669", "#059669"),
    "success_bg": ("#ECFDF5", "#0E2A22"),

    "danger": ("#EF4444", "#EF4444"),
    "danger_hover": ("#DC2626", "#DC2626"),
    "danger_bg": ("#FEF2F2", "#2C1418"),

    "warning": ("#D97706", "#FBBF24"),
    "warning_bg": ("#FFFBEB", "#2B2110"),

    "tooltip_bg": ("#1E293B", "#0B0E14"),
    "tooltip_fg": ("#F8FAFC", "#F1F5F9"),
}

FONT_FAMILY = "Segoe UI"
MONO_FONT = "Consolas"


@dataclass(frozen=True)
class ChoiceOption(Generic[T]):
    key: str
    label: str
    value: T


class ChoiceCatalog(Generic[T]):
    """Type-safe mapping between stable option keys, display labels, and domain values."""

    def __init__(self, options: list[ChoiceOption[T]], default_key: Optional[str] = None) -> None:
        self._options = options
        self._by_label = {opt.label: opt for opt in options}
        self._by_key = {opt.key: opt for opt in options}
        self._default = self._by_key[default_key] if default_key else options[0]

    @property
    def labels(self) -> list[str]:
        return [opt.label for opt in self._options]

    @property
    def default_label(self) -> str:
        return self._default.label

    def value_for_label(self, label: str) -> T:
        opt = self._by_label.get(label, self._default)
        return opt.value

    def label_for_key(self, key: str) -> str:
        return self._by_key.get(key, self._default).label

    def key_for_label(self, label: str) -> str:
        return self._by_label.get(label, self._default).key
