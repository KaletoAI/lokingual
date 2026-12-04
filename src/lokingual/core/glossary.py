"""User glossary: required translations of terms, names to keep, characters with their gender.

Two files per target language: one of the game (``<game data dir>/glossary-<lang>.json``) and
one shared by all games (``<data dir>/glossary-<lang>.json``); an entry of the game wins over a
shared entry with the same term. The terms found in a batch go into the prompt as one context
line; ``problems`` finds translations that do not follow the glossary (shown in the review)."""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from typing import Iterable

from .fsutil import atomic_write_json

FORMAT = "lokingual-glossary"
VERSION = 1
GENDERS = {"m": "male", "f": "female", "n": "neutral"}
GLOSSARY_HEAD = "# Glossary (required wording, context only, do not output this line): "
GLOSSARY_CHARS = 900           # max chars of the glossary line of a batch
TERM_MAX = 200                 # max chars of a term / translation / note
NOTE_MAX = 120


def _clip(value, n: int = TERM_MAX) -> str:
    return " ".join(str(value or "").split())[:n]


@dataclass
class Term:
    term: str
    translation: str = ""
    keep: bool = False                # keep the term as it is (names)
    case: bool = False                # match case
    note: str = ""
    gender: str = ""                  # "m" / "f" / "n" for characters, "" otherwise
    speaker: bool = False             # found as a speaker name in the game (character list)

    @classmethod
    def from_dict(cls, d: dict) -> "Term | None":
        if not isinstance(d, dict):
            return None
        term = _clip(d.get("term"))
        if not term:
            return None
        gender = d.get("gender") if d.get("gender") in GENDERS else ""
        return cls(term, _clip(d.get("translation")), d.get("keep") is True, d.get("case") is True,
                   _clip(d.get("note"), NOTE_MAX), gender, d.get("speaker") is True)

    def to_dict(self) -> dict:
        d = asdict(self)
        return {k: v for k, v in d.items() if v or k == "term"}

    @property
    def key(self) -> str:
        return self.term if self.case else self.term.casefold()

    def useful(self) -> bool:
        """Says something to the model."""
        return bool(self.keep or self.translation or self.gender or self.note)

    def expected(self) -> str:
        """What the translation must contain ("" = nothing to check)."""
        if self.keep:
            return self.term
        return self.translation

    def prompt_part(self) -> str:
        flags = []
        if self.gender:
            flags.append(f"{GENDERS[self.gender]} character")
        if self.keep:
            flags.append("keep as is")
        if self.note:
            flags.append(self.note)
        part = self.term
        if self.translation and not self.keep:
            part += f" => {self.translation}"
        return part + (f" ({', '.join(flags)})" if flags else "")


def _edge(ch: str) -> bool:
    """A word boundary makes sense at this end of a term (letters/digits of spaced scripts)."""
    return ch.isalnum() and ord(ch) < 0x2E80          # not CJK: those scripts have no spaces


_MARKUP = re.compile(r"\{[^{}]*\}|\[[^\[\]]*\]|<[^<>]*>|\\[A-Za-z]+\[[^\]]*\]")


def _plain(text: str) -> str:
    """``text`` with tags, placeholders and control codes blanked out (same length, so a term
    never matches inside markup like {color=#f00} or [PAWN_nameDef])."""
    return _MARKUP.sub(lambda m: " " * len(m.group(0)), text)


def _term_regex(t: Term) -> str:
    body = re.escape(t.term)
    if _edge(t.term[0]):
        body = r"(?<![\w'’])" + body
    if _edge(t.term[-1]):
        # English plurals/possessives of the term count as the term ("Moon Temples", "Mia's")
        tail = r"(?:e?s|'s)?" if t.term[-1].isascii() and t.term[-1].isalpha() else ""
        body += tail + r"(?!\w)"
    return body


def _norm(text: str) -> str:
    return " ".join(text.casefold().split())


