"""Godot 4 project settings: reading ``project.binary`` and writing the ``override.cfg`` that points the
game at Lokingual's translation files."""
from __future__ import annotations

import struct

from .pck import GodotFormatError

TRANSLATIONS = "internationalization/locale/translations"
_MAX_ITEMS = 10_000_000


class _Reader:
    def __init__(self, data: bytes, pos: int = 0, end: int | None = None) -> None:
        self.b = data
        self.p = pos
        self.end = len(data) if end is None else end

    def take(self, n: int) -> bytes:
        if n < 0 or self.p + n > self.end:
            raise GodotFormatError("truncated project settings")
        v = self.b[self.p:self.p + n]
        self.p += n
        return v

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def string(self) -> str:
        n = self.u32()
        raw = self.take(n)
        self.take(-n % 4)
        return raw.rstrip(b"\0").decode("utf-8", errors="replace")

    def count(self) -> int:
        n = self.u32() & 0x7FFFFFFF
        if n > _MAX_ITEMS:
            raise GodotFormatError(f"implausible element count {n}")
        return n

    def variant(self):
        """A value in Godot's ``encode_variant`` format (only the types settings need)."""
        header = self.u32()
        t, wide = header & 0xFF, bool(header & (1 << 16))
        if t == 0:
            return None
        if t == 1:
            return bool(self.u32())
        if t == 2:
            return struct.unpack("<q" if wide else "<i", self.take(8 if wide else 4))[0]
        if t == 3:
            return struct.unpack("<d" if wide else "<f", self.take(8 if wide else 4))[0]
        if t in (4, 21):
            return self.string()
        if t == 34:
            return [self.string() for _ in range(self.count())]
        if t == 27:
            out = {}
            for _ in range(self.count()):
                k = self.variant()
                out[k if isinstance(k, (str, int, float, bool)) or k is None else repr(k)] = self.variant()
            return out
        if t == 28:
            return [self.variant() for _ in range(self.count())]
        raise _Unknown(t)


class _Unknown(Exception):
    pass


def read_project_binary(data: bytes) -> dict[str, object]:
    """All settings of a ``project.binary``; values of types Lokingual does not read are None."""
    if data[:4] != b"ECFG":
        raise GodotFormatError("not a Godot project.binary")
    r = _Reader(data, 4)
    out: dict[str, object] = {}
    try:
        for _ in range(r.count()):
            key = r.take(r.u32()).rstrip(b"\0").decode("utf-8", errors="replace")
            size = r.u32()
            start = r.p
            r.take(size)
            try:
                out[key] = _Reader(data, start, start + size).variant()
            except (_Unknown, GodotFormatError, RecursionError):
                out[key] = None
    except struct.error as e:
        raise GodotFormatError(f"damaged project.binary: {e}") from e
    return out


def translation_paths(settings: dict) -> list[str]:
    raw = settings.get(TRANSLATIONS)
    return [p for p in raw if isinstance(p, str) and p] if isinstance(raw, list) else []


def _escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def override_cfg(translations: list[str], header: str) -> str:
    """``override.cfg`` text that replaces the project's translation list. ``header`` becomes comment
    lines at the top (the first one is Lokingual's marker)."""
    lines = [("; " + line).rstrip() for line in header.splitlines()]
    body = ", ".join(f'"{_escape(p)}"' for p in translations)
    return "\n".join(lines) + f"\n\n[internationalization]\n\nlocale/translations=PackedStringArray({body})\n"


def is_lokingual_override(text: str, marker: str) -> bool:
    first = (text or "").lstrip("\ufeff").split("\n", 1)[0]
    return first.startswith("; ") and marker in first
