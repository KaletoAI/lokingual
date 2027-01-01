"""Unreal Engine plugin: data tables, localization files and pak on synthetic data with made-up texts."""
from __future__ import annotations

import os
import struct

import pytest

from lokingual.plugins.conan.binary import write_fstring
from lokingual.core.games import detect_games
from lokingual.plugins.conan.locres import LocEntry, read_locres, source_hash, write_locres
from lokingual.plugins.conan.pak import PakFile, write_pak
from lokingual.plugins.unreal import OUTPUT, UnrealPlugin, split_language
from lokingual.plugins.unreal.datatable import PACKAGE_TAG, parse_table, write_table

GAME_PAK, OUTPUT_MOUNT, TABLES = "Quest-Windows.pak", "../../../Quest/Content/", "Data/Talk/"
TALK = {
    "SLEng": [("P1", "The bridge is closed."), ("P2", "Then we take the ferry."), ("P3", "..."), ("P4", "<b>Wait</> here.")],
    "SLFra": [("P1", "Le pont est fermé."), ("P2", "F2"), ("P3", "..."), ("P4", "F4")],
    "SL_TUR": [("P1", "Köprü kapalı."), ("P2", "T2"), ("P3", "..."), ("P4", "T4"), ("P9", "T9")],
}
ITEMS = {"SLItemsENG": [("IT1", "Lamp", "Gives light.")], "SLItemsFRA": [("IT1", "Lampe FR", "F")],
         "SLItemsTr": [("IT1", "Lamba", "I")]}
KEY = "0123456789ABCDEF0123456789ABCDE"


def _table(name: str, rows) -> tuple[bytes, bytes]:
    """(.uasset, .uexp) like the engine cooks them, reduced to what matters."""
    names = [r[0] for r in rows] + ["DataTable"]
    data = b"\x00\x03" + struct.pack("<iIi", -5, 0, len(rows))
    for i, (_n, *cells) in enumerate(rows):
        data += struct.pack("<iiH", i, 0, 0x100 | len(cells) << 9) + b"".join(map(write_fstring, cells))
    data += PACKAGE_TAG
    path = write_fstring(f"/Game/Data/Talk/{name}")
    table = b"".join(write_fstring(n) + b"hash" for n in names)
    head = 40 + len(path) + 12 + 8
    size = head + len(table) + 24
    asset = PACKAGE_TAG + b"\x11" * 36 + path + struct.pack("<Iii", 0x80002200, len(names), head)
    asset += struct.pack("<q", size + len(data) - 4) + table
    return asset + b"\x22" * 8 + struct.pack("<qq", len(data) - 4, size), data


def _text(key: str, source: str) -> bytes:
    return struct.pack("<Ib", 0, 0) + write_fstring("") + write_fstring(key) + write_fstring(source)


WIDGET = b"\1" * 9 + _text(KEY + "1", "New Game") + _text(KEY + "2", "1280x720") + _text(KEY + "3", "TUR")


def _files() -> list[tuple[str, bytes]]:
    out = [("UI/Menu.uasset", b"WidgetBlueprintGeneratedClass\0"), ("UI/Menu.uexp", WIDGET),
           ("Other/Thing.uasset", b"x"), ("Other/Thing.uexp", _text(KEY + "4", "A sign")),
           ("Other/Modes.uasset", b"UserDefinedEnum\0"), ("Other/Modes.uexp", _text(KEY + "5", "Editor setting")),
           ("UI/Flag_ENG.uasset", b"Texture2D\0"), ("UI/Flag_ENG.uexp", b"x"),
           ("UI/Flag_FRA.uasset", b"Texture2D\0"), ("UI/Flag_FRA.uexp", b"x")]
    for name, rows in {**TALK, **ITEMS}.items():
        asset, data = _table(name, rows)
        out += [(f"{TABLES}{name}.uasset", asset), (f"{TABLES}{name}.uexp", data)]
    return out


@pytest.fixture
def game(tmp_path):
    root = tmp_path / "games" / "Lust"
    paks = root / "Quest" / "Content" / "Paks"
    paks.mkdir(parents=True)
    (paks / GAME_PAK).write_bytes(write_pak(_files(), OUTPUT_MOUNT))
    (root / "Quest.exe").write_bytes(b"MZ")
    return root


