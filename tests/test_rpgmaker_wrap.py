"""Lokingual's own line breaks for RPG Maker messages (plugins/rpgmaker/wrap.py) and the deploy
that uses them: width from the game's own lines, re-flow of too long lines, split of messages
that get longer than the window."""
from __future__ import annotations

import json

from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.plugins.rpgmaker import RpgMakerPlugin
from lokingual.plugins.rpgmaker.wrap import line_width, pages, visible_width, wrap_lines
from test_rpgmaker import _cmd, _make_plain_mv_game, _write_json


def test_visible_width_counts_what_the_game_shows():
    assert visible_width("Hallo Welt") == 10
    assert visible_width(r"\c[2]Hallo\c[0] Welt\.\|\!") == 10            # codes take no room
    assert visible_width(r"\n<\n[7]>Hallo") == 5                          # YEP name box: own window
    assert visible_width(r"Hi \n[7]!", {7: "Chrabon"}) == 11              # actor name
    assert visible_width(r"Hi \N[9]") == 3 + 8                            # unknown actor
    assert visible_width(r"\i[64]Trank") == 3 + 5                         # icon
    assert visible_width(r"\v[3] Gold") == 4 + 5
    assert visible_width("日本語") == 6                                     # full width = 2
    assert visible_width(r"a\\b") == 3                                    # escaped backslash


def test_line_width_from_the_games_lines():
    assert line_width(["kurz"] * 5) is None                               # too few lines to tell
    lines = [("x" * n) for n in range(40, 90)] + ["y" * 300]              # one outlier
    assert line_width(lines) == 89                                        # 98th percentile
    assert line_width(["a" * 20 + "\n" + "b" * 30] * 10) == 30         # every line of a message counts
    assert line_width(["a\nbb\nccc"] * 10) is None                        # implausibly narrow: no wrapping
    assert line_width(["x" * 40] * 30 + ["y" * 200 + "<WordWrap>"] * 5) == 40   # self-wrapping ones skipped


def test_wrap_keeps_fitting_lines_and_reflows_too_long_ones():
    text = "Du bist doch nur eine Waise,\noder?"
    assert wrap_lines(text, 30) == ["Du bist doch nur eine Waise,", "oder?"]      # fits: unchanged
    long = r"\n<\n[7]>Du bist doch nur eine Waise, oder? Ich wette, du hast nie etwas gegessen."
    out = wrap_lines(long, 30, {7: "Chrabon"})
    assert out == [r"\n<\n[7]>Du bist doch nur eine Waise,", "oder? Ich wette, du hast nie", "etwas gegessen."]
    assert all(visible_width(ln, {7: "Chrabon"}) <= 30 for ln in out)
    # paragraphs stay apart, a too long paragraph is re-flowed on its own
    assert wrap_lines("Kurz.\n\nEin viel zu langer\nAbsatz hier", 12) == [
        "Kurz.", "", "Ein viel zu", "langer", "Absatz hier"]
    # a word longer than the line gets a line of its own; codes stick to their word
    assert wrap_lines(r"ab \c[2]Donaudampfschifffahrt\c[0] cd", 10) == [
        "ab", r"\c[2]Donaudampfschifffahrt\c[0]", "cd"]
    # text without spaces (full width) breaks between characters
    assert wrap_lines("あいうえおかきくけこ", 8) == ["あいうえ", "おかきく", "けこ"]


def test_pages_split_long_messages_and_repeat_name_box_and_colour():
    lines = [r"\n<Anna>eins", r"\c[2]zwei", "drei", "vier", "fünf\\c[0]", "sechs"]
    assert pages(lines[:4], 4) == [lines[:4]]
    assert pages(lines, 4) == [
        [r"\n<Anna>eins", r"\c[2]zwei", "drei", "vier"],
        [r"\n<Anna>\c[2]fünf\c[0]", "sechs"],
    ]
    assert pages(["a", "b", "", "c", "d", ""], 2) == [["a", "b"], ["c", "d"]]   # no empty page start


def _game(tmp_path, n_lines=30):
    """A game whose own messages have lines of 40 characters, and one message to translate."""
    events = [_cmd(101, "face", 3, 0, 2), _cmd(401, r"\n<Anna>Kurzer Satz."), _cmd(102, ["Ja", "Nein"], -1, -1, 2, 0)]
    for i in range(n_lines):
        events += [_cmd(101, "", 0, 0, 2), _cmd(401, ("Line %02d " % i).ljust(40, "x"))]
    root = _make_plain_mv_game(tmp_path, events)
    return root, events


