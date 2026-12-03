"""Tests for core correctness and robustness fixes (atomic writes, split_blocked, response parsing,
Unicode line breaks, gender switches, rich-text placeholders, help refusals, memory merge/rev/import,
and reuse credit exclusion)."""
from __future__ import annotations

import json
import os
import time

import pytest

from lokingual.core import masking, refusal
from lokingual.core.config import Config
from lokingual.core.exchange import credit_stats, write_exchange_file
from lokingual.core.fsutil import atomic_write_json, atomic_write_text
from lokingual.core.llm import AuthError, BadRequest, ContentBlocked, ProviderError, Usage
from lokingual.core.memory import (
    FAILED,
    HUMAN,
    LAST_OUTPUT_MAX,
    OPEN,
    REFUSED,
    REUSE,
    REVIEWED,
    STALE,
    TRANSLATED,
    Selection,
    TranslationMemory,
)
from lokingual.core.translator import apply_response, make_batches, translate
from lokingual.core.units import TextUnit


def _units(*texts: str) -> list[TextUnit]:
    return [TextUnit("mod", "keyed", f"K{i}", t) for i, t in enumerate(texts)]


# --------------------------------------------------------------- 1. atomic writes
def test_atomic_write_json_and_text_leave_no_tmp(tmp_path):
    sub = tmp_path / "nested"
    jpath = str(sub / "data.json")
    tpath = str(sub / "note.txt")
    atomic_write_json(jpath, {"grüße": "Größe"}, indent=2)
    atomic_write_text(tpath, "Hallo Welt\n")
    assert json.loads((sub / "data.json").read_text(encoding="utf-8")) == {"grüße": "Größe"}
    assert "Größe" in (sub / "data.json").read_text(encoding="utf-8")      # ensure_ascii=False
    assert (sub / "note.txt").read_text(encoding="utf-8") == "Hallo Welt\n"
    assert sorted(os.listdir(sub)) == ["data.json", "note.txt"]


def test_atomic_write_json_failure_keeps_old_file_and_cleans_tmp(tmp_path):
    p = tmp_path / "state.json"
    atomic_write_json(str(p), {"ok": 1})
    before = p.read_text(encoding="utf-8")
    with pytest.raises(TypeError):
        atomic_write_json(str(p), {"ok": 2, "bad": object()})
    assert p.read_text(encoding="utf-8") == before
    assert os.listdir(tmp_path) == ["state.json"]


def test_migrated_writers_leave_no_tmp(tmp_path, monkeypatch):
    from gui.conftest import _make_game
    from lokingual.core.workspace import Workspace

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    cfg_path = tmp_path / "cfg" / "lokingual" / "config.json"
    cfg = Config(str(cfg_path))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwcfg")
    cfg.save()
    ws = Workspace(cfg, "rimworld")
    ws.scan()
    ex_path = tmp_path / "export" / "out.lokingual.json"
    write_exchange_file(str(ex_path), {"format": "lokingual-translations", "version": 1, "entries": []})

    for folder in (cfg_path.parent, tmp_path / "data" / "lokingual" / "rimworld", ex_path.parent):
        leftovers = [f for f in os.listdir(folder) if f.endswith(".tmp")]
        assert leftovers == []


# --------------------------------------------------------------- 2. _split_blocked
def test_split_blocked_skips_429_and_saves_other_half(tmp_path):
    class HalfRateLimited:
        def chat(self, model, system, user):
            lines = [line for line in user.split("\n") if not line.startswith("#")]
            srcs = [line.split("\t", 1)[1] for line in lines]
            if len(srcs) == 4:
                raise ContentBlocked("blocked by content policy")
            if "rate_me" in srcs:
                raise ProviderError("HTTP 429: too many requests")
            return "\n".join(f"{line.split(chr(9))[0]}\tDE {line.split(chr(9))[1]}" for line in lines), Usage(5, 5)

    mem_path = str(tmp_path / "m.json")
    mem = TranslationMemory(mem_path, "de")
    texts = ["good 1", "good 2", "rate_me", "good 4"]
    logs: list[str] = []
    st = translate(_units(*texts), mem, HalfRateLimited(), ["m"], language="German", log=logs.append)
    assert st.ok == 2 and st.failed == 0 and st.refused == 0
    assert any("part of the batch failed" in msg and "429" in msg for msg in logs)
    reloaded = TranslationMemory(mem_path, "de")
    assert reloaded.translation("good 1") == "DE good 1"
    assert reloaded.translation("good 2") == "DE good 2"
    assert reloaded.status("rate_me") == OPEN
    assert reloaded.status("good 4") == OPEN


