from __future__ import annotations

import sys

from app.ui.main_window import VideoConverterWindow


def main() -> None:
    app = VideoConverterWindow()
    if "--self-test" in sys.argv:
        # Automated smoke check for frozen PyInstaller EXE verification
        app.after(350, app._on_close)
    app.mainloop()


if __name__ == "__main__":
    main()
