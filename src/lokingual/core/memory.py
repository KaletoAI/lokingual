"""Translation memory with per-string status and stale detection."""
from __future__ import annotations

import json
import os
import time
from typing import Iterable

from .units import TextUnit, text_hash

OPEN, TRANSLATED, REVIEWED, REFUSED, FAILED, STALE = "open", "translated", "reviewed", "refused", "failed", "stale"
DONE = {TRANSLATED, REVIEWED}
STATUSES = (OPEN, TRANSLATED, REVIEWED, REFUSED, FAILED, STALE)


class TranslationMemory:
    """Entries are keyed by the hash of the source text, so identical strings
    across mods are translated once. ``units`` remembers which source hash a
    unit had last time, to detect changed (stale) strings."""

    def __init__(self, path: str, lang: str):
        self.path, self.lang = path, lang
        self.entries: dict[str, dict] = {}
        self.units: dict[str, str] = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.entries, self.units = data.get("entries", {}), data.get("units", {})

    # ------------------------------------------------------------ storage
    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "lang": self.lang, "entries": self.entries, "units": self.units},
                      f, ensure_ascii=False, indent=0)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------- access
    def get(self, source: str) -> dict | None:
        return self.entries.get(text_hash(source))

    def translation(self, source: str) -> str | None:
        e = self.get(source)
        return e["dst"] if e and e.get("status") in DONE else None

    def status(self, source: str) -> str:
        e = self.get(source)
        return e["status"] if e else OPEN

    def set(self, source: str, dst: str | None, status: str, model: str = "") -> None:
        h = text_hash(source)
        e = self.entries.setdefault(h, {"src": source})
        if e.get("status") == REVIEWED and status != REVIEWED:
            return                                   # never overwrite human work
        if status == REFUSED and model:
            e.setdefault("refused_by", [])
            if model not in e["refused_by"]:
                e["refused_by"].append(model)
        if dst is not None and status in DONE:
            e["dst"] = dst
        elif dst is not None:
            e["last_output"] = dst[:500]
        e.update(status=status, model=model or e.get("model", ""), ts=int(time.time()))

    # ----------------------------------------------------------- sync/scan
    def sync(self, units: Iterable[TextUnit]) -> int:
        """Record current source hashes. A unit whose source changed gets a
        ``stale`` entry carrying the old translation as suggestion. Returns
        the number of stale strings found."""
        stale = 0
        for u in units:
            h, prev = u.hash, self.units.get(u.uid)
            if prev and prev != h and h not in self.entries:
                old = self.entries.get(prev, {})
                self.entries[h] = {"src": u.source, "status": STALE, "suggestion": old.get("dst", ""),
                                   "ts": int(time.time())}
                stale += 1
            self.units[u.uid] = h
        return stale

    def pending(self, units: Iterable[TextUnit], model: str) -> list[str]:
        """Unique source texts that still need a translation by ``model``."""
        out, seen = [], set()
        for u in units:
            if u.source in seen:
                continue
            seen.add(u.source)
            e = self.get(u.source)
            if e is None or e["status"] in (OPEN, FAILED, STALE):
                out.append(u.source)
            elif e["status"] == REFUSED and model not in e.get("refused_by", []):
                out.append(u.source)
        return out

    def counts(self, units: Iterable[TextUnit]) -> dict[str, int]:
        c = {s: 0 for s in STATUSES}
        seen = set()
        for u in units:
            if u.source in seen:
                continue
            seen.add(u.source)
            c[self.status(u.source)] += 1
        return c

    def import_pairs(self, pairs: dict[str, str], model: str = "legacy") -> int:
        n = 0
        for src, dst in pairs.items():
            if dst and self.status(src) not in DONE:
                self.set(src, dst, TRANSLATED, model)
                n += 1
        return n
