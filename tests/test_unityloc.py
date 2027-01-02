"""Unity (Localization package) plugin on synthetic bundles and objects with made-up texts."""
from __future__ import annotations

import os
import struct
import zlib

import pytest

from lokingual.plugins import unityloc
from lokingual.plugins.antoolkit.unityassets import build_tree
from lokingual.plugins.renpy import isolate
from lokingual.plugins.unityi2 import BACKUP_SUFFIX
from lokingual.plugins.unityi2.assetfile import AssetFile, is_patched
from lokingual.plugins.unityloc import UnityLocalizationPlugin, bundle, fields, tables
from lokingual.plugins.unityloc.names import language_code
from test_unityi2 import _asset, _s

ENGLISH = {1: "Start", 2: "Press {key} to <b>skip</b>", 3: "Ferry ticket", 4: "New entry"}
KOREAN = {1: "K1", 2: "K2", 3: "K3"}                 # entry 4 was never translated
KEYS = {1: "UI_START", 2: "UI_SKIP", 3: "UI_TICKET", 4: "UI_NEW"}
HEAD = b"\0" * 12 + b"\1\0\0\0" + struct.pack("<iq", 0, 77)


def _string_table(name: str, code: str, texts: dict[int, str], meta: int = 0) -> bytes:
    out = HEAD + _s(f"{name}_{code}") + _s(code) + struct.pack("<iq", 1, 5) + struct.pack("<i", meta) + b"\7" * 8 * meta
    out += struct.pack("<i", len(texts))
    for i, t in texts.items():
        out += struct.pack("<q", i) + _s(t) + struct.pack("<i", 0)
    return out + b"REFERENCES!!"


def _shared(name: str, keys: dict[int, str]) -> bytes:
    out = HEAD + _s(name + " Shared Data") + _s(name) + _s("0123456789abcdef" * 2) + struct.pack("<i", len(keys))
    for i, k in keys.items():
        out += struct.pack("<q", i) + _s(k) + struct.pack("<i", 0)
    return out + b"\0" * 12


def _bundle(*objects: bytes) -> bytes:
    data = _asset([(9, 28, b"some picture" * 3), *((20 + i, 114, o) for i, o in enumerate(objects))])
    return bundle.Bundle(8, "5.x.x", "2022.3.14f1", 0x243, [("CAB-0", 4, len(data))], data).to_bytes()


class _Memory:
    def __init__(self, t):
        self.t = t

    def translation(self, source):
        return self.t.get(source)


GERMAN = _Memory({"Start": "Los", "Press {key} to <b>skip</b>": "{key} drücken zum <b>Überspringen</b>",
                  "New entry": "Neuer Eintrag", "Hello.": "Grüß dich.", "Bye.": "Tschüss."})


@pytest.fixture
def game(tmp_path):
    data = tmp_path / "Game" / "Ferry_Data"
    aa = data / "StreamingAssets" / "aa" / "StandaloneWindows64"
    aa.mkdir(parents=True)
    (data / "globalgamemanagers").write_bytes(b"x")
    (data / "app.info").write_text("Studio\nFerry Tale", encoding="utf-8")
    (aa / "localization-assets-shared_assets_all.bundle").write_bytes(_bundle(_shared("UI Text", KEYS)))
    for lang, code, texts in (("english(en)", "en", ENGLISH), ("korean(ko-kr)", "ko-KR", KOREAN),
                              ("japanese(ja)", "ja", {i: f"J{i}" for i in KEYS})):
        (aa / f"localization-string-tables-{lang}_assets_all.bundle").write_bytes(
            _bundle(_string_table("UI Text", code, texts)))
    return tmp_path / "Game"


def _path(game, lang: str) -> str:
    folder = game / "Ferry_Data" / "StreamingAssets" / "aa" / "StandaloneWindows64"
    return str(next(p for p in folder.iterdir() if f"-{lang}(" in p.name and p.name.endswith(".bundle")))


