"""Unity (I2 Localization) plugin: asset file and language table on synthetic data with made-up texts."""
from __future__ import annotations

import os
import struct

import pytest

from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.plugins.unityi2 import BACKUP_SUFFIX, UnityI2Plugin, decode, encode, is_translatable
from lokingual.plugins.unityi2.assetfile import AssetFile, AssetFormatError, is_patched, patch_file
from lokingual.plugins.unityi2.i2table import I2FormatError, looks_like_table, parse_table

LANGS = (("English", "en-US"), ("Japanese", "ja"), ("French", "fr"), ("Thai", "th"))
TERMS = (
    ("UI/Start", ("Start game", "J1", "F1", "T1")),
    ("UI/Damage", ("<sprite=3> Deals {AMOUNT} damage", "J2", "F2", "T2")),
    ("UI/OwnName", ("English", "日本語", "Français", "ไทย")),
    ("UI/Empty", ("", "", "", "")),
    ("Story/01/001", ('"The bridge is closed today."', "J3", "F3", "T3")),
    ("Story/01/002", ('"Then we take the ferry."', "J4", "F4", "T4")),
)


def _s(x: str | bytes) -> bytes:
    b = x.encode() if isinstance(x, str) else x
    return struct.pack("<i", len(b)) + b + b"\0" * (-len(b) % 4)


def _table(terms=TERMS, langs=LANGS, freq: int = 0, types=None, password: bool = False) -> bytes:
    out = struct.pack("<iq", 0, 0) + struct.pack("<iiq", 1, 1, 7) + _s("I2Languages") + b"\0" * 12
    out += struct.pack("<i", len(terms))
    for i, (name, texts) in enumerate(terms):
        out += _s(name) + struct.pack("<2i", (types or {}).get(i, 0), len(texts)) + b"".join(map(_s, texts))
        out += _s(b"\0" * len(texts)) + struct.pack("<i", 0)
    out += struct.pack("<2i", 0, 1) + _s("App") + struct.pack("<i", len(langs))
    for name, code in langs:
        out += _s(name) + _s(code) + b"\0" * 4
    out += b"\0" * 8 + _s("https://example.invalid/x") + _s("key") + _s("sheet") + _s("123") + (_s("") if password else b"")
    return out + struct.pack("<3ifi", freq, 2, 1, 5.0, 1) + b"\7" * 12


def _asset(objects: list[tuple[int, int, bytes]], fmt: int = 22) -> bytes:
    """An asset file with (path id, class id, data) objects, no type trees."""
    wide, base = fmt >= 22, 48 if fmt >= 22 else 20
    meta = b"6000.0.1f1\0" + struct.pack("<iB", 19, 0) + struct.pack("<i", len(objects))
    for _pid, cid, _d in objects:
        meta += struct.pack("<iBh", cid, 0, 0 if cid == 114 else -1) + b"\1" * (32 if cid == 114 else 16)
    meta += struct.pack("<i", len(objects))
    data = b""
    for i, (pid, _cid, blob) in enumerate(objects):
        data += b"\0" * (-len(data) % 16)
        meta += b"\0" * (-(base + len(meta)) % 4)
        meta += struct.pack("<q" + ("q" if wide else "I") + "Ii", pid, len(data), len(blob), i)
        data += blob
    meta += struct.pack("<iii", 0, 0, 0) + b"\0"
    offset = (base + len(meta) + 15) // 16 * 16
    total = offset + len(data)
    if wide:
        head = struct.pack(">4IB3xIqqq", 0, 0, fmt, 0, 0, len(meta), total, offset, 0)
    else:
        head = struct.pack(">4IB3x", len(meta), total, fmt, offset, 0)
    return (head + meta).ljust(offset, b"\0") + data


@pytest.fixture
def game(tmp_path):
    return _make_game(tmp_path / "Game")


def _make_game(root, table: bytes | None = None, fmt: int = 22):
    data = root / "Ferry Tale_Data"
    data.mkdir(parents=True)
    (data / "globalgamemanagers").write_bytes(b"x")
    (data / "app.info").write_text("Studio\nFerry Tale", encoding="utf-8")
    (data / "resources.assets").write_bytes(_asset(
        [(5, 28, b"picture-bytes" * 9), (-9, 114, _table() if table is None else table), (6, 114, b"\2" * 90)], fmt))
    return root


