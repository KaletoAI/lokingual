"""Control-code encoding and decoding for RPG Maker MV/MZ texts.

RPG Maker control codes (``\\C[2]``, ``\\.``, ``\\^``, ``\\{``, ``\\n<Name>``, …) are
converted into ``{…}`` placeholders so Lokingual's translator and placeholder
validator preserve them intact, with ``decode(encode(s)) == s`` for every string.
"""
from __future__ import annotations

import re

from ...core.units import is_translatable as _core_is_translatable

_ENCODE_RE = re.compile(
    r"\\([A-Za-z]+(?:\[[^\[\]{}\r\n]*\])?)"   # \Letters or \Letters[...]
    r"|\\([.|!><^$\\])"                       # \. \| \! \> \< \^ \$ \\
    r"|\\([{}])"                              # \{ \}
    r"|([{}])"                                # literal { }
)

_CODE_TOKEN_RE = re.compile(r"[A-Za-z]+(?:\[[^\[\]{}\r\n]*\])?")
_SINGLE_ESCAPES = frozenset(".|!><^$\\")
_SPECIAL_DECODE = {
    "+": r"\{",
    "-": r"\}",
    "(": "{",
    ")": "}",
}
_DECODE_RE = re.compile(r"\{([^{}]+)\}")
# Script code some games keep in text fields (e.g. an actor profile evaluated by a plugin):
# references to engine globals, or a whole text that is a single function call.
_SCRIPT_RE = re.compile(r"\$(?:game|data)[A-Z]\w*|^\s*[A-Za-z_$][\w$.]*\([\s\S]*\)\s*;?\s*$")


def _encode_match(m: re.Match[str]) -> str:
    if m.group(1) is not None:
        return "{" + m.group(1) + "}"
    if m.group(2) is not None:
        return "{" + m.group(2) + "}"
    if m.group(3) is not None:
        return "{+}" if m.group(3) == "{" else "{-}"
    return "{(}" if m.group(4) == "{" else "{)}"


def encode(text: str) -> str:
    """Encode RPG Maker control codes and literal braces into ``{…}`` tokens."""
    if not text:
        return text
    return _ENCODE_RE.sub(_encode_match, text)


def _is_valid_token(tok: str) -> bool:
    return tok in _SPECIAL_DECODE or tok in _SINGLE_ESCAPES or _CODE_TOKEN_RE.fullmatch(tok) is not None


def _decode_match(m: re.Match[str]) -> str:
    tok = m.group(1)
    if tok in _SPECIAL_DECODE:
        return _SPECIAL_DECODE[tok]
    if tok in _SINGLE_ESCAPES or _CODE_TOKEN_RE.fullmatch(tok) is not None:
        return "\\" + tok
    return m.group(0)


def decode(text: str) -> str:
    """Inverse of :func:`encode` (only touches valid ``{…}`` tokens without inner braces)."""
    if not text or "{" not in text:
        return text
    return _DECODE_RE.sub(_decode_match, text)


def is_translatable(source: str) -> bool:
    """Check whether an ``encode()``d RPG Maker string contains translatable natural language.

    Tokens like ``{C[2]}`` contain ``[2]`` inside ``{…}``, which ``core.units.is_translatable``
    would split via ``_TAG`` before ``_PLACEHOLDER``. Normalising encoded tokens to ``{0}``
    lets ``core.units.is_translatable`` evaluate the surrounding text accurately.
    """
    if not source:
        return False
    normalised = _DECODE_RE.sub(lambda m: "{0}" if _is_valid_token(m.group(1)) else m.group(0), source)
    return _core_is_translatable(normalised)


def looks_like_script(text: str) -> bool:
    """True for JavaScript the game evaluates rather than shows (``$gameSwitches.value(3)``,
    ``hide_choice(3, "...")``); translating it would break the game."""
    return bool(text) and _SCRIPT_RE.search(text) is not None
