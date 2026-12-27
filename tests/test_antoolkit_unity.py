"""Tests for ANToolkit fixed-language mode: Unity type-tree reader, item subclass detection,
template builder, #US menu renaming, isolated plugin scan/build, and Neon Nights integration."""
from __future__ import annotations

import json
import os
import shutil
import struct
import time
import types

import pytest

from lokingual.core.fsutil import atomic_write_bytes as real_atomic_write_bytes
from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.plugins import antoolkit
from lokingual.plugins.antoolkit import (
    FIXED_OUTPUT_NAME,
    HISTORY_FIX_BACKUP,
    LANGUAGE_NAMES,
    LANGUAGES,
    MARKER,
    OUTPUT_NAME,
    ANToolkitPlugin,
    menuname,
    unityassets,
)
from lokingual.plugins.renpy import isolate


def _n(m_type: str, m_name: str, m_level: int, m_meta_flag: int = 0) -> dict:
    return {"m_Type": m_type, "m_Name": m_name, "m_Level": m_level, "m_MetaFlag": m_meta_flag}


def _str_nodes(name: str, level: int, flag: int = 0) -> list[dict]:
    return [
        _n("string", name, level, flag),
        _n("Array", "Array", level + 1, 0x4000),
        _n("int", "size", level + 2),
        _n("char", "data", level + 2),
    ]


def _ustr(s: str) -> bytes:
    raw = s.encode("utf-8")
    pad = (4 - (len(raw) & 3)) & 3
    return struct.pack("<i", len(raw)) + raw + (b"\x00" * pad)


def _tok(n: int, table: int) -> bytes:
    return n.to_bytes(3, "little") + bytes([table])


HISTORY_IL = (
    b"\x28" + _tok(1, 0x0A) + b"\x2C\x34"
    + b"\x03\x7B" + _tok(2, 4) + b"\x7B" + _tok(3, 4) + b"\x7B" + _tok(4, 4)
    + b"\x03\x7B" + _tok(2, 4) + b"\x7B" + _tok(5, 4)
    + b"\x03\x7B" + _tok(6, 4)
    + b"\x28" + _tok(7, 0x06) + b"\x0C"
    + b"\x08\x28" + _tok(8, 0x0A) + b"\x2C\x03\x06\x2B\x01\x08\x0A"
)


# ------------------------------------------------------------------ type-tree reader & item trees
def test_reader_string_alignment():
    flat = [
        _n("TestObj", "Base", 0),
        *_str_nodes("s0", 1),
        *_str_nodes("s1", 1),
        *_str_nodes("s2", 1),
        *_str_nodes("s3", 1),
        *_str_nodes("s4", 1),
        *_str_nodes("s5", 1),
        _n("int", "tail", 1),
    ]
    tree = unityassets.build_tree(flat)
    raw = (
        _ustr("")
        + _ustr("a")
        + _ustr("ab")
        + _ustr("abc")
        + _ustr("abcd")
        + _ustr("abcde")
        + struct.pack("<i", 42)
    )
    assert unityassets.read_object(tree, raw) == {
        "s0": "",
        "s1": "a",
        "s2": "ab",
        "s3": "abc",
        "s4": "abcd",
        "s5": "abcde",
        "tail": 42,
    }


def test_reader_list_of_strings_described_as_string():
    flat = [
        _n("TaskLike", "Base", 0),
        _n("string", "AliasIDs", 1),
        _n("Array", "Array", 2, 0x4000),
        _n("int", "size", 3),
        *_str_nodes("data", 3),
        _n("int", "After", 1),
    ]
    raw = struct.pack("<i", 3) + _ustr("alpha") + _ustr("be") + _ustr("gamma!") + struct.pack("<i", 99)
    parsed = unityassets.read_object(unityassets.build_tree(flat), raw)
    assert parsed == {"AliasIDs": ["alpha", "be", "gamma!"], "After": 99}


def test_reader_nested_arrays_aligned_uint8_and_pptr():
    flat = [
        _n("Complex", "Base", 0),
        _n("UInt8", "flagAligned", 1, 0x4000),
        _n("UInt8", "b1", 1, 0),
        _n("UInt8", "b2", 1, 0x4000),
        _n("PPtr<$NewTask>", "startTask", 1),
        _n("int", "m_FileID", 2),
        _n("SInt64", "m_PathID", 2),
        _n("vector", "rows", 1),
        _n("Array", "Array", 2, 0x4000),
        _n("int", "size", 3),
        _n("Row", "data", 3),
        *_str_nodes("label", 4),
        _n("vector", "nums", 4),
        _n("Array", "Array", 5, 0x4000),
        _n("int", "size", 6),
        _n("SInt16", "data", 6),
    ]
    row0 = _ustr("first") + struct.pack("<i3h2x", 3, 10, 20, 30)
    row1 = _ustr("second") + struct.pack("<i2h", 2, -5, 7)
    raw = (
        struct.pack("<B3x", 1)
        + struct.pack("<BB2x", 2, 3)
        + struct.pack("<iq", 4, -3777503652685613220)
        + struct.pack("<i", 2)
        + row0
        + row1
    )
    parsed = unityassets.read_object(unityassets.build_tree(flat), raw)
    assert parsed == {
        "flagAligned": 1,
        "b1": 2,
        "b2": 3,
        "startTask": {"m_FileID": 4, "m_PathID": -3777503652685613220},
        "rows": [
            {"label": "first", "nums": [10, 20, 30]},
            {"label": "second", "nums": [-5, 7]},
        ],
    }