def _scan(plugin, root, settings=None):
    settings = settings or {}
    inst = plugin.probe(str(root))
    plugin.begin_scan(inst, settings)
    mods = {m.mod_id: m for m in plugin.list_mods(inst, settings)}
    return inst, mods, {k: plugin.extract(inst, m) for k, m in mods.items()}


class _Memory:
    def __init__(self, **by_source):
        self.t = by_source

    def translation(self, source):
        return self.t.get(source)


GERMAN = _Memory(**{
    "Start game": "Spiel starten",
    "{<sprite=3>} Deals {AMOUNT} damage": "{<sprite=3>} Verursacht {AMOUNT} Schaden",
    '"The bridge is closed today."': '„Die Brücke ist heute gesperrt.“',
})


def _live(root) -> str:
    return str(root / "Ferry Tale_Data" / "resources.assets")


def _texts(path) -> tuple[list[str], dict[str, list[str]]]:
    asset = AssetFile(path)
    obj = next(o for o in asset.objects if o.path_id == -9)
    t = parse_table(asset.read(obj))
    return [x.name for x in t.languages], {x.name: [x.text(i) for i in range(len(x.texts))] for x in t.terms}


# ------------------------------------------------------------------ formats
def test_table_roundtrip_new_language_and_online_update():
    raw = _table()
    assert looks_like_table(raw[:200])
    t = parse_table(raw)
    assert t.to_bytes() == raw and [x.code for x in t.languages] == ["en-US", "ja", "fr", "th"]
    for password in (False, True):
        for freq in (0, 2, 3, 4, 5, 6):
            x = parse_table(_table(freq=freq, password=password))
            assert x.stop_online_update() and not x.stop_online_update()
            assert x.to_bytes() == _table(freq=1, password=password)
    t.tail += b"\0" * 4                          # unknown layout: nothing is changed
    assert not t.stop_online_update()
    t.tail = t.tail[:-4]
    assert t.add_language("German", "de", 0) == 4
    again = parse_table(t.to_bytes())
    assert again.languages[4].code == "de" and again.terms[0].text(4) == "Start game"


def test_damaged_tables_are_rejected_not_misread():
    raw = _table()
    for cut in range(0, len(raw) - 120, 7):
        with pytest.raises(I2FormatError):
            parse_table(raw[:cut])
    with pytest.raises(I2FormatError):
        parse_table(raw.replace(b"\x04\0\0\0\x0a\0\0\0Start", b"\xff\xff\xff\x7f\x0a\0\0\0Start"))
    assert not looks_like_table(b"\2" * 90) and not looks_like_table(b"")


@pytest.mark.parametrize("fmt", [17, 21, 22])
def test_patching_keeps_every_other_byte(tmp_path, fmt):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(_asset([(5, 28, b"abc" * 30), (-9, 114, _table()), (6, 28, b"z" * 40)], fmt))
    b.write_bytes(a.read_bytes())
    asset = AssetFile(str(a))
    obj = asset.objects[1]
    patch_file(asset, obj, b"new" * 1000, str(b))
    new = AssetFile(str(b))
    assert is_patched(str(b)) and not is_patched(str(a))
    assert new.read(new.objects[1]) == b"new" * 1000
    assert (new.objects[1].start - new.data_offset) % 16 == 0
    assert [new.read(new.objects[i]) for i in (0, 2)] == [asset.read(asset.objects[i]) for i in (0, 2)]
    old, now = a.read_bytes(), b.read_bytes()
    changed = {i for i in range(len(old)) if old[i] != now[i]}
    header = range(24, 32) if fmt >= 22 else range(4, 8)
    assert changed <= {*header, *range(obj.entry, obj.entry + 12)}


def test_damaged_asset_files(tmp_path):
    good = _asset([(1, 114, _table())])
    p = tmp_path / "x"
    for bad in (b"", good[:30], good[:-1], b"UnityFS\0" * 6 + good[48:], good[:60] + b"\xff" * 60 + good[120:]):
        p.write_bytes(bad)
        with pytest.raises(AssetFormatError):
            AssetFile(str(p))


