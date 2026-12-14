# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec building both Lokingual (GUI) and lokingual (CLI) as onefile executables."""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules, copy_metadata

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
    *collect_data_files("UnityPy"),         # type tree archive (lzma.tpk) for reading Unity assets
]

# Plugins are loaded through entry points at run time, which PyInstaller cannot see: bundle them all.
COMMON_HIDDENIMPORTS = [
    *collect_submodules("lokingual.plugins"),
    *collect_submodules("keyring.backends"),
    "ooz",                                  # Oodle decompression (pyooz) for the Conan Exiles plugin
    # Unity assets (ANToolkit games without a translation template); imported inside functions
    *collect_submodules("UnityPy"),
    "TypeTreeGeneratorAPI",
]
if sys.platform == "win32":
    COMMON_HIDDENIMPORTS += [
        "keyring.backends.Windows",
        *collect_submodules("win32ctypes"),
    ]

# ooz.pyd (pyooz) links MSVCP140.dll, which PyInstaller does not pick up for it: without it, a PC
# without the Visual C++ runtime cannot read Oodle-compressed mods. Bundle it next to ooz.pyd.
EXTRA_BINARIES = [
    # TypeTreeGeneratorAPI loads its native library (and capstone) from its own package folder
    *collect_dynamic_libs("TypeTreeGeneratorAPI", destdir="TypeTreeGeneratorAPI"),
]
if sys.platform == "win32":
    import os

    import PySide6                          # ships the Visual C++ runtime DLLs itself

    _candidates = [Path(PySide6.__file__).parent / "MSVCP140.dll",
                   Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "msvcp140.dll"]
    _msvcp = next((c for c in _candidates if c.is_file()), None)
    if _msvcp is None:
        raise SystemExit("MSVCP140.dll not found (PySide6 folder, System32): needed by ooz.pyd")
    EXTRA_BINARIES.append((str(_msvcp), "."))

GUI_HIDDENIMPORTS = [
    *COMMON_HIDDENIMPORTS,
    "PySide6.QtSvg",
]

gui_a = Analysis(
    [str(SPEC_DIR / "entry_gui.py")],
    pathex=[str(SRC_DIR)],
    binaries=EXTRA_BINARIES,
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
    binaries=EXTRA_BINARIES,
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
