"""Search & replace in translations."""
import pytest

from lokingual.core import replace
from lokingual.core.memory import FAILED, REVIEWED, TRANSLATED, TranslationMemory


def _mem(tmp_path):
    m = TranslationMemory(str(tmp_path / "m.json"), "de")
    m.set("Hello {0}.", "Hallo {0}, Sie.", TRANSLATED, "m1")
    m.set("You win.", "Sie gewinnen.", TRANSLATED, "m1")
    m.review("Sit down.", "Setzen Sie sich.")
    m.set("Bad.", "Sie schlecht", FAILED, "m1", reason="x")
    return m


def _pairs(m):
    return [(e["src"], e.get("dst", "")) for e in m.entries.values() if e.get("status") in ("translated", "reviewed")]


def test_compile_pattern_options():
    assert replace.compile_pattern("sie").search("Sie")
    assert not replace.compile_pattern("sie", case=True).search("Sie")
    assert not replace.compile_pattern("Sie", whole_word=True).search("Siegen")
    assert replace.compile_pattern("a.c", regex=False).search("a.c") and not replace.compile_pattern("a.c").search("abc")
    with pytest.raises(ValueError, match="invalid regular expression"):
        replace.compile_pattern("(", regex=True)
    with pytest.raises(ValueError):
        replace.compile_pattern("")


def test_plan_and_apply_keeps_status(tmp_path):
    m = _mem(tmp_path)
    pat = replace.compile_pattern("Sie", case=True, whole_word=True)
    changes = replace.plan(_pairs(m), pat, "du")
    assert {c.source: c.new for c in changes} == {"Hello {0}.": "Hallo {0}, du.", "You win.": "du gewinnen.",
                                                  "Sit down.": "Setzen du sich."}
    applied = replace.apply(m, changes)
    assert len(applied) == 3
    assert m.get("You win.")["status"] == TRANSLATED and m.get("You win.")["model"] == "m1"
    assert m.get("You win.")["previous"]["dst"] == "Sie gewinnen."
    assert m.get("Sit down.")["status"] == REVIEWED
    assert m.get("Bad.")["last_output"] == "Sie schlecht" and "dst" not in m.get("Bad.")   # failed: untouched
    m.save()
    m2 = TranslationMemory(m.path, "de")
    assert m2.get("You win.")["dst"] == "du gewinnen."
    assert replace.undo(m2, applied) == 3
    assert m2.get("You win.")["dst"] == "Sie gewinnen."


def test_regex_groups_literal_backslash(tmp_path):
    pat = replace.compile_pattern(r"(\w+) (\w+)", regex=True)
    assert replace.plan([("s", "ab cd")], pat, r"\2 \1", regex=True)[0].new == "cd ab"
    lit = replace.compile_pattern("ab")
    assert replace.plan([("s", "ab")], lit, r"\1x")[0].new == r"\1x"     # not a regex: taken literally
    with pytest.raises(ValueError, match="invalid replacement"):
        replace.plan([("s", "ab")], replace.compile_pattern("ab", regex=True), r"\3", regex=True)


def test_skips_broken_placeholders_and_empty(tmp_path):
    m = _mem(tmp_path)
    changes = replace.plan(_pairs(m), replace.compile_pattern("{0}"), "{1}")
    assert changes[0].skip == replace.SKIP_PLACEHOLDERS
    changes += replace.plan([("You win.", "Sie gewinnen.")], replace.compile_pattern(".*", regex=True), "", True)
    assert changes[-1].skip == replace.SKIP_EMPTY
    assert replace.apply(m, changes) == []
    assert m.get("Hello {0}.")["dst"] == "Hallo {0}, Sie."


def test_apply_skips_changed_meanwhile(tmp_path):
    m = _mem(tmp_path)
    changes = replace.plan(_pairs(m), replace.compile_pattern("Sie"), "du")
    m.review("You win.", "Ihr gewinnt.")
    applied = replace.apply(m, changes)
    assert "You win." not in {c.source for c in applied}
    assert m.get("You win.")["dst"] == "Ihr gewinnt."


def test_undo_restores_previous(tmp_path):
    m = _mem(tmp_path)
    m.set("You win.", "Ihr gewinnt.", TRANSLATED, "m2")          # previous = "Sie gewinnen."
    before = dict(m.get("You win.")["previous"])
    applied = replace.apply(m, replace.plan([("You win.", "Ihr gewinnt.")], replace.compile_pattern("Ihr"), "Du"))
    assert m.get("You win.")["previous"]["dst"] == "Ihr gewinnt."
    assert replace.undo(m, applied) == 1
    assert m.get("You win.")["dst"] == "Ihr gewinnt." and m.get("You win.")["previous"] == before