def test_tags_become_placeholders():
    s = "<sprite=3> <color=red>Hot</color> <u>x</u> a < b"
    assert encode(s) == "{<sprite=3>} <color=red>Hot</color> {<u>}x{</u>} a < b"
    assert decode(encode(s), s) == s
    assert decode(encode("{<u>} <b>"), "{<u>} <b>") == "{<u>} <b>"
    assert not is_translatable("{<sprite=3>}")


# ------------------------------------------------------------------ scan
def test_detection_and_scan(game, tmp_path):
    p = UnityI2Plugin()
    assert p.probe(str(tmp_path)) is None and p.probe("") is None
    inst = p.probe(str(game / "Ferry Tale_Data"))
    assert inst.path == os.path.realpath(game) and inst.extra["title"] == "Ferry Tale"
    assert [i.path for i in p.find_installs(str(tmp_path))] == [inst.path]
    assert p.source_languages(inst) == ["English", "Japanese", "French", "Thai"]
    _i, mods, units = _scan(p, game)
    us = {u.key: u for v in units.values() for u in v}
    assert "UI/Empty" not in us and not us["UI/OwnName"].translatable
    assert us["Story/01/002"].kind == "dialogue"
    assert us["Story/01/002"].extra["context"] == '"The bridge is closed today."'
    _i, _m, units = _scan(p, game, {"source_language": "Japanese"})
    assert {u.source for v in units.values() for u in v} >= {"J1", "J4"}
    with pytest.raises(ValueError, match="source_language"):
        _scan(p, game, {"source_language": "Klingon"})


def test_repeated_terms_and_non_text_terms(tmp_path):
    root = _make_game(tmp_path / "G", _table(
        (("A", ("One", "j", "f", "t")), ("A", ("Two", "j", "f", "t")), ("Font", ("Arial", "j", "Fr", "t"))),
        types={2: 1}))
    p = UnityI2Plugin()
    inst, mods, units = _scan(p, root)
    assert [(u.key, u.source) for v in units.values() for u in v] == [("A", "One"), ("A#2", "Two")]
    p.build(inst, units, mods, _Memory(One="Eins", Two="Zwei"), "de", {})
    asset = AssetFile(_live(root))
    t = parse_table(asset.read(asset.objects[1]))
    assert [x.text(2) for x in t.terms] == ["Eins", "Zwei", "Fr"]


# ------------------------------------------------------------------ build
def test_build_replaces_french_and_keeps_the_original(game):
    live, original = _live(game), open(_live(game), "rb").read()
    p = UnityI2Plugin()
    inst, mods, units = _scan(p, game)
    r = p.build(inst, units, mods, GERMAN, "de", {})
    assert r.entries == 3 and r.output_path == live
    assert any("Deutsch" in w and "Français" in w for w in r.warnings)
    assert open(live + BACKUP_SUFFIX, "rb").read() == original
    names, texts = _texts(live)
    assert names == [n for n, _c in LANGS]
    assert texts["UI/Damage"] == ["<sprite=3> Deals {AMOUNT} damage", "J2", "<sprite=3> Verursacht {AMOUNT} Schaden", "T2"]
    assert texts["UI/OwnName"][2] == "Deutsch"
    assert texts["Story/01/002"][2] == '"Then we take the ferry."'          # untranslated: source language
    # a second scan and build start from the original
    first = open(live, "rb").read()
    fresh = UnityI2Plugin()
    inst, mods, units = _scan(fresh, game)
    assert fresh.source_languages(inst) == ["English", "Japanese", "French", "Thai"]
    fresh.build(inst, units, mods, GERMAN, "de", {})
    assert open(live, "rb").read() == first and open(live + BACKUP_SUFFIX, "rb").read() == original
    assert sorted(os.listdir(os.path.dirname(live))) == ["app.info", "globalgamemanagers", "resources.assets",
                                                         "resources.assets" + BACKUP_SUFFIX]


def test_build_slot_setting_and_existing_target(game, tmp_path):
    p = UnityI2Plugin()
    inst, mods, units = _scan(p, game)
    p.build(inst, units, mods, GERMAN, "de", {"language_slot": "add"})
    names, texts = _texts(_live(game))
    assert names[-1] == "German" and texts["UI/Start"] == ["Start game", "J1", "F1", "T1", "Spiel starten"]
    p.build(inst, units, mods, GERMAN, "de", {"language_slot": "Thai"})
    names, texts = _texts(_live(game))
    assert len(names) == 4 and texts["UI/Start"] == ["Start game", "J1", "F1", "Spiel starten"]
    for bad in ("English", "Klingon"):
        with pytest.raises(ValueError, match="language_slot"):
            p.build(inst, units, mods, GERMAN, "de", {"language_slot": bad})
    # the game already has the target language: its own texts stay where nothing is translated
    p.build(inst, units, mods, GERMAN, "fr", {})
    assert _texts(_live(game))[1]["Story/01/002"][2] == "F4"
    with pytest.raises(ValueError, match="source language"):
        p.build(inst, units, mods, GERMAN, "en", {})