def test_split_blocked_auth_error_saves_earlier_subbatch_and_raises(tmp_path):
    class AuthMidSplit:
        def chat(self, model, system, user):
            lines = [line for line in user.split("\n") if not line.startswith("#")]
            srcs = [line.split("\t", 1)[1] for line in lines]
            if len(srcs) == 4:
                raise ContentBlocked("blocked by content policy")
            if "second_half" in srcs:
                raise AuthError("access denied (401)")
            return "\n".join(f"{line.split(chr(9))[0]}\tDE {line.split(chr(9))[1]}" for line in lines), Usage(5, 5)

    mem_path = str(tmp_path / "m.json")
    mem = TranslationMemory(mem_path, "de")
    texts = ["first 1", "first 2", "second_half", "fourth"]
    with pytest.raises(AuthError):
        translate(_units(*texts), mem, AuthMidSplit(), ["m"], language="German", log=lambda *_: None)
    reloaded = TranslationMemory(mem_path, "de")
    assert reloaded.translation("first 1") == "DE first 1"
    assert reloaded.translation("first 2") == "DE first 2"
    assert reloaded.status("second_half") == OPEN


def test_split_blocked_bad_request_also_reraises(tmp_path):
    class BadReqMidSplit:
        def chat(self, model, system, user):
            lines = [line for line in user.split("\n") if not line.startswith("#")]
            if len(lines) > 1:
                raise ContentBlocked("blocked")
            raise BadRequest("400 bad model")

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    with pytest.raises(BadRequest):
        translate(_units("a", "b"), mem, BadReqMidSplit(), ["m"], language="German", log=lambda *_: None)


def test_split_blocked_honours_should_stop(tmp_path):
    calls: list[list[str]] = []
    stop = False

    class Stoppable:
        def chat(self, model, system, user):
            nonlocal stop
            lines = [line for line in user.split("\n") if not line.startswith("#")]
            srcs = [line.split("\t", 1)[1] for line in lines]
            calls.append(srcs)
            if len(srcs) == 4:
                raise ContentBlocked("blocked")
            stop = True
            return "\n".join(f"{line.split(chr(9))[0]}\tDE {line.split(chr(9))[1]}" for line in lines), Usage(5, 5)

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    texts = ["t1", "t2", "t3", "t4"]
    st = translate(_units(*texts), mem, Stoppable(), ["m"], language="German",
                   should_stop=lambda: stop, log=lambda *_: None)
    # 1 initial batch request + 1 sub-request before stop became True; second half not sent
    assert len(calls) == 2
    assert st.ok == 2
    assert mem.translation("t1") == "DE t1" and mem.translation("t2") == "DE t2"
    assert mem.status("t3") == OPEN and mem.status("t4") == OPEN


def test_split_blocked_passes_overwrite_reviewed_for_single_item(tmp_path):
    class BlockBad:
        def chat(self, model, system, user):
            if "BAD" in user:
                raise ContentBlocked("policy block")
            lines = [line for line in user.split("\n") if not line.startswith("#")]
            return "\n".join(f"{line.split(chr(9))[0]}\tDE {line.split(chr(9))[1]}" for line in lines), Usage(5, 5)

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.review("BAD text", "Menschliche Übersetzung")
    mem.review("Good text", "Gut")
    sel = Selection({REVIEWED}, include_reviewed=True)
    translate(_units("BAD text", "Good text"), mem, BlockBad(), ["strict-m"],
              language="German", selection=sel, log=lambda *_: None)
    # Reviewed text stays active, AND refusing model is recorded in refused_by
    assert mem.status("BAD text") == REVIEWED
    assert mem.translation("BAD text") == "Menschliche Übersetzung"
    assert mem.get("BAD text")["refused_by"] == ["strict-m"]
    assert mem.translation("Good text") == "DE Good text"


