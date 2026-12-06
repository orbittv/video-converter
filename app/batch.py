from __future__ import annotations

import os
import uuid
from typing import Iterable, Optional

from .models import (
    ConversionOptions,
    PreflightIssue,
    QueueItem,
    QueueItemStatus,
)
from .presets import validate_options_for_media
from .utils import normalize_path


class BatchQueueManager:
    """GUI-independent state manager and preflight validator for the conversion queue."""

    def __init__(self) -> None:
        self._items: list[QueueItem] = []
        self._by_id: dict[str, QueueItem] = {}

    @property
    def items(self) -> list[QueueItem]:
        return self._items

    def __len__(self) -> int:
        return len(self._items)

    def get(self, item_id: str) -> Optional[QueueItem]:
        return self._by_id.get(item_id)

    def add_files(self, paths: Iterable[str]) -> list[QueueItem]:
        existing = {normalize_path(it.input_path) for it in self._items}
        added: list[QueueItem] = []
        for p in paths:
            if not os.path.isfile(p):
                continue
            norm = normalize_path(p)
            if norm in existing:
                continue
            existing.add(norm)
            item = QueueItem(item_id=uuid.uuid4().hex[:10], input_path=p)
            self._items.append(item)
            self._by_id[item.item_id] = item
            added.append(item)
        return added

    def remove(self, item_id: str) -> Optional[QueueItem]:
        item = self._by_id.pop(item_id, None)
        if item is not None:
            self._items = [it for it in self._items if it.item_id != item_id]
        return item

    def clear(self) -> None:
        self._items.clear()
        self._by_id.clear()

    def completed_items(self) -> list[QueueItem]:
        return [it for it in self._items if it.status == QueueItemStatus.DONE]

    def unfinished_items(self) -> list[QueueItem]:
        return [it for it in self._items if it.status != QueueItemStatus.DONE]

    @staticmethod
    def reset_for_run(items: Iterable[QueueItem]) -> None:
        for it in items:
            it.status = QueueItemStatus.PENDING
            it.output_path = None
            it.output_size_bytes = 0
            it.error_message = None
            it.progress = 0.0

    @staticmethod
    def preflight_check(
        items: Iterable[QueueItem],
        options: ConversionOptions,
    ) -> list[PreflightIssue]:
        """Validate all candidate items upfront before starting batch execution."""
        issues: list[PreflightIssue] = []
        for item in items:
            fname = os.path.basename(item.input_path)
            if not os.path.isfile(item.input_path):
                issues.append(
                    PreflightIssue(
                        item_id=item.item_id,
                        filename=fname,
                        message="Файл не найден на диске",
                        fatal=True,
                    )
                )
                continue

            if item.media_info is not None:
                if item.media_info.error:
                    issues.append(
                        PreflightIssue(
                            item_id=item.item_id,
                            filename=fname,
                            message=item.media_info.error,
                            fatal=True,
                        )
                    )
                    continue
                try:
                    validate_options_for_media(item.media_info, options)
                except ValueError as exc:
                    issues.append(
                        PreflightIssue(
                            item_id=item.item_id,
                            filename=fname,
                            message=str(exc),
                            fatal=True,
                        )
                    )
        return issues
