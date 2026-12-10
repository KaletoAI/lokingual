"""IoStore containers (``.utoc`` table of contents + ``.ucas`` data), TOC version 8 (UE 5.x).

Reading: the directory index maps file names to chunks; a chunk is read from its compression
blocks. Writing: an empty container (only a container header without packages). The game mounts
a ``.pak`` only together with a ``.utoc``/``.ucas`` pair of the same name, even when the pak
holds no packages."""
from __future__ import annotations

import hashlib
import struct
from collections import OrderedDict

from .binary import Reader
from .pak import decompress

MAGIC = b"-==--==--==--==-"
TOC_HEADER = 144
NONE = 0xFFFFFFFF
FLAG_ENCRYPTED, FLAG_SIGNED, FLAG_INDEXED = 2, 4, 8
CONTAINER_HEADER_CHUNK = 6
MAX_CHUNK = 512 << 20


class Toc:
    def __init__(self, data: bytes, what: str = "utoc") -> None:
        if len(data) < TOC_HEADER or data[:16] != MAGIC:
            raise ValueError(f"{what}: not an IoStore table of contents")
        self.version = data[16]
        if self.version < 3:
            raise ValueError(f"{what}: TOC version {self.version} is not supported")
        (header_size, entries, blocks, block_entry, n_methods, method_len, self.block_size,
         dir_size, _partitions) = struct.unpack_from("<9I", data, 20)
        if header_size != TOC_HEADER or block_entry != 12 or method_len > 256 or n_methods > 64:
            raise ValueError(f"{what}: unexpected TOC header")
        flags = data[80]
        if flags & FLAG_ENCRYPTED:
            raise ValueError(f"{what}: the container is encrypted")
        if flags & FLAG_SIGNED:
            raise ValueError(f"{what}: signed containers are not supported")
        seeds, = struct.unpack_from("<I", data, 84)
        without_hash = struct.unpack_from("<I", data, 96)[0] if self.version >= 5 else 0
        if max(entries, blocks, seeds, without_hash) > 10_000_000:
            raise ValueError(f"{what}: implausible TOC counts")
        r = Reader(data, TOC_HEADER, what)
        r.need(entries * 12)
        r.pos += entries * 12                              # chunk ids (not needed)
        ol = r.raw(entries * 10)
        self.chunks = [(int.from_bytes(ol[i * 10:i * 10 + 5], "big"), int.from_bytes(ol[i * 10 + 5:i * 10 + 10], "big"))
                       for i in range(entries)]
        r.need((seeds + without_hash) * 4)
        r.pos += (seeds + without_hash) * 4
        raw = r.raw(blocks * 12)
        self.blocks = []
        for i in range(blocks):
            b = raw[i * 12:(i + 1) * 12]
            self.blocks.append((int.from_bytes(b[0:5], "little"), int.from_bytes(b[5:8], "little"),
                                int.from_bytes(b[8:11], "little"), b[11]))
        names = r.raw(n_methods * method_len)
        self.methods = [names[i * method_len:(i + 1) * method_len].split(b"\0", 1)[0].decode("ascii", "replace")
                        for i in range(n_methods)]
        self.files: dict[str, int] = {}                     # path -> chunk index
        if flags & FLAG_INDEXED and dir_size:
            self._directory(Reader(r.raw(dir_size), what=what), entries)

    def _directory(self, r: Reader, entries: int) -> None:
        mount = r.fstring()
        dirs = [struct.unpack("<4I", r.raw(16)) for _ in range(_count(r))]
        files = [struct.unpack("<3I", r.raw(12)) for _ in range(_count(r))]
        strings = [r.fstring() for _ in range(_count(r))]

        def name(i: int) -> str:
            if i == NONE:
                return ""
            if i >= len(strings):
                raise ValueError(f"{r.what}: bad directory index")
            return strings[i]

        stack = [(0, mount)] if dirs else []
        seen = set()
        while stack:
            d, prefix = stack.pop()
            while d != NONE:
                if d >= len(dirs) or d in seen:
                    raise ValueError(f"{r.what}: bad directory index")
                seen.add(d)
                n, child, sibling, first = dirs[d]
                path = prefix + (name(n) + "/" if n != NONE else "")
                f, guard = first, 0
                while f != NONE:
                    if f >= len(files) or guard > len(files):
                        raise ValueError(f"{r.what}: bad directory index")
                    fn, nxt, chunk = files[f]
                    if chunk < entries:
                        self.files[path + name(fn)] = chunk
                    f, guard = nxt, guard + 1
                if child != NONE:
                    stack.append((child, path))
                d = sibling


