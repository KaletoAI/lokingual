"""PyInstaller entry point for the Lokingual GUI."""
import multiprocessing
import sys

multiprocessing.freeze_support()

from lokingual.gui.app import main  # noqa: E402

sys.exit(main())
