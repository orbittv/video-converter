from __future__ import annotations

from app.ui.main_window import VideoConverterWindow


def main() -> None:
    app = VideoConverterWindow()
    app.mainloop()


if __name__ == "__main__":
    main()
