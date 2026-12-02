"""GUI entry point (``lokingual-gui``)."""
from __future__ import annotations

import sys

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from ..core.config import Config
from .icons import app_icon
from .main_window import MainWindow
from .theme import apply_theme


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Lokingual")
    app.setOrganizationName("Lokingual")
    QGuiApplication.setDesktopFileName("lokingual")
    app.setWindowIcon(app_icon())
    cfg = Config()
    apply_theme(app, cfg.get("theme", "system"))
    window = MainWindow(cfg)
    window.show()
    code = app.exec()
    # The event loop may also end without a close event (app.quit(), session logout): never let a running
    # worker thread be destroyed with the window – wait for it.
    window.shutdown()
    return code


if __name__ == "__main__":
    sys.exit(main())
