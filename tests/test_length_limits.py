"""Tests for maximum translation length tiers, stored character counts, migration, Selection, Workspace and CLI."""
from __future__ import annotations

import json
import os
import time

import pytest

from lokingual import cli
from lokingual.core import secrets
from lokingual.core.config import DEFAULTS, Config
from lokingual.core.length import (
    DEFAULT_TIERS,
    clean_tiers,
    count_chars,
    describe_tier,
    describe_tiers,
    is_too_long,
    limit_for,
    limit_from_count,
    tier_for,
    tiers_to_config,
)
from lokingual.core.llm import ContentBlocked, OpenAICompatible, Usage
from lokingual.core.memory import (
    FAILED,
    OPEN,
    REFUSED,
    REUSE,
    REVIEWED,
    STALE,
    TRANSLATED,
    Selection,
    TranslationMemory,
)
from lokingual.core.translator import (
    CONTEXT_HEAD,
    PROMPT,
    PROMPT_LIMITS,
    Batch,
    apply_response,
    count_batches,
    make_batches,
    plan_batches,
    text_cost,
    translate,
)
from lokingual.core.units import TextUnit, text_hash
from lokingual.core.workspace import Workspace


def _units(*texts: str) -> list[TextUnit]:
    return [TextUnit("mod", "keyed", f"K{i}", t) for i, t in enumerate(texts)]


class FakeProvider:
    def __init__(self, fn):
        self.fn = fn
        self.calls: list[tuple[str, str, str]] = []

    def chat(self, model: str, system: str, user: str):
        self.calls.append((model, system, user))
        return self.fn(user), Usage(10, 12)


# ------------------------------------------------------------------ 1. length.py
def test_count_chars_limit_for_tiers_and_is_too_long():
    assert DEFAULT_TIERS == ((20, 30, 3), (None, 40, 3))
    assert describe_tier((20, 30, 3)) == "+30 % (min +3)"
    assert describe_tier((None, 40, 0)) == "+40 %"
    assert describe_tiers(DEFAULT_TIERS) == "≤ 20 chars: +30 % (min +3); longer: +40 % (min +3)"
    assert describe_tiers(50) == "+50 %"
    assert describe_tiers(((None, 40, 3),)) == "+40 % (min +3)"

    assert count_chars(None) == 0
    assert count_chars("") == 0
    assert count_chars("Hello") == 5
    assert count_chars("a\r\nb\r\nc") == 5
    assert count_chars("a\nb\rc") == 5

    # Tier lookup and min_extra ("Save" 4 -> 7; 20 -> 26; 21 -> 30 at +40 %)
    assert tier_for(4, DEFAULT_TIERS) == (20, 30, 3)
    assert tier_for(20, DEFAULT_TIERS) == (20, 30, 3)
    assert tier_for(21, DEFAULT_TIERS) == (None, 40, 3)
    assert limit_for("Save", DEFAULT_TIERS) == 7                  # 4 + max(ceil(1.2)=2, 3) = 7
    assert limit_from_count(4, DEFAULT_TIERS) == 7
    assert limit_for("x" * 20, DEFAULT_TIERS) == 26               # 20 + max(6, 3) = 26
    assert limit_from_count(20, DEFAULT_TIERS) == 26
    assert limit_for("x" * 21, DEFAULT_TIERS) == 30               # 21 + max(ceil(8.4)=9, 3) = 30
    assert limit_from_count(21, DEFAULT_TIERS) == 30
    assert limit_for("Sa\r\nve", DEFAULT_TIERS) == 8              # 5 normalised chars + min_extra 3 = 8
    assert limit_for("", DEFAULT_TIERS) == 3                      # 0 + min_extra 3 = 3
    assert limit_for("", ((None, 0, 0),)) == 1                    # at least 1

    # Backward-compat uniform int percent -> ((None, int, 0),)
    assert limit_for("", 30) == 1
    assert limit_for("", 0) == 1
    assert limit_for("Hello", 30) == 7            # ceil(5 * 1.3) = ceil(6.5) = 7
    assert limit_for("abcdefghij", 30) == 13      # exact 10 * 1.3 = 13
    assert limit_for("ab\r\ncd", 0) == 5          # count_chars("ab\r\ncd") == 5

    assert is_too_long("1234567", 7) is False
    assert is_too_long("12345678", 7) is True
    assert is_too_long("1234\r\n567", 7) is True  # 8 normalised chars > 7
    assert is_too_long("123\r\n456", 7) is False  # 7 normalised chars <= 7
    assert is_too_long(None, 5) is False
    assert is_too_long("anything", None) is False
    assert is_too_long("anything", 0) is False
    assert is_too_long("anything", -3) is False
    assert is_too_long("anything", True) is False
    assert is_too_long("anything", False) is False


