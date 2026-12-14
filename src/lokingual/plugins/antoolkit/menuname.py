"""Rename the Spanish menu entry in ``Assembly-CSharp.dll`` (#US user-string heap).

Newer ANToolkit games load only four fixed translation files (``es_translation.tjson``,
``ja_translation.tjson``, ``ru_translation.tjson``, ``zh-CN_translation.tjson``) and have no
``customtranslated_*.json`` support. Lokingual uses the Spanish slot (Latin fonts) and replaces its
56-character menu label in place with a space-padded label of the same byte length, recomputing the
trailing #US flag byte so no metadata offsets or heap sizes change.
"""
from __future__ import annotations

ORIGINAL = "Spanish Machine Translated / Español traducido a máquina"
LOKINGUAL_SUFFIX = " (Lokingual)"
_CHAR_LEN = len(ORIGINAL)                    # 56 UTF-16 code units -> 112 bytes
_BYTE_LEN = _CHAR_LEN * 2
_ENTRY_LEN = 1 + _BYTE_LEN + 1               # 0x71 + 112 UTF-16LE bytes + 1 flag byte = 114 bytes
_LEN_PREFIX = bytes([_BYTE_LEN + 1])         # 0x71 = 113
_ORIG_HEAD = _LEN_PREFIX + ORIGINAL.encode("utf-16-le")
_SUFFIX_UTF16 = LOKINGUAL_SUFFIX.encode("utf-16-le")


def us_flag_byte(encoded_utf16le: bytes) -> int:
    """Trailing flag byte of a CLI ``#US`` blob entry as emitted by C# compilers: 1 iff any UTF-16
    code unit is >= 0x80 or in 0x01..0x08, 0x0E..0x1F, 0x27, 0x2D or 0x7F; else 0."""
    for i in range(0, len(encoded_utf16le), 2):
        u = encoded_utf16le[i] | (encoded_utf16le[i + 1] << 8)
        if u >= 0x80 or 0x01 <= u <= 0x08 or 0x0E <= u <= 0x1F or u in (0x27, 0x2D, 0x7F):
            return 1
    return 0


def _encode_entry(new_name: str) -> bytes:
    if not isinstance(new_name, str) or len(new_name) > _CHAR_LEN:
        raise ValueError(f"Menu name {new_name!r} exceeds {_CHAR_LEN} characters")
    padded = new_name.ljust(_CHAR_LEN)
    raw = padded.encode("utf-16-le")
    if len(raw) != _BYTE_LEN:
        raise ValueError(f"Menu name {new_name!r} does not encode to {_BYTE_LEN} UTF-16LE bytes")
    return _LEN_PREFIX + raw + bytes([us_flag_byte(raw)])


def _find_original_entries(data: bytes) -> list[int]:
    out: list[int] = []
    idx = 0
    limit = len(data) - _ENTRY_LEN
    while idx <= limit:
        pos = data.find(_ORIG_HEAD, idx)
        if pos < 0 or pos > limit:
            break
        if data[pos + 1 + _BYTE_LEN] in (0, 1):
            out.append(pos)
        idx = pos + 1
    return out


def _find_lokingual_entries(data: bytes) -> list[int]:
    candidates: set[int] = set()
    idx = 0
    limit = len(data) - _ENTRY_LEN
    while True:
        s_pos = data.find(_SUFFIX_UTF16, idx)
        if s_pos < 0:
            break
        # Entry starts at pos; UTF-16LE text is at [pos + 1 : pos + 1 + _BYTE_LEN].
        lo = max(0, s_pos + len(_SUFFIX_UTF16) - _BYTE_LEN - 1)
        hi = min(limit, s_pos - 1)
        for pos in range(lo, hi + 1):
            if (s_pos - (pos + 1)) % 2 == 0 and data[pos] == 0x71 and data[pos + 1 + _BYTE_LEN] in (0, 1):
                candidates.add(pos)
        idx = s_pos + 1

    out: list[int] = []
    for pos in sorted(candidates):
        try:
            text = data[pos + 1 : pos + 1 + _BYTE_LEN].decode("utf-16-le")
        except UnicodeDecodeError:
            continue
        if "\x00" not in text and text.rstrip(" ").endswith(LOKINGUAL_SUFFIX):
            out.append(pos)
    return out


def patch(current: bytes, new_name: str) -> tuple[bytes, str]:
    """Rewrite the Spanish menu string (or an earlier ``… (Lokingual)`` string) in ``current`` to
    ``new_name`` (padded to 56 chars).

    Returns ``(new_bytes, state)`` where ``state`` is one of ``"patched"``, ``"renamed"``,
    ``"already"`` or ``"unknown"`` (``current`` returned unchanged).
    """
    replacement = _encode_entry(new_name)
    orig = _find_original_entries(current)
    lok = _find_lokingual_entries(current)

    if len(orig) == 1 and not lok:
        pos = orig[0]
        return current[:pos] + replacement + current[pos + _ENTRY_LEN :], "patched"
    if len(lok) == 1 and not orig:
        pos = lok[0]
        if current[pos : pos + _ENTRY_LEN] == replacement:
            return current, "already"
        return current[:pos] + replacement + current[pos + _ENTRY_LEN :], "renamed"
    return current, "unknown"
