"""Godot 4 resource packs (PCK): a separate ``.pck`` file or one embedded at the end of the executable.

Only the directory is read; file data is read on demand with ``seek`` (packs are often gigabytes)."""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass

from ...core.fsutil import long_path


class GodotFormatError(ValueError):
    """A Godot file that is damaged or uses a feature Lokingual cannot read."""


MAGIC = b"GDPC"
PACK_DIR_ENCRYPTED = 1
PACK_REL_FILEBASE = 2
PACK_SPARSE_BUNDLE = 4
FILE_ENCRYPTED = 1
FILE_REMOVAL = 2
_MAX_FILES = 10_000_000
_MAX_PATH = 4096


def norm(path: str) -> str:
    """Pack path without ``res://`` (Godot 4.0–4.4 store it, 4.5 does not)."""
    return path[len("res://"):] if path.startswith("res://") else path


def _section_offset(f) -> int | None:
    """File offset of the executable section named ``pck`` (Windows PE or 64-bit ELF), where Godot
    embeds the pack; None when there is none."""
    try:
        f.seek(0)
        head = f.read(64)
        if head[:2] == b"MZ" and len(head) >= 64:
            pe = struct.unpack_from("<I", head, 0x3C)[0]
            f.seek(pe)
            coff = f.read(24)
            if len(coff) < 24 or coff[:4] != b"PE\0\0":
                return None
            n_sections, opt_size = struct.unpack_from("<H", coff, 6)[0], struct.unpack_from("<H", coff, 20)[0]
            f.seek(pe + 24 + opt_size)
            for _ in range(min(n_sections, 96)):
                sec = f.read(40)
                if len(sec) < 40:
                    return None
                if sec[:8].rstrip(b"\0") == b"pck":
                    return struct.unpack_from("<I", sec, 20)[0]
        elif head[:4] == b"\x7fELF" and head[4] == 2 and head[5] == 1:          # 64 bit, little endian
            shoff = struct.unpack_from("<Q", head, 0x28)[0]
            shentsize, shnum, shstrndx = struct.unpack_from("<HHH", head, 0x3A)
            if not 64 <= shentsize <= 256 or not shnum or shstrndx >= shnum or shnum > 4096:
                return None
            f.seek(shoff)
            table = f.read(shentsize * shnum)
            if len(table) < shentsize * shnum:
                return None
            def sec(i: int) -> tuple[int, int, int]:
                name, = struct.unpack_from("<I", table, i * shentsize)
                off, size = struct.unpack_from("<QQ", table, i * shentsize + 0x18)
                return name, off, size
            _n, str_off, str_size = sec(shstrndx)
            f.seek(str_off)
            names = f.read(min(str_size, 1 << 20))
            for i in range(shnum):
                name, off, _size = sec(i)
                if names[name:name + 4] == b"pck\0":
                    return off
    except (OSError, struct.error, IndexError, ValueError, OverflowError):
        return None
    return None


def find_pck_start(path: str) -> int | None:
    """Offset of the pack header in ``path``: 0 for a ``.pck`` file, the start of the embedded pack
    for an executable (its ``pck`` section, else the size field at the end – Godot's order), None
    when the file holds no pack."""
    try:
        with open(long_path(path), "rb") as f:
            if f.read(4) == MAGIC:
                return 0
            sec = _section_offset(f)
            f.seek(0, os.SEEK_END)
            if sec and sec < f.tell():
                for start in range(sec, sec + 8):                # Godot allows a few bytes of alignment
                    f.seek(start)
                    if f.read(4) == MAGIC:
                        return start
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size < 16:
                return None
            f.seek(size - 12)
            tail = f.read(12)
            if tail[8:] != MAGIC:
                return None
            pck_size = struct.unpack("<Q", tail[:8])[0]
            start = size - 12 - pck_size
            if start < 0:
                return None
            f.seek(start)
            return start if f.read(4) == MAGIC else None
    except OSError:
        return None


@dataclass(frozen=True)
class PckEntry:
    path: str
    offset: int            # absolute position in the file
    size: int
    encrypted: bool


class Pck:
    def __init__(self, path: str, start: int, version: int, godot_version: tuple[int, int, int],
                 entries: dict[str, PckEntry]) -> None:
        self.path = path
        self.start = start
        self.version = version
        self.godot_version = godot_version
        self.entries = entries

    @classmethod
    def open(cls, path: str) -> "Pck":
        start = find_pck_start(path)
        if start is None:
            raise GodotFormatError(f"{os.path.basename(path)} contains no Godot resource pack")
        try:
            with open(long_path(path), "rb") as f:
                f.seek(0, os.SEEK_END)
                file_size = f.tell()
                f.seek(start + 4)
                head = f.read(32)
                if len(head) < 32:
                    raise GodotFormatError("truncated pack header")
                version, major, minor, patch, flags = struct.unpack("<5I", head[:20])
                file_base = struct.unpack("<Q", head[20:28])[0]
                if version in (0, 1):
                    raise GodotFormatError("Godot 3 resource packs are not supported (Godot 4 only)")
                if version not in (2, 3):
                    raise GodotFormatError(f"unknown pack format version {version}")
                if flags & PACK_DIR_ENCRYPTED:
                    raise GodotFormatError("encrypted PCK is not supported")
                if flags & PACK_SPARSE_BUNDLE:
                    raise GodotFormatError("sparse resource bundles are not supported")
                if version == 3 or flags & PACK_REL_FILEBASE:
                    file_base += start
                if version == 3:
                    f.seek(start + 32)
                    dir_offset = struct.unpack("<Q", _read(f, 8))[0]
                    f.seek(start + dir_offset)
                else:
                    f.seek(start + 32 + 16 * 4)
                count = struct.unpack("<I", _read(f, 4))[0]
                if count > _MAX_FILES:
                    raise GodotFormatError(f"implausible file count {count}")
                entries: dict[str, PckEntry] = {}
                for _ in range(count):
                    n = struct.unpack("<I", _read(f, 4))[0]
                    if n > _MAX_PATH:
                        raise GodotFormatError(f"implausible path length {n}")
                    raw = _read(f, n).rstrip(b"\0")
                    ofs, size = struct.unpack("<QQ", _read(f, 16))
                    _read(f, 16)                                   # md5
                    fflags = struct.unpack("<I", _read(f, 4))[0]
                    rel = norm(raw.decode("utf-8", errors="replace"))
                    if fflags & FILE_REMOVAL:
                        entries.pop(rel, None)
                        continue
                    pos = file_base + ofs
                    if pos + size > file_size:
                        raise GodotFormatError(f"{rel} lies outside the file")
                    entries[rel] = PckEntry(rel, pos, size, bool(fflags & FILE_ENCRYPTED))
        except OSError as e:
            raise GodotFormatError(f"cannot read {os.path.basename(path)}: {e}") from e
        except struct.error as e:
            raise GodotFormatError(f"damaged pack: {e}") from e
        return cls(path, start, version, (major, minor, patch), entries)

    def read(self, rel_path: str) -> bytes:
        e = self.entries[norm(rel_path)]
        if e.encrypted:
            raise GodotFormatError(f"{e.path} is encrypted")
        try:
            with open(long_path(self.path), "rb") as f:
                f.seek(e.offset)
                data = f.read(e.size)
        except OSError as err:
            raise GodotFormatError(f"cannot read {e.path}: {err}") from err
        if len(data) != e.size:
            raise GodotFormatError(f"{e.path} is truncated")
        return data


def _read(f, n: int) -> bytes:
    b = f.read(n)
    if len(b) != n:
        raise GodotFormatError("truncated pack directory")
    return b
