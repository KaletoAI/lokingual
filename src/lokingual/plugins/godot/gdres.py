"""Godot 4 binary resources (``RSRC``, compressed ``RSCC``): reading the few variant types translation
resources use, reading ``Translation``/``OptimizedTranslation`` and writing an ``OptimizedTranslation``."""
from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass, field

from .pck import GodotFormatError

# Smaz codebook (Godot thirdparty/misc/smaz.c), used by OptimizedTranslation for short strings.
RCB: tuple[bytes, ...] = (
    b' ', b'the', b'e', b't', b'a', b'of', b'o', b'and', b'i', b'n', b's', b'e ', b'r', b' th', b' t', b'in',
    b'he', b'th', b'h', b'he ', b'to', b'\r\n', b'l', b's ', b'd', b' a', b'an', b'er', b'c', b' o', b'd ',
    b'on', b' of', b're', b'of ', b't ', b', ', b'is', b'u', b'at', b'   ', b'n ', b'or', b'which', b'f',
    b'm', b'as', b'it', b'that', b'\n', b'was', b'en', b'  ', b' w', b'es', b' an', b' i', b'\r', b'f ',
    b'g', b'p', b'nd', b' s', b'nd ', b'ed ', b'w', b'ed', b'http://', b'for', b'te', b'ing', b'y ', b'The',
    b' c', b'ti', b'r ', b'his', b'st', b' in', b'ar', b'nt', b',', b' to', b'y', b'ng', b' h', b'with',
    b'le', b'al', b'to ', b'b', b'ou', b'be', b'were', b' b', b'se', b'o ', b'ent', b'ha', b'ng ', b'their',
    b'"', b'hi', b'from', b' f', b'in ', b'de', b'ion', b'me', b'v', b'.', b've', b'all', b're ', b'ri',
    b'ro', b'is ', b'co', b'f t', b'are', b'ea', b'. ', b'her', b' m', b'er ', b' p', b'es ', b'by', b'they',
    b'di', b'ra', b'ic', b'not', b's, ', b'd t', b'at ', b'ce', b'la', b'h ', b'ne', b'as ', b'tio', b'on ',
    b'n t', b'io', b'we', b' a ', b'om', b', a', b's o', b'ur', b'li', b'll', b'ch', b'had', b'this', b'e t',
    b'g ', b'e\r\n', b' wh', b'ere', b' co', b'e o', b'a ', b'us', b' d', b'ss', b'\n\r\n', b'\r\n\r', b'="',
    b' be', b' e', b's a', b'ma', b'one', b't t', b'or ', b'but', b'el', b'so', b'l ', b'e s', b's,', b'no',
    b'ter', b' wa', b'iv', b'ho', b'e a', b' r', b'hat', b's t', b'ns', b'ch ', b'wh', b'tr', b'ut', b'/',
    b'have', b'ly ', b'ta', b' ha', b' on', b'tha', b'-', b' l', b'ati', b'en ', b'pe', b' re', b'there',
    b'ass', b'si', b' fo', b'wa', b'ec', b'our', b'who', b'its', b'z', b'fo', b'rs', b'>', b'ot', b'un',
    b'<', b'im', b'th ', b'nc', b'ate', b'><', b'ver', b'ad', b' we', b'ly', b'ee', b' n', b'id', b' cl',
    b'ac', b'il', b'</', b'rt', b' wi', b'div', b'e, ', b' it', b'whi', b' ma', b'ge', b'x', b'e c', b'men',
    b'.com'
)

_MAX_ITEMS = 50_000_000
_LOCALE_RE = re.compile(r"[A-Za-z0-9_@-]{1,32}")


def smaz_decompress(data: bytes) -> bytes:
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        if c == 254:
            if i + 1 >= n:
                raise GodotFormatError("damaged compressed string")
            out += data[i + 1:i + 2]
            i += 2
        elif c == 255:
            if i + 1 >= n:
                raise GodotFormatError("damaged compressed string")
            k = data[i + 1] + 1
            if i + 2 + k > n:
                raise GodotFormatError("damaged compressed string")
            out += data[i + 2:i + 2 + k]
            i += 2 + k
        else:
            out += RCB[c]
            i += 1
    return bytes(out)


# ------------------------------------------------------------------ RSCC
def _zlib_decompress(block: bytes, wbits: int, limit: int) -> bytes:
    d = zlib.decompressobj(wbits)
    out = d.decompress(block, limit + 1)
    if len(out) > limit or d.unconsumed_tail:
        raise GodotFormatError("compressed block exceeds block size")
    if not d.eof:
        raise GodotFormatError("truncated compressed resource")
    return out


