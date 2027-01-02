"""Minimal reader for Unity asset files (SerializedFile, format 17+ = Unity 5.5 and newer).

Reads only the object table and hands out raw object bytes; nothing is interpreted beyond that. An
object is replaced by appending its new bytes to a copy of the file and pointing its table entry at
them, so everything else in the file stays byte for byte the same."""
from __future__ import annotations

import io
import os
import struct
from dataclasses import dataclass
from typing import BinaryIO

from ...core.fsutil import long_path

MONO_BEHAVIOUR = 114
MIN_FORMAT, MAX_FORMAT = 17, 40
MAX_METADATA = 256 * 1024 * 1024
MAX_OBJECTS = 5_000_000
ALIGN = 16
MARKER = b"\0LOKINGUAL-PATCH\0"          # the last bytes of a file Lokingual wrote


class AssetFormatError(ValueError):
    """Not an asset file Lokingual can read, or a damaged one."""


@dataclass(frozen=True, slots=True)
class AssetObject:
    path_id: int
    start: int               # absolute offset in the file
    size: int
    class_id: int
    entry: int               # absolute offset of "byteStart" in the object table


class _Reader:
    def __init__(self, data: bytes, base: int, endian: str):
        self.data, self.base, self.pos, self.e = data, base, 0, endian

    def take(self, n: int) -> int:
        p = self.pos
        if n < 0 or p + n > len(self.data):
            raise AssetFormatError("unexpected end of the object table")
        self.pos = p + n
        return p

    def num(self, fmt: str) -> int:
        return struct.unpack_from(self.e + fmt, self.data, self.take(struct.calcsize(fmt)))[0]

    def align(self) -> None:
        # alignment counts from the start of the file
        self.take(-(self.base + self.pos) % 4)

    def cstr(self) -> str:
        end = self.data.find(b"\0", self.pos)
        if end < 0:
            raise AssetFormatError("unterminated string")
        s = self.data[self.pos:end]
        self.pos = end + 1
        return s.decode("utf-8", "replace")


class AssetFile:
    """The object table of one asset file. ``read(obj)`` opens the file again, so no handle stays.
    With ``content`` the file is that (one file of an asset bundle, say) and ``path`` only its name."""

    def __init__(self, path: str, content: bytes | None = None):
        self.path, self.content = path, content
        with self._open() as f:
            self.length = f.seek(0, os.SEEK_END)
            f.seek(0)
            self._read_table(f)

    def _open(self) -> BinaryIO:
        return open(long_path(self.path), "rb") if self.content is None else io.BytesIO(self.content)

    def _read_table(self, f: BinaryIO) -> None:
        head = f.read(48)
        if len(head) < 20:
            raise AssetFormatError("too small for an asset file")
        meta_size, file_size, self.format, data_offset = struct.unpack_from(">4I", head)
        if not MIN_FORMAT <= self.format <= MAX_FORMAT:
            raise AssetFormatError(f"unsupported asset format {self.format}")
        big = head[16]
        base = 20
        if self.format >= 22:
            if len(head) < 48:
                raise AssetFormatError("header cut off")
            meta_size, file_size, data_offset = struct.unpack_from(">Iqq", head, 20)
            base = 48
        if big not in (0, 1) or file_size != self.length or not base <= data_offset <= self.length \
                or not 0 < meta_size <= min(MAX_METADATA, self.length - base):
            raise AssetFormatError("damaged header")
        self.data_offset, self.endian = data_offset, "><"[1 - big]
        f.seek(base)
        r = _Reader(f.read(meta_size), base, self.endian)
        self.unity_version = r.cstr()
        r.num("i")                                       # target platform
        trees = bool(r.num("B"))
        if trees and self.format >= 23:
            raise AssetFormatError("type trees of this Unity version are not supported")
        classes: list[int] = []
        for _ in range(self._count(r)):
            cid = r.num("i")
            r.take(1)
            r.num("h")
            if cid == MONO_BEHAVIOUR:
                r.take(16)
            r.take(16)
            if trees:
                nodes, strings = r.num("i"), r.num("i")
                if nodes < 0 or strings < 0:
                    raise AssetFormatError("damaged type tree")
                r.take(nodes * (32 if self.format >= 19 else 24) + strings)
                if self.format >= 21:
                    r.take(4 * self._count(r))
            classes.append(cid)
        self.objects: list[AssetObject] = []
        for _ in range(self._count(r)):
            r.align()
            pid = r.num("q")
            entry = base + r.pos
            start = r.num("q" if self.format >= 22 else "I") + data_offset
            size, tid = r.num("I"), r.num("i")
            if not 0 <= tid < len(classes) or start < data_offset or start + size > self.length:
                raise AssetFormatError("damaged object table")
            self.objects.append(AssetObject(pid, start, size, classes[tid], entry))

    @staticmethod
    def _count(r: _Reader) -> int:
        n = r.num("i")
        if not 0 <= n <= MAX_OBJECTS:
            raise AssetFormatError(f"implausible count {n}")
        return n

    def read(self, obj: AssetObject, limit: int | None = None, f: BinaryIO | None = None) -> bytes:
        n = obj.size if limit is None else min(limit, obj.size)
        if f is not None:
            f.seek(obj.start)
            return f.read(n)
        with self._open() as own:
            return self.read(obj, limit, own)


def is_patched(path: str) -> bool:
    try:
        with open(long_path(path), "rb") as f:
            f.seek(-len(MARKER), os.SEEK_END)
            return f.read() == MARKER
    except OSError:
        return False


def patch_file(asset: AssetFile, obj: AssetObject, data: bytes, target: str) -> None:
    """Change ``target`` – a byte-identical copy of ``asset`` – so that ``obj`` holds ``data``."""
    patch_objects(asset, [(obj, data)], target)


def patch_objects(asset: AssetFile, changes: list[tuple[AssetObject, bytes]], target: str) -> None:
    """:func:`patch_file` for several objects."""
    with open(long_path(target), "r+b") as f:
        patch_stream(asset, changes, f)
        f.flush()
        os.fsync(f.fileno())


def patch_stream(asset: AssetFile, changes: list[tuple[AssetObject, bytes]], f: BinaryIO, spare: int = 0) -> None:
    """Patch the open copy ``f``; ``spare`` zero bytes stay free right before the marker at the end."""
    if f.seek(0, os.SEEK_END) != asset.length:
        raise AssetFormatError("the copy differs from the original")
    wide = asset.format >= 22
    starts = []
    for _obj, data in changes:
        end = f.tell()
        start = end + (-(end - asset.data_offset) % ALIGN)     # counted from the start of the data area
        f.write(b"\0" * (start - end) + data)
        starts.append(start)
    f.write(b"\0" * (-(f.tell() - asset.data_offset) % ALIGN + spare) + MARKER)
    total = f.tell()
    if not wide and total > 0xFFFFFFFF:
        raise AssetFormatError("the file would become too large")
    for (obj, data), start in zip(changes, starts):
        f.seek(obj.entry)
        f.write(struct.pack(asset.endian + ("qI" if wide else "II"), start - asset.data_offset, len(data)))
    f.seek(24 if wide else 4)
    f.write(struct.pack(">q" if wide else ">I", total))