class _Memory:
    def __init__(self, t):
        self.t = t

    def translation(self, source):
        return self.t.get(source)


GERMAN = _Memory({"The bridge is closed.": "Die Brücke ist gesperrt.", "{<b>}Wait{</>} here.": "{<b>}Warte{</>} hier.",
                  "Lamp": "Lampe", "New Game": "Neues Spiel"})


def _scan(plugin, root, settings=None):
    settings = settings or {}
    inst = plugin.probe(str(root))
    plugin.begin_scan(inst, settings)
    mods = {m.mod_id: m for m in plugin.list_mods(inst, settings)}
    return inst, mods, {k: plugin.extract(inst, m) for k, m in mods.items()}


def _output(root, name: str) -> list[list[str]]:
    with PakFile(str(root / "Quest" / "Content" / "Paks" / OUTPUT)) as pak:
        t = parse_table(*(pak.read(pak.find(f"{TABLES}{name}{e}")) for e in (".uasset", ".uexp")))
    return [[r.name, *r.texts] for r in t.rows]


def test_table_roundtrip_and_new_sizes():
    for name, rows in {**TALK, **ITEMS}.items():
        asset, data = _table(name, rows)
        t = parse_table(asset, data)
        assert [(r.name, *r.texts) for r in t.rows] == rows
        assert write_table(t) == (asset, data)
        t.rows[0].texts[0] = "Größer als vorher – viel größer"
        new = write_table(t)
        assert len(new[0]) == len(asset) and [r.texts for r in parse_table(*new).rows] == [r.texts for r in t.rows]
        assert struct.pack("<q", len(new[1]) - 4) in new[0] and struct.pack("<q", len(asset) + len(new[1]) - 4) in new[0]
        assert write_table(parse_table(*new)) == new


def test_table_with_empty_column():
    asset, data = _table("SLItemsENG", ITEMS["SLItemsENG"])
    masked = data[:22] + struct.pack("<H", 0x180 | 2 << 9) + b"\x02" + write_fstring("Lamp") + PACKAGE_TAG
    asset = asset.replace(struct.pack("<q", len(data) - 4), struct.pack("<q", len(masked) - 4)).replace(
        struct.pack("<q", len(asset) + len(data) - 4), struct.pack("<q", len(asset) + len(masked) - 4))
    t = parse_table(asset, masked)
    assert t.rows[0].texts == ["Lamp", None] and write_table(t) == (asset, masked)


def test_damaged_or_unknown_tables_are_rejected():
    asset, data = _table("SLEng", TALK["SLEng"])
    for bad in (b"", data[:40], data[:-4] + b"\0\0\0\0", data[:-4] + b"\0" + PACKAGE_TAG, b"\x00\x05" + data[2:],
                data[:10] + struct.pack("<i", 99) + data[14:], data[:10] + struct.pack("<i", -1) + data[14:],
                data[:14] + struct.pack("<i", 999) + data[18:], data[:22] + b"\0\0" + data[24:],
                data[:24] + struct.pack("<i", 0x6FFFFFFF) + data[28:]):
        with pytest.raises(ValueError):
            parse_table(asset, bad)
    with pytest.raises(ValueError):
        parse_table(b"nothing", data)
    t = parse_table(asset + struct.pack("<q", len(data) - 4), data)      # size field not unique
    with pytest.raises(ValueError, match="size fields"):
        write_table(t)


def test_find(game, tmp_path):
    p = UnrealPlugin()
    assert [i.path for i in p.find_installs(str(tmp_path))] == [os.path.realpath(game)]
    assert p.probe(str(game / "Quest.exe")).path == p.probe(str(game / "Quest")).path == os.path.realpath(game)
    assert p.probe(str(game / "Quest")).path == os.path.realpath(game)
    other = tmp_path / "other" / "Quest" / "Content" / "Paks"
    other.mkdir(parents=True)
    (other / GAME_PAK).write_bytes(write_pak([("a.txt", b"x")], OUTPUT_MOUNT))
    assert p.probe(str(tmp_path / "other")) is None and "IoStore" in p.explain(str(tmp_path / "other"))
    (other / GAME_PAK).write_bytes(b"no pak")
    assert p.probe(str(tmp_path / "other")) is None and p.probe("") is None and p.explain(str(tmp_path)) == ""
    (game / "Quest" / "Content" / "Paks" / GAME_PAK).with_suffix(".sig").write_bytes(b"s")
    assert p.probe(str(game)) is None and "signed" in p.explain(str(game)) and p.explain("") == ""
    assert any("signed" in n for n in detect_games({"unreal": p}, str(game)).notes)


