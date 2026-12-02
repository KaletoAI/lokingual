"""Tests for maximum translation length, stored character counts, migration, Workspace and CLI."""
from __future__ import annotations

import json
import os
import time

import pytest

from lokingual import cli
from lokingual.core import secrets
from lokingual.core.config import DEFAULTS, Config
from lokingual.core.length import DEFAULT_PERCENT, count_chars, is_too_long, limit_for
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
def test_count_chars_limit_for_and_is_too_long():
    assert DEFAULT_PERCENT == 30
    assert count_chars(None) == 0
    assert count_chars("") == 0
    assert count_chars("Hello") == 5
    assert count_chars("a\r\nb\r\nc") == 5
    assert count_chars("a\nb\rc") == 5

    # Empty source -> at least 1; ceiling rounding; CRLF normalised before limit calculation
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


# ------------------------------------------------------------------ 2. config.py & Workspace settings
def test_config_defaults_effective_limit_and_workspace_validation(tmp_path, monkeypatch):
    from gui.conftest import _make_game

    assert DEFAULTS["length_limit"] is True
    assert DEFAULTS["length_percent"] == 30

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "sk")

    # Existing config file without length keys gets the defaults
    cfg_path = tmp_path / "cfg" / "lokingual" / "config.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({
        "target_language": "de",
        "games": {"rimworld": {"game_path": str(_make_game(tmp_path)), "config_path": str(tmp_path / "rwcfg")}},
    }), encoding="utf-8")
    cfg = Config(str(cfg_path))
    assert cfg["length_limit"] is True
    assert cfg["length_percent"] == 30

    ws = Workspace(cfg, "rimworld")
    assert ws.length_settings() == (True, 30)
    assert ws.limit_for("Hello") == 7
    assert ws.limit_for("Hello", percent=0) == 5
    assert ws.limit_for("Hello", percent=100) == 10
    assert ws.effective_limit("Hello") == 7
    assert ws.effective_limit("Hello", {"max_chars": 12}) == 12

    # Clamping 0..500 and fallback to 30 on garbage
    cfg["length_percent"] = -20
    assert ws.length_settings() == (True, 0)
    cfg["length_percent"] = 999
    assert ws.length_settings() == (True, 500)
    for bad in ("garbage", None, True, False, [], {}):
        cfg["length_percent"] = bad
        assert ws.length_settings() == (True, 30)

    # Disabled in config: limit_for(source) returns None; effective_limit still honours manual max_chars
    ws.memory.set_max_chars("Hello", 99)
    cfg["length_percent"] = 30
    assert ws.limit_for("Hello") == 7
    assert ws.effective_limit("Hello") == 99
    cfg["length_limit"] = False
    assert ws.length_settings() == (False, 30)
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
    assert lim_batches[0].limits == {"0": 6}
    assert count_batches(texts, token_budget=10, max_chars=lambda _s: 6) == 2
    assert len(plan_batches(texts, token_budget=10, max_chars=lambda _s: 6)) == 2


