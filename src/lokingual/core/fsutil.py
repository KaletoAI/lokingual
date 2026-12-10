"""Atomic file writes via temporary files in the target directory."""
from __future__ import annotations

import json
import os
import sys
import tempfile

_EXTENDED = "\\\\?\\"


def long_path(path: str) -> str:
    """The path to hand to file operations: on Windows its extended-length form (``\\\\?\\C:\\...``),
    which works past MAX_PATH (260 characters) without the system-wide ``LongPathsEnabled`` setting
    (off by default). Mod translations easily get there (deep DefInjected folders under Steam).
    Unchanged on other systems. Use it for I/O only: show and store the normal path."""
    if sys.platform != "win32" or not path:
        return path
    return extended_path(os.path.abspath(path))


def extended_path(absolute: str) -> str:
    """``\\\\?\\`` form of an absolute, normalised Windows path (drive or UNC); idempotent."""
    if absolute.startswith(_EXTENDED):
        return absolute
    if absolute.startswith("\\\\"):                # UNC share: \\server\share -> \\?\UNC\server\share
        return _EXTENDED + "UNC\\" + absolute[2:]
    return _EXTENDED + absolute


def _atomic_write(path: str, write_fn, *, binary: bool = False) -> None:
    path = long_path(path)
    parent = os.path.dirname(path) or "."
    basename = os.path.basename(path)
    os.makedirs(parent, exist_ok=True)
    fd = tempfile.NamedTemporaryFile(
        "wb" if binary else "w", encoding=None if binary else "utf-8", dir=parent,
        prefix="." + basename + ".", suffix=".tmp", delete=False
    )
    tmp = fd.name
    try:
        try:
            write_fn(fd)
            fd.flush()
            os.fsync(fd.fileno())
        finally:
            fd.close()
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_bytes(path: str, data: bytes) -> None:
    _atomic_write(path, lambda f: f.write(data), binary=True)


def atomic_write_text(path: str, text: str) -> None:
    _atomic_write(path, lambda f: f.write(text))


def atomic_write_json(path: str, payload, *, indent: int | None = None) -> None:
    _atomic_write(path, lambda f: json.dump(payload, f, ensure_ascii=False, indent=indent))