# --------------------------------------------------------------- 3. response parsing & batch IDs
def test_second_batch_starts_at_id_zero():
    batches = make_batches(["x" * 350] * 4, token_budget=300)
    assert len(batches) == 2
    ids0 = [i for i, *_ in batches[0].items]
    ids1 = [i for i, *_ in batches[1].items]
    assert len(ids0) == 2 and len(set(ids0)) == 2
    assert ids1 == ids0


def test_apply_response_strict_pass_beats_preamble_and_accepts_uppercase_hex(tmp_path):
    texts = [f"item {i}" for i in range(12)]
    batch = make_batches(texts, token_budget=10000)[0]
    ids = [i for i, *_ in batch.items]

    lines = [f"{ids[10]}: Here is the translation:"]
    for i in range(10):
        lines.append(f"{ids[i]}\tArtikel {i}")
    lines.append(f"{ids[10].upper()}\tHallo")          # uppercase ID + strict tab
    lines.append(f"{ids[11].upper()}: Tschüss")        # lenient fallback still works for missing id
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    ok, ref, bad = apply_response(batch, "\n".join(lines), mem, "m")
    assert (ok, ref, bad) == (12, 0, 0)
    assert mem.translation("item 10") == "Hallo"
    assert mem.translation("item 11") == "Tschüss"


# --------------------------------------------------------------- 4. unicode line separators
def test_unicode_line_separators_roundtrip(tmp_path):
    for sep in ("\u2028", "\u2029", "\x85"):
        src = f"First part{sep}Second part"
        assert masking.to_line(src) == "First part<br>Second part"
        assert masking.from_line("Erster Teil<br>Zweiter Teil", src) == "Erster Teil\nZweiter Teil"

    # Full batch + apply_response roundtrip with U+2028 source and U+2028 in response
    src = "Hello there\u2028general."
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    batch = make_batches([src], token_budget=1000)[0]
    assert batch.items[0][2] == "Hello there<br>general."
    ok, ref, bad = apply_response(batch, f"{batch.items[0][0]}\tHallo da<br>General.", mem, "m")
    assert (ok, ref, bad) == (1, 0, 0)
    assert mem.translation(src) == "Hallo da\nGeneral."

    # U+2028 inside a response line does not split the line in apply_response
    src2 = "Plain sentence."
    b2 = make_batches([src2], token_budget=1000)[0]
    ok2, _, _ = apply_response(b2, f"{b2.items[0][0]}\tEinfacher\u2028Satz.", mem, "m")
    assert ok2 == 1 and mem.translation(src2) == "Einfacher\u2028Satz."


# --------------------------------------------------------------- 5. gender switches
def test_gender_switch_only_source_pawn_validated_and_unmasked():
    assert masking.placeholders_ok("{PAWN_gender ? He : She} left.", "{PAWN_gender ? Er : Sie} ging.")
    assert not masking.placeholders_ok("{PAWN_gender ? He : She} left.", "Er ging.")
    assert masking.placeholders_ok("{PAWN_gender ? He : She} left.", "{PAWN_pronoun} ging.")
    assert not masking.placeholders_ok("{PAWN_gender ? He : She} left.", "{OTHER_gender ? Er : Sie} ging.")
    assert not masking.placeholders_ok("[INITIATOR_nameDef] saw {PAWN_gender ? him : her}.",
                                       "[INITIATOR_nameDef] sah ihn.")

    masked, inv = masking.mask("[INITIATOR_nameDef] left.")
    assert masked == "[A_nameDef] left."
    unmasked = masking.unmask("[A_nameDef] ging, und {A_gender ? er : sie} winkte.", inv)
    assert unmasked == "[INITIATOR_nameDef] ging, und {INITIATOR_gender ? er : sie} winkte."
    assert masking.placeholders_ok("[INITIATOR_nameDef] left.", unmasked)


# --------------------------------------------------------------- 6. rich-text placeholder regex
def test_rich_text_placeholder_regex_excludes_words_and_br():
    assert masking.placeholders("<blushes> hi") == set()
    assert masking.placeholders("<item> <br> hi") == set()
    assert masking.placeholders("<b>bold</b> and <i>italic</i>") == {"<b>", "</b>", "<i>", "</i>"}
    assert masking.placeholders("<color=#ff0000>red</color>") == {"<color=#ff0000>", "</color>"}
    assert masking.placeholders("<size=14>big</size>") == {"<size=14>", "</size>"}