def _unpack(path: str) -> bundle.Bundle:
    return bundle.from_json(bundle.unpack(path))


def _texts(path: str) -> dict[int, str]:
    b = _unpack(path)
    asset = AssetFile(path, b.part(b.asset_node))
    return next({e.id: e.text for e in t.entries} for o in asset.objects
                if (t := tables.string_table(asset.read(o))) is not None)


def _scan(plugin, root, settings=None):
    inst = plugin.probe(str(root))
    plugin.begin_scan(inst, settings or {})
    mods = {m.mod_id: m for m in plugin.list_mods(inst, settings or {})}
    return inst, mods, {k: plugin.extract(inst, m) for k, m in mods.items()}


# ------------------------------------------------------------------ names and fields
@pytest.mark.parametrize("field,expected", [
    ("enSentence", ("sentence", "en")), ("krSentence", ("sentence", "ko")), ("tcSentence", ("sentence", "zh-hant")),
    ("m_TextEnglish", ("text", "en")), ("Text_zh_CN", ("text", "zh-hans")), ("text_ko_KR", ("text", "ko")),
    ("simplifiedChinese", ("", "zh-hans")), ("japanese", ("", "ja")), ("textPtBr", ("text", "pt-br")),
    ("description", None), ("m_Name", None), ("speed", None)])
def test_split_field(field, expected):
    assert fields.split_field(field) == expected


def test_language_code():
    assert [language_code(c) for c in ("ko-KR", "zh-Hans", "zh-TW", "pt-BR", "en-US", "xx", "")] == \
        ["ko", "zh-hans", "zh-hant", "pt-br", "en", "", ""]


def test_two_languages_are_not_enough():
    assert not fields.group([(("enName",), 1), (("itName",), 2), (("other",), 3)])
    assert fields.group([(("a", 0, "enT"), 1), (("a", 0, "jpT"), 2), (("a", 0, "krT"), 3), (("a", 1, "enT"), 4)]) == \
        [(("a", 0), "t", {"en": 1, "ja": 2, "ko": 3})]


def _tree() -> list[dict]:
    rows = [(0, "MonoBehaviour", "Base", 0), (1, "string", "m_Name", 0), (1, "UInt8", "flag", 0x4000),
            (1, "Line", "lines", 0), (2, "Array", "Array", 0), (3, "int", "size", 0), (3, "Line", "data", 0),
            (4, "string", "enText", 0), (4, "string", "jpText", 0), (4, "string", "krText", 0), (4, "float", "time", 0)]
    return [{"m_Level": lv, "m_Type": t, "m_Name": n, "m_MetaFlag": f} for lv, t, n, f in rows]


def _object(lines) -> bytes:
    return _s("Talk_1") + b"\1\0\0\0" + struct.pack("<i", len(lines)) + b"".join(
        _s(a) + _s(b) + _s(c) + struct.pack("<f", 1.5) for a, b, c in lines)


def test_object_strings_give_offsets():
    tree, raw = build_tree(_tree()), _object([("Hello.", "J", "K"), ("Bye.", "J2", "")])
    found = fields.object_strings(tree, raw, "flag")
    groups = fields.group(found)
    assert [(p, {c: v[1] for c, v in langs.items()}) for p, _s, langs in groups] == \
        [(("lines", 0), {"en": "Hello.", "ja": "J", "ko": "K"}), (("lines", 1), {"en": "Bye.", "ja": "J2", "ko": ""})]
    new = tables.splice(raw, {langs["ko"][0]: "Grüße" for _p, _st, langs in groups})
    assert new == _object([("Hello.", "J", "Grüße"), ("Bye.", "J2", "Grüße")])
    assert dict(found)["flag",] == (len(_s("Talk_1")), "")
    with pytest.raises(ValueError):
        fields.object_strings(tree, raw + b"\0\0\0\0")
    with pytest.raises(ValueError):
        fields.object_strings(tree, raw[:-6])