def test_clean_tiers_edge_cases():
    # Config dict form round-trips cleanly
    cfg_form = [{"up_to": 20, "percent": 30, "min_extra": 3}, {"up_to": None, "percent": 40, "min_extra": 3}]
    assert clean_tiers(cfg_form) == DEFAULT_TIERS
    assert tiers_to_config(DEFAULT_TIERS) == cfg_form

    # Unsorted entries sorted by up_to, open tier placed at the end
    assert clean_tiers([(50, 35, 4), (None, 45, 5), (15, 25, 2)]) == (
        (15, 25, 2),
        (50, 35, 4),
        (None, 45, 5),
    )

    # Duplicate up_to (and duplicate open tier) removed, keeping first occurrence
    assert clean_tiers([(20, 30, 3), (20, 99, 9), (None, 40, 3), (None, 80, 8)]) == DEFAULT_TIERS

    # Missing open tier: guarantees final (None, ...) reusing the last tier's values
    assert clean_tiers([(15, 25, 2), (40, 35, 5)]) == ((15, 25, 2), (40, 35, 5), (None, 35, 5))
    assert clean_tiers([{"up_to": 20, "percent": 30, "min_extra": 3}]) == ((20, 30, 3), (None, 30, 3))

    # Clamping: up_to 1..100000, percent 0..500, min_extra 0..1000
    assert clean_tiers([(-5, -20, -3), (999_999, 999, 5000), (None, 600, -1)]) == (
        (1, 0, 0),
        (100_000, 500, 1000),
        (None, 500, 0),
    )

    # Invalid entries dropped while keeping valid ones
    mixed = [
        {"bad": 1},
        {"up_to": "nope", "percent": 20, "min_extra": 1},
        {"up_to": True, "percent": 20, "min_extra": 1},
        {"up_to": 10, "percent": False, "min_extra": 1},
        {"up_to": 10, "percent": 20, "min_extra": "bad"},
        (10, 20),
        "not-a-tier",
        (12, 25, 2),
        (None, 45, 4),
    ]
    assert clean_tiers(mixed) == ((12, 25, 2), (None, 45, 4))

    # Empty or completely invalid -> DEFAULT_TIERS
    for bad in (None, "", "garbage", 30, True, False, [], (), {}, [{"bad": 1}], [(1, "x", 2)]):
        assert clean_tiers(bad) == DEFAULT_TIERS


# ------------------------------------------------------------------ 2. config.py & Workspace settings
def test_config_defaults_effective_limit_and_workspace_validation(tmp_path, monkeypatch):
    from gui.conftest import _make_game

    assert DEFAULTS["length_limit"] is True
    assert DEFAULTS["length_tiers"] == [
        {"up_to": 20, "percent": 30, "min_extra": 3},
        {"up_to": None, "percent": 40, "min_extra": 3},
    ]
    assert "length_percent" not in DEFAULTS

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "sk")

    # Existing config file without length_tiers (or with obsolete length_percent) gets DEFAULT_TIERS
    cfg_path = tmp_path / "cfg" / "lokingual" / "config.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({
        "target_language": "de",
        "length_percent": 99,
        "games": {"rimworld": {"added": True, "game_path": str(_make_game(tmp_path)),
                               "config_path": str(tmp_path / "rwcfg")}},
    }), encoding="utf-8")
    cfg = Config(str(cfg_path))
    assert cfg["length_limit"] is True
    assert cfg["length_tiers"] == DEFAULTS["length_tiers"]

    ws = Workspace(cfg, "rimworld")
    assert ws.length_settings() == (True, DEFAULT_TIERS)
    assert ws.limit_for("Save") == 7
    assert ws.limit_for("Hello") == 8                             # 5 + max(ceil(1.5)=2, 3) = 8
    assert ws.limit_for("x" * 21) == 30                           # 21 + max(ceil(8.4)=9, 3) = 30
    assert ws.limit_for("Hello", 0) == 5
    assert ws.limit_for("Hello", 100) == 10
    assert ws.effective_limit("Hello") == 8
    assert ws.effective_limit("Hello", {"max_chars": 12}) == 12

    # Clamping and fallback to DEFAULT_TIERS on garbage
    cfg["length_tiers"] = [{"up_to": None, "percent": -20, "min_extra": 0}]
    assert ws.length_settings() == (True, ((None, 0, 0),))
    cfg["length_tiers"] = [{"up_to": None, "percent": 999, "min_extra": 2000}]
    assert ws.length_settings() == (True, ((None, 500, 1000),))
    for bad in ("garbage", None, True, False, [], {}):
        cfg["length_tiers"] = bad
        assert ws.length_settings() == (True, DEFAULT_TIERS)

    # Disabled in config: limit_for(source) returns None; effective_limit still honours manual max_chars
    ws.memory.set_max_chars("Hello", 99)
    cfg["length_tiers"] = tiers_to_config(DEFAULT_TIERS)
    assert ws.limit_for("Hello") == 8
    assert ws.effective_limit("Hello") == 99
    cfg["length_limit"] = False
    assert ws.length_settings() == (False, DEFAULT_TIERS)
    assert ws.limit_for("Hello") is None
    assert ws.effective_limit("Hello") == 99
    assert ws.effective_limit("Other") is None