def test_deploy_breaks_and_splits_messages(tmp_path):
    root, _ = _game(tmp_path)
    p = RpgMakerPlugin()
    inst = p.detect({"game_path": str(root)})[0]
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    words = " ".join(f"Wort{i:02d}" for i in range(40))                  # 279 chars: 8 lines of <= 40
    mem.set("Kurzer Satz.", words, TRANSLATED)
    res = p.build(inst, units, mods, mem, "de", {})
    assert res.warnings == []
    cmds = json.loads((root / "data" / "Map001.json").read_text(encoding="utf-8"))["events"][1]["pages"][0]["list"]
    head = cmds[:cmds.index(next(c for c in cmds if c["code"] == 102)) + 1]
    # with a face the line has less room: 40 * (780 - 168) / 780 -> 31 characters, 4 words a line
    assert [c["code"] for c in head] == [101] + [401] * 4 + [101] + [401] * 4 + [101] + [401] * 2 + [102]
    assert head[0]["parameters"] == head[5]["parameters"] == ["face", 3, 0, 2]     # same face, same window
    texts = [c["parameters"][0] for c in head if c["code"] == 401]
    assert texts[0].startswith(r"\n<Anna>Wort00") and texts[4].startswith(r"\n<Anna>")
    assert all(visible_width(t) <= 31 for t in texts)
    assert " ".join(t.replace(r"\n<Anna>", "") for t in texts) == words

    # a second deploy starts from the original again (no extra messages pile up)
    p.build(inst, units, mods, mem, "de", {})
    again = json.loads((root / "data" / "Map001.json").read_text(encoding="utf-8"))["events"][1]["pages"][0]["list"]
    assert again == cmds

    # off: the translation's breaks, one message
    p.build(inst, units, mods, mem, "de", {"word_wrap": "off"})
    off = json.loads((root / "data" / "Map001.json").read_text(encoding="utf-8"))["events"][1]["pages"][0]["list"]
    assert [c["code"] for c in off[:3]] == [101, 401, 102]


def test_deploy_uses_yep_message_rows(tmp_path):
    root, _ = _game(tmp_path)
    plugins = [{"name": "YEP_MessageCore", "status": True, "description": "", "parameters": {"Message Rows": "6"}}]
    (root / "js" / "plugins.js").write_text("var $plugins =\n[\n" + json.dumps(plugins[0]) + "\n];\n", encoding="utf-8")
    p = RpgMakerPlugin()
    inst = p.detect({"game_path": str(root)})[0]
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    mem.set("Kurzer Satz.", " ".join(f"Wort{i:02d}" for i in range(40)), TRANSLATED)
    p.build(inst, units, mods, mem, "de", {})
    cmds = json.loads((root / "data" / "Map001.json").read_text(encoding="utf-8"))["events"][1]["pages"][0]["list"]
    head = cmds[:cmds.index(next(c for c in cmds if c["code"] == 102)) + 1]
    assert [c["code"] for c in head] == [101] + [401] * 6 + [101] + [401] * 4 + [102]


def test_review_cases():
    # zero-width codes at the end never get a line (or a message) of their own
    assert wrap_lines("aaaaa bbbb cccc dddd \\|\\^", 10) == ["aaaaa bbbb", "cccc dddd \\|\\^"]
    # the colour of the name box does not leak into the next message's text
    assert pages([r"\n<\c[6]Anna\c[0]>eins", "zwei", "drei", "vier", "fuenf"], 4)[1] == [r"\n<\c[6]Anna\c[0]>fuenf"]
    assert pages(["\\\\C[2] eins", "zwei", "drei", "vier", "fuenf"], 4)[1] == ["fuenf"]   # escaped: no colour
    # structured paragraphs keep their breaks, only the too long line is broken
    assert wrap_lines("Rewards:\n- 100 Gold and a very long description here\n- Sword", 30) == [
        "Rewards:", "- 100 Gold and a very long", "description here", "- Sword"]
    assert wrap_lines("【Anna】\nThis is a line that is way too long for it\nshort", 30)[0] == "【Anna】"
    # <…> after an ordinary code is text; a name box with spaces stays whole
    assert visible_width(r"\c[2]<System>\c[0] hi") == 11
    assert wrap_lines(r"\n<Old Man>Hello there my dear friend", 12) == [
        r"\n<Old Man>Hello there", "my dear", "friend"]
    # YEP text codes take room
    assert visible_width(r"\ii[5]") == 11 and visible_width(r"\ni[5]") == 8
    # a translation with its own <WordWrap> is left to the game
    assert wrap_lines("x " * 50 + "<WordWrap>", 10) == ["x " * 50 + "<WordWrap>"]
    # CJK: Latin words stay whole, closing punctuation does not start a line
    assert wrap_lines("あいう。えおかきくけこ", 8)[1][0] != "。"
    assert any("Hello" in ln for ln in wrap_lines("あいうえおHello世界かきくけこ", 10))


def test_actor_names_use_the_translation(tmp_path):
    from lokingual.plugins.rpgmaker import _actor_names
    root, _ = _game(tmp_path)
    _write_json(root / "data" / "Actors.json", [None, {"id": 1, "name": "Ann"}])
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    assert _actor_names(str(root), mem) == {1: "Ann"}
    mem.set("Ann", "Annabella", TRANSLATED)
    assert _actor_names(str(root), mem) == {1: "Annabella"}
