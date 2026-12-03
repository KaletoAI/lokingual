"""Carry translations over when a plugin changes how it splits texts.

A plugin that changes its text split (e.g. RPG Maker moving the speaker name window out of message
texts) marks the affected units with ``extra["legacy_sources"]`` – the old memory source strings –
and offers ``migrate_translation(unit, legacy_source, legacy_dst) -> str | None``. A scan then
derives the new translations from the old entries, so nothing has to be translated (and paid
for) again. Old entries are never changed or deleted.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from .memory import FAILED, OPEN, REFUSED, REVIEWED, TRANSLATED, TranslationMemory
from .units import text_hash

_RANK = {REVIEWED: 0, TRANSLATED: 1, FAILED: 2}       # which old entry is the best source
# a word mixing Latin and Cyrillic/Greek letters ("Orест") comes from a broken old output
_MIXED_WORD = re.compile(r"\b(?=\w*[A-Za-z])(?=\w*[\u0370-\u03ff\u0400-\u04ff])\w+\b")


@dataclass
class MigrationResult:
    migrated: int = 0          # written as translated or reviewed
    reviewed: int = 0          # of which reviewed (the user had checked the old line)
    failed: int = 0            # derived text did not pass the checks: stored as failed/refused
    errors: int = 0            # the plugin hook raised
    first_error: str = ""

    @property
    def total(self) -> int:
        return self.migrated + self.failed

    def summary(self) -> str:
        if not self.total and not self.errors:
            return ""
        parts = [f"Migrated {self.total} translations to the new text split "
                 f"({self.reviewed} reviewed, {self.failed} need a new translation)."]
        if self.errors:
            parts.append(f"{self.errors} texts could not be migrated: {self.first_error}")
        return " ".join(parts)


def _free(memory: TranslationMemory, source: str) -> bool:
    e = memory.get(source)
    return e is None or (e.get("status", OPEN) == OPEN and not e.get("dst"))


def migrate_legacy(units, memory: TranslationMemory, plugin,
                   check_line_reason: Callable[[str, str], tuple]) -> MigrationResult:
    res = MigrationResult()
    hook = getattr(plugin, "migrate_translation", None)
    if not callable(hook):
        return res
    for u in units:
        legacy = u.extra.get("legacy_sources") if isinstance(u.extra, dict) else None
        if not legacy or not getattr(u, "translatable", True) or not _free(memory, u.source):
            continue
        cands = []
        for pos, ls in enumerate(x for x in legacy if isinstance(x, str) and x):
            e = memory.get(ls)
            # a failed entry keeps the model's output in last_output (dst is only a good translation)
            text = (e.get("dst") if e.get("status") != FAILED else e.get("last_output")) if e else None
            if e and e.get("status") in _RANK and text and not e.get("last_output_cut"):
                cands.append((_RANK[e["status"]], pos, ls, e, text))
        if not cands:
            continue
        cands.sort(key=lambda c: (c[0], c[1]))
        results: list[tuple[str, tuple]] = []
        try:
            for c in cands:
                new = hook(u, c[2], c[4])
                if isinstance(new, str) and new.strip() and not _MIXED_WORD.search(new):
                    results.append((new, c))
                    if len(legacy) == 1:
                        break
        except Exception as ex:                       # one broken unit must not stop the scan
            res.errors += 1
            res.first_error = res.first_error or f"{type(ex).__name__}: {ex}"
            continue
        if not results:
            continue
        counts = Counter(r[0] for r in results)
        best = max(counts.values())
        new, (_, _, ls, e, _) = next(r for r in results if counts[r[0]] == best)   # tie: best-ranked first
        model, provider = e.get("model", ""), e.get("provider", "")
        if e["status"] == REVIEWED:
            if memory.migrate_entry(u.source, new, REVIEWED, model, provider, text_hash(ls)):
                res.migrated += 1
                res.reviewed += 1
            continue
        problem, reason = check_line_reason(u.source, new)
        if problem:
            memory.set(u.source, new, REFUSED if problem == REFUSED else FAILED, model, provider,
                       reason=f"migrated: {reason}")
            memory.get(u.source)["migrated_from"] = text_hash(ls)
            res.failed += 1
        elif memory.migrate_entry(u.source, new, TRANSLATED, model, provider, text_hash(ls)):
            res.migrated += 1
    return res
