"""Translation memory with per-string status and stale detection."""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable

from .fsutil import atomic_write_json
from .length import count_chars
from .units import TextUnit, text_hash

OPEN, TRANSLATED, REVIEWED, REFUSED, FAILED, STALE = "open", "translated", "reviewed", "refused", "failed", "stale"
DONE = {TRANSLATED, REVIEWED}
STATUSES = (OPEN, TRANSLATED, REVIEWED, REFUSED, FAILED, STALE)
TODO = frozenset({OPEN, FAILED, STALE, REFUSED})     # default selection of a translation run
HUMAN, LEGACY = "human", "legacy"                      # "model" of reviewed / imported entries
REUSE = "reuse"                                        # "model" of translations taken over from an equal string
BLOCKED_PREFIX = "[blocked by content policy]"         # last_output of a content-filter block
LAST_OUTPUT_MAX = 8000                                 # cap of last_output kept on failed/refused attempts
LEGACY_LAST_OUTPUT_CUT = 500                           # older memories cut last_output at 500 chars
FORMAT_VERSION = 2


def _count(e: dict) -> None:
    """Keep stored ``src_chars`` and ``dst_chars`` in sync with ``e['src']`` / ``e['dst']``."""
    if "src" in e:
        e["src_chars"] = count_chars(e["src"])
    else:
        e.pop("src_chars", None)
    if e.get("dst") is not None:
        e["dst_chars"] = count_chars(e["dst"])
    else:
        e.pop("dst_chars", None)


@dataclass
class Selection:
    """What a translation run sends to the model.

    ``statuses``: entries in these states (open, failed, stale, refused, translated, reviewed).
    ``models``: only for translated/reviewed entries – restrict them to translations made by
    these models (None = any; "" and "legacy" match old entries without a known model,
    "human" matches reviews). Open/failed/stale/refused entries are not affected.
    ``packages``: package folder or display names (None = all; used by Workspace).
    ``include_reviewed``: reviewed entries are only ever selected with this explicit opt-in.
    ``texts``: optional set of source texts to restrict to (e.g. the strings refused in a run).
    ``refused_by``: optional set of models; only entries one of them has refused (persistent
    counterpart of ``texts`` for "retry what model X refused", e.g. from the CLI).
    ``src_min`` / ``src_max``: optional inclusive source-length bounds in characters (by
    ``count_chars(source)``).
    A text a model has refused before is never sent to that same model again."""
    statuses: set = field(default_factory=lambda: set(TODO))
    models: set | None = None
    packages: list | None = None
    include_reviewed: bool = False
    texts: set | None = None
    refused_by: set | None = None
    src_min: int | None = None
    src_max: int | None = None

    @classmethod
    def retry(cls, texts: Iterable[str], include_reviewed: bool = False, packages=None) -> "Selection":
        """Exactly ``texts`` (e.g. RunStats.refused_texts), whatever their state now – for
        "translate the refused strings with another provider"."""
        st = set(TODO) | {TRANSLATED} | ({REVIEWED} if include_reviewed else set())
        return cls(st, None, packages, include_reviewed, set(texts))

    def matches(self, entry: dict | None, model: str) -> bool:
        """True if an entry (None = never translated) should be sent to ``model``.
        (``texts`` is applied by TranslationMemory.select.)"""
        if entry is None:
            return OPEN in self.statuses and self.refused_by is None
        if self.refused_by is not None and not set(self.refused_by) & set(entry.get("refused_by", ())):
            return False
        status = entry.get("status", OPEN)
        if status not in self.statuses:
            return False
        if status == REVIEWED and not self.include_reviewed:
            return False
        if model and model in entry.get("refused_by", ()):
            return False
        if status in DONE and self.models is not None:
            m = entry.get("model") or ""
            wanted = set(self.models)
            if wanted & {"", LEGACY}:
                wanted |= {"", LEGACY}
            if m not in wanted:
                return False
        return True