def test_language_in_table_names():
    for name, want in (("SLItemsENG", ("SLItems", "English")), ("SLEng", ("SL", "English")), ("SL_TUR", ("SL", "Turkish")),
                       ("SLItemsTr", ("SLItems", "Turkish")), ("talk_de", ("talk", "German")), ("Talk-German", ("Talk", "German")),
                       ("Menu", None), ("Credit", None), ("BEEN", None), ("ENG", None), ("Garden", None), ("SLIT", None)):
        assert split_language(name) == want, name


def test_scan(game):
    _inst, _mods, units = _scan(UnrealPlugin(), game)
    talk = units["table:SL"]
    assert [(u.key, u.source, u.translatable) for u in talk] == [
        ("P1", "The bridge is closed.", True), ("P2", "Then we take the ferry.", True), ("P3", "...", False),
        ("P4", "{<b>}Wait{</>} here.", True)]
    assert "context" not in talk[0].extra and talk[1].extra["context"] == "The bridge is closed."
    assert [(u.key, u.source, u.extra.get("context")) for u in units["table:SLItems"]] == [
        ("IT1/0", "Lamp", None), ("IT1/1", "Gives light.", "Lamp")]
    assert [(u.source, u.translatable) for u in units["widgets"]] == [("New Game", True), ("1280x720", False), ("TUR", False)]
    assert [u.source for u in units["other"]] == ["A sign"] and set(units) == {"table:SL", "table:SLItems", "widgets", "other"}


def test_build(game):
    p = UnrealPlugin()
    inst, mods, units = _scan(p, game)
    pak = game / "Quest" / "Content" / "Paks" / GAME_PAK
    before = pak.read_bytes()
    r = p.build(inst, units, mods, GERMAN, "de", {}, "")
    assert r.entries == 4 and os.path.basename(r.output_path) == OUTPUT and "Turkish" in r.warnings[0]
    assert pak.read_bytes() == before
    # untranslated lines show English; a line only the replaced language has stays
    assert _output(game, "SL_TUR") == [["P1", "Die Brücke ist gesperrt."], ["P2", "Then we take the ferry."], ["P3", "..."],
                                       ["P4", "<b>Warte</> hier."], ["P9", "T9"]]
    assert _output(game, "SLItemsTr") == [["IT1", "Lampe", "Gives light."]]
    with PakFile(r.output_path) as out:
        assert out.find(f"{TABLES}SLFra.uexp") is None and out.find(f"{TABLES}SLEng.uexp") is None
        for culture in ("en", "de"):
            e, = read_locres(out.read(out.find(f"Quest/Content/Localization/Game/{culture}/Game.locres")))
            assert (e.namespace, e.key, e.source_hash, e.text) == ("", KEY + "1", source_hash("New Game"), "Neues Spiel")
    p.build(inst, units, mods, GERMAN, "de", {"language_slot": "French"}, "")
    assert _output(game, "SLFra")[0] == ["P1", "Die Brücke ist gesperrt."]


