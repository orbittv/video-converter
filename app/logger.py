from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from .settings import get_settings_path

_LOGGER_INITIALIZED = False


def get_logger(name: str = "ffmpeg_studio") -> logging.Logger:
    global _LOGGER_INITIALIZED
    root = logging.getLogger("ffmpeg_studio")
    if not _LOGGER_INITIALIZED:
        root.setLevel(logging.INFO)
        try:
            log_path = get_settings_path().parent / "app.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                log_path,
                maxBytes=1_000_000,
                backupCount=2,
                encoding="utf-8",
            )
            handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            )
            root.addHandler(handler)
        except OSError:
            root.addHandler(logging.NullHandler())
        _LOGGER_INITIALIZED = True

    return logging.getLogger(name)