class TranslationMemory:
    """Entries are keyed by the hash of the source text, so identical strings
    across mods are translated once. ``units`` remembers which source hash a
    unit had last time, to detect changed (stale) strings."""

    _count = staticmethod(_count)

    def __init__(self, path: str, lang: str):
        self.path, self.lang = path, lang
        self.entries: dict[str, dict] = {}
        self.units: dict[str, str] = {}
        self.rev: int = 0
        self.migrated: int = 0
        self._mtime: tuple[int, int] | None = None
        self._units_changed: bool = False
        # hash -> ts of the reviewed entry this process deliberately replaced (overwrite_reviewed / reset)
        self._overwrote: dict[str, float] = {}
        if os.path.exists(path):
            self.entries, self.units = self._read()

    def _read(self) -> tuple[dict, dict]:
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("entries", {}), dict) \
                or not isinstance(data.get("units", {}), dict):
            raise ValueError(f"{self.path} is not a translation memory file")
        entries = data.get("entries", {})
        version = data.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < FORMAT_VERSION:
            counted = 0
            for e in entries.values():
                if isinstance(e, dict):
                    _count(e)
                    counted += 1
            self.migrated = counted
        self._mtime = self._stamp()
        return entries, data.get("units", {})

    def _stamp(self) -> tuple[int, int]:
        st = os.stat(self.path)
        return st.st_mtime_ns, st.st_size

    def _merge_from_disk(self) -> bool:
        """Another process (CLI, second GUI) may have saved meanwhile: take its
        newer entries instead of overwriting them. The newest change wins, except that
        - a human-reviewed entry (mine or theirs) is never replaced by a non-reviewed one, unless
          this process deliberately replaced exactly that review (overwrite_reviewed, reset);
        - a model backfill only annotates: it never wins over a different translation.
        Returns True only when entries written by another process were merged."""
        if not os.path.exists(self.path) or self._stamp() == self._mtime:
            return False
        disk_entries, disk_units = self._read()
        changed = False

        def merge_refused(mine: dict, theirs: dict) -> None:
            nonlocal changed
            if mine.get("status") != OPEN and theirs.get("refused_by"):
                cur = list(mine.get("refused_by", ()))
                new = [m for m in theirs["refused_by"] if m not in cur]
                if new:
                    mine["refused_by"] = cur + new
                    changed = True

        for h, theirs in disk_entries.items():
            mine = self.entries.get(h)
            if mine is None:
                self.entries[h] = theirs
                changed = True
                continue
            if theirs.get("status") == REVIEWED and mine.get("status") != REVIEWED:
                if not (h in self._overwrote and theirs.get("ts", 0) <= self._overwrote[h]):
                    self.entries[h] = theirs              # their review beats my (older view's) machine write
                    changed = True
                else:
                    merge_refused(mine, theirs)
                continue
            if mine.get("backfilled") and (theirs.get("dst"), theirs.get("status")) != \
                    (mine.get("dst"), mine.get("status")):
                self.entries[h] = theirs                  # their new result beats my metadata-only backfill
                changed = True
                continue
            if theirs.get("ts", 0) <= mine.get("ts", 0):
                merge_refused(mine, theirs)
                continue                                  # my change is newer (e.g. a reset or review)
            if mine.get("status") == REVIEWED and theirs.get("status") != REVIEWED:
                continue                                  # human work beats a later machine result
            self.entries[h] = theirs
            changed = True
        if changed:
            self.rev += 1
        if not self._units_changed:
            self.units = dict(disk_units)
        else:
            for uid, h in disk_units.items():
                self.units.setdefault(uid, h)
        return changed

    # ------------------------------------------------------------ storage
    def save(self) -> bool:
        merged = self._merge_from_disk()
        atomic_write_json(self.path, {"version": FORMAT_VERSION, "lang": self.lang,
                                      "entries": self.entries, "units": self.units}, indent=0)
        self._mtime = self._stamp()
        self._units_changed = False
        return merged

    # ------------------------------------------------------------- access
    def get(self, source: str) -> dict | None:
        return self.entries.get(text_hash(source))

    def translation(self, source: str) -> str | None:
        e = self.get(source)
        return e["dst"] if e and e.get("status") in DONE else None

    def status(self, source: str) -> str:
        e = self.get(source)
        return e["status"] if e else OPEN

    def set(self, source: str, dst: str | None, status: str, model: str = "", provider: str = "",
            overwrite_reviewed: bool = False) -> None:
        """Record a (machine) result. A reviewed entry is only replaced with ``overwrite_reviewed``.
        An entry that already has a good translation (translated/reviewed) keeps it when the new
        result is refused/failed: the refusal is recorded, status and text stay. A replaced
        translation is kept as ``previous``."""
        h = text_hash(source)
        created = h not in self.entries
        e = self.entries.setdefault(h, {"src": source})
        if created or "src_chars" not in e:
            _count(e)
        old_status = e.get("status")
        if old_status == REVIEWED and status != REVIEWED and not overwrite_reviewed:
            return                                   # never overwrite human work
        if status == REFUSED and model:
            e.setdefault("refused_by", [])
            if model not in e["refused_by"]:
                e["refused_by"].append(model)
        if status not in DONE:
            # "model"/"provider" name the maker of the current translation; an attempt without a
            # result is recorded separately
            if model:
                e["attempt_model"], e["attempt_provider"] = model, provider or ""
            if dst is not None:
                # the maker of this output: a later attempt without output must not take its credit
                e["last_output"] = dst[:LAST_OUTPUT_MAX]  # long enough to reuse a long letter text as suggestion
                if len(dst) > LAST_OUTPUT_MAX:
                    e["last_output_cut"] = True
                else:
                    e.pop("last_output_cut", None)
                e["last_output_model"], e["last_output_provider"] = model or "", provider or ""
        has_good = old_status in DONE and bool(e.get("dst"))
        if status not in DONE and has_good:
            self.rev += 1
            return                                   # keep the old translation active (ts unchanged:
                                                     # bookkeeping must not win a merge over newer work)
        if old_status == REVIEWED and status != REVIEWED:
            self._overwrote[h] = e.get("ts", 0)      # deliberate overwrite_reviewed
        if dst is not None and status in DONE:
            if has_good and (e.get("dst") != dst or old_status != status):
                e["previous"] = {"dst": e["dst"], "status": old_status, "model": e.get("model", ""),
                                 "provider": e.get("provider", "")}
            e["dst"] = dst
            for k in ("backfilled", "revalidated", "reused_from"):
                e.pop(k, None)
            e["model"], e["provider"] = model or e.get("model", ""), provider or ""
        e.update(status=status, ts=time.time())
        _count(e)
        self.rev += 1

    def review(self, source: str, dst: str) -> None:
        """Human-approved translation; never overwritten automatically."""
        h = text_hash(source)
        e = self.entries.setdefault(h, {"src": source})
        if e.get("dst") and e.get("dst") != dst and e.get("status") in DONE:
            e["previous"] = {"dst": e["dst"], "status": e["status"], "model": e.get("model", ""),
                             "provider": e.get("provider", "")}
        e.update(dst=dst, status=REVIEWED, model=HUMAN, provider="", ts=time.time())
        for k in ("backfilled", "revalidated", "reused_from"):
            e.pop(k, None)
        _count(e)
        self.rev += 1

    def reset(self, source: str) -> None:
        """Back to open (e.g. a bad translation); keeps the old text as suggestion."""
        h = text_hash(source)
        e = self.entries.get(h)
        if not e:
            return
        if e.get("status") == REVIEWED:
            self._overwrote[h] = e.get("ts", 0)      # deliberate: the reset beats that review in a merge
        dst = e.pop("dst", None)
        if dst:
            e["suggestion"] = dst
        for k in ("refused_by", "model", "provider", "backfilled", "revalidated", "reused_from"):
            e.pop(k, None)
        e.update(status=OPEN, ts=time.time())
        _count(e)
        self.rev += 1

    def set_max_chars(self, source: str, value: int | None) -> None:
        """Store or clear (None / <= 0) a manual character limit without changing status or ts."""
        h = text_hash(source)
        valid = value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
        e = self.entries.get(h)
        if e is None:
            if valid is None:
                return
            e = self.entries[h] = {"src": source, "status": OPEN, "max_chars": valid}
            _count(e)
            self.rev += 1
            return
        if valid is not None:
            e["max_chars"] = valid
        else:
            e.pop("max_chars", None)
        _count(e)
        self.rev += 1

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
                entry = {"src": u.source, "status": STALE, "suggestion": old.get("dst", ""),
                         "ts": time.time()}
                _count(entry)
                self.entries[h] = entry
                stale += 1
            if prev != h:
                self.units[u.uid] = h
                self._units_changed = True
        if stale:
            self.rev += 1
        return stale

    def select(self, units: Iterable[TextUnit], selection: "Selection | None", model: str,
               skipped: list | None = None) -> list[str]:
        """Unique source texts of ``units`` that ``selection`` sends to ``model``.
        Units marked ``translatable=False`` are never selected. When ``skipped`` is given, texts
        that would match with ``model=""`` but were refused by ``model`` before are appended."""
        selection = selection or Selection()
        src_min, src_max = selection.src_min, selection.src_max
        out, seen = [], set()
        for u in units:
            if not u.translatable or u.source in seen:
                continue
            seen.add(u.source)
            if selection.texts is not None and u.source not in selection.texts:
                continue
            if src_min is not None or src_max is not None:
                n = count_chars(u.source)
                if (src_min is not None and n < src_min) or (src_max is not None and n > src_max):
                    continue
            entry = self.get(u.source)
            if selection.matches(entry, model):
                out.append(u.source)
            elif (skipped is not None and model and entry is not None
                  and model in entry.get("refused_by", ()) and selection.matches(entry, "")):
                skipped.append(u.source)
        return out

    def pending(self, units: Iterable[TextUnit], model: str) -> list[str]:
        """Unique source texts that still need a translation by ``model`` (default selection:
        open, failed, stale, and refused by other models)."""
        return self.select(units, Selection(), model)

    def models(self, units: Iterable[TextUnit] | None = None) -> Counter:
        """Model -> number of translated/reviewed entries made by it (optionally only the
        unique strings of ``units``). Old entries without a model count as "" ."""
        c: Counter = Counter()
        if units is None:
            entries = self.entries.values()
        else:
            seen, entries = set(), []
            for u in units:
                if u.translatable and u.source not in seen:
                    seen.add(u.source)
                    e = self.get(u.source)
                    if e:
                        entries.append(e)
        for e in entries:
            if e.get("status") in DONE:
                c[e.get("model") or ""] += 1
        return c

    def backfill_candidates(self, only: Iterable[str] = (LEGACY, "")) -> int:
        """Number of translated (not reviewed) entries whose model is in ``only``."""
        only = set(only)
        return sum(1 for e in self.entries.values()
                   if e.get("status") == TRANSLATED and (e.get("model") or "") in only)

    def backfill_model(self, model: str, provider: str = "", only: Iterable[str] = (LEGACY, "")) -> int:
        """Set ``model``/``provider`` on translated entries whose model is in ``only`` (old data
        without a known model). Marks them ``backfilled``. Reviewed entries are never touched.
        Returns the number of changed entries (call save() afterwards)."""
        if not model:
            raise ValueError("model is empty")
        only, n = set(only), 0
        for e in self.entries.values():
            if e.get("status") == TRANSLATED and (e.get("model") or "") in only:
                e.update(model=model, provider=provider, backfilled=True, ts=time.time())
                n += 1
        if n:
            self.rev += 1
        return n

    def revalidate(self, checker, refused_checker=None) -> int:
        """Re-check entries against the current rules: a failed entry whose ``last_output`` now
        passes ``checker(source, output) -> bool`` becomes translated with it (model/provider =
        the attempt that produced it, marked ``revalidated``). With ``refused_checker`` the same is
        done for refused entries (a false refusal, e.g. a game text that apologises itself);
        outputs of a content-policy block ("[blocked by content policy] …") are never promoted.
        A promoted refusal drops ``refused_by`` (all of it: the refusal is known to be false), so
        the string is no longer kept away from those models. Truncated outputs (``last_output_cut``,
        or at the 500 / 8000 character cut) are skipped. Returns the number of changed entries
        (save() after)."""
        n = 0
        for e in self.entries.values():
            out, src, status = e.get("last_output") or "", e.get("src"), e.get("status")
            if status == TRANSLATED and e.get("revalidated") and e.get("refused_by") \
                    and refused_checker is not None and out and out == e.get("dst") and src \
                    and refused_checker(src, out):
                e.pop("refused_by")           # promoted before refused_by was cleared (see below)
                n += 1
                continue
            if status == FAILED:
                check = checker
            elif status == REFUSED and refused_checker is not None:
                if out.startswith(BLOCKED_PREFIX):
                    continue
                check = refused_checker
            else:
                continue
            if not out or not src or e.get("last_output_cut") \
                    or len(out) in (LEGACY_LAST_OUTPUT_CUT, LAST_OUTPUT_MAX) or not check(src, out):
                continue
            if "last_output_model" in e:
                model, provider = e["last_output_model"], e.get("last_output_provider", "")
            else:                                     # older memory: best guess
                model, provider = e.get("attempt_model") or e.get("model", ""), \
                    e.get("attempt_provider") or e.get("provider", "")
            if status == REFUSED:
                # the refusals were judged by the old, wrong rule (only the last output is kept,
                # so the other models' "refusals" cannot be re-checked): none of them stands
                e.pop("refused_by", None)
            e.update(dst=out, status=TRANSLATED, model=model, provider=provider, revalidated=True,
                     ts=time.time())
            e.pop("backfilled", None)
            e.pop("reused_from", None)
            _count(e)
            n += 1
        if n:
            self.rev += 1
        return n

    def reuse(self, source: str, dst: str, reused_from: str) -> bool:
        """Take over the translation of the (equivalent) string ``reused_from`` for ``source``:
        translated, model "reuse". Never touches translated/reviewed entries. True if applied."""
        h = text_hash(source)
        e = self.entries.get(h)
        if e and e.get("status") in DONE:
            return False
        e = self.entries.setdefault(h, {"src": source})
        e.update(dst=dst, status=TRANSLATED, model=REUSE, provider="", reused_from=reused_from, ts=time.time())
        for k in ("backfilled", "revalidated"):
            e.pop(k, None)
        _count(e)
        self.rev += 1
        return True

    def counts(self, units: Iterable[TextUnit]) -> dict[str, int]:
        c = {s: 0 for s in STATUSES}
        seen = set()
        for u in units:
            if not u.translatable or u.source in seen:
                continue
            seen.add(u.source)
            c[self.status(u.source)] += 1
        return c

    def import_pairs(self, pairs: dict[str, str], model: str = LEGACY) -> int:
        if not isinstance(pairs, dict):
            raise ValueError("expected a JSON object of source -> translation strings")
        n = 0
        for src, dst in pairs.items():
            if isinstance(src, str) and src and isinstance(dst, str) and dst and self.status(src) not in DONE:
                self.set(src, dst, TRANSLATED, model)
                n += 1
        return n