def test_reader_exact_length_and_bounds():
    tree = unityassets.build_tree([
        _n("ArrObj", "Base", 0),
        _n("vector", "items", 1),
        _n("Array", "Array", 2, 0x4000),
        _n("int", "size", 3),
        _n("int", "data", 3),
    ])
    valid = struct.pack("<3i", 2, 11, 22)
    assert unityassets.read_object(tree, valid) == {"items": [11, 22]}

    with pytest.raises(ValueError, match="bytes"):
        unityassets.read_object(tree, valid + b"\x00\x00\x00\x00")
    with pytest.raises(ValueError):
        unityassets.read_object(tree, valid[:-2])
    with pytest.raises(ValueError, match="array length"):
        unityassets.read_object(tree, struct.pack("<i", 100_001))
    with pytest.raises(ValueError, match="array length"):
        unityassets.read_object(tree, struct.pack("<i", -1))
    with pytest.raises(ValueError):
        unityassets.build_tree([_n("Bad", "Base", 0), _n("int", "jump", 2)])


def test_item_subclass_classification_and_read_texts(tmp_path, monkeypatch):
    import UnityPy

    consumable_tree = [
        _n("Consumable", "Base", 0),
        *_str_nodes("Name", 1),
        *_str_nodes("TranslationGuid", 1),
        *_str_nodes("Description", 1),
        _n("int", "HealAmount", 1),
    ]
    not_item_tree = [
        _n("FakeItem", "Base", 0),
        *_str_nodes("Name", 1),
        *_str_nodes("Description", 1),
    ]
    list_name_tree = [
        _n("ListItem", "Base", 0),
        _n("string", "Name", 1),
        _n("Array", "Array", 2, 0x4000),
        _n("int", "size", 3),
        *_str_nodes("data", 3),
        *_str_nodes("TranslationGuid", 1),
        *_str_nodes("Description", 1),
    ]
    assert unityassets.is_item_tree(consumable_tree)
    assert not unityassets.is_item_tree(not_item_tree)
    assert not unityassets.is_item_tree(list_name_tree)

    # Mock UnityPy.load to verify read_texts reads an Item subclass (Asuna.Items.Consumable)
    # into items -> template_from_texts -> tpl["Items"].
    data_dir = tmp_path / "Game_Data"
    data_dir.mkdir()
    (data_dir / "resources.assets").write_bytes(b"stub")

    raw_consumable = _ustr("Beer") + _ustr("guid-beer") + _ustr("Cold drink.") + struct.pack("<i", 15)
    fake_af = types.SimpleNamespace(name="resources.assets", externals=[], objects={})
    fake_script = types.SimpleNamespace(m_Namespace="Asuna.Items", m_ClassName="Consumable")
    fake_sp = types.SimpleNamespace(m_FileID=0, m_PathID=1, read=lambda: fake_script)
    fake_mb = types.SimpleNamespace(m_Script=fake_sp)
    fake_obj = types.SimpleNamespace(
        type=types.SimpleNamespace(name="MonoBehaviour"),
        assets_file=fake_af,
        path_id=2,
        read=lambda check_read=False: fake_mb,
        get_raw_data=lambda: raw_consumable,
    )
    fake_env = types.SimpleNamespace(objects=[fake_obj])
    monkeypatch.setattr(UnityPy, "load", lambda _p: fake_env)

    types_payload = {
        "trees": {"Asuna.Items.Consumable": consumable_tree},
        "kinds": {"Asuna.Items.Consumable": "Item"},
    }
    texts = unityassets.read_texts(str(data_dir), types_payload)
    assert texts["items"] == [{"TranslationGuid": "guid-beer", "Name": "Beer", "Description": "Cold drink."}]
    tpl, _tmp = unityassets.template_from_texts(texts)
    assert tpl["Items"] == [{
        "Id": "guid-beer",
        "Name": "Beer",
        "Description": "Cold drink.",
        "TranslatedName": "",
        "TranslatedDescription": "",
    }]


def test_memory_error_is_never_swallowed(tmp_path, monkeypatch):
    import UnityPy

    data_dir = tmp_path / "Game_Data"
    (data_dir / "Managed").mkdir(parents=True)
    (data_dir / "resources.assets").write_bytes(b"stub")

    def oom(_path):
        raise MemoryError("out of address space")

    monkeypatch.setattr(UnityPy, "load", oom)
    with pytest.raises(MemoryError):
        unityassets.read_texts(str(data_dir), {"trees": {}, "kinds": {}})
    with pytest.raises(MemoryError):
        unityassets.type_trees(str(data_dir))


