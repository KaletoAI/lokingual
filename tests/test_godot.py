"""Godot 4 plugin: pack, resource and settings formats on synthetic data, the plugin on a made-up game,
and (gated) the real Train45."""
from __future__ import annotations

import os
import shutil
import struct
import zlib

import pytest

from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.plugins.godot import (MARKER, OUTPUT_DIR, OVERRIDE_NAME, GodotPlugin, decode, encode,
                                     is_translatable)
from lokingual.plugins.godot import dialogic
from lokingual.plugins.godot.gdres import (RCB, TranslationTable, TrEntry, generate_tables, hash_key,
                                           read_translation, smaz_decompress, uncompress_rscc, write_optimized)
from lokingual.plugins.godot.keys import KeyMatcher, candidates_from_binary, candidates_from_text
from lokingual.plugins.godot.pck import GodotFormatError, Pck, find_pck_start
from lokingual.plugins.godot.projectsettings import (TRANSLATIONS, is_lokingual_override, override_cfg,
                                                     read_project_binary, translation_paths)


# ------------------------------------------------------------------ builders
def _pck(files: dict[str, bytes], *, version: int = 3, godot=(4, 5, 0), removed=(), res_prefix=False) -> bytes:
    """A Godot pack (format 2 or 3) with ``files``; ``removed`` adds removal entries."""
    data = bytearray()
    offsets = {}
    for name, blob in files.items():
        offsets[name] = len(data)
        data += blob
    directory = bytearray(struct.pack("<I", len(files) + len(removed)))
    for name, blob in [*files.items(), *((r, b"") for r in removed)]:
        path = (("res://" if res_prefix else "") + name).encode()
        path += b"\0" * (-len(path) % 4)
        flags = 2 if name in removed else 0
        directory += struct.pack("<I", len(path)) + path
        directory += struct.pack("<QQ", offsets.get(name, 0), len(blob)) + b"\0" * 16 + struct.pack("<I", flags)
    if version == 3:
        header_len = 4 + 20 + 8 + 8 + 16 * 4
        file_base = header_len
        dir_offset = header_len + len(data)
        head = b"GDPC" + struct.pack("<5I", 3, *godot, 2) + struct.pack("<QQ", file_base, dir_offset) + b"\0" * 64
        return bytes(head + data + directory)
    header_len = 4 + 20 + 8 + 16 * 4
    file_base = header_len + len(directory)
    head = b"GDPC" + struct.pack("<5I", 2, *godot, 2) + struct.pack("<Q", file_base) + b"\0" * 64
    return bytes(head + directory + data)


def _embedded(pck: bytes, pad: int = 2_000) -> bytes:
    return b"MZ" + b"\x90" * pad + pck + struct.pack("<Q", len(pck)) + b"GDPC"


def _mstr(s: str) -> bytes:
    b = s.encode()
    return struct.pack("<I", len(b)) + b + b"\0" * (-len(b) % 4)


def _variant(v) -> bytes:
    if v is None:
        return struct.pack("<I", 0)
    if isinstance(v, bool):
        return struct.pack("<II", 1, int(v))
    if isinstance(v, int):
        return struct.pack("<Ii", 2, v)
    if isinstance(v, str):
        return struct.pack("<I", 4) + _mstr(v)
    if isinstance(v, list):
        return struct.pack("<II", 34, len(v)) + b"".join(_mstr(s) for s in v)
    if isinstance(v, dict):
        return struct.pack("<II", 27, len(v)) + b"".join(_variant(k) + _variant(x) for k, x in v.items())
    raise TypeError(v)


def _project(settings: dict, raw: dict[str, bytes] | None = None) -> bytes:
    items = [(k, _variant(v)) for k, v in settings.items()] + list((raw or {}).items())
    out = b"ECFG" + struct.pack("<I", len(items))
    for k, data in items:
        kb = k.encode()
        out += struct.pack("<I", len(kb)) + kb + struct.pack("<I", len(data)) + data
    return out


def _translation(messages: dict[str, str], locale: str) -> bytes:
    """An OptimizedTranslation (hash-only keys) like Godot's CSV import makes."""
    table = TranslationTable(locale, "plain", [TrEntry(k, 0, -1, v) for k, v in messages.items()],
                             version=(4, 5, 6))
    return write_optimized(table, list(messages.values()), locale)


def _get_message(table: TranslationTable, key: str) -> str | None:
    """Godot's OptimizedTranslation::get_message on a parsed table."""
    ht, bt = table.hash_table, table.bucket_table
    pos = ht[hash_key(0, key) % len(ht)]
    if pos == 0xFFFFFFFF:
        return None
    h = hash_key(bt[pos + 1], key)
    for e in table.entries:
        if e.bucket == pos and e.key_hash == h:
            return e.text
    return None


EN = {
    "Text/1a/text": "Hello there.",
    "Text/1b/text": "You found %d coins!",
    "Choice/1c/text": "Of course.",
    "Choice/1c/disabled_text": "",
    "Character/77/name": "Reina",
    "Character/77/nicknames": "Rei",
    "MENU_START": "Start game",
    "MENU_HIDDEN": "Only in data",
}
KO = {k: (f"KO {v}" if v else "") for k, v in EN.items()}
JP = {k: (f"JP {v}" if v else "") for k, v in EN.items()}
TIMELINE = (
    "join reina left\n"
    "reina (happy): 안녕. #id:1a\n"
    "#reina: commented out #id:1f\n"
    "보물이다 %d. #id:1b\n"
    "- 물론. #id:1c\n"
)
CHARACTER = '{\n&"_translation_id": "77",\n&"display_name": "레이나",\n&"nicknames": ["Reina"]\n}\n'
SCRIPT = 'extends Node\nfunc _ready():\n\t$Label.text = tr("MENU_START")\n'
TR_DIR = "Gameplay/Translation"


def _game_files(extra_settings: dict | None = None) -> dict[str, bytes]:
    paths = [f"res://{TR_DIR}/texts.{loc}.translation" for loc in ("ko", "en", "jp")]
    settings = {"application/config/name": "Tiny Train", "application/config/version": "1.2",
                TRANSLATIONS: paths + ["res://other/thing.po"],
                "dialogic/translation/original_locale": "ko", **(extra_settings or {})}
    return {
        "project.binary": _project(settings),
        f"{TR_DIR}/texts.en.translation": _translation(EN, "en"),
        f"{TR_DIR}/texts.ko.translation": _translation(KO, "ko"),
        f"{TR_DIR}/texts.jp.translation": _translation(JP, "jp"),
        "Dialog/intro.dtl": TIMELINE.encode(),
        "Dialog/reina.dch": CHARACTER.encode(),
        "scenes/menu.gd": SCRIPT.encode(),
        "music/theme.ogg": b"OggS" + b"\0" * 100,
    }


