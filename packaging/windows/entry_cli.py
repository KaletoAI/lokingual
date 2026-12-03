"""PyInstaller entry point for the Lokingual CLI."""
import sys

if len(sys.argv) > 1 and sys.argv[1] == "--lokingual-renpy-reader":
    # the isolated reader for Ren'Py scripts (lokingual/plugins/renpy/isolate.py)
    from lokingual.plugins.renpy.isolate import child_main

    sys.exit(child_main(sys.argv[2:]))

from lokingual.cli import main  # noqa: E402

sys.exit(main())