# ------------------------------------------------------------------ template_from_texts
def test_template_from_texts_rules():
    texts = {
        "dialogues": [
            {"name": "NoGuid", "Guid": "", "IgnoreLocalization": False,
             "Lines": [{"LineID": "l0", "Text": "Skip me", "IgnoreLocalization": False, "persistentChoices": []}]},
            {"name": "IgnoredDlg", "Guid": "dg-ign", "IgnoreLocalization": True,
             "Lines": [{"LineID": "l0", "Text": "Skip me too", "IgnoreLocalization": False, "persistentChoices": []}]},
            {"name": "Main", "Guid": "dg-1", "IgnoreLocalization": False, "Lines": [
                {"LineID": "l0", "Text": "Keep this.", "IgnoreLocalization": False,
                 "persistentChoices": [
                     {"ChoiceID": "c1", "Text": "Sure", "IgnoreLocalization": False},
                     {"ChoiceID": "c2", "Text": "Debug skip", "IgnoreLocalization": True},
                 ]},
                {"LineID": "l1", "Text": "Secret dev note", "IgnoreLocalization": True, "persistentChoices": []},
            ]},
            {"name": "BundleDlg", "Guid": "dg-2", "IgnoreLocalization": False, "Lines": [
                {"LineID": "b0", "Text": "From bundle.", "IgnoreLocalization": False, "persistentChoices": []},
            ]},
        ],
        "ui": [
            {"guid": "ui-tmp", "text": "Settings", "tmp": True},
            {"guid": "ui-leg", "text": "Back", "tmp": False},
            {"guid": "ui-ign", "text": "Debug", "tmp": True, "IgnoreTranslation": True},
            {"guid": "ui-ph", "text": "999", "tmp": True, "isPlaceholderText": True},
            {"guid": "", "text": "No guid", "tmp": True},
            {"guid": "ui-empty", "text": "", "tmp": True},
        ],
        "strings": [
            {"Identifier": "Menu.Play", "originalText": "Play"},
            {"Identifier": "", "originalText": "Ignored"},
        ],
        "missions": [
            {"Id": "M_Intro", "Name": "Wake Up", "Description": "Leave the apartment.",
             "Tasks": ["resources.assets:10", "cab-123:20", "missing:99"]},
        ],
        "tasks": {
            "resources.assets:10": {"Id": "T_Door", "DisplayName": "Unlock the door"},
            "cab-123:20": {"Id": "T_Street", "DisplayName": "Step outside"},
        },
        "journal": [
            {"Category": "City Lore", "Name": "Neon District", "Contents": "Bright lights everywhere."},
        ],
        "items": [
            {"TranslationGuid": "", "Name": "InternalToken", "Description": "Hidden"},
            {"TranslationGuid": "it-card", "Name": "Keycard", "Description": "Opens sector B."},
        ],
        "scenes": [
            {"SceneID": "sc_club", "DisplayName": "Neon Club"},
            {"SceneID": "", "DisplayName": "No Id"},
            {"SceneID": "sc_hidden", "DisplayName": ""},
        ],
        "errors": {},
    }

    tpl, tmp_guids = unityassets.template_from_texts(texts)
    assert tpl["Info"] == {"Language": 4}
    assert tmp_guids == {"ui-tmp"}

    assert [d["guid"] for d in tpl["Dialogues"]] == ["dg-1", "dg-2"]
    assert tpl["Dialogues"][0]["Lines"] == [{
        "LineId": "l0",
        "originalText": "Keep this.",
        "text": "",
        "Choices": [{"choiceId": "c1", "originalText": "Sure", "text": ""}],
    }]

    assert tpl["UILocalizations"] == [
        {"guid": "ui-tmp", "duplicates": [], "originalText": "Settings", "text": ""},
        {"guid": "ui-leg", "duplicates": [], "originalText": "Back", "text": ""},
    ]
    assert tpl["LocalizedStrings"] == [{"Identifier": "Menu.Play", "originalText": "Play", "text": ""}]
    assert tpl["Missions"] == [{
        "Id": "M_Intro",
        "Name": "Wake Up",
        "Description": "Leave the apartment.",
        "Tasks": [
            {"Id": "T_Door", "DisplayName": "Unlock the door", "TranslatedDisplayName": ""},
            {"Id": "T_Street", "DisplayName": "Step outside", "TranslatedDisplayName": ""},
        ],
        "TranslatedName": "",
        "TranslatedDescription": "",
    }]
    assert tpl["JournalEntries"] == [{
        "Id": "city_lore:neon_district",
        "Name": "Neon District",
        "Contents": "Bright lights everywhere.",
        "TranslatedName": "",
        "TranslatedContents": "",
    }]
    assert tpl["Items"] == [{
        "Id": "it-card",
        "Name": "Keycard",
        "Description": "Opens sector B.",
        "TranslatedName": "",
        "TranslatedDescription": "",
    }]
    assert tpl["SceneNames"] == [{
        "Id": "sc_club",
        "Name": "Neon Club",
        "TranslatedName": "",
    }]


# ------------------------------------------------------------------ menuname.patch
def _us_entry(label: str) -> bytes:
    raw = label.ljust(len(menuname.ORIGINAL)).encode("utf-16-le")
    return b"\x71" + raw + bytes([menuname.us_flag_byte(raw)])