def _zstd_decompress(block: bytes, limit: int) -> bytes:
    try:
        from compression import zstd                      # Python >= 3.14
    except ImportError:
        zstd = None
    if zstd is not None:
        d = zstd.ZstdDecompressor()
        out = d.decompress(block, max_length=limit + 1)
        if len(out) > limit:
            raise GodotFormatError("compressed block exceeds block size")
        if not d.eof:
            raise GodotFormatError("truncated compressed resource")
        while d.unused_data:
            rem = d.unused_data
            d = zstd.ZstdDecompressor()
            out += d.decompress(rem, max_length=limit + 1 - len(out))
            if len(out) > limit:
                raise GodotFormatError("compressed block exceeds block size")
            if not d.eof:
                raise GodotFormatError("truncated compressed resource")
        return out
    try:
        import zstandard
    except ImportError as e:
        raise GodotFormatError("Zstandard support is missing (install the 'zstandard' package)") from e
    return zstandard.ZstdDecompressor().decompress(block, max_output_size=limit)


def uncompress_rscc(data: bytes) -> bytes:
    """Content of an ``RSCC`` file (starts without the ``RSRC`` magic)."""
    try:
        mode, block_size, total = struct.unpack_from("<III", data, 4)
        if block_size <= 0 or total > _MAX_ITEMS:
            raise GodotFormatError("damaged compressed resource")
        n = total // block_size + 1                   # as Godot: one (empty) block more at exact multiples
        sizes = struct.unpack_from(f"<{n}I", data, 16)
    except struct.error as e:
        raise GodotFormatError("damaged compressed resource") from e
    if sum(sizes) > _MAX_ITEMS:
        raise GodotFormatError("damaged compressed resource")
    limit = min(block_size, _MAX_ITEMS)
    pos = 16 + 4 * n
    out = bytearray()
    for size in sizes:
        block = data[pos:pos + size]
        if len(block) != size:
            raise GodotFormatError("truncated compressed resource")
        pos += size
        try:
            if mode == 2:
                out += _zstd_decompress(block, limit)
            elif mode == 1:
                out += _zlib_decompress(block, zlib.MAX_WBITS, limit)
            elif mode == 3:
                out += _zlib_decompress(block, 31, limit)
            else:
                raise GodotFormatError(f"unsupported compression mode {mode}")
        except GodotFormatError:
            raise
        except Exception as e:                                # zlib.error, zstd errors
            raise GodotFormatError(f"damaged compressed resource: {e}") from e
        if len(out) > total or len(out) > _MAX_ITEMS:
            raise GodotFormatError("damaged compressed resource (wrong size)")
    if len(out) != total:
        raise GodotFormatError("damaged compressed resource (wrong size)")
    return bytes(out)


# ------------------------------------------------------------------ RSRC reader
class _Reader:
    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.b = data
        self.p = pos
        self.double = False                             # floats saved as 64 bit (REAL_T_IS_DOUBLE)

    def take(self, n: int) -> bytes:
        if n < 0 or self.p + n > len(self.b):
            raise GodotFormatError("truncated resource")
        v = self.b[self.p:self.p + n]
        self.p += n
        return v

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def i32(self) -> int:
        return struct.unpack("<i", self.take(4))[0]

    def u64(self) -> int:
        return struct.unpack("<Q", self.take(8))[0]

    def string(self) -> str:
        n = self.u32()
        return self.take(n).rstrip(b"\0").decode("utf-8", errors="replace")

    def count(self) -> int:
        n = self.u32()
        if n > _MAX_ITEMS:
            raise GodotFormatError(f"implausible element count {n}")
        return n

    def variant(self):
        t = self.u32()
        if t == 1:
            return None
        if t == 2:
            return bool(self.u32())
        if t == 3:
            return self.i32()
        if t == 40:
            return struct.unpack("<q", self.take(8))[0]
        if t == 4:
            return struct.unpack("<d", self.take(8))[0] if self.double else struct.unpack("<f", self.take(4))[0]
        if t == 41:
            return struct.unpack("<d", self.take(8))[0]
        if t in (5, 44):
            return self.string()
        if t == 26:
            n = self.u32() & 0x7FFFFFFF
            out = {}
            for _ in range(n):
                k = self.variant()
                out[k] = self.variant()
            return out
        if t == 30:
            return [self.variant() for _ in range(self.u32() & 0x7FFFFFFF)]
        if t == 31:
            n = self.count()
            v = self.take(n)
            self.take(-n % 4)
            return v
        if t == 32:
            n = self.count()
            return list(struct.unpack(f"<{n}i", self.take(4 * n)))
        if t == 34:
            return [self.string() for _ in range(self.count())]
        if t == 24:
            sub = self.u32()
            if sub == 0:
                return None
            raise GodotFormatError("resources with sub-objects are not supported")
        raise GodotFormatError(f"unsupported variant type {t}")


