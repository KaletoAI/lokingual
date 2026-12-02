"""Atomic file writes via temporary files in the target directory."""
from __future__ import annotations

import json
import os
import tempfile


def _atomic_write(path: str, write_fn) -> None:
    parent = os.path.dirname(path) or "."
    basename = os.path.basename(path)
    os.makedirs(parent, exist_ok=True)
    fd = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=parent, prefix="." + basename + ".", suffix=".tmp", delete=False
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


def atomic_write_text(path: str, text: str) -> None:
    _atomic_write(path, lambda f: f.write(text))


def atomic_write_json(path: str, payload, *, indent: int | None = None) -> None:
    _atomic_write(path, lambda f: json.dump(payload, f, ensure_ascii=False, indent=indent))