def _fake_fixed_dll(*, entries: list[str] | None = None, include_history_il: bool = True) -> bytes:
    marker = FIXED_OUTPUT_NAME.encode("utf-16-le")
    body = b"MZ\x90\x00" + b"\x00" * 32 + marker + b"\x00" * 16
    for label in (entries if entries is not None else [menuname.ORIGINAL]):
        body += _us_entry(label) + b"\x00" * 8
    if include_history_il:
        body += b"\x03\x7B" + _tok(9, 4) + b"\x0A" + HISTORY_IL + b"\x28"
    return body + b"\x00" * 32


def test_menuname_patch_states_without_backup_and_flag_bytes():
    # Compiler flag byte rule: 1 iff any UTF-16 code unit >= 0x80 or special low control/punct.
    assert menuname.us_flag_byte(menuname.ORIGINAL.encode("utf-16-le")) == 1
    assert menuname.us_flag_byte("Français (Lokingual)".ljust(56).encode("utf-16-le")) == 1
    assert menuname.us_flag_byte("Čeština (Lokingual)".ljust(56).encode("utf-16-le")) == 1
    assert menuname.us_flag_byte("Deutsch (Lokingual)".ljust(56).encode("utf-16-le")) == 0
    assert menuname.us_flag_byte("pt-BR (Lokingual)".ljust(56).encode("utf-16-le")) == 1

    orig = _fake_fixed_dll()
    offset = orig.index(b"\x71" + menuname.ORIGINAL.encode("utf-16-le"))

    de_bytes, state = menuname.patch(orig, "Deutsch (Lokingual)")
    assert state == "patched" and len(de_bytes) == len(orig)
    assert de_bytes[offset] == 0x71
    assert de_bytes[offset + 1 : offset + 113].decode("utf-16-le") == "Deutsch (Lokingual)".ljust(56)
    assert de_bytes[offset + 113] == 0
    assert de_bytes[:offset] == orig[:offset] and de_bytes[offset + 114 :] == orig[offset + 114 :]

    # Already patched (no backup needed).
    same_bytes, state = menuname.patch(de_bytes, "Deutsch (Lokingual)")
    assert state == "already" and same_bytes == de_bytes

    # Rename in place without backup, even when other bytes of the DLL were modified by another mod!
    modded = bytearray(de_bytes)
    modded[0] ^= 0xFF
    fr_bytes, state = menuname.patch(bytes(modded), "Français (Lokingual)")
    assert state == "renamed" and len(fr_bytes) == len(orig)
    assert fr_bytes[0] == modded[0]
    assert fr_bytes[offset + 1 : offset + 113].decode("utf-16-le") == "Français (Lokingual)".ljust(56)
    assert fr_bytes[offset + 113] == 1

    # Unknown when 0 matches, 2 original matches, 2 Lokingual matches, or 1 original + 1 Lokingual.
    assert menuname.patch(b"not a dll", "Deutsch (Lokingual)") == (b"not a dll", "unknown")
    dup_orig = _fake_fixed_dll(entries=[menuname.ORIGINAL, menuname.ORIGINAL])
    assert menuname.patch(dup_orig, "Deutsch (Lokingual)") == (dup_orig, "unknown")
    dup_lok = _fake_fixed_dll(entries=["Deutsch (Lokingual)", "Français (Lokingual)"])
    assert menuname.patch(dup_lok, "Italiano (Lokingual)") == (dup_lok, "unknown")
    mixed = _fake_fixed_dll(entries=[menuname.ORIGINAL, "Deutsch (Lokingual)"])
    assert menuname.patch(mixed, "Italiano (Lokingual)") == (mixed, "unknown")

    with pytest.raises(ValueError, match="exceeds"):
        menuname.patch(orig, "X" * (len(menuname.ORIGINAL) + 1))

    for code in LANGUAGES:
        label = f"{LANGUAGE_NAMES[code]} (Lokingual)"
        assert len(label) <= len(menuname.ORIGINAL)


# ------------------------------------------------------------------ plugin in fixed & custom modes
def _prepared_texts(*, errors: dict | None = None) -> dict:
    return {
        "dialogues": [
            {"name": "Intro", "Guid": "dlg-1", "IgnoreLocalization": False, "Lines": [
                {"LineID": "line_0", "Text": "Welcome to #CityName#.", "IgnoreLocalization": False,
                 "persistentChoices": [
                     {"ChoiceID": "c_go", "Text": "Enter the club.", "IgnoreLocalization": False},
                 ]},
            ]},
        ],
        "ui": [
            {"guid": "ui-tmp-1", "text": "Settings", "tmp": True},
            {"guid": "ui-leg-1", "text": "Back", "tmp": False},
        ],
        "strings": [{"Identifier": "HUD.Credits", "originalText": "Credits"}],
        "missions": [{"Id": "M1", "Name": "Neon Trail", "Description": "Follow the courier.",
                      "Tasks": ["resources.assets:5"]}],
        "tasks": {"resources.assets:5": {"Id": "T1", "DisplayName": "Check the alley"}},
        "journal": [{"Category": "Contacts", "Name": "The Broker", "Contents": "Deals in secrets."}],
        "items": [{"TranslationGuid": "item-chip", "Name": "Data Chip", "Description": "Encrypted."}],
        "scenes": [{"SceneID": "sc_alley", "DisplayName": "Back Alley"}],
        "errors": dict(errors or {}),
    }


