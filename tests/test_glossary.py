"""User glossary: matching, prompt line, problems, files, translation run."""
import json

from lokingual.core import glossary as g
from lokingual.core.memory import TranslationMemory
from lokingual.core.translator import apply_response, batch_payload, make_batches

T = [g.Term("Moon Temple", "Mondtempel"), g.Term("Moon", "Mond"), g.Term("Kai", keep=True, gender="m"),
     g.Term("HP", "LP", case=True), g.Term("Mia", gender="f"), g.Term("ignored")]


def test_matching_words_plurals_case():
    gl = g.Glossary(T)
    assert [t.term for t in gl.matches("The Moon Temples of Kai's land")] == ["Moon Temple", "Kai"]
    assert [t.term for t in gl.matches("moonlight hp")] == []           # whole words; HP matches case
    assert [t.term for t in gl.matches("Full HP under the moon")] == ["Moon", "HP"]
    assert "ignored" not in {t.term for t in gl.terms}                 # says nothing to the model


def test_cjk_terms_without_word_boundaries():
    gl = g.Glossary([g.Term("勇者", "Held")])
    assert gl.matches("勇者は言った") and gl.matches("その勇者")


def test_line_and_budget():
    gl = g.Glossary(T)
    line = gl.line(["Kai saw the Moon Temple.", "Mia waved."])
    assert line.startswith(g.GLOSSARY_HEAD)
    assert "Moon Temple => Mondtempel" in line and "Kai (male character, keep as is)" in line
    assert "Mia (female character)" in line and "Moon =>" not in line
    assert gl.line(["nothing here"]) == ""
    assert gl.line(["Kai saw the Moon Temple."], budget=len(g.GLOSSARY_HEAD) + 30).count(";") == 0


def test_problems_with_inflection():
    gl = g.Glossary(T)
    assert gl.problems("The Moon Temple", "Des Mondtempels Tor") == []
    assert [t.term for t in gl.problems("The Moon Temple", "Der Tempel des Mondes")] == ["Moon Temple"]
    assert [t.term for t in gl.problems("Kai waits.", "Kay wartet.")] == ["Kai"]
    assert gl.problems("Mia waits.", "Sie wartet.") == []              # gender only: nothing to check


def test_game_terms_override_shared(tmp_path):
    game, root = tmp_path / "game", tmp_path
    game.mkdir()
    g.save_terms(g.game_path(str(game), "de"), [g.Term("Moon", "Mond")])
    g.save_terms(g.shared_path(str(root), "de"), [g.Term("moon", "Luna"), g.Term("Sun", "Sonne")])
    gl = g.load(str(game), str(root), "de")
    assert {(t.term, t.translation) for t in gl.terms} == {("Moon", "Mond"), ("Sun", "Sonne")}
    data = json.loads(open(g.game_path(str(game), "de"), encoding="utf-8").read())
    assert data["format"] == g.FORMAT and data["terms"] == [{"term": "Moon", "translation": "Mond"}]
    (game / "glossary-de.json").write_text("{broken")
    assert [t.term for t in g.load(str(game), str(root), "de").terms] == ["moon", "Sun"]


def test_glossary_in_payload_and_apply(tmp_path):
    gl = g.Glossary(T)
    b = make_batches(["Enter the Moon Temple.", "Hello."], 4000)[0]
    p = batch_payload(b, None, None, glossary=gl)
    assert p.splitlines()[0] == gl.line(["Enter the Moon Temple."])
    ids = {s: i for i, s, _, _ in b.items}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    ans = f"{ids['Enter the Moon Temple.']}\tBetritt den Mondtempel.\n{ids['Hello.']}\tHallo."
    assert apply_response(b, ans, mem, "m") == (2, 0, 0)


def test_longest_match_across_case_groups_and_markup():
    gl = g.Glossary([g.Term("Fire Sword", "Flammenschwert", case=True), g.Term("Fire", "Feuer"),
                     g.Term("color", "Farbe"), g.Term("s", "x")])
    assert [t.term for t in gl.matches("The Fire Sword glows")] == ["Fire Sword"]
    assert gl.problems("The Fire Sword glows", "Das Flammenschwert leuchtet") == []
    assert gl.matches("{color=#f00}It's [PAWN_color] <color> red") == []
