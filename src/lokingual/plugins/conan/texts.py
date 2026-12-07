"""Finding localizable texts (``FText``) in cooked Unreal packages, and protecting rich-text markup.

A cooked package stores an ``FText`` with "base" history as
``u32 flags, i8 history type (0), FString namespace, FString key, FString source``. Packages of
UE5 (Zen format, unversioned properties) carry no schema we could use without the game's type
mappings, so the data is scanned for that byte pattern: every 32-hex-digit key (the GUID keys the
editor assigns) is checked backwards for a plausible namespace, history type and flags and
forwards for the source string."""
from __future__ import annotations

import re
import struct

from ...core.units import is_translatable
from .binary import read_fstring_at

_KEY = re.compile(rb"\x21\x00\x00\x00([0-9A-Fa-f]{32})\x00")
_MAX_NAMESPACE = 512
_MAX_SOURCE = 100_000
_MAX_FLAGS = 0x400


def _namespace_before(data: bytes, key_at: int) -> str | None:
    """The namespace FString that ends right before ``key_at``, if preceded by history type 0 and
    plausible text flags."""
    for length in range(0, _MAX_NAMESPACE * 2 + 1):
        q = key_at - 4 - length
        if q < 5:
            return None
        n = struct.unpack_from("<i", data, q)[0]
        if n == length and (length == 0 or data[key_at - 1] == 0):
            ns = bytes(data[q + 4:key_at - 1]).decode("latin-1") if length else ""
        elif length and length % 2 == 0 and n == -(length // 2) and data[key_at - 2:key_at] == b"\0\0":
            ns = bytes(data[q + 4:key_at - 2]).decode("utf-16-le", errors="replace")
        else:
            continue
        if data[q - 1] != 0 or "\0" in ns:                # history type: Base
            continue
        if struct.unpack_from("<I", data, q - 5)[0] < _MAX_FLAGS:
            return ns
    return None


def scan_texts(data: bytes) -> list[tuple[str, str, str]]:
    """(namespace, key, source) of every base-history FText found in ``data``, in order."""
    out = []
    for m in _KEY.finditer(data):
        ns = _namespace_before(data, m.start())
        if ns is None:
            continue
        src = read_fstring_at(data, m.end(), _MAX_SOURCE)
        if src is None or not src[0].strip():
            continue
        out.append((ns, m.group(1).decode("ascii"), src[0]))
    return out


# ------------------------------------------------------------------ rich text
# UE rich text: <Style>…</>, <img id="x"/>, <span style="italic">. They become {<…>} placeholders,
# which Lokingual's translator keeps intact.
_TAG = re.compile(r"</>|<[A-Za-z_][\w.\-]*(?:\s[^<>{}\r\n]*)?/?>")
_ENCODED = re.compile(r"\{(</>|<[A-Za-z_][\w.\-]*(?:\s[^<>{}\r\n]*)?/?>)\}")


def encode(text: str) -> str:
    """Rich-text tags -> ``{<tag>}`` placeholders; ``decode(encode(s)) == s`` for every string."""
    return _TAG.sub(lambda m: "{" + m.group(0) + "}", text)


def decode(text: str) -> str:
    return _ENCODED.sub(lambda m: m.group(1), text)


# ------------------------------------------------------------------ filter
_LOREM = re.compile(r"^\s*lorem ipsum", re.I)
_PLACEHOLDER_WORDS = frozenset({"dummy", "text", "new text", "textblock", "text block", "placeholder"})


def is_text(source: str) -> bool:
    """False for strings that need no translation: no natural language, Lorem ipsum, widget
    defaults like "Text" or "Dummy"."""
    t = _TAG.sub(" ", source).strip()              # markup is no text: "<b>700</>" is a number
    if not is_translatable(t) or _LOREM.match(t):
        return False
    return t.lower() not in _PLACEHOLDER_WORDS