def _default_types() -> dict:
    return {
        "trees": {
            "Asuna.Dialogues.Dialogue": [_n("Dialogue", "Base", 0)],
            "ANToolkit.Localization.UILocalization": [_n("UILocalization", "Base", 0)],
        },
        "kinds": {
            "Asuna.Dialogues.Dialogue": "Dialogue",
            "ANToolkit.Localization.UILocalization": "UILocalization",
        },
    }


def _fixed_game(tmp_path, *, with_languages_dir: bool = False, entries: list[str] | None = None):
    root = tmp_path / "Neon Nights"
    data = root / "Neon Nights_Data"
    (data / "StreamingAssets").mkdir(parents=True)
    if with_languages_dir:
        (data / "StreamingAssets" / "Languages").mkdir()
    (data / "Managed").mkdir()
    (data / "globalgamemanagers").write_bytes(b"fake-ggm")
    dll = data / "Managed" / "Assembly-CSharp.dll"
    dll.write_bytes(_fake_fixed_dll(entries=entries, include_history_il=True))
    return root, data, dll


def _memory(tmp_path, pairs: dict[str, str], lang: str = "de") -> TranslationMemory:
    mem = TranslationMemory(str(tmp_path / f"mem_{lang}.json"), lang)
    for src, dst in pairs.items():
        mem.set(src, dst, TRANSLATED)
    return mem


def _mock_isolate(monkeypatch, *, texts: dict | None = None, types_payload: dict | None = None):
    calls: list[tuple] = []
    t_payload = texts if texts is not None else _prepared_texts()
    ty_payload = types_payload if types_payload is not None else _default_types()

    def fake_run(task: str, *args, **kwargs):
        assert kwargs.get("module") == "lokingual.plugins.antoolkit"
        calls.append((task, args, kwargs))
        if task == "types":
            assert kwargs.get("memory_limit") == 6 * 1024 ** 3
            return ty_payload
        if task == "texts":
            return t_payload
        raise AssertionError(f"unexpected task {task}")

    monkeypatch.setattr(isolate, "run", fake_run)
    return calls


def test_fixed_mode_probe_scan_two_builds_cache_and_scenes(tmp_path, monkeypatch):
    root, data_dir, dll = _fixed_game(tmp_path, with_languages_dir=False)
    orig_dll = dll.read_bytes()
    calls = _mock_isolate(monkeypatch)

    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    assert inst is not None and inst.extra["title"] == "Neon Nights"
    assert p.probe(str(data_dir)).path == inst.path
    assert [i.path for i in p.find_installs(str(tmp_path))] == [inst.path]

    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    assert set(mods) == {"dialogue", "interface", "content"}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    assert any(u.kind == "scene.Name" and u.source == "Back Alley" for u in units["content"])
    assert [c[0] for c in calls] == ["types", "texts"]

    mem_de = _memory(tmp_path, {
        "Welcome to {#CityName}.": "Willkommen in {#CityName}.",
        "Enter the club.": "Betritt den Club.",
        "Settings": "Einstellungen",
        "Back": "Zurück",
        "Check the alley": "Prüfe die Gasse",
        "Data Chip": "Datenchip",
        "Back Alley": "Hintergasse",
    }, lang="de")

    res = p.build(inst, units, mods, mem_de, "de", {}, str(tmp_path / "backups"))
    out_file = data_dir / "StreamingAssets" / "Languages" / FIXED_OUTPUT_NAME
    assert res.output_path == str(out_file) and out_file.is_file()

    built = json.loads(out_file.read_text(encoding="utf-8"))
    for section in ("Dialogues", "UILocalizations", "LocalizedStrings", "Missions",
                    "JournalEntries", "Items", "SceneNames", "Abilities"):
        assert isinstance(built.get(section), list)
    assert built[MARKER]["language"] == "de"
    assert built["Dialogues"][0]["Lines"][0]["text"] == "Willkommen in #CityName#."
    assert built["Dialogues"][0]["Lines"][0]["Choices"][0]["text"] == "Betritt den Club."
    ui_by_guid = {x["guid"]: x["text"] for x in built["UILocalizations"]}
    assert ui_by_guid["ui-tmp-1"] == "<size=70%>Einstellungen"
    assert ui_by_guid["ui-leg-1"] == "Zurück"
    assert built["Missions"][0]["Tasks"][0]["TranslatedDisplayName"] == "Prüfe die Gasse"
    assert built["Items"][0]["TranslatedName"] == "Datenchip"
    assert built["JournalEntries"][0]["Id"] == "contacts:the_broker"
    assert built["SceneNames"] == [{"Id": "sc_alley", "Name": "Back Alley", "TranslatedName": "Hintergasse"}]

    backup_dll = dll.parent / HISTORY_FIX_BACKUP
    assert backup_dll.read_bytes() == orig_dll
    patched_de = dll.read_bytes()
    assert "Deutsch (Lokingual)".ljust(56).encode("utf-16-le") in patched_de
    assert HISTORY_IL in patched_de
    assert any("Settings → Game → Language → 'Deutsch (Lokingual)'" in w for w in res.warnings)
    assert any(FIXED_OUTPUT_NAME in w and HISTORY_FIX_BACKUP in w for w in res.warnings)

    # Deleting the backup and building a second language still renames in place, omits the
    # copy-back hint (since the backup no longer exists), and does NOT re-run isolate.run!
    backup_dll.unlink()
    mem_fr = _memory(tmp_path, {"Settings": "Paramètres"}, lang="fr")
    res2 = p.build(inst, units, mods, mem_fr, "fr", {}, str(tmp_path / "backups"))
    assert [c[0] for c in calls] == ["types", "texts"]
    assert res2.backup_path and os.path.isfile(res2.backup_path)
    assert not backup_dll.exists()
    assert "Français (Lokingual)".ljust(56).encode("utf-16-le") in dll.read_bytes()
    assert any("Settings → Game → Language → 'Français (Lokingual)'" in w for w in res2.warnings)
    assert not any(HISTORY_FIX_BACKUP in w for w in res2.warnings)


