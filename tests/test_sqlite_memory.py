"""SQLite translation memory: schema, dirty tracking, multi-process merge, per-game units,
JSON migration, backup/export, thread safety, Workspace/GUI/CLI integration."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from lokingual import cli
from lokingual.core import secrets
from lokingual.core.config import Config
from lokingual.core.memory import (
    FAILED,
    FORMAT_VERSION,
    HUMAN,
    LAST_OUTPUT_MAX,
    LEGACY,
    OPEN,
    REFUSED,
    REUSE,
    REVIEWED,
    STALE,
    TRANSLATED,
    TranslationMemory,
)
from lokingual.core.units import TextUnit, text_hash
from lokingual.core.workspace import Workspace, WorkspaceError


def _unit(uid: str, source: str, mod: str = "mod") -> TextUnit:
    return TextUnit(mod, "keyed", uid, source)


def _db_seq(path: str) -> int:
    conn = sqlite3.connect(path)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'seq'").fetchone()
        return int(row[0])
    finally:
        conn.close()


def _assert_round_trip(mem: TranslationMemory) -> None:
    mem.save()
    reopened = TranslationMemory(mem.path, mem.lang, game=mem.game)
    try:
        assert dict(reopened.entries) == dict(mem.entries)
        assert dict(reopened.units) == dict(mem.units)
    finally:
        reopened.close()


# ------------------------------------------------------------------ 1. schema & state
def test_schema_pragmas_path_state_and_close(tmp_path):
    # Both .json and .sqlite inputs resolve to the .sqlite DB path
    mem = TranslationMemory(str(tmp_path / "memory-de.json"), "de", game="rimworld")
    assert mem.path == str(tmp_path / "memory-de.sqlite")
    assert os.path.exists(mem.path)

    conn = sqlite3.connect(mem.path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"entries", "deleted", "units", "meta"}.issubset(tables)
        entry_cols = [r[1] for r in conn.execute("PRAGMA table_info(entries)")]
        assert entry_cols == ["hash", "src", "status", "ts", "seq", "data"]
        del_cols = [r[1] for r in conn.execute("PRAGMA table_info(deleted)")]
        assert del_cols == ["hash", "seq"]
        unit_cols = [r[1] for r in conn.execute("PRAGMA table_info(units)")]
        assert unit_cols == ["game", "uid", "hash", "seq"]
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        assert meta["lang"] == "de" and int(meta["seq"]) == 0 and float(meta["created"]) > 0
    finally:
        conn.close()

    # Check connection-level pragmas on TranslationMemory's own connection
    assert mem._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
    assert mem._conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL = 1

    # state() is hashable and changes on every local or foreign change
    s0 = mem.state()
    hash(s0)
    mem.set("Hello", "Hallo", TRANSLATED, "m1")
    s1 = mem.state()
    assert s1 != s0
    mem.save()
    s1_saved = mem.state()
    assert s1_saved == s1

    other = TranslationMemory(mem.path, "de", game="rimworld")
    other.review("Other", "Andere")
    other.save()
    other.close()

    assert mem.save() is True
    s2 = mem.state()
    assert s2 != s1

    mem.close()
    mem.close()  # idempotent


# ------------------------------------------------------------------ 2. dirty-tracking round trip
def test_dirty_tracking_round_trip_every_mutating_method(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de", game="g1")
    try:
        # 1. set: open -> translated, replacement -> previous, refused on DONE (early return!), failed + cut
        mem.set("Alpha", "Alpha DE", TRANSLATED, "m1", "p1")
        _assert_round_trip(mem)

        mem.set("Alpha", "Alpha Neu", TRANSLATED, "m2", "p2")
        assert mem.get("Alpha")["previous"]["dst"] == "Alpha DE"
        _assert_round_trip(mem)

        mem.set("Alpha", "I cannot translate this.", REFUSED, "m_strict", "p_strict")
        assert mem.get("Alpha")["refused_by"] == ["m_strict"]
        assert mem.get("Alpha")["status"] == TRANSLATED
        _assert_round_trip(mem)

        mem.set("LongFail", "x" * (LAST_OUTPUT_MAX + 25), FAILED, "m1", "p1")
        assert mem.get("LongFail")["last_output_cut"] is True
        _assert_round_trip(mem)

        # 2. review (new & existing) + set(..., overwrite_reviewed=True)
        mem.review("ReviewedNew", "Handgeprüft")
        mem.review("Alpha", "Alpha Mensch")
        _assert_round_trip(mem)

        mem.set("ReviewedNew", "Maschinell", TRANSLATED, "m3", "p3", overwrite_reviewed=True)
        assert mem.status("ReviewedNew") == TRANSLATED
        _assert_round_trip(mem)

        # 3. reset (on translated and on reviewed)
        mem.reset("ReviewedNew")
        mem.reset("Alpha")
        assert mem.status("Alpha") == OPEN and mem.get("Alpha")["suggestion"] == "Alpha Mensch"
        _assert_round_trip(mem)

        # 4. set_max_chars (create new open entry, update existing, clear)
        mem.set_max_chars("BrandNewLimit", 25)
        mem.set_max_chars("Alpha", 40)
        _assert_round_trip(mem)

        mem.set_max_chars("BrandNewLimit", None)
        mem.set_max_chars("Alpha", 0)
        assert "max_chars" not in mem.get("BrandNewLimit")
        assert "max_chars" not in mem.get("Alpha")
        _assert_round_trip(mem)

        # 5. sync (initial units + changed unit -> STALE + suggestion)
        mem.set("UnitOld", "Alt Übersetzt", TRANSLATED, "m1")
        assert mem.sync([_unit("U1", "UnitOld"), _unit("U2", "UnitTwo")]) == 0
        _assert_round_trip(mem)

        assert mem.sync([_unit("U1", "UnitChanged"), _unit("U2", "UnitTwo")]) == 1
        assert mem.status("UnitChanged") == STALE
        assert mem.get("UnitChanged")["suggestion"] == "Alt Übersetzt"
        _assert_round_trip(mem)

        # 6. import_pairs + backfill_model
        assert mem.import_pairs({"Imp1": "Import Eins", "Imp2": "Import Zwei"}) == 2
        _assert_round_trip(mem)

        assert mem.backfill_model("backfilled-m", "backfilled-p") == 2
        assert mem.get("Imp1")["backfilled"] is True
        _assert_round_trip(mem)

        # 7. revalidate (failed promotion, false-refusal promotion, and cleanup of leftover refused_by)
        mem.set("RevFail", "Gut [A_x]", FAILED, "m_rev", "p_rev")
        mem.set("RevRef", "Entschuldigung, [B_x]", REFUSED, "m_ref1", "p_ref1")
        _assert_round_trip(mem)

        assert mem.revalidate(
            lambda s, o: s == "RevFail",
            refused_checker=lambda s, o: s == "RevRef",
        ) == 2
        assert mem.status("RevFail") == TRANSLATED and mem.get("RevFail")["revalidated"] is True
        assert mem.status("RevRef") == TRANSLATED and "refused_by" not in mem.get("RevRef")
        _assert_round_trip(mem)

        # Leftover refused_by branch in revalidate
        h_rev = text_hash("RevRef")
        mem.entries[h_rev] = {**mem.entries[h_rev], "refused_by": ["old_strict"]}
        _assert_round_trip(mem)
        assert mem.revalidate(lambda _s, _o: False, refused_checker=lambda s, _o: s == "RevRef") == 1
        assert "refused_by" not in mem.get("RevRef")
        _assert_round_trip(mem)

        # 8. reuse (new string + existing non-done string)
        assert mem.reuse("ReuseBrandNew", "Wiederverwendet", "Other") is True
        assert mem.reuse("Alpha", "Alpha Reuse", "OtherAlpha") is True
        _assert_round_trip(mem)

        # 9. ReviewWindow-style direct dict restore: entries[h] = ..., entries.pop(h), del entries[h], units.pop
        h_temp = text_hash("TempEntry")
        snap_missing = copy.deepcopy(mem.entries.get(h_temp))
        assert snap_missing is None
        mem.review("TempEntry", "Kurzzeitig")
        _assert_round_trip(mem)

        # Pop existing entry -> tombstone removes it from SQLite on save
        mem.entries.pop(h_temp, None)
        assert h_temp not in mem.entries
        _assert_round_trip(mem)

        # Restore snapshot of an existing entry via entries[h] = snap
        h_alpha = text_hash("Alpha")
        snap_alpha = copy.deepcopy(mem.entries[h_alpha])
        mem.review("Alpha", "Geändert")
        _assert_round_trip(mem)
        mem.entries[h_alpha] = snap_alpha
        _assert_round_trip(mem)

        # del entries[h], entries.update(...), units.pop(...)
        del mem.entries[h_alpha]
        _assert_round_trip(mem)

        mem.entries.update({h_alpha: snap_alpha})
        mem.units.pop(_unit("U2", "UnitTwo").uid, None)
        _assert_round_trip(mem)
    finally:
        mem.close()


# ------------------------------------------------------------------ 3. two-process merge rules
def test_two_instances_merge_rules_and_tombstones(tmp_path):
    db = str(tmp_path / "shared.sqlite")
    seed = TranslationMemory(db, "de", game="rimworld")
    seed.review("OldReviewReset", "Alt geprüft")
    seed.review("OldReviewOverwrite", "Alt geprüft 2")
    seed.review("OldReviewBeatenByNewReview", "Alt geprüft 3")
    seed.set("BackfillTarget", "Alt übersetzt", TRANSLATED, "")
    seed.set("TsRace", "Start", TRANSLATED, "m0")
    seed.set("RefusedUnion", "Behalten", TRANSLATED, "m0")
    seed.set("TombClean", "Wird gelöscht", TRANSLATED, "m0")
    seed.set("TombDirty", "Bleibt da", TRANSLATED, "m0")
    seed.save()
    seed.close()

    time.sleep(0.01)
    a = TranslationMemory(db, "de", game="rimworld")
    b = TranslationMemory(db, "de", game="rimworld")
    try:
        # 1) Their review beats my (even newer) machine write
        b.review("MachineVsTheirReview", "Mensch B")
        b.save()
        time.sleep(0.01)
        a.set("MachineVsTheirReview", "Maschine A", TRANSLATED, "mA")

        # 2) My human review beats their later machine write
        a.review("MyReviewVsTheirMachine", "Mensch A")
        time.sleep(0.01)
        b.set("MyReviewVsTheirMachine", "Maschine B", TRANSLATED, "mB")
        b.save()

        # 3) My deliberate reset / overwrite_reviewed beats their old review (ts <= _overwrote),
        #    even if b re-wrote that reviewed row (e.g. set_max_chars); but a NEWER foreign review wins!
        b.set_max_chars("OldReviewReset", 50)
        b.set_max_chars("OldReviewOverwrite", 50)
        time.sleep(0.01)
        b.review("OldReviewBeatenByNewReview", "Frisch geprüft B")
        b.save()

        a.reset("OldReviewReset")
        a.set("OldReviewOverwrite", "Neu maschinell", TRANSLATED, "mA", overwrite_reviewed=True)
        a.reset("OldReviewBeatenByNewReview")

        # 4) Backfill never wins over a different translation, even when backfill has newer ts
        b.set("BackfillTarget", "Frische Übersetzung B", TRANSLATED, "mB")
        b.save()
        time.sleep(0.01)
        assert a.backfill_model("m_back") == 1

        # 5) Newer ts wins on non-reviewed entries (one where B is newer, one where A is newer)
        b.set("TsRace", "Von B neuer", TRANSLATED, "mB")
        b.set("TsMineNewer", "Von B älter", TRANSLATED, "mB")
        b.save()
        time.sleep(0.01)
        a.set("TsMineNewer", "Von A neuer", TRANSLATED, "mA")
        # Force a's TsRace to have an older ts than b's
        a.entries[text_hash("TsRace")]["dst"] = "Von A älter"
        a.entries[text_hash("TsRace")]["ts"] = b.get("TsRace")["ts"] - 5.0
        a._dirty.add(text_hash("TsRace"))

        # 6) refused_by unioned when mine wins
        b.set("RefusedUnion", "sorry", REFUSED, "m_b1")
        b.set("RefusedUnion", "sorry", REFUSED, "m_b2")
        b.save()
        time.sleep(0.01)
        a.set("RefusedUnion", "sorry", REFUSED, "m_a1")
        a.set("RefusedUnion", "sorry", REFUSED, "m_b1")
        a.review("RefusedUnion", "Menschlich geprüft")

        # 7) Tombstone: removes TombClean (not dirty in a), keeps TombDirty (dirty in a)
        del b.entries[text_hash("TombClean")]
        del b.entries[text_hash("TombDirty")]
        b.save()
        a.review("TombDirty", "Lokal geändert, darf nicht verschwinden")

        rev_before = a.rev
        assert a.save() is True
        assert a.rev > rev_before

        check = TranslationMemory(db, "de", game="rimworld")
        try:
            assert check.translation("MachineVsTheirReview") == "Mensch B"
            assert check.status("MachineVsTheirReview") == REVIEWED

            assert check.translation("MyReviewVsTheirMachine") == "Mensch A"
            assert check.status("MyReviewVsTheirMachine") == REVIEWED

            assert check.status("OldReviewReset") == OPEN
            assert check.translation("OldReviewOverwrite") == "Neu maschinell"
            assert check.status("OldReviewOverwrite") == TRANSLATED
            assert check.translation("OldReviewBeatenByNewReview") == "Frisch geprüft B"
            assert check.status("OldReviewBeatenByNewReview") == REVIEWED

            assert check.translation("BackfillTarget") == "Frische Übersetzung B"
            assert check.get("BackfillTarget")["model"] == "mB"
            assert "backfilled" not in check.get("BackfillTarget")

            assert check.translation("TsRace") == "Von B neuer"
            assert check.translation("TsMineNewer") == "Von A neuer"

            assert check.get("RefusedUnion")["status"] == REVIEWED
            assert check.get("RefusedUnion")["refused_by"] == ["m_a1", "m_b1", "m_b2"]

            assert check.get("TombClean") is None
            assert check.translation("TombDirty") == "Lokal geändert, darf nicht verschwinden"
        finally:
            check.close()
    finally:
        a.close()
        b.close()


# ------------------------------------------------------------------ 4. units separated by game
def test_units_separated_by_game_while_entries_shared(tmp_path):
    db = str(tmp_path / "rpgmaker.sqlite")
    g1 = TranslationMemory(db, "de", game="game_one")
    g2 = TranslationMemory(db, "de", game="game_two")
    try:
        # Same uid in two different games with different source texts
        assert g1.sync([_unit("actor_1_name", "Hero")]) == 0
        g1.set("Hero", "Held", TRANSLATED, "m1")
        g1.save()

        # game_two opens/merges shared entries, but its units start empty
        assert g2.units == {}
        assert g2.save() is True
        assert g2.translation("Hero") == "Held"

        assert g2.sync([_unit("actor_1_name", "Villain")]) == 0  # NOT stale despite same uid in game_one!
        assert g2.status("Villain") == OPEN
        g2.save()

        # Changing actor_1_name in game_one marks stale in game_one without touching game_two's units
        assert g1.sync([_unit("actor_1_name", "Brave Hero")]) == 1
        assert g1.status("Brave Hero") == STALE
        g1.save()

        uid = _unit("actor_1_name", "Hero").uid
        r1 = TranslationMemory(db, "de", game="game_one")
        r2 = TranslationMemory(db, "de", game="game_two")
        try:
            assert r1.units == {uid: text_hash("Brave Hero")}
            assert r2.units == {uid: text_hash("Villain")}
            assert r2.translation("Hero") == "Held"
        finally:
            r1.close()
            r2.close()
    finally:
        g1.close()
        g2.close()


# ------------------------------------------------------------------ 5. no-op save writes nothing
def test_save_without_changes_does_not_write(tmp_path):
    db = str(tmp_path / "noop.sqlite")
    a = TranslationMemory(db, "de", game="rimworld")
    b = TranslationMemory(db, "de", game="rimworld")
    try:
        assert _db_seq(db) == 0
        assert a.save() is False
        assert _db_seq(db) == 0

        a.set("One", "Eins", TRANSLATED, "m")
        assert a.save() is False
        assert _db_seq(db) == 1

        # Saving again with no dirty rows does not increment seq
        assert a.save() is False
        assert _db_seq(db) == 1

        # Foreign merge with no local dirty rows updates b in RAM without incrementing seq
        assert b.save() is True
        assert b.translation("One") == "Eins"
        assert _db_seq(db) == 1
        assert b.save() is False
        assert _db_seq(db) == 1
    finally:
        a.close()
        b.close()


# ------------------------------------------------------------------ 6. worker-thread safety
def test_worker_thread_save_while_main_thread_reads(tmp_path):
    mem = TranslationMemory(str(tmp_path / "threaded.sqlite"), "de", game="rimworld")
    errors: list[BaseException] = []
    done = threading.Event()

    def worker() -> None:
        try:
            for i in range(250):
                mem.set(f"source {i}", f"ziel {i}", TRANSLATED, "m", "p")
                if i % 10 == 0:
                    mem.save()
            mem.save()
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    t = threading.Thread(target=worker)
    t.start()
    try:
        while not done.is_set():
            _ = len(mem.entries)
            _ = mem.status("source 0")
            _ = mem.translation("source 10")
            _ = list(mem.entries.values())
            _ = mem.state()
        t.join(timeout=10)
        assert not t.is_alive()
        assert errors == []
        assert len(mem.entries) == 250
        reloaded = TranslationMemory(mem.path, "de", game="rimworld")
        try:
            assert len(reloaded.entries) == 250
            assert reloaded.translation("source 249") == "ziel 249"
        finally:
            reloaded.close()
    finally:
        mem.close()


# ------------------------------------------------------------------ 7. JSON migration & notes
def test_json_migration_units_rename_failure_and_damaged_files(tmp_path, monkeypatch):
    # 1. Valid v1 JSON with entries + units -> SQLite, .json.migrated kept
    json_path = tmp_path / "memory-de.json"
    h1 = text_hash("Hello\r\nWorld")
    payload = {
        "version": 1,
        "lang": "de",
        "entries": {
            h1: {"src": "Hello\r\nWorld", "dst": "Hallo\r\nWelt", "status": REVIEWED, "model": HUMAN, "ts": 12.0},
        },
        "units": {"mod:keyed:K1": h1},
    }
    json_path.write_text(json.dumps(payload), encoding="utf-8")

    mem = TranslationMemory(str(json_path), "de", game="rimworld")
    try:
        assert mem.migrated == 1
        assert mem.migrated_from == str(json_path)
        assert not json_path.exists()
        assert (tmp_path / "memory-de.json.migrated").exists()
        assert mem.get("Hello\r\nWorld")["src_chars"] == 11
        assert mem.get("Hello\r\nWorld")["dst_chars"] == 10
        assert dict(mem.units) == {"mod:keyed:K1": h1}
    finally:
        mem.close()

    # Units migrated under game="rimworld", so another game sees empty units
    other_game = TranslationMemory(str(tmp_path / "memory-de.sqlite"), "de", game="other")
    try:
        assert other_game.units == {}
        assert other_game.translation("Hello\r\nWorld") == "Hallo\r\nWelt"
    finally:
        other_game.close()

    # 2. Rename failure: DB is still valid and migrated_from is still set
    sub = tmp_path / "rename_fail"
    sub.mkdir()
    jp2 = sub / "memory-de.json"
    jp2.write_text(json.dumps({"version": 2, "lang": "de", "entries": payload["entries"], "units": {}}),
                   encoding="utf-8")
    real_replace = os.replace
    monkeypatch.setattr(os, "replace", lambda *_a, **_k: (_ for _ in ()).throw(OSError("busy")))
    mem2 = TranslationMemory(str(jp2), "de", game="rimworld")
    monkeypatch.setattr(os, "replace", real_replace)
    try:
        assert mem2.migrated_from == str(jp2)
        assert mem2.migrated == 1
        assert mem2.translation("Hello\r\nWorld") == "Hallo\r\nWelt"
        assert os.path.exists(mem2.path)
        assert jp2.exists()  # never deleted
    finally:
        mem2.close()

    # 3. Damaged / non-memory JSON -> ValueError and no empty .sqlite left behind
    for idx, bad_text in enumerate([
        "{broken json",
        "[]",
        '{"entries": [], "units": {}}',
        '{"entries": {"h": "not-a-dict"}, "units": {}}',
        '{"entries": {}, "units": {"u": 123}}',
    ]):
        d = tmp_path / f"bad_{idx}"
        d.mkdir()
        bp = d / "memory-de.json"
        bp.write_text(bad_text, encoding="utf-8")
        with pytest.raises(ValueError):
            TranslationMemory(str(bp), "de", game="rimworld")
        assert not (d / "memory-de.sqlite").exists()


def test_workspace_cli_and_gui_migration_note_and_damaged_db(tmp_path, qtbot, monkeypatch, capsys):
    from gui.conftest import _make_game
    import lokingual.gui.main_window as mw
    from PySide6.QtCore import QSettings

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "sk")
    monkeypatch.setattr(secrets, "_keyring_key", lambda _p: "sk")
    monkeypatch.setattr(secrets, "set_key", lambda _p, _k: None)
    monkeypatch.setattr(secrets, "delete_key", lambda _p: None)
    qpath = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(qpath, QSettings.Format.IniFormat))

    cfg = Config(str(tmp_path / "cfg" / "lokingual" / "config.json"))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwcfg")
    cfg.set_provider("hub", "http://fake.invalid/v1", "fake-model")
    cfg.save()

    mem_dir = tmp_path / "data" / "lokingual" / "rimworld"
    mem_dir.mkdir(parents=True)
    legacy = mem_dir / "memory-de.json"
    h = text_hash("happy alpha")
    legacy.write_text(json.dumps({
        "version": 2,
        "lang": "de",
        "entries": {h: {"src": "happy alpha", "dst": "fröhlich alpha", "status": TRANSLATED, "ts": 1.0}},
        "units": {},
    }), encoding="utf-8")

    # CLI scan prints the migration note once (even though scan calls cmd_status internally)
    cli.main(["scan", "rimworld"])
    captured = capsys.readouterr()
    note_lines = [ln for ln in (captured.err + "\n" + captured.out).splitlines()
                  if "Translation memory converted to SQLite: 1 strings" in ln]
    assert len(note_lines) == 1
    assert "memory-de.json.migrated" in note_lines[0]

    # Subsequent Workspace open has memory_note = None
    ws_again = Workspace(cfg, "rimworld")
    assert ws_again.memory_note is None
    ws_again.close()

    # GUI MainWindow appends memory_note to log_view when migrating on open
    os.unlink(mem_dir / "memory-de.sqlite")
    for ext in ("-wal", "-shm"):
        p = mem_dir / f"memory-de.sqlite{ext}"
        if p.exists():
            os.unlink(p)
    os.replace(mem_dir / "memory-de.json.migrated", legacy)

    win = mw.MainWindow(cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    assert win.workspace is not None and win.workspace.memory_note is not None
    assert "Translation memory converted to SQLite: 1 strings" in win.log_view.toPlainText()
    assert "memory-de.json.migrated" in win.log_view.toPlainText()
    win.close()

    # Damaged SQLite file raises WorkspaceError with the updated message
    (mem_dir / "memory-de.sqlite").write_bytes(b"corrupt sqlite header bytes")
    with pytest.raises(WorkspaceError, match=r"is damaged\. Restore it from a backup"):
        Workspace(cfg, "rimworld")


# ------------------------------------------------------------------ 8. backup / export & CLI
def test_export_json_backup_and_cli_memory_backup(tmp_path, monkeypatch, capsys):
    from gui.conftest import _make_game

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "sk")
    monkeypatch.setattr(secrets, "_keyring_key", lambda _p: "sk")
    monkeypatch.setattr(secrets, "set_key", lambda _p, _k: None)
    monkeypatch.setattr(secrets, "delete_key", lambda _p: None)

    cfg = Config(str(tmp_path / "cfg" / "lokingual" / "config.json"))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwcfg")
    cfg.save()

    ws = Workspace(cfg, "rimworld")
    ws.scan()
    ws.memory.review("happy alpha", "fröhlich alpha")
    ws.memory.set("happy beta", "fröhlich beta", TRANSLATED, "m1", "p1")
    ws.memory.save()
    orig_entries = dict(ws.memory.entries)
    orig_units = dict(ws.memory.units)

    # 1. Direct export_json round trip
    json_export = tmp_path / "export" / "mem.json"
    ws.memory.export_json(str(json_export))
    raw = json.loads(json_export.read_text(encoding="utf-8"))
    assert raw["version"] == FORMAT_VERSION and raw["lang"] == "de"
    assert raw["entries"] == orig_entries and raw["units"] == orig_units

    from_json = TranslationMemory(str(json_export), "de", game="rimworld")
    try:
        assert dict(from_json.entries) == orig_entries
        assert dict(from_json.units) == orig_units
    finally:
        from_json.close()

    # 2. Direct backup round trip + self-backup guard
    with pytest.raises(ValueError):
        ws.memory.backup(ws.memory.path)

    sqlite_bk = tmp_path / "bk" / "copy.sqlite"
    ws.memory.backup(str(sqlite_bk))
    from_bk = TranslationMemory(str(sqlite_bk), "de", game="rimworld")
    try:
        assert dict(from_bk.entries) == orig_entries
        assert dict(from_bk.units) == orig_units
    finally:
        from_bk.close()
    ws.close()

    # 3. CLI: lokingual memory backup <game> (default path, custom path, --json default, --json custom)
    cli.main(["memory", "backup", "rimworld"])
    default_sqlite = capsys.readouterr().out.strip()
    assert default_sqlite.startswith(str(tmp_path / "data" / "lokingual" / "rimworld" / "memory-de.backup-"))
    assert default_sqlite.endswith(".sqlite") and os.path.exists(default_sqlite)
    chk1 = TranslationMemory(default_sqlite, "de", game="rimworld")
    try:
        assert dict(chk1.entries) == orig_entries and dict(chk1.units) == orig_units
    finally:
        chk1.close()

    cli.main(["memory", "backup", "rimworld", "--json"])
    default_json = capsys.readouterr().out.strip()
    assert default_json.startswith(str(tmp_path / "data" / "lokingual" / "rimworld" / "memory-de.backup-"))
    assert default_json.endswith(".json") and os.path.exists(default_json)
    assert json.loads(open(default_json, encoding="utf-8").read())["entries"] == orig_entries

    custom_sqlite = str(tmp_path / "custom.sqlite")
    cli.main(["memory", "backup", "rimworld", custom_sqlite])
    assert capsys.readouterr().out.strip() == custom_sqlite and os.path.exists(custom_sqlite)

    custom_json = str(tmp_path / "custom.json")
    cli.main(["memory", "backup", "rimworld", "--json", custom_json])
    assert capsys.readouterr().out.strip() == custom_json
    assert json.loads(open(custom_json, encoding="utf-8").read())["units"] == orig_units
