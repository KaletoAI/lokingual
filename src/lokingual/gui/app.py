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
    # before the QApplication exists: Qt registers the app id with the desktop portal on start-up,
    # setting it later registers a second time ("Connection already associated with an application ID")
    QGuiApplication.setDesktopFileName("lokingual")
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Lokingual")
    app.setOrganizationName("Lokingual")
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
