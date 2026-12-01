"""GUI entry point (``lokingual-gui``)."""
from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from ..core.config import Config
from .main_window import MainWindow


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Lokingual")
    app.setOrganizationName("Lokingual")
    window = MainWindow(Config())
    window.show()
    code = app.exec()
    # The event loop may also end without a close event (app.quit(), session logout): never let a running
    # worker thread be destroyed with the window – wait for it.
    window.shutdown()
    return code


if __name__ == "__main__":
    sys.exit(main())
