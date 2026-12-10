"""Unreal localization resources (``.locres``, format version 3 "Optimized_CityHash64_UTF16").

Namespace and key hashes are CityHash64 (v1.1) of the UTF-16LE string, folded to 32 bits the way
``GetTypeHash(uint64)`` does; the source-string hash is CRC32 of the UTF-32LE source. Both were
checked against the game's own files."""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

from .binary import Reader, write_fstring

MAGIC = bytes.fromhex("0e147475674a03fc4a15909dc3377f1b")
VERSION = 3

_M = (1 << 64) - 1
_K0 = 0xC3A5C85C97CB3127
_K1 = 0xB492B66FBE98F273
_K2 = 0x9AE16A3B2F90404F
_KMUL = 0x9DDFEA08EB382D69


def _f64(s: bytes, i: int) -> int:
    return int.from_bytes(s[i:i + 8], "little")


def _f32(s: bytes, i: int) -> int:
    return int.from_bytes(s[i:i + 4], "little")


def _rot(v: int, shift: int) -> int:
    return v if shift == 0 else ((v >> shift) | (v << (64 - shift))) & _M


def _smix(v: int) -> int:
    return v ^ (v >> 47)


def _bswap(v: int) -> int:
    return int.from_bytes(v.to_bytes(8, "little"), "big")


def _hash_len16(u: int, v: int, mul: int = _KMUL) -> int:
    a = ((u ^ v) * mul) & _M
    a ^= a >> 47
    b = ((v ^ a) * mul) & _M
    b ^= b >> 47
    return (b * mul) & _M


def _len0to16(s: bytes) -> int:
    n = len(s)
    if n >= 8:
        mul = _K2 + n * 2
        a = (_f64(s, 0) + _K2) & _M
        b = _f64(s, n - 8)
        c = (_rot(b, 37) * mul + a) & _M
        d = ((_rot(a, 25) + b) * mul) & _M
        return _hash_len16(c, d, mul)
    if n >= 4:
        mul = _K2 + n * 2
        a = _f32(s, 0)
        return _hash_len16((n + (a << 3)) & _M, _f32(s, n - 4), mul)
    if n > 0:
        a, b, c = s[0], s[n >> 1], s[n - 1]
        y = (a + (b << 8)) & 0xFFFFFFFF
        z = n + (c << 2)
        return (_smix(((y * _K2) ^ (z * _K0)) & _M) * _K2) & _M
    return _K2


def _len17to32(s: bytes) -> int:
    n = len(s)
    mul = _K2 + n * 2
    a = (_f64(s, 0) * _K1) & _M
    b = _f64(s, 8)
    c = (_f64(s, n - 8) * mul) & _M
    d = (_f64(s, n - 16) * _K2) & _M
    return _hash_len16((_rot((a + b) & _M, 43) + _rot(c, 30) + d) & _M,
                       (a + _rot((b + _K2) & _M, 18) + c) & _M, mul)


def _len33to64(s: bytes) -> int:
    n = len(s)
    mul = _K2 + n * 2
    a = (_f64(s, 0) * _K2) & _M
    b = _f64(s, 8)
    c = _f64(s, n - 24)
    d = _f64(s, n - 32)
    e = (_f64(s, 16) * _K2) & _M
    f = (_f64(s, 24) * 9) & _M
    g = _f64(s, n - 8)
    h = (_f64(s, n - 16) * mul) & _M
    u = (_rot((a + g) & _M, 43) + (_rot(b, 30) + c) * 9) & _M
    v = (((a + g) ^ d) + f + 1) & _M
    w = (_bswap(((u + v) * mul) & _M) + h) & _M
    x = (_rot((e + f) & _M, 42) + c) & _M
    y = ((_bswap(((v + w) * mul) & _M) + g) * mul) & _M
    z = (e + f + c) & _M
    a = (_bswap(((x + z) * mul + y) & _M) + b) & _M
    b = (_smix(((z + a) * mul + d + h) & _M) * mul) & _M
    return (b + x) & _M


def _weak_hash32(s: bytes, i: int, a: int, b: int) -> tuple[int, int]:
    w, x, y, z = _f64(s, i), _f64(s, i + 8), _f64(s, i + 16), _f64(s, i + 24)
    a = (a + w) & _M
    b = _rot((b + a + z) & _M, 21)
    c = a
    a = (a + x + y) & _M
    b = (b + _rot(a, 44)) & _M
    return (a + z) & _M, (b + c) & _M