# ------------------------------------------------------------------ tables and bundles
@pytest.mark.parametrize("meta", [0, 2])
def test_string_table(meta):
    raw = _string_table("UI Text", "ko-KR", KOREAN, meta)
    t = tables.string_table(raw)
    assert (t.name, t.code, {e.id: e.text for e in t.entries}) == ("UI Text_ko-KR", "ko-KR", KOREAN)
    assert raw[t.end:] == b"REFERENCES!!"
    assert tables.splice(raw, {e.offset: e.text for e in t.entries}) == raw
    assert tables.shared_table(raw) is None


def test_other_objects_are_no_string_table():
    assert tables.string_table(_string_table("Pictures", "en", {1: "ab" * 16, 2: "cd" * 16})) is None     # asset table
    assert tables.string_table(_shared("UI Text", KEYS)) is None
    assert tables.string_table(b"\xff" * 200) is None and tables.string_table(b"") is None


def test_keep_crc():
    for n in (0, 1, 50):
        data = os.urandom(300) + b"\0" * 4 + os.urandom(n)
        new = bundle.keep_crc(data, 300, 0x1234ABCD)
        assert zlib.crc32(new) == 0x1234ABCD and new[:300] == data[:300] and new[304:] == data[304:]


@pytest.mark.parametrize("version,flags", [(8, 0x243), (7, 0x43), (6, 0x43)])
def test_bundle_round_trip(tmp_path, version, flags):
    data = _asset([(1, 114, os.urandom(300_000))])             # more than one block
    b = bundle.Bundle(version, "5.x.x", "2022.3.14f1", flags, [("CAB-0", 4, len(data))], data)
    path = tmp_path / "x.bundle"
    path.write_bytes(b.to_bytes())
    again = _unpack(str(path))
    assert (again.data, again.nodes, again.version) == (data, b.nodes, version)


# ------------------------------------------------------------------ plugin
def test_scan(game):
    plugin = UnityLocalizationPlugin()
    inst, mods, units = _scan(plugin, game)
    assert inst.extra["title"] == "Ferry Tale" and list(mods) == ["table:UI Text"]
    assert [(u.key, u.source) for u in units["table:UI Text"]] == [(KEYS[i], t) for i, t in ENGLISH.items()]
    assert plugin.source_languages(inst)[0] == "English"
    assert plugin.source_language(inst, {"source_language": "Japanese"}) == "Japanese"
    with pytest.raises(ValueError, match="Valid values"):
        plugin.source_language(inst, {"source_language": "Klingon"})


def test_build_replaces_a_language_and_keeps_the_checksum(game):
    plugin = UnityLocalizationPlugin()
    inst, mods, units = _scan(plugin, game)
    live = _path(game, "korean")
    original, crc = open(live, "rb").read(), zlib.crc32(_unpack(live).data)
    result = plugin.build(inst, units, mods, GERMAN, "de", {})
    assert result.entries == 3 and "Korean" in result.warnings[0]
    assert any("IL2CPP" in w for w in result.warnings)
    want = {1: "Los", 2: "{key} drücken zum <b>Überspringen</b>", 3: "Ferry ticket", 4: "Neuer Eintrag"}
    assert _texts(live) == want                                  # untranslated: English; missing entry: added
    assert zlib.crc32(_unpack(live).data) == crc and is_patched(live)
    assert open(live + BACKUP_SUFFIX, "rb").read() == original
    # scanning and building again starts from the original
    assert _scan(plugin, game)[2] == units
    plugin.build(inst, units, mods, GERMAN, "de", {})
    assert _texts(live) == want and open(live + BACKUP_SUFFIX, "rb").read() == original


