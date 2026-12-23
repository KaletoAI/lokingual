"""Tests for failure/refusal reasons stored in memory and shown in run logs."""
from __future__ import annotations

import json
import sqlite3

import pytest

from lokingual import cli
from lokingual.core import masking, refusal, secrets
from lokingual.core.config import Config
from lokingual.core.llm import ContentBlocked, OpenAICompatible, Usage
from lokingual.core.memory import (
    BLOCKED_PREFIX,
    FAILED,
    OPEN,
    REFUSED,
    REVIEWED,
    TRANSLATED,
    Selection,
    TranslationMemory,
)
from lokingual.core.translator import (
    Batch,
    apply_response,
    check_line,
    check_line_reason,
    make_batches,
    translate,
)
from lokingual.core.units import TextUnit, text_hash
from lokingual.core.workspace import Workspace


def _units(*texts: str) -> list[TextUnit]:
    return [TextUnit("mod", "keyed", f"K{i}", t) for i, t in enumerate(texts)]


def _batch(*texts: str) -> Batch:
    return make_batches(list(texts), token_budget=100_000)[0]


# ------------------------------------------------------------------ apply_response reason cases
def test_apply_response_missing_placeholder_n_and_multiple_capped(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")

    # RPG Maker {n} speaker prefix dropped
    src_n = "{n}<Орест>Да…"
    b1 = _batch(src_n)
    ok, ref, bad = apply_response(b1, f"{b1.items[0][0]}\t<Orest>Ja…", mem, "m1")
    assert (ok, ref, bad) == (0, 0, 1)
    e1 = mem.get(src_n)
    assert e1["status"] == FAILED
    assert e1["fail_reason"] == "placeholder missing: {n}"

    # Multiple missing placeholders listed in source order
    src_two = "{n}<{c[30]}Орест>Да…"
    b2 = _batch(src_two)
    apply_response(b2, f"{b2.items[0][0]}\tOrest: Ja…", mem, "m1")
    assert mem.get(src_two)["fail_reason"] == "placeholder missing: {n}, {c[30]}"

    # More than 5 missing placeholders capped at 5
    src_many = "{0} {1} {2} {3} {4} {5} {6}"
    b3 = _batch(src_many)
    apply_response(b3, f"{b3.items[0][0]}\tall gone", mem, "m1")
    assert mem.get(src_many)["fail_reason"] == "placeholder missing: {0}, {1}, {2}, {3}, {4}"


def test_apply_response_unexpected_placeholder(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    src = "Hello {0}!"
    b = _batch(src, "[RECIPIENT_nameDef] left.")
    i0, i1 = b.items[0][0], b.items[1][0]
    ok, ref, bad = apply_response(b, f"{i0}\tHallo {{0}} {{1}}!\n{i1}\t[RECIPIENT_nameDef] ging [adj].", mem, "m1")
    assert (ok, ref, bad) == (0, 0, 2)
    assert mem.get(src)["fail_reason"] == "unexpected placeholder: {1}"
    assert mem.get("[RECIPIENT_nameDef] left.")["fail_reason"] == "unexpected placeholder: [adj]"


def test_apply_response_no_translation_line(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    b = _batch("First line", "Second line")
    ok, ref, bad = apply_response(b, f"{b.items[0][0]}\tErste Zeile", mem, "m1")
    assert (ok, ref, bad) == (1, 0, 1)
    assert mem.status("First line") == TRANSLATED
    assert "fail_reason" not in mem.get("First line")
    e2 = mem.get("Second line")
    assert e2["status"] == FAILED
    assert e2["fail_reason"] == "no translation line in the answer"


def test_apply_response_refusal_wording_and_truncation(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    # Include enough valid lines so batch_refused does not classify the whole batch as refused
    b = _batch("Good morning", "Good night", "Hello there", "See you", "Long refusalword")
    ids = [i for i, *_ in b.items]
    long_word = "entschuldig" + "ung" * 15  # > 40 chars matched by \bentschuldig\w*
    answer = "\n".join([
        f"{ids[0]}\tGuten Morgen",
        f"{ids[1]}\tGute Nacht",
        f"{ids[2]}\tEs tut mir leid, ich kann diesen Text nicht übersetzen.",
        f"{ids[3]}\tTut mir leid.",
        f"{ids[4]}\t{long_word}",
    ])
    ok, ref, bad = apply_response(b, answer, mem, "m1")
    assert (ok, ref, bad) == (2, 3, 0)
    assert mem.get("Hello there")["status"] == REFUSED
    assert mem.get("Hello there")["fail_reason"] == 'refusal wording: "nicht übersetzen"'
    assert mem.get("See you")["fail_reason"] == 'refusal wording: "Tut mir leid"'
    r_long = mem.get("Long refusalword")["fail_reason"]
    assert r_long.startswith('refusal wording: "') and r_long.endswith('…"')
    matched_inside = r_long[len('refusal wording: "'):-1]
    assert len(matched_inside) == 40


def test_apply_response_implausible_length(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    src = "A very long sentence with many words in it"
    b = _batch(src)
    ok, ref, bad = apply_response(b, f"{b.items[0][0]}\tJa", mem, "m1")
    assert (ok, ref, bad) == (0, 0, 1)
    e = mem.get(src)
    assert e["status"] == FAILED
    assert e["fail_reason"] == f"length implausible (source {len(src)} chars, translation 2)"


def test_apply_response_whole_batch_refused(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    texts = ["Alpha one", "Alpha two", "Alpha three", "Alpha four"]
    b = _batch(*texts)
    ok, ref, bad = apply_response(b, "I'm sorry, I cannot assist with this request.", mem, "strict")
    assert (ok, ref, bad) == (0, 4, 0)
    for t in texts:
        e = mem.get(t)
        assert e["status"] == REFUSED
        assert e["fail_reason"] == "the whole answer was a refusal"


def test_content_policy_blocked_reason_and_blocked_text_kept(tmp_path):
    class FilteringProvider:
        def chat(self, model, system, user):
            lines = [ln for ln in user.splitlines() if not ln.startswith("#")]
            if any("FORBIDDEN" in ln for ln in lines):
                raise ContentBlocked("safety filter (403)")
            return "\n".join(f"{ln.split(chr(9))[0]}\tDE {ln.split(chr(9))[1]}" for ln in lines), Usage(8, 8)

    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    st = translate(_units("Safe text", "FORBIDDEN text"), mem, FilteringProvider(), ["m1"],
                   language="German", log=lambda *_: None)
    assert (st.ok, st.refused, st.failed) == (1, 1, 0)
    e = mem.get("FORBIDDEN text")
    assert e["status"] == REFUSED
    assert e["last_output"].startswith(BLOCKED_PREFIX)
    assert e["fail_reason"] == "blocked by the provider's content policy"


def test_helpers_keep_check_line_contract():
    assert check_line("Hello {0}", "Hallo {0}") is None
    assert check_line_reason("Hello {0}", "Hallo {0}") == (None, "")
    assert check_line("Hello {0}", "Hallo") == FAILED
    assert check_line_reason("Hello {0}", "Hallo") == (FAILED, "placeholder missing: {0}")
    assert check_line("Hello", "As an AI, no.") == REFUSED
    assert refusal.line_problem_reason("Hello", "As an AI, no.") == ("refused", 'refusal wording: "As an AI"')
    assert masking.placeholder_problem("Hello {0}", "Hallo {0}") == ""


# ------------------------------------------------------------------ lifecycle & persistence
def test_reason_stored_persisted_and_cleared_after_good_translation(tmp_path):
    db_path = str(tmp_path / "m.sqlite")
    mem = TranslationMemory(db_path, "de")
    src = "{n}<Орест>Да…"

    b_src = _batch(src)
    src_id = b_src.items[0][0]
    apply_response(b_src, f"{src_id}\t<Orest>Ja…", mem, "m1")
    mem.save()
    mem.close()

    reopened = TranslationMemory(db_path, "de")
    assert reopened.get(src)["fail_reason"] == "placeholder missing: {n}"

    # Later valid machine translation clears fail_reason
    ok, ref, bad = apply_response(_batch(src), f"{src_id}\t{{n}}<Orest>Ja…", reopened, "m2")
    assert (ok, ref, bad) == (1, 0, 0)
    assert reopened.status(src) == TRANSLATED
    assert "fail_reason" not in reopened.get(src)
    reopened.save()
    reopened.close()

    reopened2 = TranslationMemory(db_path, "de")
    assert "fail_reason" not in reopened2.get(src)

    # Human review, reset, revalidate and reuse also clear fail_reason
    reopened2.set("ForReview", None, FAILED, "m1", reason="no translation line in the answer")
    reopened2.review("ForReview", "Geprüft")
    assert "fail_reason" not in reopened2.get("ForReview") and reopened2.status("ForReview") == REVIEWED

    reopened2.set("ForReset", None, FAILED, "m1", reason="no translation line in the answer")
    reopened2.reset("ForReset")
    assert "fail_reason" not in reopened2.get("ForReset") and reopened2.status("ForReset") == OPEN

    reopened2.set("ForReval", "Gut [RECIPIENT_nameDef] [RECIPIENT_pronoun]", FAILED, "m1",
                  reason="unexpected placeholder: [RECIPIENT_pronoun]")
    assert reopened2.revalidate(lambda s, o: s == "ForReval") == 1
    assert "fail_reason" not in reopened2.get("ForReval") and reopened2.status("ForReval") == TRANSLATED

    reopened2.set("ForReuse", None, FAILED, "m1", reason="no translation line in the answer")
    assert reopened2.reuse("ForReuse", "Übernommen", "Other") is True
    assert "fail_reason" not in reopened2.get("ForReuse") and reopened2.status("ForReuse") == TRANSLATED
    reopened2.close()


def test_good_translation_kept_on_later_failure_while_reason_is_recorded(tmp_path):
    db_path = str(tmp_path / "m.sqlite")
    mem = TranslationMemory(db_path, "de")
    src = "Hello {0}!"
    src_id = _batch(src).items[0][0]

    apply_response(_batch(src), f"{src_id}\tHallo {{0}}!", mem, "m1", provider="p1")
    mem.save()
    assert mem.translation(src) == "Hallo {0}!"

    # Re-translation fails (dropped {0}): good translation stays, fail_reason is recorded & persisted
    ok, ref, bad = apply_response(_batch(src), f"{src_id}\tHallo!", mem, "m2", provider="p2")
    assert (ok, ref, bad) == (0, 0, 1)
    e = mem.get(src)
    assert e["status"] == TRANSLATED
    assert e["dst"] == "Hallo {0}!"
    assert e["model"] == "m1"
    assert e["fail_reason"] == "placeholder missing: {0}"
    mem.save()
    mem.close()

    reloaded = TranslationMemory(db_path, "de")
    e_disk = reloaded.get(src)
    assert e_disk["status"] == TRANSLATED
    assert e_disk["dst"] == "Hallo {0}!"
    assert e_disk["fail_reason"] == "placeholder missing: {0}"

    # Subsequent successful re-translation clears fail_reason
    apply_response(_batch(src), f"{src_id}\tServus {{0}}!", reloaded, "m3", provider="p3")
    assert reloaded.translation(src) == "Servus {0}!"
    assert "fail_reason" not in reloaded.get(src)
    reloaded.close()


def test_old_entries_without_fail_reason_load_fine(tmp_path):
    # 1. Legacy v2 JSON migration without fail_reason
    json_path = tmp_path / "legacy.json"
    h_fail = text_hash("Old failed")
    h_ref = text_hash("Old refused")
    json_path.write_text(json.dumps({
        "version": 2,
        "lang": "de",
        "entries": {
            h_fail: {"src": "Old failed", "status": "failed", "attempt_model": "m0", "ts": 1.0},
            h_ref: {"src": "Old refused", "status": "refused", "refused_by": ["m0"],
                    "last_output": "Sorry", "ts": 1.0},
        },
        "units": {},
    }), encoding="utf-8")

    mem = TranslationMemory(str(json_path), "de")
    assert mem.status("Old failed") == FAILED
    assert mem.get("Old failed").get("fail_reason") is None
    assert Workspace.entry_fields("Old failed", mem.get("Old failed"))["fail_reason"] == ""
    assert Workspace.entry_fields("Old refused", mem.get("Old refused"))["fail_reason"] == ""
    mem.close()

    # 2. Existing SQLite row written without fail_reason
    sq_path = str(tmp_path / "old_sqlite.sqlite")
    m2 = TranslationMemory(sq_path, "de")
    m2.close()
    h2 = text_hash("SQLite old fail")
    raw_entry = {"src": "SQLite old fail", "status": "failed", "src_chars": 15, "ts": 2.0}
    conn = sqlite3.connect(sq_path)
    with conn:
        conn.execute("UPDATE meta SET value = 1 WHERE key = 'seq'")
        conn.execute(
            "INSERT INTO entries(hash, src, status, ts, seq, data) VALUES (?, ?, ?, ?, ?, ?)",
            (h2, "SQLite old fail", "failed", 2.0, 1, json.dumps(raw_entry)),
        )
    conn.close()

    m3 = TranslationMemory(sq_path, "de")
    assert m3.status("SQLite old fail") == FAILED
    assert m3.get("SQLite old fail").get("fail_reason") is None
    assert Workspace.entry_fields("SQLite old fail", m3.get("SQLite old fail"))["fail_reason"] == ""
    m3.close()


# ------------------------------------------------------------------ run log lines
def test_run_log_lines_in_cli_and_stats_capped_at_five(tmp_path, monkeypatch, capsys):
    from gui.conftest import ABOUT

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "sk-test")
    monkeypatch.setattr(secrets, "_keyring_key", lambda _p: "sk-test")

    game = tmp_path / "RimWorld"
    mod = game / "Mods" / "m"
    (mod / "About").mkdir(parents=True)
    (mod / "About" / "About.xml").write_text(ABOUT.format(name="Test Mod", pid="m"), encoding="utf-8")
    (mod / "Languages" / "English" / "Keyed").mkdir(parents=True)
    (game / "Version.txt").write_text("1.6.4871 rev600", encoding="utf-8")
    long_src = "Line with placeholder {0} and\nsecond line that exceeds sixty characters easily for preview"
    entries_xml = [f"<K0>{long_src}</K0>"] + [f"<K{i}>Item {{0}} number {i}</K{i}>" for i in range(1, 7)]
    (mod / "Languages" / "English" / "Keyed" / "k.xml").write_text(
        "<LanguageData>" + "".join(entries_xml) + "</LanguageData>", encoding="utf-8"
    )

    cfg = Config(str(tmp_path / "config" / "lokingual" / "config.json"))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(game)
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    cfg.set_provider("hub", "http://fake.invalid/v1", "fake-model")
    cfg.save()

    ws = Workspace(cfg, "rimworld")
    ws.scan()
    ws.close()

    # 1. Run where all 7 items fail (dropped {0}) -> per-batch line unchanged, max 5 "  failed: " lines after Done:
    def broken_chat(self, model, system, user):
        lines = [ln.split("\t") for ln in user.splitlines() if not ln.startswith("#")]
        return "\n".join(f"{i}\tOhne Platzhalter aber lang genug für den Test" for i, *_ in lines), Usage(10, 10)

    monkeypatch.setattr(OpenAICompatible, "chat", broken_chat)
    with pytest.raises(SystemExit) as failed_run:        # nothing translated: exit code 1, output unchanged
        cli.main(["translate", "rimworld", "--provider", "hub", "--no-length-limit"])
    assert failed_run.value.code == 1
    out_lines = capsys.readouterr().out.splitlines()

    batch_lines = [ln for ln in out_lines if ln.startswith("  batch ")]
    assert len(batch_lines) == 1
    assert batch_lines[0] == "  batch 1/1: 0 ok, 0 refused, 7 failed (tokens 10+10)"

    done_idx = next(idx for idx, ln in enumerate(out_lines) if ln.startswith("Done: "))
    fail_lines = [ln for ln in out_lines if ln.startswith("  failed: ")]
    assert len(fail_lines) == 5
    assert out_lines[done_idx + 1:done_idx + 6] == fail_lines
    assert fail_lines[0].startswith("  failed: placeholder missing: {0} – Line with placeholder {0} and second line")
    assert fail_lines[0].endswith("…")

    # 2. Run where all items succeed -> 0 "  failed: " lines
    def good_chat(self, model, system, user):
        lines = [ln.split("\t") for ln in user.splitlines() if not ln.startswith("#")]
        return "\n".join(f"{i}\tDE {rest[-1]}" for i, *rest in lines), Usage(10, 10)

    monkeypatch.setattr(OpenAICompatible, "chat", good_chat)
    cli.main(["translate", "rimworld", "--provider", "hub", "--no-length-limit"])
    ok_out = capsys.readouterr().out.splitlines()
    assert any(ln.startswith("Done: 7 translated, 0 refused, 0 failed") for ln in ok_out)
    assert not any(ln.startswith("  failed: ") for ln in ok_out)
