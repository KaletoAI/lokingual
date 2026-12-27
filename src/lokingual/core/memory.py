"""Translation memory with per-string status and stale detection."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .config import backup_path
from .fsutil import atomic_write_json
from .length import count_chars
from .units import TextUnit, text_hash

OPEN, TRANSLATED, REVIEWED, REFUSED, FAILED, STALE = "open", "translated", "reviewed", "refused", "failed", "stale"
DONE = {TRANSLATED, REVIEWED}
STATUSES = (OPEN, TRANSLATED, REVIEWED, REFUSED, FAILED, STALE)
TODO = frozenset({OPEN, FAILED, STALE, REFUSED})     # default selection of a translation run
HUMAN, LEGACY = "human", "legacy"                      # "model" of reviewed / imported entries
REUSE = "reuse"                                        # "model" of translations taken over from an equal string
_KEEP = object()                                     # edit_dst: keep the old text as previous
BLOCKED_PREFIX = "[blocked by content policy]"         # last_output of a content-filter block
LAST_OUTPUT_MAX = 8000                                 # cap of last_output kept on failed/refused attempts
LEGACY_LAST_OUTPUT_CUT = 500                           # older memories cut last_output at 500 chars
FORMAT_VERSION = 2
SCHEMA_VERSION = 1

_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS entries (
        hash TEXT PRIMARY KEY,
        src TEXT NOT NULL,
        status TEXT,
        ts REAL,
        seq INTEGER NOT NULL,
        data TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS deleted (
        hash TEXT PRIMARY KEY,
        seq INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS units (
        game TEXT NOT NULL,
        uid TEXT NOT NULL,
        hash TEXT NOT NULL,
        seq INTEGER NOT NULL,
        PRIMARY KEY (game, uid)
    )""",
    """CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value
    )""",
    "CREATE INDEX IF NOT EXISTS idx_entries_seq ON entries(seq)",
    "CREATE INDEX IF NOT EXISTS idx_deleted_seq ON deleted(seq)",
    "CREATE INDEX IF NOT EXISTS idx_units_game_seq ON units(game, seq)",
)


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


class _TrackedDict(dict):
    """Dict subclass recording key-level mutations into ``dirty`` and ``removed`` sets."""

    def __init__(self, dirty: set, removed: set, mutations: list[int], initial=()):
        super().__init__(initial)
        self._dirty = dirty
        self._removed = removed
        self._mutations = mutations

    def _put_clean(self, key, value) -> None:
        super().__setitem__(key, value)
        self._dirty.discard(key)
        self._removed.discard(key)

    def _del_clean(self, key) -> None:
        super().pop(key, None)
        self._dirty.discard(key)
        self._removed.discard(key)

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self._dirty.add(key)
        self._removed.discard(key)
        self._mutations[0] += 1

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        self._dirty.discard(key)
        self._removed.add(key)
        self._mutations[0] += 1

    def pop(self, key, *default):
        if len(default) > 1:
            return super().pop(key, *default)
        existed = key in self
        val = super().pop(key, *default)
        if existed:
            self._dirty.discard(key)
            self._removed.add(key)
            self._mutations[0] += 1
        return val

    def popitem(self):
        key, val = super().popitem()
        self._dirty.discard(key)
        self._removed.add(key)
        self._mutations[0] += 1
        return key, val

    def setdefault(self, key, default=None):
        if key not in self:
            super().__setitem__(key, default)
            self._dirty.add(key)
            self._removed.discard(key)
            self._mutations[0] += 1
            return default
        return self[key]

    def update(self, *args, **kwargs) -> None:
        if len(args) > 1:
            raise TypeError(f"update expected at most 1 argument, got {len(args)}")
        if args:
            other = args[0]
            if isinstance(other, dict) or hasattr(other, "keys"):
                for k in other:
                    self[k] = other[k]
            else:
                for k, v in other:
                    self[k] = v
        for k, v in kwargs.items():
            self[k] = v

    def __ior__(self, other):
        self.update(other)
        return self

    def clear(self) -> None:
        if self:
            self._removed.update(self.keys())
            self._dirty.clear()
            super().clear()
            self._mutations[0] += 1