class Glossary:
    def __init__(self, terms: Iterable[Term] = ()):
        merged: dict[str, Term] = {}
        for t in terms:
            if t and t.term and t.key not in merged:
                merged[t.key] = t
        self.terms: list[Term] = [t for t in merged.values() if t.useful()]
        self._characters: dict[str, Term] | None = None
        # longest terms first: "Moon Temple" before "Moon"
        ordered = sorted(enumerate(self.terms), key=lambda it: -len(it[1].term))
        self._patterns: list[tuple[re.Pattern, list[int]]] = []
        for case in (False, True):
            group = [(i, t) for i, t in ordered if t.case == case]
            for start in range(0, len(group), 200):           # keep each alternation small
                chunk = group[start:start + 200]
                pat = "|".join(f"(?P<t{i}>{_term_regex(t)})" for i, t in chunk)
                self._patterns.append((re.compile(pat, 0 if case else re.IGNORECASE), [i for i, _ in chunk]))

    def __bool__(self) -> bool:
        return bool(self.terms)

    def character(self, name: str) -> Term | None:
        """The glossary entry of a speaker name that has a gender (None if there is none)."""
        if not name:
            return None
        if self._characters is None:
            self._characters = {}
            for t in self.terms:
                if t.gender:
                    self._characters.setdefault(t.term, t)
                    self._characters.setdefault(t.term.casefold(), t)
        name = " ".join(name.split())
        t = self._characters.get(name) or self._characters.get(name.casefold())
        return t if t is not None and (not t.case or t.term == name) else None

    def matches(self, text: str) -> list[Term]:
        """Terms found in ``text`` (each once, in glossary order)."""
        if not self.terms or not text:
            return []
        text = _plain(text)
        hits: list[tuple[int, int, int]] = []             # (start, end, term index)
        for pat, _ids in self._patterns:
            for m in pat.finditer(text):
                if m.lastgroup:
                    hits.append((m.start(), m.end(), int(m.lastgroup[1:])))
        # the longest match wins where matches of different patterns overlap ("Fire Sword" > "Fire")
        taken: list[tuple[int, int]] = []
        found: set[int] = set()
        for start, end, i in sorted(hits, key=lambda h: (h[0] - h[1], h[0])):
            if any(start < e and s < end for s, e in taken):
                continue
            taken.append((start, end))
            found.add(i)
        return [self.terms[i] for i in sorted(found)]

    def line(self, sources: Iterable[str], budget: int = GLOSSARY_CHARS) -> str:
        """The glossary context line of a batch ("" when no term occurs in ``sources``)."""
        seen: dict[str, Term] = {}
        for s in sources:
            for t in self.matches(s):
                seen.setdefault(t.key, t)
        parts, left = [], budget - len(GLOSSARY_HEAD)
        for t in seen.values():
            p = t.prompt_part()
            if len(p) + 2 > left:
                continue
            parts.append(p)
            left -= len(p) + 2
        return GLOSSARY_HEAD + "; ".join(parts) if parts else ""

    def problems(self, source: str, translation: str) -> list[Term]:
        """Terms of ``source`` whose required wording is missing in ``translation``. Inflected
        forms pass when they keep the start of the word (Mondtempel → Mondtempels)."""
        if not translation:
            return []
        out = []
        have = _norm(translation)
        for t in self.matches(source):
            want = _norm(t.expected())
            if not want:
                continue
            stem = want[:-2] if len(want) >= 6 and " " not in want else want
            if stem not in have:
                out.append(t)
        return out


# ------------------------------------------------------------------ files
def game_path(game_dir: str, lang: str) -> str:
    return os.path.join(game_dir, f"glossary-{lang}.json")


def shared_path(data_root: str, lang: str) -> str:
    return os.path.join(data_root, f"glossary-{lang}.json")


def load_terms(path: str) -> list[Term]:
    """Terms of a glossary file ([] if it does not exist). Raises ValueError for a damaged file."""
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"{path}: {e}") from None
    raw = data.get("terms") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        raise ValueError(f"{path}: not a glossary file")
    return [t for t in (Term.from_dict(d) for d in raw) if t]


def save_terms(path: str, terms: Iterable[Term]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    atomic_write_json(path, {"format": FORMAT, "version": VERSION,
                             "terms": [t.to_dict() for t in terms if t.term.strip()]}, indent=1)


def load(game_dir: str, data_root: str, lang: str) -> Glossary:
    """The glossary of a game: its own terms first, then the shared ones. A damaged file is
    skipped (the editor reports it)."""
    terms: list[Term] = []
    for p in (game_path(game_dir, lang), shared_path(data_root, lang)):
        try:
            terms += load_terms(p)
        except ValueError:
            pass
    return Glossary(terms)