def test_fixed_mode_refuses_foreign_spanish_file_on_scan_and_build(tmp_path, monkeypatch):
    root, data_dir, dll = _fixed_game(tmp_path, with_languages_dir=True)
    orig_dll = dll.read_bytes()
    foreign = data_dir / "StreamingAssets" / "Languages" / FIXED_OUTPUT_NAME
    foreign.write_text('{"Dialogues":[]}', encoding="utf-8")
    calls = _mock_isolate(monkeypatch)

    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    with pytest.raises(ValueError, match="not written by Lokingual"):
        p.list_mods(inst, {})
    assert calls == []

    with pytest.raises(ValueError, match="not written by Lokingual"):
        p.build(inst, {}, {}, _memory(tmp_path, {}), "de", {}, "")
    assert foreign.read_text(encoding="utf-8") == '{"Dialogues":[]}'
    assert dll.read_bytes() == orig_dll
    assert not (dll.parent / HISTORY_FIX_BACKUP).exists()


def test_core_class_missing_or_only_errors_raises_on_scan(tmp_path, monkeypatch):
    root, _data_dir, _dll = _fixed_game(tmp_path)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))

    # Missing UILocalization tree -> scan raises
    _mock_isolate(monkeypatch, types_payload={
        "trees": {"Asuna.Dialogues.Dialogue": [_n("Dialogue", "Base", 0)]},
        "kinds": {"Asuna.Dialogues.Dialogue": "Dialogue"},
    })
    with pytest.raises(ValueError, match="UILocalization"):
        p.list_mods(inst, {})

    # Core class Dialogue has read errors and zero read objects -> scan raises
    broken_texts = _prepared_texts(errors={"Dialogue: Read 12 of 48 bytes": 5})
    broken_texts["dialogues"] = []
    _mock_isolate(monkeypatch, texts=broken_texts)
    with pytest.raises(ValueError, match="Dialogue"):
        p.list_mods(inst, {})


def test_reader_errors_produce_one_build_warning(tmp_path, monkeypatch):
    root, _data_dir, _dll = _fixed_game(tmp_path)
    errs = {
        "Consumable: Read 10 of 20 bytes": 2,
        "JournalEntry: Invalid string length": 3,
        "NewTask: Unexpected end of data": 1,
        "Weapon: Read 4 of 8 bytes": 4,
    }
    _mock_isolate(monkeypatch, texts=_prepared_texts(errors=errs))

    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    res = p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")

    err_warnings = [w for w in res.warnings if "could not be read at the last scan" in w]
    assert len(err_warnings) == 1
    w = err_warnings[0]
    assert w.startswith("10 objects of the game could not be read at the last scan (their texts stay English): ")
    assert "Consumable:" in w and "JournalEntry:" in w and "NewTask:" in w
    assert "Weapon:" not in w                                               # capped to first 3 error kinds


def test_locked_dll_after_backup_write_removes_backup_and_adjusts_warnings(tmp_path, monkeypatch):
    root, data_dir, dll = _fixed_game(tmp_path)
    orig_dll = dll.read_bytes()
    backup_dll = dll.parent / HISTORY_FIX_BACKUP
    _mock_isolate(monkeypatch)

    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}

    write_calls = []

    def fail_on_dll(path: str, data: bytes) -> None:
        write_calls.append(path)
        if os.path.basename(path) == "Assembly-CSharp.dll":
            assert backup_dll.is_file()                                     # backup was written first
            raise PermissionError("DLL locked by running game")
        real_atomic_write_bytes(path, data)

    monkeypatch.setattr(antoolkit, "atomic_write_bytes", fail_on_dll)
    res = p.build(inst, units, mods, _memory(tmp_path, {"Settings": "Einstellungen"}), "de", {}, "")

    assert len(write_calls) == 2
    assert (data_dir / "StreamingAssets" / "Languages" / FIXED_OUTPUT_NAME).is_file()
    assert not backup_dll.exists()                                          # cleaned up again!
    assert dll.read_bytes() == orig_dll
    assert any("Close the game" in w for w in res.warnings)
    # Rename failed: tell user to choose the original Spanish label, no Deutsch (Lokingual) or copy-back hint.
    choose_w = [w for w in res.warnings if "Settings → Game → Language" in w]
    assert len(choose_w) == 1
    assert menuname.ORIGINAL in choose_w[0]
    assert "earlier Lokingual build" in choose_w[0]
    assert HISTORY_FIX_BACKUP not in choose_w[0]