def test_slot_and_errors(game):
    p = UnrealPlugin()
    inst, mods, units = _scan(p, game)
    found = p._texts(inst)
    assert p.source_languages(inst) == ["English", "French", "Turkish"] and p.source_language(inst, {}) == "English"
    assert [p._slot(found, x, {}) for x in ("fr", "tr", "de")] == ["French", "Turkish", "Turkish"]
    assert p._slot(found, "de", {"source_language": "Turkish"}) == "French"
    for lang, settings, msg in (("fr", {"source_language": "French"}, "is the source"),
                                ("de", {"language_slot": "English"}, "Invalid language_slot"),
                                ("de", {"source_language": "Klingon"}, "Unknown source_language")):
        with pytest.raises(ValueError, match=msg):
            p._slot(found, lang, settings)
    with pytest.raises(ValueError, match="Nothing is translated"):
        p.build(inst, units, mods, _Memory({}), "de", {}, "")
    with pytest.raises(ValueError, match="another source language"):
        p.build(inst, units, mods, GERMAN, "de", {"source_language": "French"}, "")
    with pytest.raises(ValueError, match="no language"):
        p.build(inst, units, mods, GERMAN, "xx", {}, "")
    assert not (game / "Quest" / "Content" / "Paks" / OUTPUT).exists()


def test_changed_game_is_noticed(game):
    p = UnrealPlugin()
    inst, mods, units = _scan(p, game)
    for u in units["table:SL"][:1]:
        u.source = "An older version of the line."
    r = p.build(inst, units, mods, GERMAN, "de", {}, "")
    assert r.warnings[0].startswith("1 texts are new or changed")
    assert _output(game, "SL_TUR")[0] == ["P1", "The bridge is closed."]


def _locres(*rows) -> bytes:
    return write_locres([LocEntry("Menu", k, source_hash(src), text) for k, src, text in rows])


def _locres_game(root, cultures, iostore=False):
    paks = root / "Quest" / "Content" / "Paks"
    paks.mkdir(parents=True)
    texts = {"en": ("New Game", "Quit"), "fr": ("Jouer", "Quitter"), "pt-BR": ("Jogar", "Sair"), "de": ("Los", "Ende")}
    files = [(f"Localization/Game/{c}/Game.locres", _locres(("start", "New Game", texts[c][0]), ("quit", "Quit", texts[c][1])))
             for c in cultures]
    (paks / "pakchunk0-Windows.pak").write_bytes(write_pak(files, OUTPUT_MOUNT))
    if iostore:
        (paks / "global.utoc").write_bytes(b"x")
    return root


def _built(root) -> dict[str, list[str]]:
    with PakFile(str(root / "Quest" / "Content" / "Paks" / OUTPUT)) as pak:
        return {n.split("/")[-2]: [e.text for e in read_locres(pak.read(e))] for n, e in pak.entries.items()}


@pytest.mark.parametrize("cultures, lang, slot", [(("en", "fr", "pt-BR"), "de", "pt-BR"), (("en", "fr", "de"), "de", "de")])
def test_localization_files(tmp_path, cultures, lang, slot):
    root = _locres_game(tmp_path / "g", cultures, iostore=True)
    p = UnrealPlugin()
    inst, mods, units = _scan(p, root)
    assert [(u.key, u.source) for u in units["localization"]] == [("Menu::start", "New Game"), ("Menu::quit", "Quit")]
    r = p.build(inst, units, mods, GERMAN, lang, {}, "")
    assert _built(root) == {slot: ["Neues Spiel", "Quit"]}         # the whole file: it replaces the game's
    assert os.path.isfile(r.output_path[:-4] + ".utoc") and os.path.isfile(r.output_path[:-4] + ".ucas")
    assert ".utoc" in r.warnings[0]
    assert len(p.probe(str(root)).path) and _scan(p, root)[2]["localization"][0].source == "New Game"   # not our own pak


def test_single_language_game_shows_translation_everywhere(tmp_path):
    root = _locres_game(tmp_path / "g", ("en",))
    p = UnrealPlugin()
    inst, mods, units = _scan(p, root)
    r = p.build(inst, units, mods, GERMAN, "de", {}, "")
    assert {"en", "de", "fr"} <= set(_built(root)) and "one language only" in r.warnings[0]


def test_later_pak_wins(game):
    paks = game / "Quest" / "Content" / "Paks"
    asset, data = _table("SLEng", [("P1", "The patched line.")])
    (paks / "A_Patch_P.pak").write_bytes(write_pak([(f"{TABLES}SLEng.uasset", asset), (f"{TABLES}SLEng.uexp", data)], OUTPUT_MOUNT))
    assert [u.source for u in _scan(UnrealPlugin(), game)[2]["table:SL"]] == ["The patched line."]