class TranslationMemory:
    """Entries are keyed by the hash of the source text, so identical strings
    across mods are translated once. ``units`` remembers which source hash a
    unit had last time, to detect changed (stale) strings."""

    _count = staticmethod(_count)

    def __init__(self, path: str, lang: str, game: str = ""):
        stem, _ = os.path.splitext(os.fspath(path))
        self.path = stem + ".sqlite"
        json_path = stem + ".json"
        self.lang = lang
        self.game = game
        self.plain_brackets = False                # "[Word]" is ordinary text in this game (GamePlugin)
        self._lock = threading.RLock()
        self._dirty: set[str] = set()
        self._dirty_limits: set[str] = set()
        self._dirty_reviews: set[str] = set()      # unsaved human reviews (not: a limit set on a saved one)
        self._removed: set[str] = set()
        self._dirty_units: set[str] = set()
        self._removed_units: set[str] = set()
        self._mutations: list[int] = [0]
        self.entries: dict[str, dict] = _TrackedDict(self._dirty, self._removed, self._mutations)
        self.units: dict[str, str] = _TrackedDict(self._dirty_units, self._removed_units, self._mutations)
        self.rev: int = 0
        self.migrated: int = 0
        self.migrated_from: str | None = None
        self._migrated_to: str | None = None
        self._seen: int = 0
        # hash -> ts of the reviewed entry this process deliberately replaced (overwrite_reviewed / reset)
        self._overwrote: dict[str, float] = {}
        self._conn: sqlite3.Connection | None = None

        db_exists = os.path.exists(self.path) and os.path.getsize(self.path) > 0
        if not db_exists and os.path.exists(json_path):
            self._migrate_json(json_path)
        elif db_exists:
            self._open_existing()
        else:
            self._create_empty()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @property
    def _units_changed(self) -> bool:
        return bool(self._dirty_units or self._removed_units)

    def state(self) -> tuple[int, int]:
        """Hashable token that changes on any local edit or merged foreign change."""
        return (self.rev, self._mutations[0])

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def rename_game(self, old: str, new: str) -> int:
        """Move the per-game unit hashes from game key ``old`` to ``new`` (one UPDATE in a
        transaction; entries are shared and stay as they are). Returns the number of moved units.
        sqlite3.IntegrityError (nothing changed) if ``new`` already has one of the units."""
        if old == new:
            return 0
        with self._lock:
            conn = self._conn
            if conn is None:
                raise ValueError(f"{self.path} is closed")
            conn.execute("BEGIN IMMEDIATE")
            try:
                n = conn.execute("UPDATE units SET game = ? WHERE game = ?", (new, old)).rowcount
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            if self.game in (old, new) and not self._units_changed:
                self.game = new
                self.units = _TrackedDict(self._dirty_units, self._removed_units, self._mutations,
                                          dict(conn.execute("SELECT uid, hash FROM units WHERE game = ?", (new,))))
        return n

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        conn = sqlite3.connect(
            self.path, timeout=10.0, isolation_level=None, check_same_thread=False
        )
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
            # Switching a new file to WAL reports "locked" at once, without the busy timeout, while
            # another process switches or creates it: try again for as long as the timeout allows.
            deadline = time.monotonic() + 10.0
            while True:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                    break
                except sqlite3.OperationalError as e:
                    if "locked" not in str(e) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
            conn.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            conn.close()
            raise
        return conn

    def _create_empty(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    ver = conn.execute("PRAGMA user_version").fetchone()[0]
                    if ver == 0:
                        for stmt in _SCHEMA_STATEMENTS:
                            conn.execute(stmt)
                        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                        conn.executemany(
                            "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                            [("lang", self.lang), ("seq", 0), ("created", time.time())],
                        )
                        conn.execute("COMMIT")
                        self._conn = conn
                        self._seen = 0
                        return
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                self._conn = conn
                self._load_all()
            except BaseException:
                conn.close()
                self._conn = None
                raise

    def _open_existing(self) -> None:
        with self._lock:
            with open(self.path, "rb") as f:
                if f.read(16) != b"SQLite format 3\x00":
                    raise sqlite3.DatabaseError(f"{self.path} is not a valid SQLite database")
            conn = self._connect()
            self._conn = conn
            try:
                ver = conn.execute("PRAGMA user_version").fetchone()[0]
                if ver == 0:
                    # Wait for an in-flight migration/creation transaction before rejecting version 0.
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            ver = conn.execute("PRAGMA user_version").fetchone()[0]
                        finally:
                            conn.execute("COMMIT")
                    except sqlite3.OperationalError:
                        pass
                if ver != SCHEMA_VERSION:
                    raise ValueError(f"{self.path} is not a translation memory file (version {ver})")
                self._load_all()
            except BaseException:
                conn.close()
                self._conn = None
                raise

    def _load_all(self) -> None:
        conn = self._conn
        assert conn is not None
        conn.execute("BEGIN")
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'seq'").fetchone()
            if row is None:
                raise ValueError(f"{self.path} is missing metadata")
            seen = int(row[0])
            loaded_entries: dict[str, dict] = {}
            for h, raw in conn.execute("SELECT hash, data FROM entries"):
                e = json.loads(raw)
                if not isinstance(e, dict):
                    raise ValueError(f"{self.path} contains an invalid entry")
                loaded_entries[h] = e
            loaded_units: dict[str, str] = dict(
                conn.execute("SELECT uid, hash FROM units WHERE game = ?", (self.game,))
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        self._seen = seen
        self.entries = _TrackedDict(self._dirty, self._removed, self._mutations, loaded_entries)
        self.units = _TrackedDict(self._dirty_units, self._removed_units, self._mutations, loaded_units)

    @staticmethod
    def _read_json(json_path: str) -> tuple[dict[str, dict], dict[str, str]]:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("entries", {}), dict) \
                or not isinstance(data.get("units", {}), dict):
            raise ValueError(f"{json_path} is not a translation memory file")
        entries = data.get("entries", {})
        units = data.get("units", {})
        for e in entries.values():
            if not isinstance(e, dict):
                raise ValueError(f"{json_path} is not a translation memory file")
        for k, v in units.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise ValueError(f"{json_path} is not a translation memory file")
        version = data.get("version")
        is_v1 = isinstance(version, bool) or not isinstance(version, int) or version < FORMAT_VERSION
        for e in entries.values():
            if is_v1 or "src_chars" not in e:
                _count(e)
        return entries, units

    def _migrate_json(self, json_path: str) -> None:
        with self._lock:
            try:
                entries, units = self._read_json(json_path)
            except FileNotFoundError:
                if os.path.exists(self.path) and os.path.getsize(self.path) > 0:
                    self._open_existing()
                    return
                raise
            seq = 1 if (entries or units) else 0
            conn = self._connect()
            created = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    ver = conn.execute("PRAGMA user_version").fetchone()[0]
                    if ver == 0:
                        created = True
                        for stmt in _SCHEMA_STATEMENTS:
                            conn.execute(stmt)
                        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                        conn.executemany(
                            "INSERT INTO meta(key, value) VALUES (?, ?)",
                            [("lang", self.lang), ("seq", seq), ("created", time.time())],
                        )
                        if entries:
                            conn.executemany(
                                "INSERT INTO entries(hash, src, status, ts, seq, data) VALUES (?, ?, ?, ?, ?, ?)",
                                (
                                    (
                                        h,
                                        e.get("src", ""),
                                        e.get("status"),
                                        e.get("ts"),
                                        seq,
                                        json.dumps(e, ensure_ascii=False),
                                    )
                                    for h, e in entries.items()
                                ),
                            )
                        if units:
                            conn.executemany(
                                "INSERT INTO units(game, uid, hash, seq) VALUES (?, ?, ?, ?)",
                                ((self.game, uid, h, seq) for uid, h in units.items()),
                            )
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                if not created:
                    # Another process finished migrating first; open its database without touching files.
                    self._conn = conn
                    if ver != SCHEMA_VERSION:
                        raise ValueError(f"{self.path} is not a translation memory file (version {ver})")
                    self._load_all()
                    return
            except BaseException:
                conn.close()
                self._conn = None
                if created:
                    for suffix in ("", "-wal", "-shm"):
                        try:
                            os.unlink(self.path + suffix)
                        except OSError:
                            pass
                raise

            self._conn = conn
            self._seen = seq
            self.entries = _TrackedDict(self._dirty, self._removed, self._mutations, entries)
            self.units = _TrackedDict(self._dirty_units, self._removed_units, self._mutations, units)
            self.migrated = len(entries)
            self.migrated_from = json_path

            target = backup_path(json_path + ".migrated")
            try:
                os.replace(json_path, target)
                self._migrated_to = target
            except OSError:
                self._migrated_to = None

    def _merge_refused(self, h: str, mine: dict, theirs: dict) -> bool:
        if mine.get("status") != OPEN and theirs.get("refused_by"):
            cur = list(mine.get("refused_by", ()))
            new = [m for m in theirs["refused_by"] if m not in cur]
            if new:
                mine["refused_by"] = cur + new
                self._dirty.add(h)
                return True
        return False

    def _take_theirs(self, h: str, mine: dict | None, theirs: dict) -> bool:
        entries: _TrackedDict = self.entries  # type: ignore[assignment]
        if mine is not None and h in self._dirty_limits:
            # set_max_chars does not bump ts; preserve a locally changed or cleared limit when theirs wins.
            if "max_chars" in mine:
                theirs["max_chars"] = mine["max_chars"]
            else:
                theirs.pop("max_chars", None)
            _count(theirs)
            entries._put_clean(h, theirs)
            self._dirty.add(h)
            return True
        entries._put_clean(h, theirs)
        return True

    def _merge_entry(self, h: str, theirs: dict) -> bool:
        """Merge a foreign entry ``theirs`` into ``self.entries``.
        The newest change wins, except that
        - a human-reviewed entry (an unsaved local one or theirs) is never replaced by a non-reviewed
          one, unless a process deliberately replaced that review (overwrite_reviewed, reset);
        - a model backfill only annotates: it never wins over a different translation.
        Returns True only when foreign data was merged."""
        entries: _TrackedDict = self.entries  # type: ignore[assignment]
        mine = entries.get(h)
        if mine is None:
            if h in self._removed:
                if theirs.get("status") == REVIEWED and not (
                    h in self._overwrote and theirs.get("ts", 0) <= self._overwrote[h]
                ):
                    entries._put_clean(h, theirs)
                    return True
                return False
            entries._put_clean(h, theirs)
            return True
        if theirs.get("status") == REVIEWED and mine.get("status") != REVIEWED:
            if not (h in self._overwrote and theirs.get("ts", 0) <= self._overwrote[h]):
                return self._take_theirs(h, mine, theirs)     # their review beats my (older view's) machine write
            changed = self._merge_refused(h, mine, theirs)
            self._dirty.add(h)
            return changed
        if mine.get("backfilled") and (theirs.get("dst"), theirs.get("status")) != \
                (mine.get("dst"), mine.get("status")):
            return self._take_theirs(h, mine, theirs)         # their new result beats my metadata-only backfill
        theirs_ts, mine_ts = theirs.get("ts", 0), mine.get("ts", 0)
        if theirs_ts <= mine_ts:
            if theirs_ts == mine_ts and h not in self._dirty:
                if mine == theirs:
                    return False
                entries._put_clean(h, theirs)
                return True
            changed = self._merge_refused(h, mine, theirs)
            if mine != theirs:
                self._dirty.add(h)
            return changed                                    # my change is newer (e.g. a reset or review)
        if mine.get("status") == REVIEWED and theirs.get("status") != REVIEWED and h in self._dirty_reviews:
            return False                                      # unsaved local review beats a later machine result
        # A newer non-reviewed row on disk over a saved review can only be another process's reset / overwrite.
        return self._take_theirs(h, mine, theirs)

    # ------------------------------------------------------------ storage
    def save(self) -> bool:
        with self._lock:
            conn = self._conn
            if conn is None:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            entries: _TrackedDict = self.entries  # type: ignore[assignment]
            units: _TrackedDict = self.units      # type: ignore[assignment]
            has_local = bool(
                self._dirty or self._removed or self._dirty_units or self._removed_units
            )
            if not has_local:
                row = conn.execute("SELECT value FROM meta WHERE key = 'seq'").fetchone()
                cur_seq = int(row[0]) if row is not None else 0
                if cur_seq <= self._seen:
                    return False

            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT value FROM meta WHERE key = 'seq'").fetchone()
                db_seq = int(row[0]) if row is not None else 0
                merged = False
                if db_seq > self._seen:
                    for h, raw in conn.execute(
                        "SELECT hash, data FROM entries WHERE seq > ?", (self._seen,)
                    ):
                        theirs = json.loads(raw)
                        if "src" in theirs and "src_chars" not in theirs:
                            _count(theirs)
                        if self._merge_entry(h, theirs):
                            merged = True
                    for (h,) in conn.execute(
                        "SELECT hash FROM deleted WHERE seq > ?", (self._seen,)
                    ):
                        if h not in self._dirty:
                            if h in entries:
                                entries._del_clean(h)
                                merged = True
                            else:
                                self._removed.discard(h)
                    if merged:
                        self.rev += 1
                    for uid, h in conn.execute(
                        "SELECT uid, hash FROM units WHERE game = ? AND seq > ?",
                        (self.game, self._seen),
                    ):
                        if uid not in self._dirty_units and uid not in self._removed_units:
                            if units.get(uid) != h:
                                units._put_clean(uid, h)
                                self._mutations[0] += 1

                dirty_snap = set(self._dirty)
                dirty_limits_snap = set(self._dirty_limits)
                dirty_reviews_snap = set(self._dirty_reviews)
                removed_snap = set(self._removed)
                dirty_units_snap = set(self._dirty_units)
                removed_units_snap = set(self._removed_units)
                if not (dirty_snap or removed_snap or dirty_units_snap or removed_units_snap):
                    conn.execute("COMMIT")
                    self._seen = db_seq
                    self._dirty_limits.difference_update(dirty_limits_snap)
                    return merged

                new_seq = db_seq + 1
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('seq', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (new_seq,),
                )
                if dirty_snap:
                    entry_rows = []
                    del_hashes = []
                    for h in dirty_snap:
                        e = entries.get(h)
                        if e is None:
                            continue
                        entry_rows.append((
                            h,
                            e.get("src", ""),
                            e.get("status"),
                            e.get("ts"),
                            new_seq,
                            json.dumps(e, ensure_ascii=False),
                        ))
                        del_hashes.append((h,))
                    if del_hashes:
                        conn.executemany("DELETE FROM deleted WHERE hash = ?", del_hashes)
                        conn.executemany(
                            "INSERT INTO entries(hash, src, status, ts, seq, data) "
                            "VALUES (?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(hash) DO UPDATE SET "
                            "src = excluded.src, status = excluded.status, ts = excluded.ts, "
                            "seq = excluded.seq, data = excluded.data",
                            entry_rows,
                        )
                if removed_snap:
                    conn.executemany(
                        "DELETE FROM entries WHERE hash = ?",
                        [(h,) for h in removed_snap],
                    )
                    conn.executemany(
                        "INSERT INTO deleted(hash, seq) VALUES (?, ?) "
                        "ON CONFLICT(hash) DO UPDATE SET seq = excluded.seq",
                        [(h, new_seq) for h in removed_snap],
                    )
                if dirty_units_snap:
                    unit_rows = [
                        (self.game, uid, units[uid], new_seq)
                        for uid in dirty_units_snap
                        if uid in units
                    ]
                    if unit_rows:
                        conn.executemany(
                            "INSERT INTO units(game, uid, hash, seq) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(game, uid) DO UPDATE SET "
                            "hash = excluded.hash, seq = excluded.seq",
                            unit_rows,
                        )
                if removed_units_snap:
                    conn.executemany(
                        "DELETE FROM units WHERE game = ? AND uid = ?",
                        [(self.game, uid) for uid in removed_units_snap],
                    )
                conn.execute("COMMIT")
                self._seen = new_seq
                self._dirty.difference_update(dirty_snap)
                self._dirty_limits.difference_update(dirty_limits_snap)
                self._dirty_reviews.difference_update(dirty_reviews_snap)
                self._removed.difference_update(removed_snap)
                self._dirty_units.difference_update(dirty_units_snap)
                self._removed_units.difference_update(removed_units_snap)
                return merged
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def export_json(self, path: str) -> str:
        """Write a portable JSON dump in the legacy v2 format."""
        target = os.fspath(path)
        with self._lock:
            payload = {
                "version": FORMAT_VERSION,
                "lang": self.lang,
                "entries": dict(self.entries),
                "units": dict(self.units),
            }
        atomic_write_json(target, payload, indent=0)
        return target

    def backup(self, path: str) -> str:
        """Online SQLite backup to ``path``."""
        target = os.fspath(path)
        if os.path.exists(target) and os.path.exists(self.path) and os.path.samefile(target, self.path):
            raise ValueError("backup path must differ from the active translation memory file")
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with self._lock:
            if self._conn is None:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            dest = sqlite3.connect(target)
            try:
                self._conn.backup(dest)
            finally:
                dest.close()
        return target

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
            overwrite_reviewed: bool = False, reason: str | None = None) -> None:
        """Record a (machine) result. A reviewed entry is only replaced with ``overwrite_reviewed``.
        An entry that already has a good translation (translated/reviewed) keeps it when the new
        result is refused/failed: the refusal is recorded, status and text stay. A replaced
        translation is kept as ``previous``."""
        with self._lock:
            h = text_hash(source)
            created = h not in self.entries
            e = self.entries.setdefault(h, {"src": source})
            if created or "src_chars" not in e:
                _count(e)
                self._dirty.add(h)
            old_status = e.get("status")
            if old_status == REVIEWED and status != REVIEWED and not overwrite_reviewed:
                return                                   # never overwrite human work
            if status == REFUSED and model:
                e.setdefault("refused_by", [])
                if model not in e["refused_by"]:
                    e["refused_by"].append(model)
            if status in (FAILED, REFUSED):
                if reason:
                    e["fail_reason"] = reason
                else:
                    e.pop("fail_reason", None)
            elif status in DONE:
                e.pop("fail_reason", None)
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
                self._dirty.add(h)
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
            self._dirty.add(h)
            if status == REVIEWED:
                self._dirty_reviews.add(h)
            self.rev += 1

    def migrate_entry(self, source: str, dst: str, status: str, model: str, provider: str,
                      migrated_from: str) -> bool:
        """Carry an existing translation over to a new source text (a plugin changed how it splits
        texts). Only writes when ``source`` has no entry yet (or an open one without text); the
        legacy entry is never touched. Returns True when written."""
        if status not in DONE or not dst:
            return False
        with self._lock:
            h = text_hash(source)
            old = self.entries.get(h)
            if old is not None and (old.get("status", OPEN) != OPEN or old.get("dst")):
                return False
            e = {"src": source, "dst": dst, "status": status, "model": model or "",
                 "provider": provider or "", "migrated_from": migrated_from, "ts": time.time()}
            self.entries[h] = e
            if status == REVIEWED:
                self._dirty_reviews.add(h)
            _count(e)
            self._dirty.add(h)
            self.rev += 1
            return True

    def review(self, source: str, dst: str) -> None:
        """Human-approved translation; never overwritten automatically."""
        with self._lock:
            h = text_hash(source)
            e = self.entries.setdefault(h, {"src": source})
            if e.get("dst") and e.get("dst") != dst and e.get("status") in DONE:
                e["previous"] = {"dst": e["dst"], "status": e["status"], "model": e.get("model", ""),
                                 "provider": e.get("provider", "")}
            e.update(dst=dst, status=REVIEWED, model=HUMAN, provider="", ts=time.time())
            for k in ("backfilled", "revalidated", "reused_from", "fail_reason"):
                e.pop(k, None)
            _count(e)
            self._dirty.add(h)
            self._dirty_reviews.add(h)
            self.rev += 1

    def edit_dst(self, source: str, dst: str, expected: str | None = None,
                 previous: object = _KEEP) -> bool:
        """Change the text of a finished translation (search & replace) without changing its
        status or maker. Only when its text is still ``expected`` (if given). The old text becomes
        ``previous``, unless ``previous`` is given: then that is stored (None = no previous;
        an undo puts back what was there). False if nothing was changed."""
        with self._lock:
            h = text_hash(source)
            e = self.entries.get(h)
            if not e or e.get("status") not in DONE or not e.get("dst") or not dst:
                return False
            if expected is not None and e["dst"] != expected:
                return False
            if e["dst"] == dst:
                return True
            if previous is _KEEP:
                e["previous"] = {"dst": e["dst"], "status": e["status"], "model": e.get("model", ""),
                                 "provider": e.get("provider", "")}
            elif previous:
                e["previous"] = copy.deepcopy(previous)
            else:
                e.pop("previous", None)
            e.update(dst=dst, ts=time.time())
            e.pop("revalidated", None)
            _count(e)
            self._dirty.add(h)
            if e["status"] == REVIEWED:
                self._dirty_reviews.add(h)
            self.rev += 1
            return True

    def rewrite_once(self, name: str, fix: Callable[[str, str], str]) -> int:
        """Apply ``fix(source, dst)`` to the machine translations, once per memory (``name`` is noted
        in the database; later edits by the user stay). Saves; returns the number of changed texts."""
        key = f"once:{name}"
        with self._lock:
            if self._conn.execute("SELECT 1 FROM meta WHERE key = ?", (key,)).fetchone():
                return 0
            n = 0
            for e in list(self.entries.values()):
                if e.get("status") == TRANSLATED and e.get("dst") and e.get("src"):
                    new = fix(e["src"], e["dst"])
                    if new != e["dst"] and self.edit_dst(e["src"], new, expected=e["dst"]):
                        n += 1
            self.save()
            with self._conn:
                self._conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, 1)", (key,))
            return n

    def reset(self, source: str) -> None:
        """Back to open (e.g. a bad translation); keeps the old text as suggestion."""
        with self._lock:
            h = text_hash(source)
            e = self.entries.get(h)
            if not e:
                return
            if e.get("status") == REVIEWED:
                self._overwrote[h] = e.get("ts", 0)      # deliberate: the reset beats that review in a merge
            dst = e.pop("dst", None)
            if dst:
                e["suggestion"] = dst
            for k in ("refused_by", "fail_reason", "model", "provider", "backfilled", "revalidated", "reused_from"):
                e.pop(k, None)
            e.update(status=OPEN, ts=time.time())
            _count(e)
            self._dirty.add(h)
            self.rev += 1

    def set_max_chars(self, source: str, value: int | None) -> None:
        """Store or clear (None / <= 0) a manual character limit without changing status or ts."""
        with self._lock:
            h = text_hash(source)
            valid = value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
            e = self.entries.get(h)
            if e is None:
                if valid is None:
                    return
                e = self.entries[h] = {"src": source, "status": OPEN, "max_chars": valid}
                _count(e)
                self._dirty.add(h)
                self._dirty_limits.add(h)
                self.rev += 1
                return
            if valid is not None:
                e["max_chars"] = valid
            else:
                e.pop("max_chars", None)
            _count(e)
            self._dirty.add(h)
            self._dirty_limits.add(h)
            self.rev += 1

    # ----------------------------------------------------------- sync/scan
    def sync(self, units: Iterable[TextUnit]) -> int:
        """Record current source hashes. A unit whose source changed while its old source had a
        translation gets a ``stale`` entry carrying that translation as suggestion (an old source
        without one leaves the new text simply open). Returns the number of stale strings found."""
        with self._lock:
            stale = 0
            for u in units:
                if not u.translatable:
                    continue
                h, prev = u.hash, self.units.get(u.uid)
                old = self.entries.get(prev, {}) if prev and prev != h else {}
                if old.get("dst") and h not in self.entries:
                    entry = {"src": u.source, "status": STALE, "suggestion": old.get("dst", ""),
                             "ts": time.time()}
                    _count(entry)
                    self.entries[h] = entry
                    stale += 1
                if prev != h:
                    self.units[u.uid] = h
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
        with self._lock:
            only, n = set(only), 0
            for h, e in self.entries.items():
                if e.get("status") == TRANSLATED and (e.get("model") or "") in only:
                    e.update(model=model, provider=provider, backfilled=True, ts=time.time())
                    self._dirty.add(h)
                    n += 1
            if n:
                self.rev += 1
            return n

    def revalidate(self, checker, refused_checker=None,
                   fix: Callable[[str, str], str] | None = None) -> int:
        """Re-check entries against the current rules: a failed entry whose ``last_output`` now
        passes ``checker(source, output) -> bool`` becomes translated with it (model/provider =
        the attempt that produced it, marked ``revalidated``). With ``refused_checker`` the same is
        done for refused entries (a false refusal, e.g. a game text that apologises itself);
        outputs of a content-policy block ("[blocked by content policy] …") are never promoted.
        With ``fix``, ``fix(source, last_output)`` is applied before the check and the promoted
        ``dst`` is the fixed text. A promoted refusal drops ``refused_by`` (all of it: the refusal
        is known to be false), so the string is no longer kept away from those models. Truncated
        outputs (``last_output_cut``, or at the 500 / 8000 character cut) are skipped. Returns the
        number of changed entries (save() after)."""
        non_translation = {
            "no translation line in the answer",
            "the whole answer was a refusal",
            "blocked by the provider's content policy",
            "much longer than the text – probably its context line was translated",
            "answer lines shifted – translations stood under the wrong IDs",
        }
        # failed only in a mod that replaces its tokens literally: the generic check cannot see that
        from .masking import LITERAL_REASONS as literal_reasons
        with self._lock:
            n = 0
            for h, e in self.entries.items():
                out, src, status = e.get("last_output") or "", e.get("src"), e.get("status")
                if status == TRANSLATED and e.get("revalidated") and e.get("refused_by") \
                        and refused_checker is not None and out and out == e.get("dst") and src \
                        and refused_checker(src, out):
                    e.pop("refused_by")           # promoted before refused_by was cleared (see below)
                    self._dirty.add(h)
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
                        or len(out) in (LEGACY_LAST_OUTPUT_CUT, LAST_OUTPUT_MAX) \
                        or e.get("fail_reason") in non_translation \
                        or (e.get("fail_reason") or "").startswith(literal_reasons):
                    continue
                fixed = fix(src, out) if fix is not None else out
                if not check(src, fixed):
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
                e.update(dst=fixed, status=TRANSLATED, model=model, provider=provider, revalidated=True,
                         ts=time.time())
                e.pop("backfilled", None)
                e.pop("reused_from", None)
                e.pop("fail_reason", None)
                _count(e)
                self._dirty.add(h)
                n += 1
            if n:
                self.rev += 1
            return n

    def reuse(self, source: str, dst: str, reused_from: str) -> bool:
        """Take over the translation of the (equivalent) string ``reused_from`` for ``source``:
        translated, model "reuse". Never touches translated/reviewed entries. True if applied."""
        with self._lock:
            h = text_hash(source)
            e = self.entries.get(h)
            if e and e.get("status") in DONE:
                return False
            e = self.entries.setdefault(h, {"src": source})
            e.update(dst=dst, status=TRANSLATED, model=REUSE, provider="", reused_from=reused_from, ts=time.time())
            for k in ("backfilled", "revalidated", "fail_reason"):
                e.pop(k, None)
            _count(e)
            self._dirty.add(h)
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
        with self._lock:
            n = 0
            for src, dst in pairs.items():
                if isinstance(src, str) and src and isinstance(dst, str) and dst and self.status(src) not in DONE:
                    self.set(src, dst, TRANSLATED, model)
                    n += 1
            return n