def test_chmod_failure_after_dll_write_is_ignored(tmp_path, monkeypatch):
    root, _data_dir, dll = _fixed_game(tmp_path)
    _mock_isolate(monkeypatch)

    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}

    def deny_chmod(*_a, **_k):
        raise PermissionError("chmod not permitted on filesystem")

    monkeypatch.setattr(os, "chmod", deny_chmod)
    res = p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")
    assert "Deutsch (Lokingual)".ljust(56).encode("utf-16-le") in dll.read_bytes()
    assert not any("Close the game" in w for w in res.warnings)
    assert any("Settings → Game → Language → 'Deutsch (Lokingual)'" in w for w in res.warnings)


def test_custom_mode_with_symlinked_languages_dir_inside_game_still_builds(tmp_path):
    root = tmp_path / "Old Game"
    data = root / "Old Game_Data"
    (data / "StreamingAssets").mkdir(parents=True)
    (data / "Managed").mkdir()
    (data / "Managed" / "Assembly-CSharp.dll").write_bytes(
        b"MZ\x00" + "customtranslated_".encode("utf-16-le") + b"\x00"
    )
    real_langs = root / "shared_languages"
    real_langs.mkdir()
    (real_langs / "translated_es_translation.json").write_text(
        json.dumps({
            "Dialogues": [{"name": "D", "guid": "g1", "Lines": [
                {"LineId": "l1", "originalText": "Hello.", "text": "Hola.", "Choices": []},
            ]}],
        }),
        encoding="utf-8",
    )
    try:
        os.symlink(real_langs, data / "StreamingAssets" / "Languages")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")

    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    assert inst is not None
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    res = p.build(inst, units, mods, _memory(tmp_path, {"Hello.": "Hallo."}), "de", {}, "")
    assert os.path.isfile(res.output_path)
    assert (real_langs / OUTPUT_NAME).is_file()


def test_find_reads_dll_at_most_once(tmp_path, monkeypatch):
    root = tmp_path / "CheckReads"
    data = root / "CheckReads_Data"
    langs = data / "StreamingAssets" / "Languages"
    langs.mkdir(parents=True)
    # Present a shipped template file name so _find checks custom mode first, then fixed mode.
    (langs / "translated_es_translation.json").write_text("{}", encoding="utf-8")
    (data / "Managed").mkdir()
    dll = data / "Managed" / "Assembly-CSharp.dll"
    dll.write_bytes(_fake_fixed_dll())

    real_open = open
    dll_opens = 0

    def counting_open(file, *args, **kwargs):
        nonlocal dll_opens
        if os.path.basename(str(file)) == "Assembly-CSharp.dll":
            dll_opens += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)
    found = antoolkit._find(str(root))
    assert found is not None and found[2] == "fixed"
    assert dll_opens == 1