# ------------------------------------------------------------------ 3. Batch, prompts, echoed MAX & stats
def test_payload_format_and_batch_costs():
    items = [("0", "Hello [INITIATOR_nameDef]", "Hello [A_nameDef]", {"A": "INITIATOR"}),
             ("1", "Bye", "Bye", {})]
    b_plain = Batch(items)
    assert b_plain.payload("term = Wort", "# Similar translated: x") == (
        f"{CONTEXT_HEAD}term = Wort\n# Similar translated: x\n0\tHello [A_nameDef]\n1\tBye"
    )

    b_lim = Batch(items, limits={"0": 33, "1": 4})
    assert b_lim.payload("term = Wort", "# Similar translated: x") == (
        f"{CONTEXT_HEAD}term = Wort\n# Similar translated: x\n0\t33\tHello [A_nameDef]\n1\t4\tBye"
    )

    # Partial limits (e.g. manual limit only on one text)
    b_partial = Batch(items, limits={"0": 20})
    assert b_partial.payload() == "0\t20\tHello [A_nameDef]\n1\tBye"

    # text_cost unchanged without limits; make_batches / plan_batches / count_batches add +2 tokens per limited text
    sample = "abcd"  # estimate_tokens("abcd") = 2 -> text_cost = 5, with limit = 7
    assert text_cost(sample) == 5
    texts = [sample, sample]
    assert len(make_batches(texts, token_budget=10)) == 1
    assert count_batches(texts, token_budget=10) == 1
    lim_batches = make_batches(texts, token_budget=10, max_chars=lambda _s: 6)
    assert len(lim_batches) == 2
    assert lim_batches[0].limits == {lim_batches[0].items[0][0]: 6}
    assert count_batches(texts, token_budget=10, max_chars=lambda _s: 6) == 2
    assert len(plan_batches(texts, token_budget=10, max_chars=lambda _s: 6)) == 2


