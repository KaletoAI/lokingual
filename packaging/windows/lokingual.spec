# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec building both Lokingual (GUI) and lokingual (CLI) as onefile executables."""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

SPEC_DIR = Path(SPECPATH).resolve()
ROOT_DIR = SPEC_DIR.parent.parent
SRC_DIR = ROOT_DIR / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

ICON_PATH = ROOT_DIR / "build" / "windows" / "lokingual.ico"
ICON_ARG = str(ICON_PATH) if ICON_PATH.is_file() else None

DATAS = [
    *copy_metadata("lokingual"),
    *copy_metadata("keyring"),
    *collect_data_files("lokingual"),
]

# Plugins are loaded through entry points at run time, which PyInstaller cannot see: bundle them all.
COMMON_HIDDENIMPORTS = [
    *collect_submodules("lokingual.plugins"),
    *collect_submodules("keyring.backends"),
    "ooz",                                  # Oodle decompression (pyooz) for the Conan Exiles plugin
]
if sys.platform == "win32":
    COMMON_HIDDENIMPORTS += [
        "keyring.backends.Windows",
        *collect_submodules("win32ctypes"),
    ]

GUI_HIDDENIMPORTS = [
    *COMMON_HIDDENIMPORTS,
    "PySide6.QtSvg",
]

gui_a = Analysis(
    [str(SPEC_DIR / "entry_gui.py")],
    pathex=[str(SRC_DIR)],
    binaries=[],
    datas=DATAS,
    hiddenimports=GUI_HIDDENIMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
gui_pyz = PYZ(gui_a.pure)
gui_exe = EXE(
    gui_pyz,
    gui_a.scripts,
    gui_a.binaries,
    gui_a.datas,
    [],
    name="Lokingual",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON_ARG,
)

cli_a = Analysis(
    [str(SPEC_DIR / "entry_cli.py")],
    pathex=[str(SRC_DIR)],
    binaries=[],
    datas=DATAS,
    hiddenimports=COMMON_HIDDENIMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["PySide6", "shiboken6"],
    noarchive=False,
    optimize=0,
)
cli_pyz = PYZ(cli_a.pure)
cli_exe = EXE(
    cli_pyz,
    cli_a.scripts,
    cli_a.binaries,
    cli_a.datas,
    [],
    name="lokingual-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON_ARG,
)
