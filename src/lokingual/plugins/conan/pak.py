"""Unreal ``.pak`` files: reading (versions 10–12, the path-hash index format of UE 4.26+/UE5)
and writing a small uncompressed version-11 pak.

Conan Exiles Enhanced (UE 5.8) uses pak version 12. A Workshop mod is an uncompressed pak that
contains the real client/server paks with their IoStore containers; the game's own
``pakchunk0-Windows.pak`` holds config and localization files, Oodle-compressed."""
from __future__ import annotations

import hashlib
import os
import struct
import zlib
from dataclasses import dataclass

from .binary import Reader, write_fstring

MAGIC = 0x5A6F12E1
WRITE_VERSION = 11
_FOOTER_TAIL = 4 + 4 + 8 + 8 + 20          # magic, version, index offset, index size, index hash
_METHOD_NAME = 32
MAX_INDEX = 256 << 20                      # bytes; the game's own index is ~1 MB
MAX_ENTRY = 512 << 20                      # bytes read into memory at once
MAX_ENTRIES = 500_000                      # files in one pak (the game's biggest has ~150 000)


@dataclass
class PakEntry:
    path: str                  # mount point + path, normalised (no leading ../, forward slashes)
    offset: int                # of the inline entry header
    size: int                  # stored size
    usize: int                 # uncompressed size
    method: str                # "" = stored
    block_size: int
    blocks: list[tuple[int, int]]   # (start, end) of each compressed block, absolute file offsets
    data_offset: int           # start of the data (after the inline header)


