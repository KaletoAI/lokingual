"""SiNiSistar 2 plugin on synthetic text files with made-up texts."""
from __future__ import annotations

import json
import os

import pytest

from lokingual.plugins.sinisistar2 import FILES, MARKER, SiNiSistar2Plugin, join_letters, space_letters

EN = {
    "LocalizeTable.json": ["Game mode:", "S e t t i n g", "English", "Lamp", "[[PlayerName]] found a lamp.", "--"],
    "LocalizeTableChoice.json": ["Cross the bridge", "ID_Choice_Test1 : No English Text"],
    "LocalizeTableEvent.json": ["The bridge is closed.\nCome back tomorrow.", "Then we take the ferry.", "", "……"],
    "LocalizeTableNameText.json": ["[[PlayerName]]", "", "Ferryman"],
}
JP = {
    "LocalizeTable.json": ["モード：", "設定", "日本語", "ランプ", "[[PlayerName]]はランプを見つけた", "--"],
    "LocalizeTableChoice.json": ["橋を渡る", "試験"],
    "LocalizeTableEvent.json": ["橋は閉鎖中です。", "では船で。", "試験です", "……"],
    "LocalizeTableNameText.json": ["[[PlayerName]]", "", "船頭"],
}


class _Memory:
    def __init__(self, t):
        self.t = t

    def translation(self, source):
        return self.t.get(source)


GERMAN = _Memory({"Game mode:": "Spielmodus:", "Setting": "Optionen", "Lamp": "Lampe",
                  "[[PlayerName]] found a lamp.": "[[PlayerName]] hat eine Lampe gefunden.",
                  "Then we take the ferry.": "Dann nehmen wir die Fähre.", "Ferryman": "Fährmann"})


def _write(folder, tables):
    folder.mkdir(parents=True)
    for name, rows in tables.items():
        text = json.dumps({"m_Array": rows}, ensure_ascii=False, indent=4).replace("\n", "\r\n")
        (folder / name).write_bytes(text.encode("utf-8"))


@pytest.fixture
def game(tmp_path):
    root = tmp_path / "games" / "SiNiSistar2"
    _write(root / "Mod" / "Localize" / "Sample_EN", EN)
    _write(root / "Mod" / "Localize" / "Sample_JP", JP)
    _write(root / "Mod" / "Localize" / "BaseMod", JP)
    (root / "Mod" / "Localize" / "BaseMod" / "TextSetting.json").write_text(
        json.dumps({"OneCharWaitTime": 0.02, "WINDOWS_FontSetting": {"FontName": "Arial", "FontSize": 14}}))
    (root / "SiNiSistar2.exe").write_bytes(b"MZ")
    return root


def _scan(plugin, root, settings=None):
    settings = settings or {}
    inst = plugin.probe(str(root))
    plugin.begin_scan(inst, settings)
    mods = {m.mod_id: m for m in plugin.list_mods(inst, settings)}
    return inst, mods, {k: plugin.extract(inst, m) for k, m in mods.items()}


def _snapshot(root):
    return {os.path.join(d, f): open(os.path.join(d, f), "rb").read() for d, _s, fs in os.walk(root) for f in fs}


def _rows(folder, name):
    return json.loads((folder / name).read_text(encoding="utf-8"))["m_Array"]


def test_spaced_letters():
    for spaced, joined in (("S e t t i n g", "Setting"), ("E  n  e  m  y  N  a  m  e", "Enemy Name"),
                           ("C l o s e   R a n g e  M a g i c", "Close Range Magic"), ("N  o", "No"),
                           ("V - s y n c", "V-sync"), ("D e m o   ", "Demo")):
        assert join_letters(spaced) == joined
    for text in ("H P", "B G M", "9 / 1 0", "I see", "A lamp", "Lamp", "a", "", "a b\nc d"):
        assert join_letters(text) == text
        assert space_letters("Übersetzung", text) == "Übersetzung"
    assert space_letters("Menü", "S e t t i n g") == "M e n ü"
    assert space_letters("Einstellungen", "S e t t i n g") == "Einstellungen"     # never wider than the original
    assert space_letters("Demo", "D e m o   ") == "D e m o   "


def test_find_and_source_languages(game):
    p = SiNiSistar2Plugin()
    assert [i.path for i in p.find_installs(str(game.parents[1]))] == [os.path.realpath(game)]
    assert p.probe(str(game / "SiNiSistar2.exe")).path == os.path.realpath(game)
    assert p.probe(str(game.parent)) is None and p.probe("") is None
    inst = p.probe(str(game))
    assert p.source_languages(inst) == ["English", "Japanese"]
    assert p.source_language(inst, {"source_language": "Japanese"}) == "Japanese"
    with pytest.raises(ValueError, match="Unknown source_language"):
        p.source_language(inst, {"source_language": "Klingon"})


