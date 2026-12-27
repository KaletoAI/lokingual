"""The language table of I2 Localization 2.8+ (``LanguageSourceAsset`` / ``LanguageSource``) as Unity
stores it: all terms with one text per language, then the languages, then settings."""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

HEAD = 28                    # game object, enabled, script: in front of the object's name
SOURCE_FLAGS = 12            # three booleans between the name and the terms
MAX_LANGUAGES = 200
MAX_TERMS = 2_000_000
TEXT_TERM = 0                # eTermType.Text; the others name fonts, sprites, sounds …
UPDATE_NEVER = 1             # eGoogleUpdateFrequency.Never


class I2FormatError(ValueError):
    """The object is not an I2 language table Lokingual knows."""


@dataclass
class Term:
    name: str
    type: int
    texts: list[bytes]
    flags: bytearray
    touch: list[bytes]

    def text(self, i: int) -> str:
        return self.texts[i].decode("utf-8", "surrogateescape")


@dataclass
class Language:
    name: str
    code: str
    flags: int = 0


@dataclass
class I2Table:
    head: bytes
    terms: list[Term]
    middle: bytes                      # between terms and languages
    languages: list[Language]
    tail: bytes
    asset_name: str = ""
    _e: str = field(default="<", repr=False)

    def add_language(self, name: str, code: str, like: int) -> int:
        """A new language whose texts start as copies of language ``like``; returns its index."""
        for t in self.terms:
            t.texts.append(t.texts[like])
            t.flags.append(0)
            if t.touch:
                t.touch.append(t.touch[like])
        self.languages.append(Language(name, code))
        return len(self.languages) - 1

    def to_bytes(self) -> bytes:
        e = self._e
        out: list[bytes] = [self.head, struct.pack(e + "i", len(self.terms))]

        def put(b: bytes) -> None:
            out.append(struct.pack(e + "i", len(b)) + b + b"\0" * (-len(b) % 4))

        for t in self.terms:
            put(t.name.encode("utf-8", "surrogateescape"))
            out.append(struct.pack(e + "2i", t.type, len(t.texts)))
            for x in t.texts:
                put(x)
            put(bytes(t.flags))
            out.append(struct.pack(e + "i", len(t.touch)))
            for x in t.touch:
                put(x)
        out.append(self.middle)
        out.append(struct.pack(e + "i", len(self.languages)))
        for lang in self.languages:
            put(lang.name.encode("utf-8", "surrogateescape"))
            put(lang.code.encode("utf-8", "surrogateescape"))
            out.append(bytes([lang.flags, 0, 0, 0]))
        out.append(self.tail)
        return b"".join(out)

    def stop_online_update(self) -> bool:
        """Switch off the download of texts from the developer's Google sheet, which would replace the
        table at runtime. True when it was on."""
        pos = self._update_frequency()
        if pos is None:
            return False
        freq = struct.unpack_from(self._e + "i", self.tail, pos)[0]
        if freq == UPDATE_NEVER:
            return False
        self.tail = self.tail[:pos] + struct.pack(self._e + "i", UPDATE_NEVER) + self.tail[pos + 4:]
        return True

    def _update_frequency(self) -> int | None:
        """Offset of the update frequency in the tail, None when the tail has an unknown layout. Newer
        versions of I2 have a password after the four strings of the sheet, older ones do not."""
        for strings in (4, 5):
            c = _Cursor(self.tail, self._e)
            try:
                c.skip(8)                          # ignore device language, unloading
                for _ in range(strings):           # URL, key, sheet name, version (, password)
                    c.raw()
                pos = c.pos
                known = 0 <= c.int() <= 10 and 0 <= c.int() <= 10 and 0 <= c.int() <= 5
                c.skip(4)                          # delay
                c.skip(12 * c.count(MAX_TERMS))    # assets
            except I2FormatError:
                continue
            if known and c.pos == len(self.tail):
                return pos
        return None


class _Cursor:
    def __init__(self, data: bytes, endian: str, pos: int = 0):
        self.data, self.pos, self.e = data, pos, endian

    def skip(self, n: int) -> None:
        if self.pos + n > len(self.data):
            raise I2FormatError("unexpected end")
        self.pos += n

    def int(self) -> int:
        p = self.pos
        self.skip(4)
        return struct.unpack_from(self.e + "i", self.data, p)[0]

    def raw(self) -> bytes:
        n = self.int()
        if n < 0:
            raise I2FormatError("negative length")
        p = self.pos
        self.skip(n)
        self.skip(-n % 4)
        return self.data[p:p + n]

    def count(self, limit: int) -> int:
        n = self.int()
        if not 0 <= n <= limit:
            raise I2FormatError(f"implausible count {n}")
        return n


def table_start(head: bytes, endian: str = "<") -> int:
    """Offset of the term count in a MonoBehaviour that may be a language table; I2FormatError when its
    first bytes already rule that out (``head``: at least the bytes up to the first term)."""
    c = _Cursor(head, endian, HEAD)
    if len(c.raw()) > 200:
        raise I2FormatError("no table")
    for _ in range(SOURCE_FLAGS // 4):
        if c.int() not in (0, 1):
            raise I2FormatError("no table")
    return c.pos


def looks_like_table(head: bytes, endian: str = "<") -> bool:
    """Cheap check on the first bytes: header, term count, first term's name, type, language count."""
    try:
        c = _Cursor(head, endian, table_start(head, endian))
        if not c.count(MAX_TERMS):
            return False
        name = c.raw()
        return bool(name) and b"\0" not in name and 0 <= c.int() <= 20 and 0 < c.int() <= MAX_LANGUAGES
    except I2FormatError:
        return False


def parse_table(data: bytes, endian: str = "<") -> I2Table:
    start = table_start(data, endian)
    c = _Cursor(data, endian, start)
    terms: list[Term] = []
    for _ in range(c.count(MAX_TERMS)):
        name, typ = c.raw().decode("utf-8", "surrogateescape"), c.int()
        texts = [c.raw() for _ in range(c.count(MAX_LANGUAGES))]
        flags = bytearray(c.raw())
        touch = [c.raw() for _ in range(c.count(MAX_LANGUAGES))]
        if len(flags) != len(texts) or (touch and len(touch) != len(texts)):
            raise I2FormatError("unknown term layout")
        terms.append(Term(name, typ, texts, flags, touch))
    middle = c.pos
    c.skip(8)                                      # case-insensitive terms, missing translation
    c.raw()                                        # term of the app name
    middle_end = c.pos
    languages = []
    for _ in range(c.count(MAX_LANGUAGES)):
        name, code = (c.raw().decode("utf-8", "surrogateescape") for _ in range(2))
        p = c.pos
        c.skip(4)
        languages.append(Language(name, code, data[p]))
    if not languages or not terms or any(len(t.texts) != len(languages) for t in terms):
        raise I2FormatError("texts and languages do not match")
    name = _Cursor(data, endian, HEAD).raw().decode("utf-8", "replace")
    table = I2Table(data[:start], terms, data[middle:middle_end], languages, data[c.pos:], name, endian)
    if table.to_bytes() != data:                   # writing must reproduce the game's data exactly
        raise I2FormatError("unknown table layout")
    return table