# --------------------------------------------------------------- 7. help refusals
def test_help_refusal_requires_negation_near_help():
    src_distant = "The prisoner screamed for help, but the raiders did not stop."
    assert refusal.line_problem(src_distant, "Dabei kann ich nicht helfen.") == "refused"
    assert refusal.looks_like_refusal("Dabei kann ich nicht helfen.", src_distant)

    src_refuses = "Can't help you with that, [counterpart]."
    out_refuses = "Dabei kann ich dir nicht helfen, [counterpart]."
    assert refusal.line_problem(src_refuses, out_refuses) is None
    assert not refusal.looks_like_refusal(out_refuses, src_refuses)

    # 'not able to help' moved to _HELP: refused normally, exempt when source refuses help
    assert refusal.line_problem("Build a chair.", "I am not able to help with that.") == "refused"
    assert refusal.line_problem(src_refuses, "I'm not able to help you with that, [counterpart].") is None


# --------------------------------------------------------------- 8. memory & workspace reuse key
def test_last_output_cut_flag_cleared_when_shorter_output_follows(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("src", "x" * (LAST_OUTPUT_MAX + 10), FAILED, "m1")
    assert mem.get("src")["last_output_cut"] is True
    mem.set("src", "shorter output", FAILED, "m2")
    assert "last_output_cut" not in mem.get("src")


def test_sync_writes_float_ts(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.sync([TextUnit("mod", "keyed", "K0", "Before")])
    mem.set("Before", "Vorher", TRANSLATED, "m")
    assert mem.sync([TextUnit("mod", "keyed", "K0", "After")]) == 1
    e = mem.get("After")
    assert e["status"] == STALE and isinstance(e["ts"], float)


def test_merge_unions_refused_by_unless_reset(tmp_path):
    path = str(tmp_path / "m.json")
    base = TranslationMemory(path, "de")
    base.set("Keep", "Behalten", TRANSLATED, "m0")
    base.set("ResetMe", "Weg", TRANSLATED, "m0")
    base.save()

    a = TranslationMemory(path, "de")
    b = TranslationMemory(path, "de")

    # Process b records refusals (ts stays equal for translated entries) and saves
    b.set("Keep", "sorry", REFUSED, "m_disk1")
    b.set("Keep", "sorry", REFUSED, "m_disk2")
    b.set("ResetMe", "sorry", REFUSED, "m_disk1")
    b.save()

    time.sleep(0.005)
    # Process a has a refusal of its own + newer review on Keep, and resets ResetMe
    a.set("Keep", "sorry", REFUSED, "m_mine")
    a.set("Keep", "sorry", REFUSED, "m_disk1")
    a.review("Keep", "Behalten!")
    a.reset("ResetMe")
    rev_before = a.rev
    a.save()
    assert a.rev > rev_before                                # _merge_from_disk took m_disk2 into Keep.refused_by

    merged = TranslationMemory(path, "de")
    assert merged.get("Keep")["status"] == REVIEWED
    # mine first, then new ones of theirs
    assert merged.get("Keep")["refused_by"] == ["m_mine", "m_disk1", "m_disk2"]
    assert merged.get("ResetMe")["status"] == OPEN
    assert "refused_by" not in merged.get("ResetMe")


def test_merge_units_wholesale_when_unchanged_else_setdefault(tmp_path):
    path = str(tmp_path / "m.json")
    u1_old = TextUnit("mod", "keyed", "K1", "Old text")
    u2 = TextUnit("mod", "keyed", "K2", "Removed later")
    init = TranslationMemory(path, "de")
    init.sync([u1_old, u2])
    init.save()
    assert init._units_changed is False

    gui = TranslationMemory(path, "de")                      # does not call sync()
    cli = TranslationMemory(path, "de")                      # runs a new scan where K1 changed & K2 is gone
    u1_new = TextUnit("mod", "keyed", "K1", "New text")
    cli.units.pop(u2.uid, None)
    cli.sync([u1_new])
    assert cli._units_changed is True
    cli.save()
    assert cli._units_changed is False

    # GUI saves a review without touching units -> takes disk_units wholesale
    gui.review("Old text", "Alter Text")
    gui.save()
    reloaded = TranslationMemory(path, "de")
    assert reloaded.units == {u1_new.uid: u1_new.hash}

    # When both processes call sync(), setdefault keeps local hash and merges missing keys from disk
    p1 = TranslationMemory(path, "de")
    p2 = TranslationMemory(path, "de")
    u3 = TextUnit("mod", "keyed", "K3", "Added by p2")
    p2.sync([u1_new, u3])
    p2.save()
    u1_newer = TextUnit("mod", "keyed", "K1", "Even newer")
    p1.sync([u1_newer])
    p1.save()
    both = TranslationMemory(path, "de")
    assert both.units[u1_newer.uid] == u1_newer.hash
    assert both.units[u3.uid] == u3.hash


def test_rev_counter_and_workspace_reuse_index_rebuilds_on_review(tmp_path, monkeypatch):
    from gui.conftest import _make_game
    from lokingual.core.workspace import Workspace

    mem = TranslationMemory(str(tmp_path / "standalone.json"), "de")
    assert mem.rev == 0
    mem.set("a", "A", TRANSLATED, "m")
    r1 = mem.rev
    assert r1 > 0
    mem.review("a", "A2")
    r2 = mem.rev
    assert r2 > r1
    mem.reset("a")
    r3 = mem.rev
    assert r3 > r2
    mem.sync([TextUnit("mod", "keyed", "K0", "x")])
    assert mem.rev == r3                                     # no stale entry created -> entries unchanged
    mem.set("x", "X", TRANSLATED, "")
    r4 = mem.rev
    assert mem.sync([TextUnit("mod", "keyed", "K0", "x!")]) == 1
    r5 = mem.rev
    assert r5 > r4
    assert mem.backfill_model("m-back") == 1
    r6 = mem.rev
    assert r6 > r5
    mem.set("f", "ok", FAILED, "m")
    r7 = mem.rev
    assert mem.revalidate(lambda s, o: s == "f") == 1
    r8 = mem.rev
    assert r8 > r7
    assert mem.reuse("r", "R", "other") is True
    r9 = mem.rev
    assert r9 > r8
    assert mem.import_pairs({"imp": "IMP"}) == 1
    assert mem.rev > r9

    # Workspace reuse_index rebuilds when an already-translated entry is edited via review()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    cfg = Config(str(tmp_path / "cfg" / "lokingual" / "config.json"))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwcfg")
    cfg.save()
    ws = Workspace(cfg, "rimworld")
    ws.scan()

    ws.memory.set("hello {9} from alpha!", "Hallo {9} alt!", TRANSLATED, "m")
    assert ws.reuse_index_pending() >= 1
    idx1 = ws.reuse_index()
    assert ws.reuse_index_pending() == 0
    assert idx1.exact_match("Hello {0} from alpha").translation == "Hallo {0} alt"

    # In-place edit of an already-done entry (same entry count, same done count, unsaved _mtime)
    ws.memory.review("hello {9} from alpha!", "Hallo {9} neu!")
    assert ws.reuse_index_pending() >= 1
    idx2 = ws.reuse_index()
    assert idx2 is not idx1
    assert ws.reuse_index_pending() == 0
    assert idx2.exact_match("Hello {0} from alpha").translation == "Hallo {0} neu"


def test_import_pairs_validates_type_and_entries(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for bad in ([("a", "b")], "not a dict", 42, None):
        with pytest.raises(ValueError, match="expected a JSON object of source -> translation strings"):
            mem.import_pairs(bad)  # type: ignore[arg-type]

    n = mem.import_pairs({
        "valid": "Gültig",
        "": "empty key",
        "empty val": "",
        123: "int key",            # type: ignore[dict-item]
        "int val": 456,            # type: ignore[dict-item]
        "none val": None,          # type: ignore[dict-item]
        "list val": ["x"],         # type: ignore[dict-item]
    })
    assert n == 1
    assert mem.translation("valid") == "Gültig"
    assert len(mem.entries) == 1


# --------------------------------------------------------------- 9. exchange credit_stats
def test_credit_stats_excludes_reuse_like_human():
    entries = [
        {"status": TRANSLATED, "model": REUSE},
        {"status": REVIEWED, "model": HUMAN},
        {"status": TRANSLATED, "model": "gpt-4o"},
        {"status": TRANSLATED, "model": ""},
    ]
    models, pct = credit_stats(entries)
    assert models == ["gpt-4o", "unknown"]
    assert REUSE not in models and HUMAN not in models
    assert pct == 25.0
