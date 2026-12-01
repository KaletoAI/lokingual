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
        self._mtime: tuple[int, int] | None = None
        if os.path.exists(path):
            self.entries, self.units = self._read()

    def _read(self) -> tuple[dict, dict]:
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("entries", {}), dict) \
                or not isinstance(data.get("units", {}), dict):
            raise ValueError(f"{self.path} is not a translation memory file")
        self._mtime = self._stamp()
        return data.get("entries", {}), data.get("units", {})

    def _stamp(self) -> tuple[int, int]:
        st = os.stat(self.path)
        return st.st_mtime_ns, st.st_size

    def _merge_from_disk(self) -> None:
        """Another process (CLI, second GUI) may have saved meanwhile: take its
        newer entries instead of overwriting them. The newest change wins, except
        that a machine result never replaces a human-reviewed entry."""
        if not os.path.exists(self.path) or self._stamp() == self._mtime:
            return
        disk_entries, disk_units = self._read()
        for h, theirs in disk_entries.items():
            mine = self.entries.get(h)
            if mine is None:
                self.entries[h] = theirs
                continue
            if theirs.get("ts", 0) <= mine.get("ts", 0):
                continue                                  # my change is newer (e.g. a reset or review)
            if mine.get("status") == REVIEWED and theirs.get("status") != REVIEWED:
                continue                                  # human work beats a later machine result
            self.entries[h] = theirs
        for uid, h in disk_units.items():
            self.units.setdefault(uid, h)

    # ------------------------------------------------------------ storage
    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._merge_from_disk()
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "lang": self.lang, "entries": self.entries, "units": self.units},
                      f, ensure_ascii=False, indent=0)
        os.replace(tmp, self.path)
        self._mtime = self._stamp()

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
        e.update(status=status, model=model or e.get("model", ""), ts=time.time())

    def review(self, source: str, dst: str) -> None:
        """Human-approved translation; never overwritten automatically."""
        h = text_hash(source)
        e = self.entries.setdefault(h, {"src": source})
        e.update(dst=dst, status=REVIEWED, model="human", ts=time.time())

    def reset(self, source: str) -> None:
        """Back to open (e.g. a bad translation); keeps the old text as suggestion."""
        h = text_hash(source)
        e = self.entries.get(h)
        if not e:
            return
        if e.get("dst"):
            e["suggestion"] = e.pop("dst")
        e.pop("refused_by", None)
        e.update(status=OPEN, ts=time.time())

    # ----------------------------------------------------------- sync/scan
    def sync(self, units: Iterable[TextUnit]) -> int:
        """Record current source hashes. A unit whose source changed gets a
        ``stale`` entry carrying the old translation as suggestion. Returns
        the number of stale strings found."""
        stale = 0
        for u in units:
            if not u.translatable:
                continue
            h, prev = u.hash, self.units.get(u.uid)
            if prev and prev != h and h not in self.entries:
                old = self.entries.get(prev, {})
                self.entries[h] = {"src": u.source, "status": STALE, "suggestion": old.get("dst", ""),
                                   "ts": int(time.time())}
                stale += 1
            self.units[u.uid] = h
        return stale

    def pending(self, units: Iterable[TextUnit], model: str) -> list[str]:
        """Unique source texts that still need a translation by ``model``.
        Units marked ``translatable=False`` are never pending."""
        out, seen = [], set()
        for u in units:
            if not u.translatable or u.source in seen:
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
            if not u.translatable or u.source in seen:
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
