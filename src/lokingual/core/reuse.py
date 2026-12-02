"""Reuse existing translations for equal or very similar strings.

``normalize`` makes strings comparable that differ only in case, spacing, trailing punctuation or
the *names* of pawn placeholders: "{PAWN_nameShort} smiled." and "{OBSERVED_nameShort} smiled"
both become "{A_nameShort} smiled". The bracket kind and the symbol after the prefix stay, so
``[A_x]`` never equals ``{A_x}``.

- exact reuse: an untranslated string whose normalised form equals that of a translated one gets
  that translation, with the placeholders mapped back to its own (``map_translation``);
- fuzzy: the best translated string with a similarity >= ``SIMILAR`` (difflib ratio of the
  normalised texts) is offered as context to the model and as suggestion in the review.

``ReuseIndex`` keeps both lookups fast for large memories (100k strings): exact matches by a dict,
fuzzy candidates through an inverted index of the rarest words of a string plus a length window.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from itertools import compress
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable, Iterable

from . import masking

SIMILAR = 0.9                  # minimum similarity for a fuzzy match (characters)
SIMILAR_WORDS = 0.7            # ... and of the word sequence ("{0} won {1}" is not "{0} on {1}")
MIN_FUZZY_CHARS = 20           # shorter strings are only reused exactly (one letter changes the meaning)
RARE_TOKENS = 4                # candidate lookup uses this many of the rarest words of a string
MAX_CANDIDATES = 60            # compared exactly (difflib) per string
_LEN_WINDOW = SIMILAR / (2 - SIMILAR)        # ratio >= t needs min/max length >= t / (2 - t)

_PREFIX = re.compile(r"^([\[{])([A-Z][A-Z0-9]*)_")     # pawn prefix: [INITIATOR_nameDef], {PAWN_gender ? a : b}
_INDEX = re.compile(r"^\{(\d+)")                         # keyed argument: {0}, {1:F0}
_TRAIL = re.compile(r"[\s.!?…:;,]+$")
_SPACE = re.compile(r"[ \t ]+")
_WORD = re.compile(r"\w+", re.UNICODE)


@dataclass
class _Sig:
    norm: str
    prefixes: list[str]        # pawn prefixes in order of first appearance
    indices: list[str]         # {n} argument numbers in order of first appearance


def _signature(text: str) -> _Sig:
    prefixes: list[str] = []
    indices: list[str] = []
    parts: list[str] = []
    pos = 0
    for m in masking.PLACEHOLDER.finditer(text):
        parts.append(_text_part(text[pos:m.start()]))
        tok = m.group(0)
        pm = _PREFIX.match(tok)
        if pm:
            if pm.group(2) not in prefixes:
                prefixes.append(pm.group(2))
            tok = pm.group(1) + _letter(prefixes.index(pm.group(2))) + "_" + tok[pm.end():]
        else:
            im = _INDEX.match(tok)
            if im:
                if im.group(1) not in indices:
                    indices.append(im.group(1))
                tok = "{#" + str(indices.index(im.group(1))) + tok[im.end():]
        parts.append(tok)
        pos = m.end()
    parts.append(_text_part(text[pos:]))
    norm = "".join(parts).strip()
    trail = _TRAIL.search(norm)
    if trail:                  # a question stays a question: "Ready?" is not "Ready."
        norm = norm[:trail.start()] + ("?" if "?" in trail.group(0) else "")
    return _Sig(norm, prefixes, indices)


def _letter(i: int) -> str:
    return chr(ord("A") + i) if i < 26 else f"Z{i}"


def _text_part(s: str) -> str:
    s = s.lower()
    s = _SPACE.sub(" ", s)
    return re.sub(r" ?\n ?", "\n", s)


def normalize(text: str) -> str:
    """Comparable form: lowercase text, collapsed spaces, no trailing punctuation (except that a
    question keeps one "?"), pawn prefixes
    and {n} arguments replaced by positional tokens (placeholder symbols keep their case)."""
    return _signature(text).norm


def _trailing(text: str) -> str:
    m = _TRAIL.search(text)
    return m.group(0).strip() if m else ""


def map_translation(source: str, reused_source: str, reused_dst: str) -> str | None:
    """The translation of ``reused_source`` adapted to ``source`` (equal after normalising): pawn
    prefixes and {n} arguments renamed to those of ``source``, first-letter case and trailing
    punctuation adjusted. None when the mapping is not unambiguous or the result would not keep
    the placeholders of ``source``."""
    a, b = _signature(source), _signature(reused_source)
    if a.norm != b.norm or len(a.prefixes) != len(b.prefixes) or len(a.indices) != len(b.indices):
        return None
    pmap = dict(zip(b.prefixes, a.prefixes))
    imap = dict(zip(b.indices, a.indices))
    bad = False

    def fix(m: re.Match) -> str:
        nonlocal bad
        tok = m.group(0)
        pm = _PREFIX.match(tok)
        if pm:
            if pm.group(2) not in pmap:
                bad = True                     # a pawn the reused source does not have
                return tok
            return pm.group(1) + pmap[pm.group(2)] + "_" + tok[pm.end():]
        im = _INDEX.match(tok)
        if im:
            if im.group(1) not in imap:
                bad = True
                return tok
            return "{" + imap[im.group(1)] + tok[im.end():]
        return tok

    dst = masking.PLACEHOLDER.sub(fix, reused_dst)
    if bad:
        return None
    # trailing punctuation: "Hello." -> "Hallo." reused for "Hello!" gives "Hallo!"
    t_src, t_old, t_dst = _trailing(source), _trailing(reused_source), _trailing(dst)
    if t_src != t_old:
        if t_dst != t_old:
            return None                       # the translation changed the punctuation: unclear
        body = dst.rstrip()
        body = body[:len(body) - len(t_dst)] if t_dst else body
        dst = body + t_src
    # first letter: "smiled" vs "Smiled"
    s0, o0 = source.lstrip()[:1], reused_source.lstrip()[:1]
    d = dst.lstrip()
    if s0.isalpha() and s0 != o0 and s0.lower() == o0.lower() and d[:1].isalpha() \
            and d[:1].isupper() == o0.isupper() and not d[1:2].isupper():      # not "OK" -> "oK"
        d = (d[:1].upper() if s0.isupper() else d[:1].lower()) + d[1:]
        dst = dst[:len(dst) - len(dst.lstrip())] + d
    if not masking.placeholders_ok(source, dst):
        return None
    return dst


@dataclass
class Match:
    source: str            # the translated string
    translation: str       # its translation (for exact matches: mapped to the asking string)
    score: float           # 1.0 = exact after normalising


def _word_bag(words: list[str]) -> frozenset:
    """The words as a set that keeps repetitions apart ("a", "a#2", ...): ``len(x & y)`` is the size
    of the multiset intersection, an upper bound of the matching words of two word sequences."""
    seen: dict[str, int] = {}
    out = []
    for w in words:
        k = seen.get(w, 0) + 1
        seen[w] = k
        out.append(w if k == 1 else f"{w}\x00{k}")
    return frozenset(out)


class ReuseIndex:
    """Translated strings by normalised form (exact) and by rare words (fuzzy)."""

    def __init__(self, pairs: Iterable[tuple[str, str]], tick: Callable[[], None] | None = None):
        """``pairs``: (source, translation) in order of preference (best first: reviewed, newest).
        ``tick``: called per pair (lets a worker thread pause for the GUI)."""
        self.exact: dict[str, tuple[str, str]] = {}
        self.docs: list[tuple[str, str, str]] = []      # (normalised, source, translation)
        self.lengths: list[int] = []
        self.postings: dict[str, list[int]] = {}
        self._bags: list[frozenset] = []                 # word multisets (fast filter of the word check)
        self._nwords: list[int] = []
        seen: set[str] = set()
        for src, dst in pairs:
            if tick is not None:
                tick()
            if not src or not dst or src in seen:
                continue
            seen.add(src)
            norm = normalize(src)
            self.exact.setdefault(norm, (src, dst))
            if len(norm) < MIN_FUZZY_CHARS:
                continue
            i = len(self.docs)
            self.docs.append((norm, src, dst))
            self.lengths.append(len(norm))
            words = norm.split()
            self._bags.append(_word_bag(words))
            self._nwords.append(len(words))
            for tok in set(_WORD.findall(norm)):
                self.postings.setdefault(tok, []).append(i)
        # lengths of the documents of each posting list, in the same order (length window in C)
        lengths = self.lengths
        self._plens: dict[str, list[int]] = {t: [lengths[i] for i in p] for t, p in self.postings.items()}

    @classmethod
    def from_memory(cls, memory, tick: Callable[[], None] | None = None) -> "ReuseIndex":
        from .memory import DONE, REVIEWED
        # list(): a snapshot in one step (another thread may add entries meanwhile)
        rows = [e for e in list(memory.entries.values())
                if e.get("status") in DONE and e.get("dst") and e.get("src")]
        rows.sort(key=lambda e: (e.get("status") != REVIEWED, -float(e.get("ts") or 0)))
        return cls(((e["src"], e["dst"]) for e in rows), tick)

    def __len__(self) -> int:
        return len(self.exact)

    def exact_match(self, source: str) -> Match | None:
        """Translation of an equal (after normalising) string, mapped to ``source``'s placeholders."""
        return self._exact(source, normalize(source))

    def _exact(self, source: str, norm: str) -> Match | None:
        hit = self.exact.get(norm)
        if not hit or hit[0] == source:
            return None
        dst = map_translation(source, hit[0], hit[1])
        return Match(hit[0], dst, 1.0) if dst is not None else None

    def lookup(self, source: str) -> tuple[Match | None, Match | None]:
        """(exact_match(source), similar(source) if there is no exact match else None), normalising once."""
        norm = normalize(source)
        m = self._exact(source, norm)
        return (m, None) if m is not None else (None, self._similar(source, norm, SIMILAR))

    def similar(self, source: str, threshold: float = SIMILAR) -> Match | None:
        """Best translated string with similarity >= ``threshold`` (its translation unchanged)."""
        return self._similar(source, normalize(source), threshold)

    def _similar(self, source: str, norm: str, threshold: float) -> Match | None:
        n = len(norm)
        if n < MIN_FUZZY_CHARS:
            return None
        postings = self.postings
        toks = [t for t in set(_WORD.findall(norm)) if t in postings]
        if not toks:
            return None
        toks.sort(key=lambda t: len(postings[t]))
        # documents of the rarest words inside the length window, counted in C (Counter keeps the
        # order of first appearance, which decides between candidates with equal counts)
        window = range(math.ceil(n * _LEN_WINDOW), math.floor(n / _LEN_WINDOW) + 1)
        inside = window.__contains__
        counts: Counter = Counter()
        for t in toks[:RARE_TOKENS]:
            counts.update(compress(postings[t], map(inside, self._plens[t])))
        if not counts:
            return None
        words = norm.split()
        bag, nwords = _word_bag(words), len(words)
        bags, nws = self._bags, self._nwords
        sm = SequenceMatcher(None, autojunk=False)
        sm.set_seq2(norm)
        best: tuple[float, int] | None = None
        for i, _ in counts.most_common(MAX_CANDIDATES):
            d = self.docs[i]
            if d[1] == source:
                continue
            # word check upper bound: matching words <= shared words (multiset); ratio = 2 M / total
            if 2.0 * len(bag & bags[i]) / (nwords + nws[i]) < SIMILAR_WORDS:
                continue
            sm.set_seq1(d[0])
            if sm.real_quick_ratio() < threshold:
                continue
            q = sm.quick_ratio()                       # ratio <= quick_ratio: cannot pass / beat best
            if q < threshold or (best is not None and q <= best[0]):
                continue
            r = sm.ratio()
            if r < threshold or (best is not None and r <= best[0]):
                continue
            if SequenceMatcher(None, d[0].split(), words, autojunk=False).ratio() < SIMILAR_WORDS:
                continue
            best = (r, i)
            if r == 1.0:
                break
        if best is None:
            return None
        _, src, dst = self.docs[best[1]]
        return Match(src, dst, round(best[0], 3))