def test_prompts_echoed_max_tab_only_too_long_and_split_blocked(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    units = _units("Good morning", "Short", "15 shots", "Numbers 99")

    # Without max_chars: PROMPT used, no MAX column
    gm_id = make_batches(["Good morning"], token_budget=2000)[0].items[0][0]
    p_no = FakeProvider(lambda u: "\n".join(f"{l.split(chr(9))[0]}\tOK {l.split(chr(9))[1]}" for l in u.splitlines()))
    translate(_units("Good morning"), mem, p_no, ["m"], language="German", log=lambda *_: None)
    assert p_no.calls[0][1] == PROMPT.format(language="German", audience="adult game", source="English")
    assert p_no.calls[0][2] == f"{gm_id}\tGood morning"
    assert "max_chars" not in mem.get("Good morning")

    # With max_chars:
    # - PROMPT_LIMITS used
    # - tab-echoed MAX ("16\t...") stripped
    # - "15 Schuss" with limit 15 (space, not tab) is NOT stripped
    # - non-matching tab number ("99\t...") is NOT stripped
    # - translator never writes max_chars into memory (tier rule is not stored)
    mem2 = TranslationMemory(str(tmp_path / "m2.json"), "de")
    limits = {"Good morning": 16, "Short": 5, "15 shots": 15, "Numbers 99": 14}
    exp_batch = make_batches([u.source for u in units], token_budget=2000, max_chars=limits.get)[0]
    ids = [i for i, *_ in exp_batch.items]

    def answer_with_echo(user: str) -> str:
        lines = user.splitlines()
        assert lines == [
            f"{ids[0]}\t16\tGood morning",
            f"{ids[1]}\t5\tShort",
            f"{ids[2]}\t15\t15 shots",
            f"{ids[3]}\t14\tNumbers 99",
        ]
        return (
            f"{ids[0]}\t16\tGuten Morgen\n"
            f"{ids[1]}\t5\tViel zu lang\n"
            f"{ids[2]}\t15 Schuss\n"
            f"{ids[3]}\t99 Luftballons"
        )

    logs: list[str] = []
    p_lim = FakeProvider(answer_with_echo)
    st = translate(units, mem2, p_lim, ["m"], language="German", log=logs.append, max_chars=limits.get)
    assert p_lim.calls[0][1] == PROMPT_LIMITS.format(language="German", audience="adult game", source="English")
    assert st.ok == 4 and st.refused == 0 and st.failed == 0
    assert st.too_long == 1 and st.too_long_texts == ["Short"]
    assert any(", 1 too long" in line for line in logs)

    assert mem2.translation("Good morning") == "Guten Morgen"
    assert mem2.status("Short") == TRANSLATED
    assert mem2.translation("Short") == "Viel zu lang"
    assert mem2.translation("15 shots") == "15 Schuss"
    assert mem2.translation("Numbers 99") == "99 Luftballons"
    for src in limits:
        assert "max_chars" not in mem2.get(src)

    # Batch with 0 too long does NOT log "too long"
    logs_fit: list[str] = []
    mem_fit = TranslationMemory(str(tmp_path / "fit.json"), "de")
    translate(_units("Good morning"), mem_fit, FakeProvider(lambda u: f"{u.split(chr(9))[0]}\tMoin"), ["m"],
              language="German", log=logs_fit.append, max_chars=lambda _s: 20)
    assert all("too long" not in line for line in logs_fit)

    # _split_blocked preserves sub-batch limits and records too_long without storing max_chars
    class SplitFilter:
        def chat(self, model, system, user):
            lines = [l for l in user.splitlines() if not l.startswith("#")]
            if any("BAD" in l for l in lines):
                raise ContentBlocked("policy")
            out = []
            for l in lines:
                i, mx, txt = l.split("\t", 2)
                out.append(f"{i}\t{mx}\t" + ("Viel zu lange Übersetzung" if txt == "tiny" else "ok"))
            return "\n".join(out), Usage(4, 4)

    mem_sp = TranslationMemory(str(tmp_path / "sp.json"), "de")
    st_sp = translate(_units("tiny", "BAD item", "normal text"), mem_sp, SplitFilter(), ["m"],
                      language="German", log=lambda *_: None, max_chars=lambda s: limit_for(s, DEFAULT_TIERS))
    assert st_sp.ok == 2 and st_sp.refused == 1
    assert st_sp.too_long == 1 and st_sp.too_long_texts == ["tiny"]
    assert mem_sp.translation("tiny") == "Viel zu lange Übersetzung"
    assert "max_chars" not in mem_sp.get("tiny")


# ------------------------------------------------------------------ 4 & 4b. Memory max_chars, counts & migration
def test_memory_manual_max_chars_preserved_across_set_review_and_reset(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    assert not hasattr(mem, "_needs_save")

    # Manual limit on new entry: status stays open, no ts set, rev bumped
    rev0 = mem.rev
    mem.set_max_chars("Hello", 12)
    assert mem.rev > rev0
    e = mem.get("Hello")
    assert e["max_chars"] == 12 and e["status"] == OPEN and "ts" not in e
    assert e["src_chars"] == 5 and "dst_chars" not in e

    # set() has no max_chars parameter and never alters or removes manual max_chars
    mem.set("Hello", "I'm sorry", REFUSED, "m1")
    assert mem.get("Hello")["max_chars"] == 12
    mem.set("Hello", None, FAILED, "m1")
    assert mem.get("Hello")["max_chars"] == 12
    mem.set("Hello", "Hallo Welt!", TRANSLATED, "m1")
    assert mem.get("Hello")["max_chars"] == 12
    assert mem.get("Hello")["dst_chars"] == 11

    # review() and reset() also keep manual max_chars
    mem.review("Hello", "Hallo")
    e = mem.get("Hello")
    assert e["status"] == REVIEWED and e["max_chars"] == 12 and e["dst_chars"] == 5

    ts_before = e["ts"]
    rev_before = mem.rev
    mem.set_max_chars("Hello", 15)
    assert mem.rev > rev_before
    assert e["max_chars"] == 15 and e["status"] == REVIEWED and e["ts"] == ts_before

    mem.reset("Hello")
    e = mem.get("Hello")
    assert e["status"] == OPEN and e["max_chars"] == 15 and "dst_chars" not in e

    # Clearing manual limit; plain set() on an entry without manual limit stores no max_chars
    mem.set_max_chars("Hello", None)
    assert "max_chars" not in mem.get("Hello")
    mem.set("Hello", "Servus", TRANSLATED, "m2")
    assert "max_chars" not in mem.get("Hello")


def test_memory_v1_to_v2_migration_workspace_save_and_char_counts(tmp_path, monkeypatch):
    from gui.conftest import _make_game

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    cfg = Config(str(tmp_path / "cfg" / "lokingual" / "config.json"))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwcfg")
    cfg.save()

    mem_dir = tmp_path / "data" / "lokingual" / "rimworld"
    mem_dir.mkdir(parents=True)
    path = mem_dir / "memory-de.json"
    v1_entries = {
        text_hash("Line 1\r\nLine 2"): {
            "src": "Line 1\r\nLine 2",
            "dst": "Zeile 1\r\nZeile 2",
            "status": TRANSLATED,
            "model": "m1",
            "ts": 100.0,
        },
        text_hash("Untranslated"): {
            "src": "Untranslated",
            "status": FAILED,
            "last_output": "bad",
            "ts": 101.0,
        },
    }
    path.write_text(json.dumps({"version": 1, "lang": "de", "entries": v1_entries, "units": {}}),
                    encoding="utf-8")

    # Opening Workspace migrates v1 JSON -> SQLite with char counts and keeps .json.migrated
    ws = Workspace(cfg, "rimworld")
    assert ws.memory.migrated == 2
    assert ws.memory.migrated_from == str(path)
    assert (mem_dir / "memory-de.sqlite").exists()
    assert not path.exists() and (mem_dir / "memory-de.json.migrated").exists()
    e1 = ws.memory.get("Line 1\r\nLine 2")
    assert e1["src_chars"] == 13 and e1["dst_chars"] == 15
    e2 = ws.memory.get("Untranslated")
    assert e2["src_chars"] == 12 and "dst_chars" not in e2

    ws2 = Workspace(cfg, "rimworld")
    assert ws2.memory.migrated == 0 and ws2.memory.migrated_from is None
    assert ws2.memory.get("Line 1\r\nLine 2")["dst_chars"] == 15

    reloaded = ws2.memory
    # Merge from another process whose entry lacks char counts computes them on merge too
    other = TranslationMemory(ws2.memory.path, "de", game="rimworld")
    other.entries[text_hash("From disk\r\nx")] = {
        "src": "From disk\r\nx", "dst": "Von Platte\r\ny", "status": TRANSLATED, "ts": time.time() + 10,
    }
    other.save()
    reloaded.set("Local\r\na", "Lokal\r\nbc", TRANSLATED, "m")
    reloaded.save()
    assert reloaded.get("From disk\r\nx")["src_chars"] == 11
    assert reloaded.get("From disk\r\nx")["dst_chars"] == 12
    assert reloaded.get("Local\r\na")["src_chars"] == 7
    assert reloaded.get("Local\r\na")["dst_chars"] == 8

    # review, reset, reuse, sync (stale), revalidate all maintain counts incl. CRLF
    reloaded.review("Local\r\na", "Geprüft\r\n!")
    assert reloaded.get("Local\r\na")["dst_chars"] == 9
    reloaded.reset("Local\r\na")
    assert reloaded.get("Local\r\na")["src_chars"] == 7 and "dst_chars" not in reloaded.get("Local\r\na")

    assert reloaded.reuse("Reused\r\nsrc", "Wieder\r\ndst", "other") is True
    assert reloaded.get("Reused\r\nsrc") == {
        **reloaded.get("Reused\r\nsrc"),
        "src_chars": 10,
        "dst_chars": 10,
        "model": REUSE,
    }

    reloaded.sync([TextUnit("mod", "keyed", "KU", "Old src")])
    reloaded.set("Old src", "Alt", TRANSLATED, "m")
    assert reloaded.sync([TextUnit("mod", "keyed", "KU", "New\r\nsrc")]) == 1
    assert reloaded.get("New\r\nsrc")["status"] == STALE
    assert reloaded.get("New\r\nsrc")["src_chars"] == 7 and "dst_chars" not in reloaded.get("New\r\nsrc")

    reloaded.set("Fail\r\nsrc", "Gut\r\ngenug", FAILED, "m")
    assert "dst_chars" not in reloaded.get("Fail\r\nsrc")
    assert reloaded.revalidate(lambda s, _o: s == "Fail\r\nsrc") == 1
    assert reloaded.get("Fail\r\nsrc")["dst_chars"] == 9


# ------------------------------------------------------------------ 5 & 6. Workspace + CLI
@pytest.fixture
def ws_env(tmp_path, monkeypatch):
    from gui.conftest import _make_game

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "sk")
    monkeypatch.setattr(secrets, "_keyring_key", lambda _p: "sk")
    monkeypatch.setattr(secrets, "set_key", lambda _p, _k: None)
    monkeypatch.setattr(secrets, "delete_key", lambda _p: None)

    cfg = Config(str(tmp_path / "config" / "lokingual" / "config.json"))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    cfg.set_provider("hub", "http://fake.invalid/v1", "fake-model")
    cfg.save()

    sent: list[tuple[str, str]] = []

    def chat(self, model, system, user):
        sent.append((system, user))
        out = []
        for line in user.splitlines():
            if line.startswith("#"):
                continue
            parts = line.split("\t")
            item_id, txt = parts[0], parts[-1]
            if txt == "happy alpha":
                out.append(f"{item_id}\tEine viel zu lange Übersetzung für happy alpha")
            else:
                out.append(f"{item_id}\tDE {txt}")
        return "\n".join(out), Usage(10, 12)

    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    ws = Workspace(cfg, "rimworld")
    ws.scan()
    return ws, cfg, sent


def test_workspace_manual_persisted_reused_and_tiers_never_stored(ws_env):
    ws, cfg, sent = ws_env

    # batch_plan must not mutate memory when max_chars is passed
    ws.batch_plan(Selection(packages=["Alpha Mod"]), "hub", max_chars={"happy alpha": 10})
    assert ws.memory.get("happy alpha") is None

    # 1) Translate Alpha Mod with length_rule=50 and manual limit 10 on "happy alpha":
    #    - manual limit persisted to memory & disk
    #    - rule-only strings do NOT get max_chars stored in memory
    logs: list[str] = []
    st = ws.translate(
        "hub",
        packages=["Alpha Mod"],
        log=logs.append,
        length_rule=50,
        max_chars={"happy alpha": 10},
    )
    assert any("length limit: +50 % (+ 1 manual limits)" in m for m in logs)
    sys_prompt, payload = sent[0]
    assert sys_prompt == PROMPT_LIMITS.format(language="German", audience="adult game", source="English")
    by_text = {}
    for line in payload.splitlines():
        if not line.startswith("#"):
            _id, mx, txt = line.split("\t", 2)
            by_text[txt] = int(mx)
    assert by_text["happy alpha"] == 10                                  # manual beats 50 % (= 17)
    assert by_text["I feel good about alpha."] == limit_for("I feel good about alpha.", 50)
    assert st.too_long == 1 and st.too_long_texts == ["happy alpha"]
    assert ws.memory.get("happy alpha")["max_chars"] == 10
    assert "max_chars" not in ws.memory.get("I feel good about alpha.")
    assert TranslationMemory(ws.memory.path, "de").get("happy alpha")["max_chars"] == 10

    # entry_fields exposes max_chars, src_chars, dst_chars (including fallback and empty entry)
    row = next(r for r in ws.strings(["Alpha Mod"], similar=False) if r["source"] == "happy alpha")
    assert row["max_chars"] == 10
    assert row["src_chars"] == len("happy alpha")
    assert row["dst_chars"] == len("Eine viel zu lange Übersetzung für happy alpha")
    other_row = next(r for r in ws.strings(["Alpha Mod"], similar=False) if r["source"] == "I feel good about alpha.")
    assert other_row["max_chars"] is None
    empty_f = Workspace.entry_fields("a\r\nb", None)
    assert (empty_f["src_chars"], empty_f["dst_chars"], empty_f["max_chars"]) == (3, 0, None)
    fallback_f = Workspace.entry_fields("a\r\nb", {"dst": "x\r\nyz", "status": TRANSLATED})
    assert (fallback_f["src_chars"], fallback_f["dst_chars"], fallback_f["max_chars"]) == (3, 4, None)

    # 2) Later re-translation of Alpha Mod WITHOUT max_chars argument reuses stored manual limit (10)
    #    and uses DEFAULT_TIERS from config for the rest
    sent.clear()
    logs.clear()
    ws.translate("hub", Selection({TRANSLATED}, packages=["Alpha Mod"]), log=logs.append)
    assert any(
        "length limit: ≤ 20 chars: +30 % (min +3); longer: +40 % (min +3) (+ 1 manual limits)" in m
        for m in logs
    )
    re_lines = {l.split("\t")[2]: int(l.split("\t")[1]) for l in sent[0][1].splitlines() if not l.startswith("#")}
    assert re_lines["happy alpha"] == 10
    assert re_lines["Hello {0} from alpha"] == limit_for("Hello {0} from alpha", DEFAULT_TIERS) == 26
    assert re_lines["I feel good about alpha."] == limit_for("I feel good about alpha.", DEFAULT_TIERS) == 34

    # 2b) Custom tiers sequence passed via length_rule, plus backward-compat length_percent keyword
    sent.clear()
    logs.clear()
    custom_tiers = ((15, 25, 4), (None, 60, 5))
    ws.translate("hub", Selection({TRANSLATED}, packages=["Alpha Mod"]), log=logs.append, length_rule=custom_tiers)
    assert any("length limit: ≤ 15 chars: +25 % (min +4); longer: +60 % (min +5) (+ 1 manual limits)" in m for m in logs)
    assert ws.batch_plan(Selection({TRANSLATED}, packages=["Alpha Mod"]), "hub", length_percent=None) == (
        ws.batch_plan(Selection({TRANSLATED}, packages=["Alpha Mod"]), "hub", length_rule=None)
    )

    # 3) Re-translation of Alpha Mod with length_rule=None STILL applies stored manual limit on "happy alpha"
    sent.clear()
    logs.clear()
    st_manual_only = ws.translate(
        "hub", Selection({TRANSLATED}, packages=["Alpha Mod"]), log=logs.append, length_rule=None
    )
    assert "length limit: off (+ 1 manual limits)" in logs
    assert sent[0][0] == PROMPT_LIMITS.format(language="German", audience="adult game", source="English")
    item_lines = [l for l in sent[0][1].splitlines() if not l.startswith("#")]
    alpha_line = next(l for l in item_lines if l.endswith("\thappy alpha"))
    plain_line = next(l for l in item_lines if l.endswith("\tI feel good about alpha."))
    assert alpha_line.count("\t") == 2 and alpha_line.split("\t")[1] == "10"
    assert plain_line.count("\t") == 1                                   # no MAX column for non-manual text
    assert st_manual_only.too_long == 1 and st_manual_only.too_long_texts == ["happy alpha"]

    # 4) Beta Mod has NO manual limits: length_rule=None sends no MAX column, uses PROMPT, logs no manual count
    sent.clear()
    logs.clear()
    st_beta = ws.translate("hub", packages=["Beta Mod"], log=logs.append, length_rule=None)
    assert "length limit: off" in logs
    assert all("manual limits" not in m for m in logs)
    sys2, payload2 = sent[0]
    assert sys2 == PROMPT.format(language="German", audience="adult game", source="English")
    assert all(line.count("\t") == 1 for line in payload2.splitlines() if not line.startswith("#"))
    assert st_beta.too_long == 0 and st_beta.too_long_texts == []
    assert "max_chars" not in ws.memory.get("happy beta")
    assert ws.effective_limit("happy alpha") == 10
    assert ws.effective_limit("happy beta") == limit_for("happy beta", cfg["length_tiers"])


def test_cli_length_flags_and_done_output(ws_env, capsys):
    _ws, _cfg, sent = ws_env
    parser = cli.build_parser()

    a1 = parser.parse_args(["translate", "rimworld", "--max-length-percent", "15"])
    assert a1.max_length_percent == 15 and a1.no_length_limit is False
    a2 = parser.parse_args(["translate", "rimworld", "--no-length-limit"])
    assert a2.no_length_limit is True and a2.max_length_percent is None
    with pytest.raises(SystemExit):
        parser.parse_args(["translate", "rimworld", "--max-length-percent", "15", "--no-length-limit"])

    # Run with --max-length-percent 20 on Alpha Mod -> "happy alpha" is too long -> Done line reports it
    cli.main(["translate", "rimworld", "--mods", "Alpha Mod", "--max-length-percent", "20"])
    out = capsys.readouterr().out
    assert "length limit: +20 %" in out
    done_line = next(line for line in out.splitlines() if line.startswith("Done:"))
    assert ", 1 too long (over their length limit)" in done_line

    # Run with --no-length-limit on Beta Mod -> no MAX column, Done line has no "too long"
    sent.clear()
    cli.main(["translate", "rimworld", "--mods", "Beta Mod", "--no-length-limit"])
    out2 = capsys.readouterr().out
    assert "length limit: off" in out2
    done_line2 = next(line for line in out2.splitlines() if line.startswith("Done:"))
    assert "too long" not in done_line2
    assert sent[0][0] == PROMPT.format(language="German", audience="adult game", source="English")


def test_selection_src_min_src_max_and_cli_flags(ws_env, capsys, tmp_path):
    ws, cfg, sent = ws_env
    mem = TranslationMemory(str(tmp_path / "sel.json"), "de")
    units = _units("Save", "ab\r\ncd", "medium label", "A much longer description sentence.")
    # Normalized lengths: "Save"=4, "ab\r\ncd"=5, "medium label"=12, "A much longer..."=35
    assert mem.select(units, Selection(src_max=5), "m") == ["Save", "ab\r\ncd"]
    assert mem.select(units, Selection(src_min=5, src_max=12), "m") == ["ab\r\ncd", "medium label"]
    assert mem.select(units, Selection(src_min=13), "m") == ["A much longer description sentence."]
    assert mem.select(units, Selection(src_min=20, src_max=10), "m") == []

    # Selection.retry keeps src_min / src_max None
    retry_sel = Selection.retry(["Save", "A much longer description sentence."])
    assert retry_sel.src_min is None and retry_sel.src_max is None
    assert mem.select(units, retry_sel, "m") == ["Save", "A much longer description sentence."]

    # CLI flags --min-chars / --max-chars map onto Selection and restrict translated strings
    parser = cli.build_parser()
    parsed = parser.parse_args(["translate", "rimworld", "--min-chars", "10", "--max-chars", "20"])
    sel = cli.selection_from_args(parsed, cfg)
    assert sel.src_min == 10 and sel.src_max == 20

    # Alpha Mod lengths: "happy alpha" (11), "Hello {0} from alpha" (20),
    # "I feel good about alpha." (24), "[INITIATOR_nameDef] waved at alpha." (35)
    assert ws.strings_for(Selection(packages=["Alpha Mod"], src_max=15), "hub") == ["happy alpha"]
    cli.main(["translate", "rimworld", "--mods", "Alpha Mod", "--max-chars", "15"])
    out = capsys.readouterr().out
    assert "length limit: ≤ 20 chars: +30 % (min +3); longer: +40 % (min +3)" in out
    assert "Done: 1 translated" in out
    ws_reloaded = Workspace(cfg, "rimworld")
    assert ws_reloaded.memory.status("happy alpha") == TRANSLATED
    assert ws_reloaded.memory.status("Hello {0} from alpha") == OPEN

    sent.clear()
    cli.main(["translate", "rimworld", "--mods", "Alpha Mod", "--min-chars", "20", "--max-chars", "24"])
    out2 = capsys.readouterr().out
    assert "Done: 2 translated" in out2
    ws_reloaded2 = Workspace(cfg, "rimworld")
    assert ws_reloaded2.memory.status("Hello {0} from alpha") == TRANSLATED
    assert ws_reloaded2.memory.status("I feel good about alpha.") == TRANSLATED
    assert ws_reloaded2.memory.status("[INITIATOR_nameDef] waved at alpha.") == OPEN


def test_echoed_number_other_than_max_stripped(tmp_path):
    """Real answers: "85\tAh… Ja" for MAX 84 – any number + TAB before the text is dropped."""
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    srcs = ["Ah... yes, that too!", "Naturally covered ({0})", "12\tkeep"]
    b = make_batches(srcs, 2000, max_chars={"Ah... yes, that too!": 84}.get)[0]
    ids = {s: i for i, s, _, _ in b.items}
    apply_response(b, f"{ids[srcs[0]]}\t85\tAh… ja, das auch!\n{ids[srcs[1]]}\t25\tNatürlich bedeckt ({{0}})\n"
                      f"{ids[srcs[2]]}\t12\tbehalten", mem, "m")
    assert mem.translation(srcs[0]) == "Ah… ja, das auch!"
    assert mem.translation(srcs[1]) == "Natürlich bedeckt ({0})"         # no limit sent, still dropped
    assert mem.get(srcs[2])["dst"] == "12\tbehalten"                    # the source starts like that