def test_another_slot_restores_the_first(game):
    plugin = UnityLocalizationPlugin()
    inst, mods, units = _scan(plugin, game)
    original = open(_path(game, "korean"), "rb").read()
    plugin.build(inst, units, mods, GERMAN, "de", {})
    plugin.build(inst, units, mods, GERMAN, "de", {"language_slot": "Japanese"})
    assert open(_path(game, "korean"), "rb").read() == original
    assert _texts(_path(game, "japanese"))[1] == "Los"
    with pytest.raises(ValueError, match="language_slot"):
        plugin.build(inst, units, mods, GERMAN, "de", {"language_slot": "English"})


def test_build_refuses_without_the_original(game):
    plugin = UnityLocalizationPlugin()
    inst, mods, units = _scan(plugin, game)
    plugin.build(inst, units, mods, GERMAN, "de", {})
    os.remove(_path(game, "korean") + BACKUP_SUFFIX)
    with pytest.raises(ValueError, match="original file is missing"):
        plugin.build(inst, units, mods, GERMAN, "de", {})


def test_a_failed_build_leaves_the_game_alone(game, monkeypatch):
    plugin = UnityLocalizationPlugin()
    inst, mods, units = _scan(plugin, game)
    before = {p: p.read_bytes() for p in game.rglob("*") if p.is_file()}
    monkeypatch.setattr(unityloc._bundle, "keep_crc", lambda *_a: (_ for _ in ()).throw(ValueError("no")))
    with pytest.raises(ValueError):
        plugin.build(inst, units, mods, GERMAN, "de", {})
    assert {p: p.read_bytes() for p in game.rglob("*") if p.is_file()} == before


def test_texts_labels_and_fonts_of_game_classes(game, monkeypatch):
    data = game / "Ferry_Data"
    (data / "Managed").mkdir()
    talk, label = _object([("Hello.\r", "J", "K"), ("Bye.", "J2", "")]), _s("English") + _s("한국어")
    assets = data / "sharedassets0.assets"
    assets.write_bytes(_asset([(1, 114, talk), (2, 114, label), (3, 28, b"locked picture")]))
    real = isolate.run

    def run(task, *args, **kw):
        if task == "types":
            return {}
        if task != "fields":
            return real(task, *args, **kw)
        path = next(p for p in args[0] if "sharedassets0" in p)
        groups = fields.group(fields.object_strings(build_tree(_tree()), talk))
        return {"texts": [[path, 1, "Talk", "Talk_1", [*map(str, p)], st, {c: list(v) for c, v in langs.items()}]
                          for p, st, langs in groups],
                "labels": [[path, 2, 0, "English"], [path, 2, len(_s("English")), "한국어"]],
                "fonts": [[path, 3, "bmV3"]], "errors": {}}
    monkeypatch.setattr(isolate, "run", run)
    plugin = UnityLocalizationPlugin()
    inst, mods, units = _scan(plugin, game)
    assert [(u.key, u.source, u.extra.get("context")) for u in units["class:Talk"]] == \
        [("Talk_1/lines/0/text", "Hello.", None), ("Talk_1/lines/1/text", "Bye.", "Hello.")]
    result = plugin.build(inst, units, mods, GERMAN, "de", {})
    assert "Choose Deutsch" in result.warnings[0]
    asset = AssetFile(str(assets))
    got = {o.path_id: asset.read(o) for o in asset.objects}
    assert got == {1: _object([("Hello.\r", "J", "Grüß dich.\r"), ("Bye.", "J2", "Tschüss.")]),
                   2: _s("English") + _s("Deutsch"), 3: b"new"}


def test_probe_ignores_other_games(tmp_path, game):
    plugin = UnityLocalizationPlugin()
    assert plugin.generic and plugin.probe(str(tmp_path / "nothing")) is None
    other = tmp_path / "Other" / "Other_Data"
    other.mkdir(parents=True)
    (other / "globalgamemanagers").write_bytes(b"x")
    assert plugin.probe(str(other.parent)) is None
    assert [i.path for i in plugin.find_installs(str(tmp_path))] == [os.path.realpath(game)]
