"""Placeholder handling: shorten before sending, restore afterwards, validate."""
from __future__ import annotations

import re

PLACEHOLDER = re.compile(r"\[[^\[\]\s]+\]|\{[^{}]+\}|\\n|</?(?:color|b|i)[^>]*>")
_LONG_PREFIX = re.compile(r"\[([A-Z][A-Z0-9]{2,})_")
_SHORT_PREFIX = re.compile(r"\[([A-Z])_")


def mask(text: str) -> tuple[str, dict[str, str]]:
    """``[INITIATOR_nameDef]`` -> ``[A_nameDef]``. Returns masked text and inverse map."""
    mapping: dict[str, str] = {}

    def rep(m: re.Match) -> str:
        pre = m.group(1)
        if pre not in mapping and len(mapping) < 26:
            mapping[pre] = chr(ord("A") + len(mapping))
        return "[" + mapping.get(pre, pre) + "_"

    if _SHORT_PREFIX.search(text):          # text already uses one-letter prefixes – leave it alone
        return text, {}
    return _LONG_PREFIX.sub(rep, text), {v: k for k, v in mapping.items()}


def unmask(text: str, inverse: dict[str, str]) -> str:
    if not inverse:
        return text
    return _SHORT_PREFIX.sub(lambda m: "[" + inverse.get(m.group(1), m.group(1)) + "_", text)


def placeholders(text: str) -> set[str]:
    # gender switches like {PAWN_gender ? er : sie} may be added by the translator
    return {p for p in PLACEHOLDER.findall(text) if "?" not in p}


def placeholders_ok(source: str, translation: str) -> bool:
    return placeholders(source) == placeholders(translation)


def to_line(text: str) -> str:
    return text.replace("\r", "").replace("\n", "\\n").replace("\t", " ")


def from_line(line: str, original: str) -> str:
    return line.replace("\\n", "\n") if "\n" in original else line
