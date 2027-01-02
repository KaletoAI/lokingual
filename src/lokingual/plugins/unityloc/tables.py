"""The assets of Unity's Localization package, read from raw object bytes.

Only the beginning of each object is read, up to the last text; what follows (metadata objects) is kept
as it is. Layout: Localization 1.0 – 1.5."""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field

_CODE_RE = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{1,8})*")
_GUID_RE = re.compile(r"[0-9a-f]{32}(?:\[.*\])?")
_MAX_ITEMS, _MAX_ENTRIES = 10_000, 1_000_000


class TableError(ValueError):
    pass


@dataclass(slots=True)
class Entry:
    id: int
    text: str
    offset: int                     # of the text (its length field) in the object


@dataclass
class StringTable:
    name: str
    code: str
    entries: list[Entry] = field(default_factory=list)
    count_offset: int = 0           # the number of entries
    end: int = 0                    # right after the last entry


@dataclass
class SharedTable:
    name: str
    keys: dict[int, str] = field(default_factory=dict)


class _R:
    def __init__(self, raw: bytes, wide: bool = True):
        self.raw, self.pos, self.wide = raw, 0, wide

    def num(self, fmt: str) -> int:
        n = struct.calcsize(fmt)
        if self.pos + n > len(self.raw):
            raise TableError("unexpected end")
        v = struct.unpack_from("<" + fmt, self.raw, self.pos)[0]
        self.pos += n
        return v

    def skip(self, n: int) -> None:
        if self.pos + n > len(self.raw):
            raise TableError("unexpected end")
        self.pos += n

    def text(self) -> str:
        n = self.num("i")
        start = self.pos
        if n < 0:
            raise TableError("damaged text")
        self.skip(n + -n % 4)
        try:
            return self.raw[start:start + n].decode("utf-8")
        except UnicodeDecodeError as e:
            raise TableError("damaged text") from e

    def head(self) -> str:
        """Game object, enabled, script; returns the asset's name."""
        self.skip(28)
        return self.text()

    def metadata(self) -> None:
        """A list of references: 8 bytes each since Unity 2021.2, 4 before."""
        n = self.num("i")
        if not 0 <= n <= _MAX_ITEMS:
            raise TableError("damaged metadata")
        self.skip(n * (8 if self.wide else 4))

    def count(self) -> int:
        n = self.num("i")
        if not 0 <= n <= _MAX_ENTRIES or n * 16 > len(self.raw) - self.pos:
            raise TableError("damaged table")
        return n


def _both(read, raw: bytes):
    for wide in (True, False):
        try:
            return read(_R(raw, wide))
        except TableError:
            continue
    return None


def string_table(raw: bytes) -> StringTable | None:
    """The string table in ``raw``; None for any other object (an asset table, too: it has the same
    layout with asset ids as texts)."""
    def read(r: _R) -> StringTable:
        t = StringTable(r.head(), r.text())
        if not t.name or not _CODE_RE.fullmatch(t.code):
            raise TableError("not a string table")
        r.skip(12)                                    # shared table data
        r.metadata()
        t.count_offset = r.pos
        for _ in range(r.count()):
            eid, off = r.num("q"), r.pos
            t.entries.append(Entry(eid, r.text(), off))
            r.metadata()
        t.end = r.pos
        if len({e.id for e in t.entries}) != len(t.entries):
            raise TableError("not a string table")
        return t
    t = _both(read, raw)
    if t is None or (texts := [e.text for e in t.entries if e.text]) and all(map(_GUID_RE.fullmatch, texts)):
        return None
    return t


def shared_table(raw: bytes) -> SharedTable | None:
    """The names of a table collection's entries."""
    def read(r: _R) -> SharedTable:
        r.head()
        t = SharedTable(r.text())
        if not t.name or not _GUID_RE.fullmatch(r.text()):
            raise TableError("not shared table data")
        for _ in range(r.count()):
            eid = r.num("q")
            t.keys[eid] = r.text()
            r.metadata()
        return t
    return _both(read, raw)


def pack_text(text: str) -> bytes:
    b = text.encode("utf-8", "replace")
    return struct.pack("<i", len(b)) + b + b"\0" * (-len(b) % 4)


def splice(raw: bytes, changes: dict[int, str], *, insert: tuple[int, bytes] | None = None) -> bytes:
    """``raw`` with the texts at the given offsets replaced (and ``insert`` = (offset, bytes) put in)."""
    out, pos = [], 0
    steps = [(o, t) for o, t in changes.items()] + ([insert] if insert else [])
    for off, new in sorted(steps, key=lambda s: s[0]):
        if off < pos:
            raise TableError("overlapping texts")
        out.append(raw[pos:off])
        if isinstance(new, bytes):
            out.append(new)
            pos = off
        else:
            n = struct.unpack_from("<i", raw, off)[0]
            if n < 0 or off + 4 + n > len(raw):
                raise TableError("damaged text")
            out.append(pack_text(new))
            pos = off + 4 + n + -n % 4
    return b"".join(out) + raw[pos:]