def load_resource(data: bytes) -> tuple[str, dict, tuple[int, int, int]]:
    """(type, properties, (major, minor, format)) of the main resource of a binary resource file."""
    # Offsets count from the start of the file (with the magic) or of the uncompressed stream (without).
    if data[:4] == b"RSCC":
        r = _Reader(uncompress_rscc(data), 0)
    elif data[:4] == b"RSRC":
        r = _Reader(data, 4)
    else:
        raise GodotFormatError("not a Godot binary resource")
    try:
        big_endian, _real64, major, minor, fmt = (r.u32() for _ in range(5))
        if big_endian:
            raise GodotFormatError("big-endian resource not supported")
        r.string()                                      # type of the file
        r.u64()                                         # import metadata offset
        flags = r.u32()
        r.u64()                                         # uid
        r.double = bool(flags & 4)                      # FORMAT_FLAG_REAL_T_IS_DOUBLE
        if flags & 8:                                   # FORMAT_FLAG_HAS_SCRIPT_CLASS
            r.string()
        r.take(11 * 4)
        names = [r.string() for _ in range(r.count())]
        for _ in range(r.count()):
            r.string()
            r.string()
            if flags & 2:
                r.u64()
        internal = [(r.string(), r.u64()) for _ in range(r.count())]
        if not internal:
            raise GodotFormatError("resource without content")
        r.p = internal[-1][1]                           # the main resource is the last one
        rtype = r.string()
        props: dict = {}
        for _ in range(r.count()):
            idx = r.u32()
            if idx & 0x80000000 or idx >= len(names):
                raise GodotFormatError("unsupported property name encoding")
            props[names[idx]] = r.variant()
    except (struct.error, TypeError, RecursionError) as e:     # TypeError: unhashable dictionary key
        raise GodotFormatError(f"damaged resource: {type(e).__name__}") from e
    return rtype, props, (major, minor, fmt)


# ------------------------------------------------------------------ translations
@dataclass
class TrEntry:
    key: str | None          # known for a plain Translation; None for OptimizedTranslation (hash only)
    key_hash: int            # OptimizedTranslation: hash_key(bucket func, key); 0 for plain
    bucket: int              # OptimizedTranslation: position of the bucket in bucket_table; -1 for plain
    text: str


@dataclass
class TranslationTable:
    locale: str
    kind: str                                      # "optimized" | "plain"
    entries: list[TrEntry]
    hash_table: list[int] = field(default_factory=list)       # uint32 values
    bucket_table: list[int] = field(default_factory=list)     # uint32 values
    version: tuple[int, int, int] = (4, 0, 5)


def read_translation(data: bytes) -> TranslationTable:
    rtype, props, version = load_resource(data)
    locale = props.get("locale", "en")             # "en" is the default, not saved
    if not isinstance(locale, str) or not _LOCALE_RE.fullmatch(locale):
        raise GodotFormatError(f"invalid locale {locale!r}")
    if rtype == "Translation":
        msgs = props.get("messages") or {}
        if not isinstance(msgs, dict):
            raise GodotFormatError("translation without messages")
        entries = [TrEntry(k, 0, -1, v if isinstance(v, str) else "")
                   for k, v in msgs.items() if isinstance(k, str)]
        return TranslationTable(locale, "plain", entries, version=version)
    if rtype != "OptimizedTranslation":
        raise GodotFormatError(f"unsupported translation type {rtype}")
    ht, bt, strings = props.get("hash_table"), props.get("bucket_table"), props.get("strings")
    if (not isinstance(ht, list) or not isinstance(bt, list) or not isinstance(strings, bytes)
            or not all(type(x) is int for x in ht) or not all(type(x) is int for x in bt)):
        raise GodotFormatError("damaged OptimizedTranslation")
    ht = [x & 0xFFFFFFFF for x in ht]
    bt = [x & 0xFFFFFFFF for x in bt]
    entries: list[TrEntry] = []
    i = 0
    while i < len(bt):
        if i + 2 > len(bt):
            raise GodotFormatError("damaged OptimizedTranslation bucket table")
        size, pos = bt[i], i
        i += 2
        if i + 4 * size > len(bt):
            raise GodotFormatError("damaged OptimizedTranslation bucket table")
        for _ in range(size):
            key, off, comp, uncomp = bt[i:i + 4]
            i += 4
            raw = strings[off:off + comp]
            if len(raw) != comp:
                raise GodotFormatError("damaged OptimizedTranslation strings")
            if comp != uncomp:
                raw = smaz_decompress(raw)
            entries.append(TrEntry(None, key, pos, raw.split(b"\0", 1)[0].decode("utf-8", errors="replace")))
    return TranslationTable(locale, "optimized", entries, ht, bt, version)