def _make_game(tmp_path, *, embedded: bool = True, files: dict | None = None):
    root = tmp_path / "Tiny Train"
    root.mkdir()
    pck = _pck(files if files is not None else _game_files())
    if embedded:
        (root / "TinyTrain.exe").write_bytes(_embedded(pck, 1024 * 1024))       # executables are >= 1 MB
        (root / "TinyTrain.console.exe").write_bytes(b"MZ" + b"\0" * (1024 * 1024 + 10))
    else:
        (root / "TinyTrain.pck").write_bytes(pck)
    return root


def _scan(plugin, inst, settings=None):
    plugin.begin_scan(inst, settings or {})
    mods = {m.mod_id: m for m in plugin.list_mods(inst, settings or {})}
    return mods, {mid: plugin.extract(inst, m) for mid, m in mods.items()}


def _memory(tmp_path, pairs: dict[str, str]) -> TranslationMemory:
    mem = TranslationMemory(str(tmp_path / "mem.json"), "de")
    for src, dst in pairs.items():
        mem.set(src, dst, TRANSLATED)
    return mem


# ------------------------------------------------------------------ pack
def test_embedded_end_padding_is_found_by_size_field(tmp_path):
    p = tmp_path / "game.exe"
    p.write_bytes(b"MZ" + _embedded(_pck({"a.txt": b"hello"}))[2:])
    assert find_pck_start(str(p)) > 0
    assert Pck.open(str(p)).read("res://a.txt") == b"hello"


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("embedded", [False, True])
def test_pck_versions_and_embedding(tmp_path, version, embedded):
    files = {"project.binary": b"ECFG", "dir/a.txt": b"alpha", "b.bin": bytes(range(7))}
    blob = _pck(files, version=version, res_prefix=version == 2, removed=("gone.txt",))
    p = tmp_path / ("g.exe" if embedded else "g.pck")
    p.write_bytes(_embedded(blob) if embedded else blob)
    pck = Pck.open(str(p))
    assert pck.version == version and pck.godot_version == (4, 5, 0)
    assert set(pck.entries) == set(files)
    assert pck.read("dir/a.txt") == b"alpha"
    assert pck.read("res://b.bin") == bytes(range(7))
    with pytest.raises(KeyError):
        pck.read("gone.txt")


def test_pck_rejects_godot3_damage_and_non_packs(tmp_path):
    p = tmp_path / "g.pck"
    blob = bytearray(_pck({"a": b"x"}))
    blob[4:8] = struct.pack("<I", 1)
    p.write_bytes(bytes(blob))
    with pytest.raises(GodotFormatError, match="Godot 3"):
        Pck.open(str(p))
    p.write_bytes(_pck({"a": b"x" * 100})[:-30])
    with pytest.raises(GodotFormatError):
        Pck.open(str(p))
    p.write_bytes(b"nothing here at all")
    assert find_pck_start(str(p)) is None
    with pytest.raises(GodotFormatError):
        Pck.open(str(p))
    blob = bytearray(_pck({"a": b"x"}))
    blob[20:24] = struct.pack("<I", 1)                        # encrypted directory
    p.write_bytes(bytes(blob))
    with pytest.raises(GodotFormatError, match="encrypted"):
        Pck.open(str(p))


# ------------------------------------------------------------------ resources
def test_smaz_codebook_and_decompression():
    assert len(RCB) == 254 and RCB[0] == b" " and RCB[-1] == b".com"
    assert smaz_decompress(bytes([1, 254, 0x41, 255, 1, 0x61, 0x62])) == b"theAab"
    with pytest.raises(GodotFormatError):
        smaz_decompress(bytes([255, 5, 0x61]))


def test_written_translation_answers_like_godot():
    msgs = {f"KEY_{i}": f"Text {i} äöü" for i in range(300)}
    msgs["EMPTY"] = ""
    table = read_translation(_translation(msgs, "de"))
    assert table.kind == "optimized" and table.locale == "de" and table.version == (4, 5, 6)
    assert len(table.entries) == len(msgs)
    for k, v in msgs.items():
        assert _get_message(table, k) == v
    assert _get_message(table, "NOT_THERE") is None
    assert any(table.bucket_table[i] > 1 for i in set(e.bucket for e in table.entries))   # shared buckets


def test_rewrite_keeps_hash_tables_and_changes_only_texts():
    table = read_translation(_translation(EN, "en"))
    new = [("DE " + e.text) if e.text else "" for e in table.entries]
    out = read_translation(write_optimized(table, new, "en"))
    assert out.hash_table == table.hash_table
    assert [(e.bucket, e.key_hash) for e in out.entries] == [(e.bucket, e.key_hash) for e in table.entries]
    assert [e.text for e in out.entries] == new
    assert _get_message(out, "MENU_START") == "DE Start game"
    with pytest.raises(ValueError):
        write_optimized(table, new[:-1], "en")


@pytest.mark.parametrize("mode", [1, 2, 3])
def test_compressed_resources(mode):
    raw = _translation(EN, "en")
    stream = bytearray(raw[4:])                       # without the RSRC magic …
    # … so the offset of the main resource moves by 4 (offsets count from the start of the stream)
    table_off = raw.index(b"local://1") + len("local://1\0")
    (off,) = struct.unpack_from("<Q", raw, table_off)
    struct.pack_into("<Q", stream, table_off - 4, off - 4)
    stream = bytes(stream)
    block = 4096
    blocks = [stream[i:i + block] for i in range(0, len(stream), block)]
    if mode == 2:
        try:
            from compression import zstd
            comp = [zstd.compress(b) for b in blocks]
        except ImportError:
            zstandard = pytest.importorskip("zstandard")
            comp = [zstandard.ZstdCompressor().compress(b) for b in blocks]
    elif mode == 1:
        comp = [zlib.compress(b) for b in blocks]
    else:
        def gz(b):
            c = zlib.compressobj(wbits=31)
            return c.compress(b) + c.flush()
        comp = [gz(b) for b in blocks]
    data = (b"RSCC" + struct.pack("<III", mode, block, len(stream)) + struct.pack(f"<{len(comp)}I", *map(len, comp))
            + b"".join(comp) + b"RSCC")
    assert uncompress_rscc(data) == stream
    table = read_translation(data)
    assert _get_message(table, "Text/1a/text") == "Hello there."
    bad = data[:4] + struct.pack("<I", 0) + data[8:]
    with pytest.raises(GodotFormatError, match="mode 0"):
        read_translation(bad)