def test_prompts_echoed_max_tab_only_too_long_and_split_blocked(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    units = _units("Good morning", "Short", "15 shots", "Numbers 99")

    # Without max_chars: PROMPT used, no MAX column
    p_no = FakeProvider(lambda u: "\n".join(f"{l.split(chr(9))[0]}\tOK {l.split(chr(9))[1]}" for l in u.splitlines()))
    translate(_units("Good morning"), mem, p_no, ["m"], language="German", log=lambda *_: None)
    assert p_no.calls[0][1] == PROMPT.format(language="German", audience="adult game")
    assert p_no.calls[0][2] == "0\tGood morning"
    assert "max_chars" not in mem.get("Good morning")

    # With max_chars:
    # - PROMPT_LIMITS used
    # - tab-echoed MAX ("16\t...") stripped
    # - "15 Schuss" with limit 15 (space, not tab) is NOT stripped
    # - non-matching tab number ("99\t...") is NOT stripped
    # - translator never writes max_chars into memory (percent rule is not stored)
    mem2 = TranslationMemory(str(tmp_path / "m2.json"), "de")
    limits = {"Good morning": 16, "Short": 5, "15 shots": 15, "Numbers 99": 14}

    def answer_with_echo(user: str) -> str:
        lines = user.splitlines()
        assert lines == [
            "0\t16\tGood morning",
            "1\t5\tShort",
            "2\t15\t15 shots",
            "3\t14\tNumbers 99",
        ]
        return (
            "0\t16\tGuten Morgen\n"
            "1\t5\tViel zu lang\n"
            "2\t15 Schuss\n"
            "3\t99 Luftballons"
        )

    logs: list[str] = []
    p_lim = FakeProvider(answer_with_echo)
    st = translate(units, mem2, p_lim, ["m"], language="German", log=logs.append, max_chars=limits.get)
    assert p_lim.calls[0][1] == PROMPT_LIMITS.format(language="German", audience="adult game")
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
    translate(_units("Good morning"), mem_fit, FakeProvider(lambda _u: "0\tMoin"), ["m"],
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
                      language="German", log=lambda *_: None, max_chars=lambda s: limit_for(s, 30))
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

    # Opening Workspace migrates v1 -> v2 and immediately persists version 2 on disk
    ws = Workspace(cfg, "rimworld")
    assert ws.memory.migrated == 2
    e1 = ws.memory.get("Line 1\r\nLine 2")
    assert e1["src_chars"] == 13 and e1["dst_chars"] == 15
    e2 = ws.memory.get("Untranslated")
    assert e2["src_chars"] == 12 and "dst_chars" not in e2

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 2

    ws2 = Workspace(cfg, "rimworld")
    assert ws2.memory.migrated == 0
    assert ws2.memory.get("Line 1\r\nLine 2")["dst_chars"] == 15

    reloaded = ws2.memory
    # Merge from a v1 disk file written by another process counts merged entries too
    other_v1 = dict(raw, version=1)
    other_v1["entries"][text_hash("From disk\r\nx")] = {
        "src": "From disk\r\nx", "dst": "Von Platte\r\ny", "status": TRANSLATED, "ts": time.time() + 10,
    }
    path.write_text(json.dumps(other_v1), encoding="utf-8")
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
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


def test_workspace_manual_persisted_reused_and_percent_never_stored(ws_env):
    ws, cfg, sent = ws_env

    # batch_plan must not mutate memory when max_chars is passed
    ws.batch_plan(Selection(packages=["Alpha Mod"]), "hub", max_chars={"happy alpha": 10})
    assert ws.memory.get("happy alpha") is None

    # 1) Translate Alpha Mod with percent=50 and manual limit 10 on "happy alpha":
    #    - manual limit persisted to memory & disk
    #    - percent-only strings do NOT get max_chars stored in memory
    logs: list[str] = []
    st = ws.translate(
        "hub",
        packages=["Alpha Mod"],
        log=logs.append,
        length_percent=50,
        max_chars={"happy alpha": 10},
    )
    assert any("length limit: source + 50 % (+ 1 manual limits)" in m for m in logs)
    sys_prompt, payload = sent[0]
    assert sys_prompt == PROMPT_LIMITS.format(language="German", audience="adult game")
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
    sent.clear()
    logs.clear()
    ws.translate("hub", Selection({TRANSLATED}, packages=["Alpha Mod"]), log=logs.append)
    assert any("length limit: source + 30 % (+ 1 manual limits)" in m for m in logs)
    re_lines = {l.split("\t")[2]: int(l.split("\t")[1]) for l in sent[0][1].splitlines() if not l.startswith("#")}
    assert re_lines["happy alpha"] == 10
    assert re_lines["I feel good about alpha."] == limit_for("I feel good about alpha.", 30)

    # 3) Re-translation of Alpha Mod with length_percent=None STILL applies stored manual limit on "happy alpha"
    sent.clear()
    logs.clear()
    st_manual_only = ws.translate(
        "hub", Selection({TRANSLATED}, packages=["Alpha Mod"]), log=logs.append, length_percent=None
    )
    assert "length limit: off (+ 1 manual limits)" in logs
    assert sent[0][0] == PROMPT_LIMITS.format(language="German", audience="adult game")
    item_lines = [l for l in sent[0][1].splitlines() if not l.startswith("#")]
    alpha_line = next(l for l in item_lines if l.endswith("\thappy alpha"))
    plain_line = next(l for l in item_lines if l.endswith("\tI feel good about alpha."))
    assert alpha_line.count("\t") == 2 and alpha_line.split("\t")[1] == "10"
    assert plain_line.count("\t") == 1                                   # no MAX column for non-manual text
    assert st_manual_only.too_long == 1 and st_manual_only.too_long_texts == ["happy alpha"]

    # 4) Beta Mod has NO manual limits: length_percent=None sends no MAX column, uses PROMPT, logs no manual count
    sent.clear()
    logs.clear()
    st_beta = ws.translate("hub", packages=["Beta Mod"], log=logs.append, length_percent=None)
    assert "length limit: off" in logs
    assert all("manual limits" not in m for m in logs)
    sys2, payload2 = sent[0]
    assert sys2 == PROMPT.format(language="German", audience="adult game")
    assert all(line.count("\t") == 1 for line in payload2.splitlines() if not line.startswith("#"))
    assert st_beta.too_long == 0 and st_beta.too_long_texts == []
    assert "max_chars" not in ws.memory.get("happy beta")
    assert ws.effective_limit("happy alpha") == 10
    assert ws.effective_limit("happy beta") == limit_for("happy beta", cfg["length_percent"])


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
    assert "length limit: source + 20 %" in out
    done_line = next(line for line in out.splitlines() if line.startswith("Done:"))
    assert ", 1 too long (over their length limit)" in done_line

    # Run with --no-length-limit on Beta Mod -> no MAX column, Done line has no "too long"
    sent.clear()
    cli.main(["translate", "rimworld", "--mods", "Beta Mod", "--no-length-limit"])
    out2 = capsys.readouterr().out
    assert "length limit: off" in out2
    done_line2 = next(line for line in out2.splitlines() if line.startswith("Done:"))
    assert "too long" not in done_line2
    assert sent[0][0] == PROMPT.format(language="German", audience="adult game")