def hash_key(d: int, key: str, signed: bool = False) -> int:
    """OptimizedTranslation::hash. Godot before 4.5 read the bytes as signed ``char`` (``signed=True``):
    bytes >= 0x80 enter the hash sign-extended."""
    if d == 0:
        d = 0x1000193
    for c in key.encode("utf-8"):
        if signed and c >= 0x80:
            c |= 0xFFFFFF00
        d = ((d * 0x1000193) & 0xFFFFFFFF) ^ c
    return d


def signed_hash(version: tuple[int, ...]) -> bool:
    """True for resources of Godot 4.0–4.4 (see :func:`hash_key`)."""
    return tuple(version[:2]) < (4, 5)


def _is_prime(n: int) -> bool:
    if n < 2:
        return False
    if n % 2 == 0:
        return n == 2
    k = 3
    while k * k <= n:
        if n % k == 0:
            return False
        k += 2
    return True


def generate_tables(keys: list[str], signed: bool = False) -> tuple[list[int], list[int], list[int]]:
    """Hash and bucket tables for ``keys`` (OptimizedTranslation::generate without compression):
    (hash_table, bucket_table with zero string fields, entry index of every bucket element in order)."""
    if not keys:
        raise GodotFormatError("a translation needs at least one message")
    if len(set(keys)) != len(keys):
        raise GodotFormatError("duplicate translation keys")
    size = len(keys) + 1
    while not _is_prime(size):
        size += 1
    buckets: list[list[int]] = [[] for _ in range(size)]
    for idx, k in enumerate(keys):
        buckets[hash_key(0, k, signed) % size].append(idx)
    hash_table = [0xFFFFFFFF] * size
    bucket_table: list[int] = []
    order: list[int] = []
    for b, items in enumerate(buckets):
        if not items:
            continue
        d = 1
        while True:
            slots = [hash_key(d, keys[i], signed) for i in items]
            if len(set(slots)) == len(slots):
                break
            d += 1
        hash_table[b] = len(bucket_table)
        bucket_table += [len(items), d]
        for i, slot in zip(items, slots):
            bucket_table += [slot, 0, 0, 0]
            order.append(i)
    return hash_table, bucket_table, order


def _ustr(s: str) -> bytes:
    b = s.encode("utf-8") + b"\0"
    return struct.pack("<I", len(b)) + b


def write_optimized(table: TranslationTable, texts: list[str], locale: str, signed: bool | None = None) -> bytes:
    """An uncompressed ``RSRC`` OptimizedTranslation with ``texts[i]`` for ``table.entries[i]``.
    An optimized table keeps its hash and bucket tables exactly (only the strings change); a plain
    one gets new tables from its keys, hashed for the engine the game runs on (``signed``: see
    :func:`hash_key`; default from the resource version)."""
    if len(texts) != len(table.entries):
        raise ValueError("one text per entry needed")
    if table.kind == "optimized":
        ht = list(table.hash_table)
        bt = list(table.bucket_table)
        order = list(range(len(table.entries)))          # entries were read in bucket order
    else:
        keys = [e.key or "" for e in table.entries]
        ht, bt, order = generate_tables(keys, signed_hash(table.version) if signed is None else signed)
    strings = bytearray()
    i = 0
    n = 0
    while i < len(bt):
        size = bt[i]
        i += 2
        for _ in range(size):
            raw = texts[order[n]].encode("utf-8", errors="replace") + b"\0"
            bt[i + 1], bt[i + 2], bt[i + 3] = len(strings), len(raw), len(raw)
            strings += raw
            i += 4
            n += 1
    if n != len(texts):
        raise GodotFormatError("bucket table does not match the entries")
    major, minor, fmt = table.version
    names = ["locale", "hash_table", "bucket_table", "strings"]
    head = b"RSRC" + struct.pack("<5I", 0, 0, major, minor, fmt) + _ustr("OptimizedTranslation")
    head += struct.pack("<QIQ", 0, 0, 0) + b"\0" * 44
    head += struct.pack("<I", len(names)) + b"".join(_ustr(x) for x in names)
    head += struct.pack("<I", 0)                                         # external resources
    path = _ustr("local://1")
    offset = len(head) + 4 + len(path) + 8
    head += struct.pack("<I", 1) + path + struct.pack("<Q", offset)
    body = _ustr("OptimizedTranslation") + struct.pack("<I", 4)
    body += struct.pack("<II", 0, 5) + _ustr(locale)
    body += struct.pack("<III", 1, 32, len(ht)) + struct.pack(f"<{len(ht)}I", *ht)
    body += struct.pack("<III", 2, 32, len(bt)) + struct.pack(f"<{len(bt)}I", *bt)
    body += struct.pack("<III", 3, 31, len(strings)) + bytes(strings) + b"\0" * (-len(strings) % 4)
    return head + body + b"RSRC"