def test_plain_translation_resource_is_read():
    # a binary "Translation" with a messages dictionary
    def s(x):
        b = x.encode() + b"\0"
        return struct.pack("<I", len(b)) + b
    names = ["messages", "locale"]
    head = b"RSRC" + struct.pack("<5I", 0, 0, 4, 2, 5) + s("Translation") + struct.pack("<QIQ", 0, 0, 0) + b"\0" * 44
    head += struct.pack("<I", 2) + b"".join(s(n) for n in names) + struct.pack("<I", 0)
    off = len(head) + 4 + len(s("local://1")) + 8
    head += struct.pack("<I", 1) + s("local://1") + struct.pack("<Q", off)
    body = s("Translation") + struct.pack("<I", 2)
    body += struct.pack("<II", 0, 26) + struct.pack("<I", 2)
    body += struct.pack("<I", 44) + s("A") + struct.pack("<I", 5) + s("Eins")
    body += struct.pack("<I", 5) + s("B") + struct.pack("<I", 5) + s("Zwei")
    body += struct.pack("<II", 1, 5) + s("de")
    table = read_translation(head + body + b"RSRC")
    assert table.kind == "plain" and table.locale == "de"
    assert [(e.key, e.text) for e in table.entries] == [("A", "Eins"), ("B", "Zwei")]
    out = read_translation(write_optimized(table, ["Uno", "Dos"], "es"))
    assert out.locale == "es" and _get_message(out, "B") == "Dos"


def test_generate_tables_rejects_empty_and_is_collision_free():
    with pytest.raises(GodotFormatError):
        generate_tables([])
    keys = [f"k{i}" for i in range(1000)]
    ht, bt, order = generate_tables(keys)
    assert sorted(order) == list(range(1000))
    i = 0
    while i < len(bt):
        size = bt[i]
        hashes = [bt[i + 2 + 4 * k] for k in range(size)]
        assert len(set(hashes)) == size
        i += 2 + 4 * size


# ------------------------------------------------------------------ settings
def test_project_binary_and_override():
    data = _project({"application/config/name": "Tiny", "n": 5, "flag": True,
                     TRANSLATIONS: ["res://a.en.translation", "res://b.ko.translation"],
                     "remaps": {"res://x.png": ["res://x_ko.png:ko"]}},
                    raw={"weird": struct.pack("<I", 17) + b"\0" * 16})
    s = read_project_binary(data)
    assert s["application/config/name"] == "Tiny" and s["n"] == 5 and s["flag"] is True
    assert s["remaps"] == {"res://x.png": ["res://x_ko.png:ko"]}
    assert s["weird"] is None                                  # unknown type: kept as None, not fatal
    assert translation_paths(s) == ["res://a.en.translation", "res://b.ko.translation"]
    assert translation_paths({}) == []
    with pytest.raises(GodotFormatError):
        read_project_binary(b"XXXX")
    text = override_cfg(['C:/Games/My "Game"/x.translation', "res://b.ko.translation", "a\\b"],
                        f"{MARKER} (test).\nSecond line.")
    assert text.startswith(f"; {MARKER} (test).\n; Second line.\n")
    assert 'PackedStringArray("C:/Games/My \\"Game\\"/x.translation", "res://b.ko.translation", "a\\\\b")' in text
    assert is_lokingual_override(text, MARKER)
    assert not is_lokingual_override("[application]\n", MARKER)


# ------------------------------------------------------------------ keys and dialogic
def test_key_recovery_from_candidates():
    table = read_translation(_translation(EN, "en"))
    km = KeyMatcher(table)
    found = km.recover(candidates_from_text(SCRIPT) | {"Text/1a/text", "nonsense", ""})
    assert set(found.values()) == {"MENU_START", "Text/1a/text"}
    assert table.entries[next(i for i, k in found.items() if k == "MENU_START")].text == "Start game"
    assert "MENU_START" in candidates_from_binary(b"\0\0\x05\0\0\0MENU_START\0\x01")
    assert 'a "quoted" text' in candidates_from_text(r'x = "a \"quoted\" text"')


def test_dialogic_timeline_and_character():
    lines = dialogic.parse_timeline("intro", TIMELINE + "\t- 아니오 #id:2a\nmai: hi #id:2B \n")
    assert [(ln.id, ln.event, ln.speaker, ln.line) for ln in lines] == [
        ("1a", "Text", "reina", 2), ("1b", "Text", "", 4), ("1c", "Choice", "", 5),
        ("2a", "Choice", "", 6), ("2B", "Text", "mai", 7)]
    assert lines[2].keys == ("Choice/1c/text", "Choice/1c/disabled_text")
    assert dialogic.character_keys(CHARACTER) == ("77", "레이나")
    assert dialogic.character_keys("{}") is None


def test_printf_codes():
    for s in ["Car %d Bonus x%.1f (%d Tickets)", "100% sure", "%s and %%", "{%d} already", "", "plain"]:
        assert decode(encode(s), s) == s
    assert encode("Car %d x%.1f") == "Car {%d} x{%.1f}"
    assert encode("50% done") == "50% done"
    assert decode("Wagen {%d}", "Car %d") == "Wagen %d"
    assert not is_translatable("{%d}+") and is_translatable("Collect {%d}+ Items")


# ------------------------------------------------------------------ plugin
@pytest.mark.parametrize("embedded", [True, False])
def test_probe_find_and_scan(tmp_path, embedded):
    root = _make_game(tmp_path, embedded=embedded)
    p = GodotPlugin()
    inst = p.probe(str(root))
    assert inst is not None and inst.extra["title"] == "Tiny Train" and inst.version == "1.2"
    assert p.probe(str(tmp_path)) is None
    assert [i.path for i in p.find_installs(str(tmp_path))] == [inst.path]
    assert p.source_languages(inst) == ["en", "jp", "ko"]
    assert p.source_language(inst, {}) == "English"
    assert p.source_language(inst, {"source_language": "jp"}) == "Japanese"
    with pytest.raises(ValueError, match="source_language"):
        p.source_language(inst, {"source_language": "xx"})
    mods, units = _scan(p, inst)
    assert list(mods) == ["texts"] and mods["texts"].name == "Tiny Train – Dialogue (texts)"
    by_key = {u.key: u for u in units["texts"]}
    extra = dict(by_key["Text/1a/text"].extra)
    assert extra.pop("slot") and extra.pop("locale") == "en"
    assert extra == {"timeline": "intro", "line": 2, "speaker": "Reina", "reference": {"Korean": "KO Hello there."}}
    assert by_key["Text/1b/text"].source == "You found {%d} coins!"
    assert by_key["Choice/1c/text"].kind == "choice"
    assert not by_key["Choice/1c/disabled_text"].translatable                 # empty
    assert by_key["Character/77/name"].kind == "name" and by_key["Character/77/name"].translatable
    assert not by_key["Character/77/nicknames"].translatable
    assert by_key["MENU_START"].kind == "text"
    hidden = [u for u in units["texts"] if u.key.startswith("#")]
    assert [u.source for u in hidden] == ["Only in data"]                     # key unknown, still translated
    order = [u.key for u in units["texts"]]
    assert order[:4] == ["Text/1a/text", "Text/1b/text", "Choice/1c/disabled_text", "Choice/1c/text"] or \
        order[:4] == ["Text/1a/text", "Text/1b/text", "Choice/1c/text", "Choice/1c/disabled_text"]
    # another source language
    mods, units = _scan(p, inst, {"source_language": "jp"})
    assert {u.key: u.source for u in units["texts"]}["MENU_START"] == "JP Start game"