def city_hash64(s: bytes) -> int:
    """Google CityHash64, version 1.1 (the one Unreal Engine ships)."""
    n = len(s)
    if n <= 16:
        return _len0to16(s)
    if n <= 32:
        return _len17to32(s)
    if n <= 64:
        return _len33to64(s)
    x = _f64(s, n - 40)
    y = (_f64(s, n - 16) + _f64(s, n - 56)) & _M
    z = _hash_len16((_f64(s, n - 48) + n) & _M, _f64(s, n - 24))
    v = _weak_hash32(s, n - 64, n, z)
    w = _weak_hash32(s, n - 32, (y + _K1) & _M, x)
    x = (x * _K1 + _f64(s, 0)) & _M
    remaining = (n - 1) & ~63
    i = 0
    while True:
        x = (_rot((x + y + v[0] + _f64(s, i + 8)) & _M, 37) * _K1) & _M
        y = (_rot((y + v[1] + _f64(s, i + 48)) & _M, 42) * _K1) & _M
        x ^= w[1]
        y = (y + v[0] + _f64(s, i + 40)) & _M
        z = (_rot((z + w[0]) & _M, 33) * _K1) & _M
        v = _weak_hash32(s, i, (v[1] * _K1) & _M, (x + w[0]) & _M)
        w = _weak_hash32(s, i + 32, (z + w[1]) & _M, (y + _f64(s, i + 16)) & _M)
        z, x = x, z
        i += 64
        remaining -= 64
        if remaining == 0:
            break
    return _hash_len16((_hash_len16(v[0], w[0]) + _smix(y) * _K1 + z) & _M,
                       (_hash_len16(v[1], w[1]) + x) & _M)


def text_key_hash(s: str) -> int:
    """Hash of a namespace or key as stored in a version-3 locres."""
    if not s:
        return 0
    h = city_hash64(s.encode("utf-16-le"))
    return ((h & 0xFFFFFFFF) + (h >> 32) * 23) & 0xFFFFFFFF


def source_hash(s: str) -> int:
    """Hash of the source string a localized entry belongs to: ``FCrc::StrCrc32`` over the TCHARs
    (UTF-16 code units on Windows, so a surrogate pair counts as two), each widened to 32 bits."""
    units = s.encode("utf-16-le", errors="surrogatepass")
    wide = b"".join(units[i:i + 2] + b"\0\0" for i in range(0, len(units), 2))
    return zlib.crc32(wide)


@dataclass
class LocEntry:
    namespace: str
    key: str
    source_hash: int
    text: str


def read_locres(data: bytes, what: str = "locres") -> list[LocEntry]:
    if data[:16] != MAGIC:
        raise ValueError(f"{what}: not a locres file (or an old version)")
    r = Reader(data, 16, what)
    version = r.u8()
    if version != VERSION:
        raise ValueError(f"{what}: locres version {version} is not supported")
    strings_at = r.i64()
    r.u32()                                               # number of entries
    s = Reader(data, strings_at, what)
    strings = []
    for _ in range(_count(s)):
        strings.append(s.fstring())
        s.i32()                                           # reference count
    out = []
    for _ in range(_count(r)):
        r.u32()
        ns = r.fstring()
        for _ in range(_count(r)):
            r.u32()
            key = r.fstring()
            sh, index = r.u32(), r.i32()
            if not 0 <= index < len(strings):
                raise ValueError(f"{what}: bad string index")
            out.append(LocEntry(ns, key, sh, strings[index]))
    return out


def _count(r: Reader) -> int:
    n = r.i32()
    if not 0 <= n <= 10_000_000:
        raise ValueError(f"{r.what}: implausible count {n}")
    return n


def write_locres(entries: list[LocEntry]) -> bytes:
    """Version-3 locres; the first entry of a (namespace, key) wins, namespace order is kept."""
    namespaces: dict[str, dict[str, LocEntry]] = {}
    for e in entries:
        namespaces.setdefault(e.namespace, {}).setdefault(e.key, e)
    strings: list[str] = []
    index: dict[str, int] = {}
    refs: list[int] = []
    body = bytearray()
    count = 0
    for ns, keys in namespaces.items():
        body += struct.pack("<I", text_key_hash(ns)) + write_fstring(ns) + struct.pack("<I", len(keys))
        for key, e in keys.items():
            i = index.get(e.text)
            if i is None:
                i = index[e.text] = len(strings)
                strings.append(e.text)
                refs.append(0)
            refs[i] += 1
            count += 1
            body += struct.pack("<I", text_key_hash(key)) + write_fstring(key) + struct.pack("<Ii", e.source_hash, i)
    header = len(MAGIC) + 1 + 8 + 4 + 4
    out = bytearray(MAGIC) + bytes([VERSION])
    out += struct.pack("<qII", header + len(body), count, len(namespaces)) + body
    out += struct.pack("<i", len(strings))
    for text, n in zip(strings, refs):
        out += write_fstring(text) + struct.pack("<i", n)
    return bytes(out)