def test_scan(game):
    _inst, mods, units = _scan(SiNiSistar2Plugin(), game)
    assert list(mods) == [pid for pid, _l, _k in FILES.values()]
    texts = {u.source: u for u in units["texts"]}
    assert [s for s, u in texts.items() if not u.translatable] == ["English", "--"]
    assert texts["Setting"].extra["reference"] == {"Japanese": "設定"}
    assert [u.translatable for u in units["choices"]] == [True, False]
    talk = units["dialogue"]
    assert [u.source for u in talk] == [EN["LocalizeTableEvent.json"][i] for i in (0, 1, 3)]   # the empty one stays out
    assert talk[1].extra["context"] == "The bridge is closed. Come back tomorrow."
    assert "context" not in talk[2].extra
    assert [(u.source, u.translatable) for u in units["names"]] == [("[[PlayerName]]", False), ("Ferryman", True)]


def test_build_writes_only_its_folder(game):
    p = SiNiSistar2Plugin()
    inst, mods, units = _scan(p, game)
    before = _snapshot(game)
    r = p.build(inst, units, mods, GERMAN, "de", {}, "")
    out = game / "Mod" / "Localize" / "Deutsch"
    assert r.output_path == os.path.realpath(out) and r.entries == 6 and "Deutsch" in r.warnings[-1]
    assert _rows(out, "LocalizeTable.json") == ["Spielmodus:", "Optionen", "Deutsch", "Lampe",
                                                "[[PlayerName]] hat eine Lampe gefunden.", "--"]
    assert _rows(out, "LocalizeTableEvent.json") == [EN["LocalizeTableEvent.json"][0], "Dann nehmen wir die Fähre.",
                                                     "", "……"]
    assert _rows(out, "LocalizeTableNameText.json") == ["[[PlayerName]]", "", "Fährmann"]
    assert json.loads((out / "TextSetting.json").read_text())["OneCharWaitTime"] == 0.02
    assert {k: v for k, v in _snapshot(game).items() if os.sep + "Deutsch" + os.sep not in k} == before
    # again: the same folder, a font chosen by the player stays
    (out / "TextSetting.json").write_text('{"mine": 1}')
    assert p.build(inst, units, mods, GERMAN, "de", {}, "").output_path == r.output_path
    assert (out / "TextSetting.json").read_text() == '{"mine": 1}'


def test_foreign_folder_is_left_alone(game):
    p = SiNiSistar2Plugin()
    inst, mods, units = _scan(p, game)
    _write(game / "Mod" / "Localize" / "Deutsch", EN)
    before = _snapshot(game / "Mod" / "Localize" / "Deutsch")
    r = p.build(inst, units, mods, GERMAN, "de", {}, "")
    assert os.path.basename(r.output_path) == "Deutsch (Lokingual)" and os.path.isfile(os.path.join(r.output_path, MARKER))
    assert _snapshot(game / "Mod" / "Localize" / "Deutsch") == before


def test_build_errors_and_changed_game(game):
    p = SiNiSistar2Plugin()
    inst, mods, units = _scan(p, game)
    with pytest.raises(ValueError, match="Nothing is translated"):
        p.build(inst, units, mods, _Memory({}), "de", {}, "")
    with pytest.raises(ValueError, match="another source language"):
        p.build(inst, units, mods, GERMAN, "de", {"source_language": "Japanese"}, "")
    with pytest.raises(ValueError, match="no language"):
        p.build(inst, units, mods, GERMAN, "xx", {}, "")
    assert not (game / "Mod" / "Localize" / "Deutsch").exists()
    table = game / "Mod" / "Localize" / "Sample_EN" / "LocalizeTable.json"      # a game update inserts a text
    table.write_text(json.dumps({"m_Array": ["Lantern", *EN["LocalizeTable.json"]]}), encoding="utf-8")
    r = p.build(inst, units, mods, GERMAN, "de", {}, "")
    assert "Scan again" in r.warnings[0]
    assert _rows(game / "Mod" / "Localize" / "Deutsch", "LocalizeTable.json")[0] == "Lantern"
    table.write_text("[1]", encoding="utf-8")
    with pytest.raises(ValueError, match="not a text file"):
        p.build(inst, units, mods, GERMAN, "de", {}, "")