def test_not_a_game(tmp_path):
    p = GodotPlugin()
    files = _game_files()
    files["project.binary"] = _project({"application/config/name": "No texts"})
    root = _make_game(tmp_path, files=files)
    assert p.probe(str(root)) is None                    # no translation files: nothing to do
    assert p.probe(str(tmp_path / "missing")) is None
    assert p.probe("") is None


def _build(tmp_path, p, inst, pairs, **kw):
    mods, units = _scan(p, inst)
    return p.build(inst, units, mods, _memory(tmp_path, pairs), "de", {}, **kw)


def test_build_writes_translation_and_override(tmp_path):
    root = _make_game(tmp_path)
    p = GodotPlugin()
    inst = p.probe(str(root))
    res = _build(tmp_path, p, inst, {"Hello there.": "Hallo.", "You found {%d} coins!": "{%d} Münzen gefunden!",
                                     "Only in data": "Nur in Daten", "Reina": "Reina"})
    assert res.entries == 4 and res.mods == [("Tiny Train – Dialogue (texts)", 4)]
    assert any("choose the language English" in w for w in res.warnings)
    assert any("could not be read" in w and "thing.po" in w for w in res.warnings)
    out = root / OUTPUT_DIR / "texts.en.translation"
    table = read_translation(out.read_bytes())
    assert table.locale == "en"
    assert _get_message(table, "Text/1a/text") == "Hallo."
    assert _get_message(table, "Text/1b/text") == "%d Münzen gefunden!"
    assert _get_message(table, "MENU_HIDDEN") == "Nur in Daten"
    assert _get_message(table, "MENU_START") == "Start game"                  # untranslated: original
    assert _get_message(table, "Choice/1c/disabled_text") == ""
    cfg = (root / OVERRIDE_NAME).read_text(encoding="utf-8")
    assert is_lokingual_override(cfg, MARKER)
    ours = str(out).replace("\\", "/")
    wine = f'"Z:{ours}", ' if os.name != "nt" else ""            # a Windows game (.exe) elsewhere: Wine path
    late = ours.replace(".en.translation", ".en.late.translation")
    wine_late = f'"Z:{late}", ' if os.name != "nt" else ""
    # ours, the game's file, a late copy of ours (Godot: first hit for "en", last hit for "en_US")
    assert (f'PackedStringArray("res://{TR_DIR}/texts.ko.translation", "{ours}", {wine}'
            f'"lokingual/texts.en.translation", "res://{TR_DIR}/texts.en.translation", "{late}", {wine_late}'
            f'"lokingual/texts.en.late.translation", '
            f'"res://{TR_DIR}/texts.jp.translation", "res://other/thing.po")') in cfg
    assert (root / OUTPUT_DIR / "texts.en.late.translation").read_bytes() == out.read_bytes()
    assert (root / OUTPUT_DIR / "README.txt").read_text(encoding="utf-8").startswith(MARKER)
    # the game's pack is unchanged
    assert Pck.open(str(root / "TinyTrain.exe")).read(f"{TR_DIR}/texts.en.translation") == \
        _game_files()[f"{TR_DIR}/texts.en.translation"]


def test_rebuild_backup_stale_files_and_refusals(tmp_path):
    root = _make_game(tmp_path)
    p = GodotPlugin()
    inst = p.probe(str(root))
    _build(tmp_path, p, inst, {"Hello there.": "Hallo."})
    (root / OUTPUT_DIR / "old.en.translation").write_bytes(b"RSRC")
    res = _build(tmp_path, p, inst, {"Hello there.": "Servus."}, backup_dir=str(tmp_path / "bk"))
    assert res.backup_path and os.path.isfile(res.backup_path)
    assert not (root / OUTPUT_DIR / "old.en.translation").exists()
    table = read_translation((root / OUTPUT_DIR / "texts.en.translation").read_bytes())
    assert _get_message(table, "Text/1a/text") == "Servus."
    mods, units = _scan(p, inst)
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError, match="Nothing is translated"):
        p.build(inst, units, mods, _memory(tmp_path / "empty", {}), "de", {})
    with pytest.raises(ValueError, match="language"):
        p.build(inst, units, mods, _memory(tmp_path, {}), "xx", {})
    # a foreign override.cfg or folder is never touched
    (root / OVERRIDE_NAME).write_text("[application]\nconfig/name=\"Mod\"\n", encoding="utf-8")
    with pytest.raises(ValueError, match="already has an override.cfg"):
        _build(tmp_path, p, inst, {"Hello there.": "Hallo."})
    assert (root / OVERRIDE_NAME).read_text(encoding="utf-8").startswith("[application]")
    (root / OVERRIDE_NAME).unlink()
    (root / OUTPUT_DIR / "README.txt").write_text("someone else's\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not made by Lokingual"):
        _build(tmp_path, p, inst, {"Hello there.": "Hallo."})


