"""PyInstaller entry point for the Lokingual GUI."""
import multiprocessing
import sys

if len(sys.argv) > 1 and sys.argv[1] == "--lokingual-renpy-reader":
    # the isolated reader for Ren'Py scripts (lokingual/plugins/renpy/isolate.py)
    from lokingual.plugins.renpy.isolate import child_main

    sys.exit(child_main(sys.argv[2:]))

multiprocessing.freeze_support()

from lokingual.gui.app import main  # noqa: E402

sys.exit(main())
