from __future__ import annotations

from pathlib import Path

import pytest

from app.settings import AppSettings, load_settings, save_settings
from app.utils import (
    build_unique_output_path,
    check_directory_writable,
    format_duration,
    format_eta,
    format_size,
    format_size_delta,
    normalize_path,
    parse_dnd_files,
    parse_timecode,
)


def test_unique_output_path_different_extension(tmp_path: Path) -> None:
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"data")
    out = build_unique_output_path(src, "mkv")
    assert Path(out) == tmp_path / "clip.mkv"


def test_unique_output_path_never_overwrites_input_even_with_converted_suffix(tmp_path: Path) -> None:
    # Critical regression test: input already named *_converted.mp4 -> must NOT return itself!
    src = tmp_path / "video_converted.mp4"
    src.write_bytes(b"original")
    out = build_unique_output_path(src, "mp4")
    assert normalize_path(out) != normalize_path(src)
    assert Path(out).name == "video_converted_2.mp4"


def test_unique_output_path_increments_on_existing_files(tmp_path: Path) -> None:
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"1")
    (tmp_path / "movie_converted.mp4").write_bytes(b"2")
    (tmp_path / "movie_converted_2.mp4").write_bytes(b"3")

    out = build_unique_output_path(src, "mp4")
    assert Path(out).name == "movie_converted_3.mp4"


def test_unique_output_path_respects_reserved_batch_paths(tmp_path: Path) -> None:
    d1 = tmp_path / "a"
    d2 = tmp_path / "b"
    out_dir = tmp_path / "out"
    d1.mkdir()
    d2.mkdir()
    out_dir.mkdir()
    f1 = d1 / "same.mp4"
    f2 = d2 / "same.mp4"
    f1.write_bytes(b"1")
    f2.write_bytes(b"2")

    reserved: set[str] = set()
    p1 = build_unique_output_path(f1, "mkv", output_dir=out_dir, reserved_paths=reserved)
    reserved.add(p1)
    p2 = build_unique_output_path(f2, "mkv", output_dir=out_dir, reserved_paths=reserved)

    assert normalize_path(p1) != normalize_path(p2)
    assert Path(p1).name == "same.mkv"
    assert Path(p2).name == "same_converted.mkv"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", None),
        ("   ", None),
        ("45", 45.0),
        ("12.5", 12.5),
        ("12,5", 12.5),
        ("01:30", 90.0),
        ("01:02:03.5", 3723.5),
    ],
)
def test_parse_timecode_valid(raw: str, expected: float | None) -> None:
    assert parse_timecode(raw) == expected


@pytest.mark.parametrize("bad", ["-5", "01:75", "1:2:3:4", "abc", "00:60"])
def test_parse_timecode_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_timecode(bad)


def test_parse_dnd_files_with_spaces_and_cyrillic() -> None:
    payload = "{C:/Видео клипы/мой файл 🎬.mp4} C:/simple.mkv {D:/a b/c.mov}"
    parsed = parse_dnd_files(payload)
    assert parsed == [
        "C:/Видео клипы/мой файл 🎬.mp4",
        "C:/simple.mkv",
        "D:/a b/c.mov",
    ]


def test_formatting_helpers() -> None:
    assert format_duration(0) == "00:00"
    assert format_duration(65) == "01:05"
    assert format_duration(3661) == "1:01:01"
    assert format_size(512) == "512 Б"
    assert format_size(2048) == "2.0 КБ"
    assert "(-50%)" in format_size_delta(1000, 500)
    assert format_eta(None) == "расчёт..."
    assert format_eta(12) == "~12 сек"


def test_directory_writable_and_settings_roundtrip(tmp_path: Path) -> None:
    ok, err = check_directory_writable(tmp_path)
    assert ok and err is None

    cfg_path = tmp_path / "settings.json"
    saved = AppSettings(appearance_mode="light", default_format="mkv", use_gpu=False)
    save_settings(saved, cfg_path)
    loaded = load_settings(cfg_path)
    assert loaded == saved

    # Corrupted JSON falls back cleanly to defaults
    cfg_path.write_text("{broken json", encoding="utf-8")
    fallback = load_settings(cfg_path)
    assert fallback == AppSettings()