def test_build_after_a_game_update(game):
    p = UnityI2Plugin()
    inst, mods, units = _scan(p, game)
    p.build(inst, units, mods, GERMAN, "de", {})
    terms = (("UI/Start", ("Begin", "J1", "F1", "T1")), *TERMS[1:])
    updated = _asset([(-9, 114, _table(terms))])
    with open(_live(game), "wb") as f:
        f.write(updated)
    r = p.build(inst, units, mods, GERMAN, "de", {})
    assert r.entries == 2 and any("1 texts are new or changed" in w for w in r.warnings)
    assert open(_live(game) + BACKUP_SUFFIX, "rb").read() == updated
    assert _texts(_live(game))[1]["UI/Start"][2] == "Begin"


def test_failed_builds_leave_the_game_alone(game, monkeypatch):
    p = UnityI2Plugin()
    inst, mods, units = _scan(p, game)
    before = open(_live(game), "rb").read()
    with pytest.raises(ValueError, match="Nothing is translated"):
        p.build(inst, units, mods, _Memory(), "de", {})
    with pytest.raises(ValueError, match="Scan again"):
        p.build(inst, units, mods, GERMAN, "de", {"source_language": "Japanese"})
    with pytest.raises(ValueError, match="no language"):
        p.build(inst, units, mods, GERMAN, "ru", {})
    assert not os.path.exists(_live(game) + BACKUP_SUFFIX)

    def fail(*_a):
        raise OSError("disk full")
    monkeypatch.setattr("lokingual.plugins.unityi2.patch_file", fail)
    with pytest.raises(OSError, match="disk full"):
        p.build(inst, units, mods, GERMAN, "de", {})
    assert open(_live(game), "rb").read() == before
    monkeypatch.undo()
    os.chmod(_live(game), 0o444)                 # write-protected files of a game work as well
    p.build(inst, units, mods, GERMAN, "de", {})
    assert open(_live(game) + BACKUP_SUFFIX, "rb").read() == before
    assert len(os.listdir(os.path.dirname(_live(game)))) == 4        # no temporary files left


def test_missing_original_and_language_flags(game):
    raw = _table()
    t = parse_table(raw)
    t.languages[2].flags, t.languages[3].flags = 1, 4       # French disabled, Thai loaded on demand
    asset = AssetFile(_live(game))
    data = asset.read(asset.objects[1])
    blob = open(_live(game), "rb").read()
    with open(_live(game), "wb") as f:
        f.write(blob.replace(data, t.to_bytes()))
    p = UnityI2Plugin()
    inst, mods, units = _scan(p, game)
    p.build(inst, units, mods, GERMAN, "de", {})
    assert _texts(_live(game))[0][-1] == "German"           # the disabled language is not used
    p.build(inst, units, mods, GERMAN, "de", {"language_slot": "Thai"})
    asset = AssetFile(_live(game))
    assert [x.flags for x in parse_table(asset.read(asset.objects[1])).languages] == [0, 0, 1, 0]
    os.remove(_live(game) + BACKUP_SUFFIX)
    now = open(_live(game), "rb").read()
    with pytest.raises(ValueError, match="original file is missing"):
        p.build(inst, units, mods, GERMAN, "de", {})
    assert open(_live(game), "rb").read() == now


def test_build_with_the_real_memory(game, tmp_path):
    p = UnityI2Plugin()
    inst, mods, units = _scan(p, game)
    memory = TranslationMemory(str(tmp_path / "mem.json"), "de")
    for src, dst in GERMAN.t.items():
        memory.set(src, dst, TRANSLATED)
    assert p.build(inst, units, mods, memory, "de", {}).entries == 3
    assert _texts(_live(game))[1]["UI/Start"][2] == "Spiel starten"