def normalise(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("../"):
        p = p[3:]
    while "//" in p:
        p = p.replace("//", "/")
    return p.lstrip("/")


def decompress(method: str, data: bytes, size: int) -> bytes:
    """One compressed block -> exactly ``size`` bytes, else ``ValueError``. Oodle runs in C and can
    crash on damaged input: data from mods is decompressed in a separate process (see
    ``ConanPlugin.extract``)."""
    m = method.lower()
    if m == "oodle":
        try:
            import ooz
        except ImportError as e:                                  # pragma: no cover - dependency
            raise ValueError("Oodle-compressed data needs the 'pyooz' package") from e
        try:
            out = ooz.decompress(data, size)
        except (RuntimeError, ValueError, TypeError) as e:
            raise ValueError(f"damaged Oodle block: {e}") from e
    elif m in ("zlib", "gzip"):
        try:
            d = zlib.decompressobj(zlib.MAX_WBITS if m == "zlib" else 16 + zlib.MAX_WBITS)
            out = d.decompress(data, size + 1)                    # never inflate past the expected size
        except zlib.error as e:
            raise ValueError(f"damaged {method} block: {e}") from e
    else:
        raise ValueError(f"unsupported compression method '{method}'")
    if len(out) != size:
        raise ValueError(f"{method} block decompressed to {len(out)} bytes, expected {size}")
    return out


class PakFile:
    """Index of one pak file; ``read`` returns a file's bytes. Use as a context manager."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._f = open(path, "rb")
        try:
            self._load()
        except BaseException:
            self._f.close()
            raise

    def close(self) -> None:
        self._f.close()

    def __enter__(self) -> "PakFile":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ index
    def _read_at(self, offset: int, n: int) -> bytes:
        if offset < 0 or n < 0 or offset + n > self.file_size:
            raise ValueError(f"{self.path}: reference outside the file")
        self._f.seek(offset)
        b = self._f.read(n)
        if len(b) != n:
            raise ValueError(f"{self.path}: unexpected end of file")
        return b

    def _load(self) -> None:
        self._f.seek(0, os.SEEK_END)
        self.file_size = self._f.tell()
        footer = None
        for names in (5, 4):                              # v8+ store 5 method names (4 in early v8)
            start = self.file_size - names * _METHOD_NAME - _FOOTER_TAIL
            if start >= 17:
                b = self._read_at(start, _FOOTER_TAIL)
                if struct.unpack_from("<I", b, 0)[0] == MAGIC:
                    footer = (start, names)
                    break
        if footer is None:
            raise ValueError(f"{self.path}: not a pak file (or an unsupported version)")
        start, names = footer
        version, index_offset, index_size = struct.unpack_from("<iqq", self._read_at(start + 4, 20))
        if not 10 <= version <= 12:
            raise ValueError(f"{self.path}: pak version {version} is not supported")
        if self._read_at(start - 1, 1)[0]:
            raise ValueError(f"{self.path}: the pak index is encrypted")
        raw = self._read_at(start + _FOOTER_TAIL, names * _METHOD_NAME)
        self.methods = [raw[i * _METHOD_NAME:(i + 1) * _METHOD_NAME].split(b"\0", 1)[0].decode("ascii", "replace")
                        for i in range(names)]
        self.version = version
        if not 0 < index_size <= MAX_INDEX:
            raise ValueError(f"{self.path}: implausible index size {index_size}")
        r = Reader(self._read_at(index_offset, index_size), what=self.path)
        self.mount = r.fstring()
        r.i32()                                           # number of entries
        r.u64()                                           # path hash seed
        if r.u32():                                       # path hash index (not needed)
            r.raw(8 + 8 + 20)
        if not r.u32():
            raise ValueError(f"{self.path}: pak without full directory index is not supported")
        dir_offset, dir_size = r.i64(), r.i64()
        r.raw(20)
        encoded = r.raw(r.i32())
        if r.i32():
            raise ValueError(f"{self.path}: pak with unencoded entries is not supported")
        if not 0 <= dir_size <= MAX_INDEX:
            raise ValueError(f"{self.path}: implausible directory index size {dir_size}")
        d = Reader(self._read_at(dir_offset, dir_size), what=self.path)
        self.entries: dict[str, PakEntry] = {}
        self.unreadable: dict[str, str] = {}             # path -> reason (encrypted, unknown method …)
        for _ in range(_count(d)):
            directory = d.fstring()
            for _ in range(_count(d)):
                name = d.fstring()
                at = d.i32()
                if len(self.entries) + len(self.unreadable) >= MAX_ENTRIES:
                    raise ValueError(f"{self.path}: implausibly many files")
                path = normalise(self.mount + "/" + (directory if directory != "/" else "") + "/" + name)
                try:
                    self.entries[path] = self._decode_entry(encoded, at, path)
                except ValueError as e:                  # one odd entry must not hide the others
                    self.unreadable[path] = str(e)

    def _decode_entry(self, encoded: bytes, at: int, path: str) -> PakEntry:
        if not 0 <= at < len(encoded):
            raise ValueError(f"{self.path}: bad entry reference for {path}")
        r = Reader(encoded, at, what=self.path)
        flags = r.u32()
        block_size = r.u32() if (flags & 0x3F) == 0x3F else (flags & 0x3F) << 11
        offset = r.u32() if flags & (1 << 31) else r.u64()
        usize = r.u32() if flags & (1 << 30) else r.u64()
        method_index = (flags >> 23) & 0x3F
        size = usize
        if method_index:
            size = r.u32() if flags & (1 << 29) else r.u64()
        if flags & (1 << 22):
            raise ValueError(f"{self.path}: {path} is encrypted")
        block_count = (flags >> 6) & 0xFFFF
        method = ""
        header = 8 + 8 + 8 + 4 + 20 + 1 + 4
        blocks: list[tuple[int, int]] = []
        if method_index:
            if method_index > len(self.methods) or not self.methods[method_index - 1]:
                raise ValueError(f"{self.path}: {path} uses an unknown compression method")
            method = self.methods[method_index - 1]
            header += 4 + 16 * block_count
            pos = offset + header
            if block_count == 1:
                blocks.append((pos, pos + size))
            else:
                for _ in range(block_count):
                    n = r.u32()
                    blocks.append((pos, pos + n))
                    pos += n
        data_offset = offset + header
        if data_offset + size > self.file_size or offset < 0:
            raise ValueError(f"{self.path}: {path} lies outside the file")
        return PakEntry(path, offset, size, usize, method, block_size, blocks, data_offset)

    # ------------------------------------------------------------------ data
    def find(self, suffix: str) -> PakEntry | None:
        """The entry whose path ends with ``suffix`` (case-insensitive, whole path components)."""
        s = normalise(suffix).lower()
        for path, e in self.entries.items():
            p = path.lower()
            if p == s or p.endswith("/" + s):
                return e
        return None

    def read(self, entry: PakEntry) -> bytes:
        if entry.usize > MAX_ENTRY:
            raise ValueError(f"{self.path}: {entry.path} is too large to read ({entry.usize} bytes)")
        if not entry.method:
            return self._read_at(entry.data_offset, entry.size)
        out = bytearray()
        rest = entry.usize
        bs = entry.block_size or entry.usize
        for a, b in entry.blocks:
            n = min(bs, rest)
            out += decompress(entry.method, self._read_at(a, b - a), n)
            rest -= n
        if rest:
            raise ValueError(f"{self.path}: {entry.path} is incomplete")
        return bytes(out)

    def region(self, entry: PakEntry) -> tuple[int, int]:
        """(file offset, size) of an uncompressed entry, for random access without copying it."""
        if entry.method:
            raise ValueError(f"{self.path}: {entry.path} is compressed")
        return entry.data_offset, entry.size

    @property
    def handle(self):
        return self._f


def _count(r: Reader) -> int:
    n = r.i32()
    if not 0 <= n <= 10_000_000:
        raise ValueError(f"{r.what}: implausible count {n}")
    return n


def write_pak(files: list[tuple[str, bytes]], mount: str) -> bytes:
    """An uncompressed version-11 pak with ``files`` ((path relative to ``mount``, data))."""
    out = bytearray()
    encoded = bytearray()
    dirs: dict[str, list[tuple[str, int]]] = {"/": []}
    for rel, data in files:
        rel = normalise(rel)
        directory, _, name = rel.rpartition("/")
        offset = len(out)
        out += struct.pack("<qqqI", 0, len(data), len(data), 0) + hashlib.sha1(data).digest()
        out += b"\0" + struct.pack("<I", 0) + data
        if offset >= 1 << 32 or len(data) >= 1 << 32:
            raise ValueError("translation pak too large")
        at = len(encoded)
        encoded += struct.pack("<III", (1 << 31) | (1 << 30) | (1 << 29), offset, len(data))
        parts = directory.split("/") if directory else []
        for i in range(len(parts)):
            dirs.setdefault("/".join(parts[:i + 1]) + "/", [])
        dirs.setdefault(directory + "/" if directory else "/", []).append((name, at))
    dir_index = struct.pack("<i", len(dirs))
    for d, names in dirs.items():
        dir_index += write_fstring(d) + struct.pack("<i", len(names))
        dir_index += b"".join(write_fstring(n) + struct.pack("<i", at) for n, at in names)
    index_offset = len(out)
    head = write_fstring(mount) + struct.pack("<iQI", len(files), 0, 0)
    tail = struct.pack("<i", len(encoded)) + bytes(encoded) + struct.pack("<i", 0)
    index_size = len(head) + 4 + 8 + 8 + 20 + len(tail)
    index = (head + struct.pack("<Iqq", 1, index_offset + index_size, len(dir_index))
             + hashlib.sha1(dir_index).digest() + tail)
    assert len(index) == index_size
    out += index + dir_index
    out += b"\0" * 17 + struct.pack("<Iiqq", MAGIC, WRITE_VERSION, index_offset, len(index))
    out += hashlib.sha1(index).digest() + b"\0" * (5 * _METHOD_NAME)
    return bytes(out)
