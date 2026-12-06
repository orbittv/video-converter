from __future__ import annotations

from pathlib import Path

import PyInstaller.__main__

from app.ui.widgets import ensure_app_icon_ico


def build() -> None:
    root = Path(__file__).resolve().parent
    build_dir = root / "build"
    dist_dir = root / "dist"
    icon_path = ensure_app_icon_ico(build_dir / "app_icon.ico")

    args = [
        str(root / "converter.py"),
        "--name=FFmpegStudio",
        "--onefile",
        "--noconsole",
        "--clean",
        "--noconfirm",
        f"--distpath={dist_dir}",
        f"--workpath={build_dir / 'pyinstaller'}",
        f"--specpath={build_dir}",
        "--collect-all=customtkinter",
        "--collect-all=tkinterdnd2",
    ]
    if icon_path:
        args.append(f"--icon={icon_path}")

    PyInstaller.__main__.run(args)
    exe_path = dist_dir / "FFmpegStudio.exe"
    print(f"\n[OK] Сборка завершена: {exe_path}")


if __name__ == "__main__":
    build()
