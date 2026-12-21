"""Finding the message keys of an OptimizedTranslation, which stores only their hashes: candidate
strings from the game's scripts, scenes and data files are hashed and compared."""
from __future__ import annotations

import json
import re
from typing import Iterable

from .gdres import TranslationTable, hash_key, signed_hash

_DQ = re.compile(r'"((?:[^"\\\n]|\\.){1,4000})"')
_SQ = re.compile(r"'([^'\n]{1,4000})'")
_WORD = re.compile(r"[A-Za-z0-9_]{2,200}")
_RUN = re.compile(r"[^\x00-\x08\x0b-\x1f\x7f]{2,}")


class KeyMatcher:
    """Looks up candidate keys in one table the way Godot's ``get_message`` does."""

    def __init__(self, table: TranslationTable) -> None:
        self.ht = table.hash_table
        self.bt = table.bucket_table
        self.signed = signed_hash(table.version)
        self.index: dict[tuple[int, int], int] = {}          # (bucket position, element hash) -> entry
        for i, e in enumerate(table.entries):
            if e.bucket >= 0:
                self.index[(e.bucket, e.key_hash)] = i

    def match(self, candidate: str) -> int | None:
        if not self.ht or not candidate:
            return None
        pos = self.ht[hash_key(0, candidate, self.signed) % len(self.ht)]
        if pos == 0xFFFFFFFF or pos + 1 >= len(self.bt):
            return None
        return self.index.get((pos, hash_key(self.bt[pos + 1], candidate, self.signed)))

    def recover(self, candidates: Iterable[str]) -> dict[int, str]:
        """Entry index -> key; the first candidate that matches an entry wins."""
        found: dict[int, str] = {}
        for c in candidates:
            i = self.match(c)
            if i is not None and i not in found:
                found[i] = c
        return found


def candidates_from_text(text: str) -> set[str]:
    out: set[str] = set()
    for m in _DQ.finditer(text):
        raw = m.group(1)
        out.add(raw)
        if "\\" in raw:
            try:
                out.add(json.loads('"' + raw + '"'))
            except ValueError:
                pass
    out.update(m.group(1) for m in _SQ.finditer(text))
    out.update(_WORD.findall(text))
    return out


def candidates_from_binary(data: bytes) -> set[str]:
    text = data.decode("utf-8", errors="ignore")
    out = set(_RUN.findall(text))
    out |= candidates_from_text(text)
    return out