def _count(r: Reader) -> int:
    n = r.i32()
    if not 0 <= n <= 10_000_000:
        raise ValueError(f"{r.what}: implausible count {n}")
    return n


class Container:
    """Chunk access to a ``.ucas`` stored at ``base`` (size ``size``) inside an open file."""

    def __init__(self, toc: Toc, handle, base: int, size: int, what: str = "ucas") -> None:
        self.toc, self.f, self.base, self.size, self.what = toc, handle, base, size, what
        self._cache: OrderedDict[int, bytes] = OrderedDict()

    def _block(self, i: int) -> bytes:
        if i in self._cache:
            self._cache.move_to_end(i)
            return self._cache[i]
        if i >= len(self.toc.blocks):
            raise ValueError(f"{self.what}: chunk outside the container")
        off, csize, usize, m = self.toc.blocks[i]
        if off + csize > self.size:
            raise ValueError(f"{self.what}: block outside the container")
        self.f.seek(self.base + off)
        raw = self.f.read(csize)
        if len(raw) != csize:
            raise ValueError(f"{self.what}: unexpected end of file")
        if usize > self.toc.block_size:
            raise ValueError(f"{self.what}: block larger than the block size")
        if m == 0:
            if len(raw) < usize:
                raise ValueError(f"{self.what}: stored block too short")
            data = raw[:usize]
        else:
            if m > len(self.toc.methods):
                raise ValueError(f"{self.what}: unknown compression method")
            data = decompress(self.toc.methods[m - 1], raw, usize)
        self._cache[i] = data
        if len(self._cache) > 16:
            self._cache.popitem(last=False)
        return data

    def chunk(self, index: int) -> bytes:
        offset, length = self.toc.chunks[index]
        if length > MAX_CHUNK:
            raise ValueError(f"{self.what}: chunk too large ({length} bytes)")
        if length == 0:
            return b""
        bs = self.toc.block_size
        if bs <= 0:
            raise ValueError(f"{self.what}: bad block size")
        first, last = offset // bs, (offset + length - 1) // bs
        out = bytearray()
        for b in range(first, last + 1):
            out += self._block(b)
        start = offset - first * bs
        data = bytes(out[start:start + length])
        if len(data) != length:
            raise ValueError(f"{self.what}: chunk incomplete")
        return data


def container_id(name: str) -> int:
    """Stable, valid container id for one of our files."""
    v = int.from_bytes(hashlib.sha1(name.lower().encode("utf-8")).digest()[:8], "little")
    return v if v not in (0, (1 << 64) - 1) else 1


def empty_container(cid: int) -> tuple[bytes, bytes]:
    """(utoc, ucas) of a container with one chunk: a container header (v5) without packages."""
    head = b"nCoI" + struct.pack("<IQ", 5, cid)
    body = struct.pack("<II", 0, 0)                  # package ids, store entries
    body += struct.pack("<5I", 0, 0, 0, 0, 0)       # optional ids/entries, redirect names, localized, redirects
    soft_refs = len(head) + len(body) + 16
    ucas = head + body + struct.pack("<qq", soft_refs, 4) + struct.pack("<I", 0)
    n = len(ucas)
    h = bytearray(TOC_HEADER)
    h[0:16] = MAGIC
    h[16] = 8
    struct.pack_into("<9I", h, 20, TOC_HEADER, 1, 1, 12, 0, 32, 65536, 0, 1)
    struct.pack_into("<Q", h, 56, cid)
    struct.pack_into("<I", h, 84, 0)
    struct.pack_into("<Q", h, 88, (1 << 64) - 1)
    struct.pack_into("<I", h, 96, 1)
    toc = bytes(h)
    toc += struct.pack("<QHBB", cid, 0, 0, CONTAINER_HEADER_CHUNK)
    toc += (0).to_bytes(5, "big") + n.to_bytes(5, "big")
    toc += struct.pack("<I", 0)                      # the chunk without perfect hash
    toc += (0).to_bytes(5, "little") + n.to_bytes(3, "little") + n.to_bytes(3, "little") + b"\0"
    toc += b"\0" * 24                                # chunk meta (hash + flags)
    return toc, ucas