def test_rescan_after_game_update(tmp_path):
    root = _make_game(tmp_path, embedded=False)
    p = GodotPlugin()
    inst = p.probe(str(root))
    _mods, units = _scan(p, inst)
    assert "Text/1a/text" in {u.key for u in units["texts"]}
    files = _game_files()
    files[f"{TR_DIR}/texts.en.translation"] = _translation({**EN, "Text/1a/text": "Hi again."}, "en")
    pck = root / "TinyTrain.pck"
    pck.write_bytes(_pck(files))
    st = os.stat(pck)
    os.utime(pck, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    _mods, units = _scan(p, inst)
    assert {u.key: u.source for u in units["texts"]}["Text/1a/text"] == "Hi again."


# ------------------------------------------------------------------ the real game (read only)
def _train45() -> str:
    game = os.environ.get("LOKINGUAL_TRAIN45")
    if not game:
        pytest.skip("set LOKINGUAL_TRAIN45 to the Train45 game folder")
    return game


def test_real_train45_scan():
    game = _train45()
    p = GodotPlugin()
    inst = p.probe(game)
    assert inst is not None and inst.extra["title"] == "Train45"
    assert p.source_languages(inst) == ["en", "cn", "jp", "ko", "zh"]      # default first
    mods, units = _scan(p, inst)
    assert set(mods) == {"ui_text_translations", "dialogic_character_translations",
                         "dialogic_timeline_translations", "undialogue_voice_list"}
    dlg = {u.key: u for u in units["dialogic_timeline_translations"]}
    assert len(dlg) == 7729
    assert sum(1 for k in dlg if k.startswith(("Text/", "Choice/"))) > 7600
    first = dlg["Text/12db/text"]
    assert first.source.startswith("This train stops at all stations.")
    assert first.extra["reference"]["Korean"].startswith("이 열차는")
    ui = {u.key: u for u in units["ui_text_translations"]}
    assert ui["MAIN_OPTION"].source == "Settings"
    assert sum(1 for k in ui if not k.startswith("#")) >= 500
    voice = units["undialogue_voice_list"]
    assert all(not u.key.startswith("#") for u in voice)


def test_real_train45_build_into_a_copy(tmp_path):
    game = _train45()
    exe = os.path.join(game, "Train45.exe")
    copy = tmp_path / "Train45"
    copy.mkdir()
    os.symlink(exe, copy / "Train45.exe")                 # the copy only reads the game's pack
    p = GodotPlugin()
    inst = p.probe(str(copy))
    mods, units = _scan(p, inst)
    pairs = {u.source: "DE " + u.source for us in units.values() for u in us[:50] if u.translatable}
    res = p.build(inst, units, mods, _memory(tmp_path, pairs), "de", {})
    assert res.entries >= len(pairs)
    for name in os.listdir(copy / OUTPUT_DIR):
        if name.endswith(".translation"):
            table = read_translation((copy / OUTPUT_DIR / name).read_bytes())
            assert table.locale == "en"
    timeline = read_translation((copy / OUTPUT_DIR / "dialogic_timeline_translations.en.translation").read_bytes())
    assert sum(e.text.startswith("DE ") for e in timeline.entries) >= 1
    assert not os.path.exists(os.path.join(game, OVERRIDE_NAME))
    assert not os.path.exists(os.path.join(game, OUTPUT_DIR))
    shutil.rmtree(copy / OUTPUT_DIR)


def test_default_source_without_english(tmp_path):
    files = _game_files({TRANSLATIONS: [f"res://{TR_DIR}/texts.ko.translation", f"res://{TR_DIR}/texts.jp.translation",
                                        f"res://{TR_DIR}/extra.jp.translation"]})
    files[f"{TR_DIR}/extra.jp.translation"] = _translation({"X": "JP x"}, "jp")
    del files[f"{TR_DIR}/texts.en.translation"]
    root = _make_game(tmp_path, files=files)
    p = GodotPlugin()
    inst = p.probe(str(root))
    assert p.source_languages(inst) == ["jp", "ko"]                  # most texts first
    assert p.source_language(inst, {}) == "Japanese"
    mods, _units = _scan(p, inst)
    assert set(mods) == {"texts", "extra"}
    assert set(_scan(p, inst, {"source_language": "ko"})[0]) == {"texts"}


# ------------------------------------------------------------------ review fixes
def _pe_with_pck_section(pck: bytes, trailing: bytes = b"") -> bytes:
    """A minimal PE file whose section "pck" holds the pack, with data after it (a signature)."""
    pe_off, sec_off = 0x80, 0x200
    head = bytearray(sec_off)
    head[:2] = b"MZ"
    struct.pack_into("<I", head, 0x3C, pe_off)
    head[pe_off:pe_off + 4] = b"PE\0\0"
    struct.pack_into("<H", head, pe_off + 6, 1)            # one section
    struct.pack_into("<H", head, pe_off + 20, 0)           # no optional header
    sec = pe_off + 24
    head[sec:sec + 8] = b"pck\0\0\0\0\0"
    struct.pack_into("<I", head, sec + 20, sec_off)        # PointerToRawData
    return bytes(head) + pck + b"\0" * (1024 * 1024) + trailing


def _elf_with_pck_section(pck: bytes) -> bytes:
    names = b"\0.shstrtab\0pck\0"
    data_off = 64
    strtab_off = data_off + len(pck)
    shoff = strtab_off + len(names)
    shoff += -shoff % 8
    head = bytearray(64)
    head[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<Q", head, 0x28, shoff)
    struct.pack_into("<HHH", head, 0x3A, 64, 3, 1)
    body = bytes(head) + pck + names + b"\0" * (shoff - strtab_off - len(names))
    shdrs = bytearray(64 * 3)
    struct.pack_into("<I", shdrs, 64 * 1, 1)                       # .shstrtab
    struct.pack_into("<QQ", shdrs, 64 * 1 + 0x18, strtab_off, len(names))
    struct.pack_into("<I", shdrs, 64 * 2, 11)                      # pck
    struct.pack_into("<QQ", shdrs, 64 * 2 + 0x18, data_off, len(pck))
    return body + bytes(shdrs) + b"\0" * (1024 * 1024)


@pytest.mark.parametrize("kind", ["pe", "elf"])
def test_pack_in_executable_section(tmp_path, kind):
    blob = _pck(_game_files())
    root = tmp_path / "Game"
    root.mkdir()
    exe = root / ("Game.exe" if kind == "pe" else "Game.x86_64")
    exe.write_bytes(_pe_with_pck_section(blob, b"SIGNATURE" * 50) if kind == "pe" else _elf_with_pck_section(blob))
    assert find_pck_start(str(exe)) in (0x200, 64)
    inst = GodotPlugin().probe(str(root))
    assert inst is not None and inst.extra["title"] == "Tiny Train"


def test_main_pack_wins_over_dlc_packs(tmp_path):
    root = _make_game(tmp_path)                                    # pack embedded in TinyTrain.exe
    (root / "Addon_dlc.pck").write_bytes(_pck({"dlc/a.txt": b"x"}))
    (root / "A_first.pck").write_bytes(_pck(_game_files({"application/config/name": "Wrong"})))
    inst = GodotPlugin().probe(str(root))
    assert inst is not None and inst.extra["title"] == "Tiny Train"
    (tmp_path / "sep").mkdir()
    root2 = _make_game(tmp_path / "sep", embedded=False)           # TinyTrain.pck next to TinyTrain.exe
    (root2 / "TinyTrain.exe").write_bytes(b"MZ" + b"\0" * (1024 * 1024))
    (root2 / "Aaa.pck").write_bytes(_pck(_game_files({"application/config/name": "Wrong"})))
    assert GodotPlugin().probe(str(root2)).extra["title"] == "Tiny Train"


def test_compressed_resource_with_exact_block_multiple():
    stream = b"x" * 8192                                           # Godot writes a third, empty block
    blocks = [stream[:4096], stream[4096:], b""]
    comp = [zlib.compress(b) for b in blocks]
    data = (b"RSCC" + struct.pack("<III", 1, 4096, len(stream)) + struct.pack("<3I", *map(len, comp))
            + b"".join(comp) + b"RSCC")
    assert uncompress_rscc(data) == stream


def _resource(props_blob: bytes, n_props: int, names: list[str], flags: int = 0, script_class: str = "",
              rtype: str = "OptimizedTranslation") -> bytes:
    def s(x):
        b = x.encode() + b"\0"
        return struct.pack("<I", len(b)) + b
    head = b"RSRC" + struct.pack("<5I", 0, 0, 4, 5, 6) + s(rtype) + struct.pack("<QIQ", 0, flags, 0)
    if flags & 8:
        head += s(script_class)
    head += b"\0" * 44 + struct.pack("<I", len(names)) + b"".join(s(n) for n in names) + struct.pack("<I", 0)
    off = len(head) + 4 + len(s("local://1")) + 8
    head += struct.pack("<I", 1) + s("local://1") + struct.pack("<Q", off)
    return head + s(rtype) + struct.pack("<I", n_props) + props_blob + b"RSRC"


def test_resource_flags_double_and_script_class():
    from lokingual.plugins.godot.gdres import load_resource
    blob = struct.pack("<II", 0, 4) + struct.pack("<d", 1.25)
    _t, props, _v = load_resource(_resource(blob, 1, ["x"], flags=4))
    assert props == {"x": 1.25}
    _t, props, _v = load_resource(_resource(struct.pack("<II", 0, 2) + struct.pack("<I", 1), 1, ["y"],
                                            flags=8, script_class="MyClass"))
    assert props == {"y": True}


def test_damaged_resources_raise_only_format_errors():
    bad_types = [
        struct.pack("<II", 0, 30) + struct.pack("<I", 1) + struct.pack("<I", 5) + struct.pack("<I", 2) + b"a\0",
        struct.pack("<II", 0, 26) + struct.pack("<I", 1) + struct.pack("<II", 30, 0) + struct.pack("<I", 1),
        struct.pack("<II", 0, 30) + struct.pack("<I", 1) * 1 + struct.pack("<I", 30) * 3000,
    ]
    for blob in bad_types:
        with pytest.raises(GodotFormatError):
            read_translation(_resource(blob, 1, ["hash_table"]))
    with pytest.raises(GodotFormatError):
        read_translation(_resource(b"", 0, [], rtype="TranslationPO"))
    deep = _project({}, raw={"deep": struct.pack("<II", 28, 1) * 3000})
    assert read_project_binary(deep)["deep"] is None


def test_non_ascii_keys_use_the_hash_of_the_engine_version():
    msgs = {"Ünïcode key": "Wert", "普通": "Text", "ascii": "x"}
    for version, signed in (((4, 5, 6), False), ((4, 3, 5), True)):
        table = TranslationTable("en", "plain", [TrEntry(k, 0, -1, v) for k, v in msgs.items()], version=version)
        out = read_translation(write_optimized(table, list(msgs.values()), "en"))
        assert out.version == version
        km = KeyMatcher(out)
        assert {k: out.entries[km.match(k)].text for k in msgs} == msgs
        assert (hash_key(0, "Ünïcode key", signed) % len(out.hash_table)
                == next(i for i, p in enumerate(out.hash_table) if p == out.entries[km.match("Ünïcode key")].bucket))
    assert hash_key(0, "a") == hash_key(0, "a", True)
    assert hash_key(0, "ä") != hash_key(0, "ä", True)


def test_build_after_source_change_asks_for_a_scan(tmp_path):
    root = _make_game(tmp_path)
    p = GodotPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    mem = _memory(tmp_path, {"Hello there.": "Hallo."})
    with pytest.raises(ValueError, match="Scan again"):
        p.build(inst, units, mods, mem, "de", {"source_language": "ko"})
    for u in units["texts"]:                                       # units of an older scan: no locale
        u.extra.pop("locale")
    with pytest.raises(ValueError, match="Scan again"):
        p.build(inst, units, mods, mem, "de", {"source_language": "ko"})
    res = p.build(inst, units, mods, mem, "de", {})
    assert res.entries == 1


def test_build_keeps_working_when_key_recovery_changes(tmp_path):
    root = _make_game(tmp_path)
    p = GodotPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    for u in units["texts"]:
        u.key = "renamed:" + u.key                                 # e.g. a better key finder after an update
    res = p.build(inst, units, mods, _memory(tmp_path, {"Hello there.": "Hallo."}), "de", {})
    table = read_translation((root / OUTPUT_DIR / "texts.en.translation").read_bytes())
    assert res.entries == 1 and _get_message(table, "Text/1a/text") == "Hallo."


def test_output_names_differing_only_in_case(tmp_path):
    files = _game_files({TRANSLATIONS: ["res://a/Texts.en.translation", "res://b/texts.en.translation"]})
    files["a/Texts.en.translation"] = _translation({"A": "Alpha"}, "en")
    files["b/texts.en.translation"] = _translation({"B": "Beta"}, "en")
    root = _make_game(tmp_path, files=files)
    p = GodotPlugin()
    inst = p.probe(str(root))
    _build(tmp_path, p, inst, {"Alpha": "Alfa", "Beta": "Beeta"})
    names = sorted(os.listdir(root / OUTPUT_DIR))
    assert len({n.casefold() for n in names}) == len(names) == 5            # two tables, their copies, README


def test_game_that_disables_override_cfg(tmp_path):
    root = _make_game(tmp_path, files=_game_files({"application/config/disable_project_settings_override": True}))
    p = GodotPlugin()
    inst = p.probe(str(root))
    with pytest.raises(ValueError, match="ignores override.cfg"):
        _build(tmp_path, p, inst, {"Hello there.": "Hallo."})
    assert not (root / OVERRIDE_NAME).exists() and not (root / OUTPUT_DIR).exists()


def test_paths_for_a_linux_game(tmp_path):
    root = _make_game(tmp_path, embedded=False)                    # TinyTrain.pck, no .exe
    for f in root.iterdir():
        if f.suffix == ".exe":
            f.unlink()
    p = GodotPlugin()
    inst = p.probe(str(root))
    _build(tmp_path, p, inst, {"Hello there.": "Hallo."})
    cfg = (root / OVERRIDE_NAME).read_text(encoding="utf-8")
    assert '"Z:' not in cfg and '"lokingual/texts.en.translation"' in cfg


def test_plain_source_is_hashed_for_the_engine_of_the_game():
    table = TranslationTable("en", "plain", [TrEntry("Größe", 0, -1, "Size")], version=(4, 3, 5))
    out = read_translation(write_optimized(table, ["Größe!"], "en", signed=False))     # 4.5 engine
    pos = out.hash_table[hash_key(0, "Größe") % len(out.hash_table)]
    assert pos == out.entries[0].bucket
    assert out.entries[0].key_hash == hash_key(out.bucket_table[pos + 1], "Größe")


def test_elf_with_offsets_out_of_range_falls_back_to_the_trailer(tmp_path):
    blob = _pck({"project.binary": b"ECFG"})
    for field, value in ((0x28, 1 << 63), (0x28, (1 << 64) - 1)):
        head = bytearray(64)
        head[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<Q", head, field, value)
        struct.pack_into("<HHH", head, 0x3A, 64, 3, 1)
        exe = tmp_path / "g.x86_64"
        exe.write_bytes(bytes(head) + b"\0" * 100 + blob + struct.pack("<Q", len(blob)) + b"GDPC")
        assert find_pck_start(str(exe)) == 164
    head = bytearray(64)
    head[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<HHH", head, 0x3A, 4096, 4096, 1)                # would read a 16 MB table
    exe.write_bytes(bytes(head) + blob + struct.pack("<Q", len(blob)) + b"GDPC")
    assert find_pck_start(str(exe)) == 64


# ------------------------------------------------------------------ defect regressions
def test_locale_validation_and_build_blocks_path_traversal(tmp_path, monkeypatch):
    import lokingual.plugins.godot as godot_mod
    from lokingual.plugins.godot.gdres import _LOCALE_RE

    bad_locale = "x/../../../escaped"
    for loc in (bad_locale, "../escaped", r"en\..\x", "", "en bad", "en.de", "a" * 33, "en\n"):
        with pytest.raises(GodotFormatError, match="locale"):
            read_translation(_translation({"A": "Alpha"}, loc))
    # non-string locale property in RSRC
    with pytest.raises(GodotFormatError, match="locale"):
        read_translation(_resource(struct.pack("<III", 0, 3, 7), 1, ["locale"], rtype="Translation"))
    for ok_loc in ("en", "pt_BR", "pt-br", "sr@latin", "a" * 32):
        assert read_translation(_translation({"A": "Alpha"}, ok_loc)).locale == ok_loc
    # omitted locale still defaults to "en"
    empty_dict = struct.pack("<III", 0, 26, 0)
    assert read_translation(_resource(empty_dict, 1, ["messages"], rtype="Translation")).locale == "en"

    # Pack with two files sharing a base name and a traversal locale: rejected by read_translation
    files = {
        "project.binary": _project({
            "application/config/name": "Traversal",
            TRANSLATIONS: ["res://a/texts.translation", "res://b/texts.translation"],
        }),
        "a/texts.translation": _translation({"A": "Alpha"}, bad_locale),
        "b/texts.translation": _translation({"B": "Beta"}, bad_locale),
    }
    root = _make_game(tmp_path, embedded=False, files=files)
    p = GodotPlugin()
    inst = godot_mod.GameInstall("godot", str(root))
    with pytest.raises(ValueError, match="no translation files"):
        _scan(p, inst)

    # Defence in depth in build(): even if _GameData had such a locale on two same-basename groups,
    # build refuses before creating out_dir or writing anything outside the game folder.
    monkeypatch.setattr("lokingual.plugins.godot.gdres._LOCALE_RE",
                        type("AllowAll", (), {"fullmatch": staticmethod(lambda _s: True)})())
    p2 = GodotPlugin()
    mods, units = _scan(p2, inst)
    assert len(mods) == 2
    monkeypatch.setattr("lokingual.plugins.godot.gdres._LOCALE_RE", _LOCALE_RE)
    mem = _memory(tmp_path, {"Alpha": "Alfa", "Beta": "Beeta"})
    with pytest.raises(ValueError, match="Refusing to write outside"):
        p2.build(inst, units, mods, mem, "de", {})
    assert not (tmp_path / "escaped.translation").exists()
    assert not (tmp_path / "escaped.late.translation").exists()
    assert not (root / OUTPUT_DIR).exists()
    assert not (root / OVERRIDE_NAME).exists()

    # Symlinked output file pointing outside out_dir is also refused before writing
    (tmp_path / "normal").mkdir()
    ok_root = _make_game(tmp_path / "normal", embedded=False)
    p3 = GodotPlugin()
    ok_inst = p3.probe(str(ok_root))
    _build(tmp_path / "normal", p3, ok_inst, {"Hello there.": "Hallo."})
    outside_target = tmp_path / "outside_victim.translation"
    (ok_root / OUTPUT_DIR / "texts.en.translation").unlink()
    os.symlink(str(outside_target), str(ok_root / OUTPUT_DIR / "texts.en.translation"))
    ok_mods, ok_units = _scan(p3, ok_inst)
    with pytest.raises(ValueError, match="Refusing to write outside"):
        p3.build(ok_inst, ok_units, ok_mods, _memory(tmp_path / "normal", {"Hello there.": "Servus."}), "de", {})
    assert not outside_target.exists()


def test_lazy_key_recovery_and_pack_cache(tmp_path, monkeypatch):
    import lokingual.plugins.godot as godot_mod

    # Game where en & ko share keys/hash_table, while jp has an extra key (different hash_table)
    jp_extra = {**JP, "MENU_EXTRA": "JP Extra"}
    files = _game_files()
    files[f"{TR_DIR}/texts.jp.translation"] = _translation(jp_extra, "jp")
    files["scenes/menu.gd"] = (SCRIPT + '\t$Other.text = tr("MENU_EXTRA")\n').encode()
    root = _make_game(tmp_path, embedded=False, files=files)

    p = GodotPlugin()
    inst = p.probe(str(root))
    assert inst is not None

    recover_calls = []
    real_recover = KeyMatcher.recover

    def counting_recover(self, candidates):
        recover_calls.append(self)
        return real_recover(self, candidates)

    collect_calls = []
    real_collect = godot_mod._collect_candidates

    def counting_collect(pck_path):
        collect_calls.append(pck_path)
        return real_collect(pck_path)

    monkeypatch.setattr(KeyMatcher, "recover", counting_recover)
    monkeypatch.setattr(godot_mod, "_collect_candidates", counting_collect)

    # _game() alone does not collect generic candidates or run KeyMatcher
    data = p._game(inst)
    assert data.keys == {}
    assert len(recover_calls) == 0 and len(collect_calls) == 0

    # A second _game() call hits cache without opening or probing the pack
    monkeypatch.setattr(godot_mod.Pck, "open",
                        classmethod(lambda cls, path: (_ for _ in ()).throw(AssertionError("Pck.open called"))))
    monkeypatch.setattr(godot_mod, "find_pck_start",
                        lambda path: (_ for _ in ()).throw(AssertionError("find_pck_start called")))
    assert p._game(inst) is data
    assert p.source_languages(inst) == ["en", "jp", "ko"]
    monkeypatch.undo()

    # Re-apply counters for scan assertions
    monkeypatch.setattr(KeyMatcher, "recover", counting_recover)
    monkeypatch.setattr(godot_mod, "_collect_candidates", counting_collect)

    # Scanning source locale "en": matcher runs ONLY ONCE (not for ko or jp), candidates collected once
    _mods_en, units_en = _scan(p, inst)
    assert len(recover_calls) == 1
    assert len(collect_calls) == 1
    en_keys = [u.key for u in units_en["texts"]]
    assert "Text/1a/text" in en_keys and "MENU_START" in en_keys and "Character/77/name" in en_keys
    assert any(k.startswith("#") for k in en_keys)
    # Big candidate set is not kept on _GameData
    assert not hasattr(data, "generic") and not hasattr(data, "candidates")

    # "ko" has identical hash_table to "en": already cached, zero extra matcher or candidate runs
    _mods_ko, units_ko = _scan(p, inst, {"source_language": "ko"})
    assert len(recover_calls) == 1
    assert len(collect_calls) == 1
    assert [u.key for u in units_ko["texts"]] == en_keys

    # "jp" has a different hash_table: recollects candidates and recovers MENU_EXTRA as before
    _mods_jp, units_jp = _scan(p, inst, {"source_language": "jp"})
    assert len(recover_calls) == 2
    assert len(collect_calls) == 2
    jp_keys = {u.key for u in units_jp["texts"]}
    assert "MENU_EXTRA" in jp_keys and set(en_keys).issubset(jp_keys)

    # Plain-only game never collects generic candidates or runs KeyMatcher
    def s(x):
        b = x.encode() + b"\0"
        return struct.pack("<I", len(b)) + b
    plain_dict = (struct.pack("<II", 0, 26) + struct.pack("<I", 1)
                  + struct.pack("<I", 5) + s("MENU_START") + struct.pack("<I", 5) + s("Start"))
    plain_res = _resource(plain_dict, 1, ["messages"], rtype="Translation")
    (tmp_path / "plain").mkdir()
    plain_root = _make_game(tmp_path / "plain", embedded=False, files={
        "project.binary": _project({"application/config/name": "Plain",
                                    TRANSLATIONS: ["res://texts.en.translation"]}),
        "texts.en.translation": plain_res,
        "scenes/menu.gd": SCRIPT.encode(),
    })
    recover_calls.clear()
    collect_calls.clear()
    p_plain = GodotPlugin()
    inst_plain = p_plain.probe(str(plain_root))
    _m, plain_units = _scan(p_plain, inst_plain)
    assert [(u.key, u.source) for u in plain_units["texts"]] == [("MENU_START", "Start")]
    assert len(recover_calls) == 0 and len(collect_calls) == 0


def _compress_block(mode: int, raw: bytes) -> bytes:
    if mode == 1:
        return zlib.compress(raw)
    if mode == 3:
        c = zlib.compressobj(wbits=31)
        return c.compress(raw) + c.flush()
    try:
        from compression import zstd
        return zstd.compress(raw)
    except ImportError:
        zstandard = pytest.importorskip("zstandard")
        return zstandard.ZstdCompressor().compress(raw)


@pytest.mark.parametrize("mode", [1, 2, 3])
def test_uncompress_rscc_rejects_bombs_oversized_totals_and_truncated_streams(mode):
    from lokingual.plugins.godot.gdres import _MAX_ITEMS

    # Small bomb: 256 KB of zeros inside a block declared with block_size = 4096
    bomb_block = _compress_block(mode, b"\0" * (256 * 1024))
    bomb = b"RSCC" + struct.pack("<IIII", mode, 4096, 4096, len(bomb_block)) + bomb_block
    with pytest.raises(GodotFormatError):
        uncompress_rscc(bomb)

    # Multi-block sum exceeding declared total (each block <= block_size, sum > total)
    b4k = _compress_block(mode, b"A" * 4096)
    over_total = (b"RSCC" + struct.pack("<III", mode, 4096, 5000)
                  + struct.pack("<2I", len(b4k), len(b4k)) + b4k + b4k)
    with pytest.raises(GodotFormatError):
        uncompress_rscc(over_total)

    # Header total exceeding _MAX_ITEMS
    huge_total = b"RSCC" + struct.pack("<IIII", mode, _MAX_ITEMS + 10, _MAX_ITEMS + 1, 0)
    with pytest.raises(GodotFormatError):
        uncompress_rscc(huge_total)

    # Header compressed sizes sum exceeding _MAX_ITEMS
    huge_sum = b"RSCC" + struct.pack("<IIIII", mode, 4096, 4096, _MAX_ITEMS, 10)
    with pytest.raises(GodotFormatError):
        uncompress_rscc(huge_sum)

    # Truncated compressed stream (header block size matches truncated byte length) stays an error
    valid_comp = _compress_block(mode, b"hello world" * 20)
    for cut in (1, 2, 5, len(valid_comp) // 2):
        if cut < len(valid_comp):
            trunc = valid_comp[:-cut]
            rscc = b"RSCC" + struct.pack("<IIII", mode, 4096, 11 * 20, len(trunc)) + trunc
            with pytest.raises(GodotFormatError):
                uncompress_rscc(rscc)


def test_plain_translation_non_string_keys_and_duplicate_key_rejection():
    def s(x):
        b = x.encode() + b"\0"
        return struct.pack("<I", len(b)) + b

    # Dictionary with int key 1 (type 3), String key "1" (type 5), and StringName key "two" (type 44)
    props_blob = (
        struct.pack("<II", 0, 26) + struct.pack("<I", 3)
        + struct.pack("<Ii", 3, 1) + struct.pack("<I", 5) + s("int one")
        + struct.pack("<I", 5) + s("1") + struct.pack("<I", 5) + s("str one")
        + struct.pack("<I", 44) + s("two") + struct.pack("<I", 5) + s("zwei")
    )
    table = read_translation(_resource(props_blob, 1, ["messages"], rtype="Translation"))
    assert [(e.key, e.text) for e in table.entries] == [("1", "str one"), ("two", "zwei")]
    rebuilt = read_translation(write_optimized(table, ["Eins", "Zwei"], "de"))
    assert _get_message(rebuilt, "1") == "Eins"
    assert _get_message(rebuilt, "two") == "Zwei"

    with pytest.raises(GodotFormatError, match="duplicate"):
        generate_tables(["1", "1"])
    with pytest.raises(GodotFormatError, match="duplicate"):
        generate_tables(["a", "b", "a"])


def test_build_warning_and_docs_mention_moving_or_updating(tmp_path):
    root = _make_game(tmp_path)
    p = GodotPlugin()
    inst = p.probe(str(root))
    res = _build(tmp_path, p, inst, {"Hello there.": "Hallo."})
    assert any("Build again after moving or updating the game." in w for w in res.warnings)
    games_md = (os.path.join(os.path.dirname(os.path.dirname(__file__)), "docs", "GAMES.md"))
    with open(games_md, encoding="utf-8") as f:
        assert "Build again after moving or updating the game." in f.read()