# ------------------------------------------------------------------ real game integration (read-only)
def test_neon_nights_scan_readonly(monkeypatch, tmp_path):
    game_dir = os.environ.get("LOKINGUAL_NEON_NIGHTS", "").strip()
    if not game_dir or not os.path.isdir(game_dir):
        pytest.skip("LOKINGUAL_NEON_NIGHTS does not point to a game folder")

    captured: dict = {}
    timings: dict[str, float] = {}
    real_run = isolate.run

    def spy_run(task: str, *args, **kwargs):
        t_start = time.perf_counter()
        res = real_run(task, *args, **kwargs)
        timings[task] = time.perf_counter() - t_start
        captured[task] = res
        return res

    monkeypatch.setattr(isolate, "run", spy_run)

    t0 = time.perf_counter()
    p = ANToolkitPlugin()
    inst = p.probe(game_dir)
    assert inst is not None
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    elapsed = time.perf_counter() - t0

    tpl, _path, tmp_guids = p._load_cached(inst)
    raw_texts = captured["texts"]
    types_info = captured["types"]
    item_classes = [k for k, v in types_info["kinds"].items() if v == "Item"]
    lines_nonempty = sum(1 for d in tpl["Dialogues"] for ln in d["Lines"] if ln["originalText"])
    choices_total = sum(len(ln["Choices"]) for d in tpl["Dialogues"] for ln in d["Lines"])
    mission_tasks = sum(len(m["Tasks"]) for m in tpl["Missions"])
    distinct_item_ids = len({x["Id"] for x in tpl["Items"]})
    print(
        f"\nNEON_COUNTS: dialogues={len(tpl['Dialogues'])} (raw={len(raw_texts['dialogues'])}), "
        f"lines={lines_nonempty}, choices={choices_total}, "
        f"ui={len(tpl['UILocalizations'])} (tmp={len(tmp_guids or ())}), "
        f"strings={len(tpl['LocalizedStrings'])}, "
        f"missions={len(tpl['Missions'])}, tasks={mission_tasks} (assets={len(raw_texts['tasks'])}), "
        f"journal={len(tpl['JournalEntries'])}, "
        f"items={len(tpl['Items'])} (distinct_ids={distinct_item_ids}, raw={len(raw_texts['items'])}, "
        f"item_classes={len(item_classes)}), "
        f"scenes={len(tpl['SceneNames'])} (raw={len(raw_texts['scenes'])}), "
        f"errors={sum(raw_texts['errors'].values())} ({raw_texts['errors']}), "
        f"types_time={timings.get('types', 0.0):.2f}s, texts_time={timings.get('texts', 0.0):.2f}s, "
        f"total_time={elapsed:.2f}s"
    )

    assert set(mods) == {"dialogue", "interface", "content"}
    assert len(tpl["Dialogues"]) >= 1400
    assert len(tpl["UILocalizations"]) >= 500
    assert tmp_guids and len(tmp_guids) >= 400
    assert len(tpl["Items"]) >= 45
    assert distinct_item_ids >= 35
    assert len(tpl["SceneNames"]) > 0
    assert lines_nonempty > 5000
    assert len(units["dialogue"]) > 5000
    assert len(units["interface"]) > 400
    assert len(units["content"]) > 100
    assert raw_texts["errors"] == {}

    # End-to-end build in tmp_path using a copy of the real Assembly-CSharp.dll (never touching game_dir).
    found = antoolkit._find(inst.path)
    assert found is not None and found[2] == "fixed"
    real_dll = os.path.join(found[0], "Managed", HISTORY_FIX_BACKUP)   # the game's own DLL, if
    if not os.path.isfile(real_dll):                                      # a build patched it already
        real_dll = os.path.join(found[0], "Managed", "Assembly-CSharp.dll")
    fake_root = tmp_path / "NeonCopy"
    fake_data = fake_root / "Third Crisis Neon Nights_Data"
    (fake_data / "StreamingAssets").mkdir(parents=True)
    (fake_data / "Managed").mkdir()
    copied_dll = fake_data / "Managed" / "Assembly-CSharp.dll"
    shutil.copy2(real_dll, copied_dll)
    orig_real_bytes = copied_dll.read_bytes()

    _mock_isolate(monkeypatch, texts=raw_texts)
    p2 = ANToolkitPlugin()
    fake_inst = p2.probe(str(fake_root))
    assert fake_inst is not None
    fake_mods = {m.mod_id: m for m in p2.list_mods(fake_inst, {})}
    fake_units = {mid: p2.extract(fake_inst, m) for mid, m in fake_mods.items()}
    res = p2.build(fake_inst, fake_units, fake_mods, _memory(tmp_path, {}), "de", {}, "")
    assert os.path.isfile(res.output_path)
    assert (fake_data / "Managed" / HISTORY_FIX_BACKUP).read_bytes() == orig_real_bytes
    assert "Deutsch (Lokingual)".ljust(56).encode("utf-16-le") in copied_dll.read_bytes()
    # Second build renames without needing backup!
    (fake_data / "Managed" / HISTORY_FIX_BACKUP).unlink()
    p2.build(fake_inst, fake_units, fake_mods, _memory(tmp_path, {}, lang="fr"), "fr", {}, "")
    assert "Français (Lokingual)".ljust(56).encode("utf-16-le") in copied_dll.read_bytes()


def test_files_beside_an_asset_file_are_found_without_unitypys_path_handling(tmp_path, monkeypatch):
    """Windows: UnityPy cannot join extended-length paths, so the class names were not found there."""
    import UnityPy
    from lokingual.plugins.antoolkit import unityassets as ua

    (tmp_path / "sub").mkdir()
    (tmp_path / "level1").write_bytes(b"x")
    (tmp_path / "sub" / "GlobalGameManagers.assets").write_bytes(b"names")

    class Env:
        cabs: dict = {}

        def get_cab(self, name):
            return self.cabs.get(name)

        def load_file(self, file, name, is_dependency):
            with file:
                self.cabs["globalgamemanagers.assets"] = file.read()
            return self.cabs["globalgamemanagers.assets"]

    env = Env()
    monkeypatch.setattr(UnityPy, "load", lambda _p: env)
    monkeypatch.setattr(ua, "long_path", lambda p: p + os.sep + "." if p.endswith("level1") else p)
    monkeypatch.setattr(ua.os.path, "dirname", lambda _p: str(tmp_path))
    assert ua._load(str(tmp_path / "level1")) is env
    assert env.find_file("Library/globalgamemanagers.assets") == b"names"
    assert env.find_file("globalgamemanagers.assets") == b"names"
    with pytest.raises(FileNotFoundError):
        env.find_file("other.assets")
