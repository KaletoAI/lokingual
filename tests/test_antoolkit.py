"""ANToolkit plugin: a made-up game folder with a tiny translation file."""
from __future__ import annotations

import json
import os

import pytest

from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.plugins import antoolkit
from lokingual.plugins.antoolkit import (
    MARKER,
    OUTPUT_NAME,
    ANToolkitPlugin,
    decode,
    encode,
    fit_label,
    is_translatable,
)


def _template() -> dict:
    return {
        "Dialogues": [
            {"name": "Intro", "guid": "g1", "Lines": [
                {"LineId": "line_0", "originalText": "Hello there.", "text": "Hola.", "Choices": []},
                {"LineId": "line_1", "originalText": "You found #ItemName#!", "text": "", "Choices": [
                    {"choiceId": "Yes", "originalText": "<color=perversion>Of course.</color>", "text": "x"},
                    {"choiceId": "No", "originalText": "No.", "text": "No."},
                ]},
                {"LineId": "line_2", "originalText": "", "text": "", "Choices": []},
            ]},
        ],
        "UILocalizations": [
            {"guid": "u1", "originalText": "Continue", "text": "Continuar"},
            {"guid": "u2", "originalText": "555", "text": "555"},
            {"guid": "u1", "originalText": "Continue", "text": "Continuar"},
        ],
        "LocalizedStrings": [{"Identifier": "Settings.GameTab", "originalText": "Game", "text": "Juego"}],
        "Missions": [{"Id": "M1", "Name": "Find the key", "Description": "Look in the cellar.",
                      "Tasks": [{"Id": "M1.T1", "DisplayName": "Open the door", "TranslatedDisplayName": "z"}],
                      "TranslatedName": "z", "TranslatedDescription": "z"}],
        "JournalEntries": [{"Id": "J1", "Name": "Log 1", "Contents": "It was a dark night.",
                            "TranslatedName": "", "TranslatedContents": ""}],
        "Items": [{"Id": "I1", "Name": "Apple", "Description": "A red apple.",
                   "TranslatedName": "", "TranslatedDescription": ""}],
        "SceneNames": [{"Id": "S1", "Name": "Old Town", "TranslatedName": ""}],
        "Abilities": [{"Id": "A1", "Name": "Punch", "Tooltip": "Hits hard.",
                       "TranslatedName": "", "TranslatedToolTip": ""}],
    }


def _game(tmp_path, *, marker: bool = True, template: dict | None = None):
    root = tmp_path / "My Game"
    data = root / "My Game_Data"
    langs = data / "StreamingAssets" / "Languages"
    langs.mkdir(parents=True)
    (data / "Managed").mkdir()
    code = b"MZ\x00" + ("customtranslated_" if marker else "nothing_here").encode("utf-16-le") + b"\x00"
    (data / "Managed" / "Assembly-CSharp.dll").write_bytes(code)
    (langs / "translated_es_translation.json").write_text(
        json.dumps(template or _template(), ensure_ascii=False), encoding="utf-8-sig")
    return root, langs


def _memory(tmp_path, pairs: dict[str, str]) -> TranslationMemory:
    mem = TranslationMemory(str(tmp_path / "mem.json"), "de")
    for src, dst in pairs.items():
        mem.set(src, dst, TRANSLATED)
    return mem


def _scan(plugin, inst):
    mods = plugin.list_mods(inst, {})
    return {m.mod_id: m for m in mods}, {m.mod_id: plugin.extract(inst, m) for m in mods}


def test_codes_roundtrip():
    for s in ["You found #ItemName#!", "#Syn_Tits<nocap># and #x#", "<color=#ee5555>Hi</color>", "## RAM: ####",
              "literal {#X} and #Y#", "", "{0}/{1}"]:
        assert decode(encode(s), s) == s
    assert encode("You found #ItemName#!") == "You found {#ItemName}!"
    assert decode("Du hast {#ItemName} gefunden!", "You found #ItemName#!") == "Du hast #ItemName# gefunden!"
    assert decode("wörtlich {#X}", "literal {#X}") == "wörtlich {#X}"
    assert encode("<color=#ee5555>Hi") == "<color=#ee5555>Hi"
    assert not is_translatable(encode("#Syn_SerifPuns#"))
    assert not is_translatable("<color=red></color>")
    assert not is_translatable("555")
    assert is_translatable("<i>Okay.</i>")


def test_probe_and_find(tmp_path):
    root, _ = _game(tmp_path)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    assert inst is not None and inst.extra["title"] == "My Game"
    assert p.probe(str(root / "My Game_Data")).path == inst.path       # the _Data folder works too
    assert [i.path for i in p.find_installs(str(tmp_path))] == [inst.path]
    assert p.detect({"game_path": str(root)})[0].path == inst.path


def test_probe_needs_custom_language_support(tmp_path):
    root, _ = _game(tmp_path, marker=False)
    assert ANToolkitPlugin().probe(str(root)) is None


def test_extract(tmp_path):
    root, _ = _game(tmp_path)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    assert set(mods) == {"dialogue", "interface", "content"}
    dia = {(u.kind, u.key): u for u in units["dialogue"]}
    assert dia[("line", "g1/line_1")].source == "You found {#ItemName}!"
    assert dia[("line", "g1/line_1")].extra["context"] == "Hello there."
    choice = dia[("choice", "g1/line_1/Yes")]
    assert choice.extra["context"] == "You found #ItemName#!"
    assert ("line", "g1/line_2") not in dia                     # empty lines are not texts
    ui = [u for u in units["interface"] if u.kind == "ui"]
    assert [u.key for u in ui] == ["u1", "u2"]                  # duplicate guid once
    assert not next(u for u in ui if u.key == "u2").translatable
    content = {(u.kind, u.key): u.source for u in units["content"]}
    assert content[("mission.Task", "M1/M1.T1")] == "Open the door"
    assert content[("ability.Tooltip", "A1")] == "Hits hard."
    keys = [(u.kind, u.key) for mod in units.values() for u in mod]
    assert len(keys) == len(set(keys))


def test_build_writes_complete_file(tmp_path):
    root, langs = _game(tmp_path)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    mem = _memory(tmp_path, {"Hello there.": "Hallo.", "You found {#ItemName}!": "Du hast {#ItemName} gefunden!",
                             "Continue": "Weiter", "Open the door": "Öffne die Tür", "Hits hard.": "Trifft hart."})
    res = p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "backup"))
    out = langs / OUTPUT_NAME
    assert res.output_path == str(out)
    data = json.loads(out.read_text(encoding="utf-8"))
    lines = data["Dialogues"][0]["Lines"]
    assert lines[0]["text"] == "Hallo."
    assert lines[1]["text"] == "Du hast #ItemName# gefunden!"
    assert lines[1]["Choices"][0]["text"] == "<color=perversion>Of course.</color>"   # untranslated: original
    assert [x["text"] for x in data["UILocalizations"]] == ["Weiter", "555", "Weiter"]
    assert data["LocalizedStrings"][0]["text"] == "Game"
    m = data["Missions"][0]
    assert (m["TranslatedName"], m["Tasks"][0]["TranslatedDisplayName"]) == ("Find the key", "Öffne die Tür")
    assert data["Abilities"][0]["TranslatedToolTip"] == "Trifft hart."
    assert data["JournalEntries"][0]["TranslatedContents"] == "It was a dark night."
    assert data[MARKER]["language"] == "de"
    assert res.entries == 5                      # distinct texts ("Weiter" counts once)
    assert dict(res.mods)[mods["dialogue"].name] == 2
    # the shipped file is untouched
    assert json.loads((langs / "translated_es_translation.json").read_text(encoding="utf-8-sig")) == _template()

    # a second build backs up the first one
    res2 = p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "backup"))
    assert res2.backup_path and os.path.isfile(res2.backup_path)


def test_build_only_selected_packages(tmp_path):
    root, langs = _game(tmp_path)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    mem = _memory(tmp_path, {"Hello there.": "Hallo.", "Continue": "Weiter"})
    p.build(inst, {"dialogue": units["dialogue"]}, mods, mem, "de", {}, "")
    data = json.loads((langs / OUTPUT_NAME).read_text(encoding="utf-8"))
    assert data["Dialogues"][0]["Lines"][0]["text"] == "Hallo."
    assert data["UILocalizations"][0]["text"] == "Continue"


def test_build_refuses_foreign_file(tmp_path):
    root, langs = _game(tmp_path)
    (langs / OUTPUT_NAME).write_text(json.dumps(_template()), encoding="utf-8")
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    with pytest.raises(ValueError, match="not written by Lokingual"):
        p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")


def test_build_rejects_bad_language(tmp_path):
    root, _ = _game(tmp_path)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    for lang in ("../x", "xx"):
        with pytest.raises(ValueError):
            p.build(inst, units, mods, _memory(tmp_path, {}), lang, {}, "")


def test_broken_template(tmp_path):
    root, langs = _game(tmp_path)
    (langs / "translated_es_translation.json").write_text("{not json", encoding="utf-8")
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    with pytest.raises(ValueError, match="No usable translation file"):
        p.list_mods(inst, {})


def test_duplicates_follow_the_game(tmp_path):
    t = _template()
    t["Dialogues"][0]["Lines"][0]["Choices"] = [
        {"choiceId": "Same", "originalText": "Talk to him.", "text": ""},
        {"choiceId": "Same", "originalText": "Give him the supplies.", "text": ""},
        {"choiceId": "", "originalText": "How are you?", "text": ""},
    ]
    t["UILocalizations"] = [{"guid": "u1", "originalText": "History", "text": ""},
                            {"guid": "u1", "originalText": "History", "text": ""},
                            {"guid": "u9", "originalText": "Auto", "text": ""},
                            {"guid": "u9", "originalText": "History", "text": ""},
                            {"guid": "box", "originalText": "Lorem ipsum dolor sit amet.", "text": ""},
                            {"guid": "tag", "originalText": "CharacterName", "text": ""}]
    t["Items"].append({"Id": "I1", "Name": "Pear", "Description": "A green pear.",
                       "TranslatedName": "", "TranslatedDescription": ""})
    t["Dialogues"][0]["Lines"][2]["originalText"] = "<:: Attention citizens. ::>"
    root, langs = _game(tmp_path, template=t)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    dia = {(u.kind, u.key): u for u in units["dialogue"]}
    assert ("choice", "g1/line_0/Same") not in dia          # ambiguous id: not translatable in the game
    assert dia[("choice", "g1/line_0/")].source == "How are you?"
    assert dia[("line", "g1/line_2")].translatable          # "<:: … ::>" is no tag
    # u9: one id for two labels; box/tag: texts the game fills in at runtime -> left out
    assert [u.key for u in units["interface"] if u.kind == "ui"] == ["u1"]
    assert "I1" not in {u.key for u in units["content"]}     # two different items with one id: left out
    mem = _memory(tmp_path, {"Talk to him.": "Rede mit ihm.", "How are you?": "Wie geht's?", "History": "Verlauf",
                             "Pear": "Birne"})
    p.build(inst, units, mods, mem, "de", {}, "")
    data = json.loads((langs / OUTPUT_NAME).read_text(encoding="utf-8"))
    choices = data["Dialogues"][0]["Lines"][0]["Choices"]
    assert [c["text"] for c in choices] == ["", "", "Wie geht's?"]   # "" -> the game shows each own English text
    assert [(x["guid"], x["text"]) for x in data["UILocalizations"]] == [("u1", "Verlauf"), ("u1", "Verlauf")]
    assert data["Items"] == []


def test_more_codes():
    for s in ["#SaveKey_met=1#Hi", "#Syn_Tits<cap># are #Syn_Tits<upper>#"]:
        assert decode(encode(s), s) == s
        assert "#" not in encode(s).replace("{#", "")
    assert not is_translatable(encode("#Syn_Tits<nocap>#"))


def test_null_lists_are_written_as_empty(tmp_path):
    t = _template()
    t["Dialogues"][0]["Lines"][0]["Choices"] = None
    t["Missions"][0]["Tasks"] = None
    del t["SceneNames"]
    root, langs = _game(tmp_path, template=t)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")
    data = json.loads((langs / OUTPUT_NAME).read_text(encoding="utf-8"))
    assert data["Dialogues"][0]["Lines"][0]["Choices"] == []
    assert data["Missions"][0]["Tasks"] == [] and data["SceneNames"] == []


def test_build_refuses_symlinked_output(tmp_path):
    root, langs = _game(tmp_path)
    target = tmp_path / "elsewhere.json"
    target.write_text("{}", encoding="utf-8")
    try:
        os.symlink(target, langs / OUTPUT_NAME)
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks")
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    with pytest.raises(ValueError):
        p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")
    assert target.read_text(encoding="utf-8") == "{}"


def test_fit_label():
    assert fit_label("Back", "Zurück") == "<size=70%>Zurück"
    assert fit_label("Settings", "Einstellungen") == "<size=70%>Einstellungen"
    assert fit_label("History", "Verlauf") == "Verlauf"                    # not longer
    assert fit_label("Continue", "Weiter") == "Weiter"
    assert fit_label("Back", "<size=90%>Zurück") == "<size=90%>Zurück"
    assert fit_label("<b>Back</b>", "<b>Zurück</b>") == "<size=70%><b>Zurück</b>"     # tags do not count
    assert fit_label("<color=red>Back</color>", "<color=red>Zurück</color>").startswith("<size=70%>")
    assert fit_label("Autoplay\n", "Automatische Wiedergabe\n").startswith("<size=")    # trailing newline
    assert fit_label("Two\nlines", "Zwei\nZeilen") == "Zwei\nZeilen"
    long = "This is a much longer sentence of text"
    assert fit_label(long, long + " und mehr") == long + " und mehr"


def test_known_runtime_ids_and_textmeshpro(tmp_path, monkeypatch):
    monkeypatch.setattr(antoolkit, "_known_ui_cache", (frozenset({"u2x"}), frozenset({"u1"})))
    t = _template()
    t["UILocalizations"].append({"guid": "u2x", "originalText": "Use", "text": ""})
    t["UILocalizations"].append({"guid": "u3", "originalText": "Back", "text": ""})
    root, langs = _game(tmp_path, template=t)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    assert "u2x" not in {u.key for u in units["interface"]}
    mem = _memory(tmp_path, {"Continue": "Fortsetzen", "Back": "Zurück"})
    p.build(inst, units, mods, mem, "de", {}, "")
    data = json.loads((langs / OUTPUT_NAME).read_text(encoding="utf-8"))
    ui = {x["guid"]: x["text"] for x in data["UILocalizations"]}
    assert "u2x" not in ui
    assert ui["u1"] == "<size=80%>Fortsetzen"                  # TextMeshPro: shrunk
    assert ui["u3"] == "Zurück"                                # unknown/legacy Text: unchanged


def test_shipped_known_ui_file():
    runtime, tmp = antoolkit._known_ui()
    assert "fa183eac-ac36-40f0-8904-2742ac91fcf8" in runtime   # item menu template ("Use")
    assert len(tmp) > 100


def test_empty_translation_keeps_the_original():
    out, n = antoolkit.translate_template(_template(), lambda raw: "")
    assert out["UILocalizations"][0]["text"] == out["UILocalizations"][0]["originalText"]
    assert n == 0


def test_items_sharing_one_id_are_left_out(tmp_path):
    t = _template()
    t["Items"] += [{"Id": "S", "Name": "Holy Armor", "Description": "", "TranslatedName": "", "TranslatedDescription": ""},
                   {"Id": "S", "Name": "Sheer Swimsuit", "Description": "", "TranslatedName": "", "TranslatedDescription": ""},
                   {"Id": "D", "Name": "Pear", "Description": "", "TranslatedName": "", "TranslatedDescription": ""},
                   {"Id": "D", "Name": "Pear", "Description": "", "TranslatedName": "", "TranslatedDescription": ""}]
    root, langs = _game(tmp_path, template=t)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    keys = {u.key for u in units["content"]}
    assert "S" not in keys and "D" in keys
    p.build(inst, units, mods, _memory(tmp_path, {"Sheer Swimsuit": "Badeanzug", "Pear": "Birne"}), "de", {}, "")
    items = json.loads((langs / OUTPUT_NAME).read_text(encoding="utf-8"))["Items"]
    # the game would show the last name for every item with id S; without the entry each shows its own
    assert [x["Id"] for x in items if x["Id"] in ("S", "D")] == ["D", "D"]
    assert {x["TranslatedName"] for x in items if x["Id"] == "D"} == {"Birne"}


# IL of DialogueHistory's OnChoiceSelected lambda (Third Crisis 1.1.0, offsets 0x07..0x41), tokens made up
def _tok(n: int, table: int) -> bytes:
    return n.to_bytes(3, "little") + bytes([table])


HISTORY_IL = (b"\x28" + _tok(1, 0x0A) + b"\x2C\x34"
              + b"\x03\x7B" + _tok(2, 4) + b"\x7B" + _tok(3, 4) + b"\x7B" + _tok(4, 4)
              + b"\x03\x7B" + _tok(2, 4) + b"\x7B" + _tok(5, 4)
              + b"\x03\x7B" + _tok(6, 4)
              + b"\x28" + _tok(7, 0x06) + b"\x0C"
              + b"\x08\x28" + _tok(8, 0x0A) + b"\x2C\x03\x06\x2B\x01\x08\x0A")


def test_history_fix_patch():
    from lokingual.plugins.antoolkit import historyfix
    data = b"\x00" * 50 + b"\x03\x7B" + _tok(9, 4) + b"\x0A" + HISTORY_IL + b"\x28" + b"\x00" * 50
    new, state = historyfix.patch(data)
    assert state == "patched" and len(new) == len(data) and new != data
    start = data.index(HISTORY_IL)
    body = new[start:start + len(HISTORY_IL)]
    assert body.startswith(HISTORY_IL[:7])                               # RequiresTranslation check kept
    assert body[7:14] == b"\x03\x7B" + _tok(2, 4) + b"\x25"              # then choice.Owner is checked
    assert body.endswith(b"\x0A\x2B\x01\x26")
    assert new[:start] == data[:start] and new[start + len(HISTORY_IL):] == data[start + len(HISTORY_IL):]
    assert historyfix.patch(new) == (new, "already")
    assert historyfix.patch(data + HISTORY_IL)[1] == "unknown"          # two matches: leave it alone
    assert historyfix.patch(b"nothing")[1] == "unknown"


def test_build_applies_history_fix_once(tmp_path):
    root, langs = _game(tmp_path)
    dll = root / "My Game_Data" / "Managed" / "Assembly-CSharp.dll"
    original = dll.read_bytes() + HISTORY_IL
    dll.write_bytes(original)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")
    assert not any("fix" in w for w in res.warnings)
    backup = dll.parent / antoolkit.HISTORY_FIX_BACKUP
    assert backup.read_bytes() == original and dll.read_bytes() != original
    patched = dll.read_bytes()
    p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")
    assert dll.read_bytes() == patched and backup.read_bytes() == original


def test_build_warns_when_the_code_is_unknown(tmp_path):
    root, langs = _game(tmp_path)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")
    assert any("not applied" in w for w in res.warnings)
    assert not (root / "My Game_Data" / "Managed" / antoolkit.HISTORY_FIX_BACKUP).exists()


def test_history_fix_token_tables_must_fit():
    from lokingual.plugins.antoolkit import historyfix
    bad = HISTORY_IL.replace(_tok(2, 4), _tok(2, 0x0A))                 # Owner is no field token
    assert historyfix.patch(b"\x00" * 9 + bad)[1] == "unknown"


def test_history_fix_problems_are_warnings(tmp_path, monkeypatch):
    root, langs = _game(tmp_path)
    managed = root / "My Game_Data" / "Managed"
    dll = managed / "Assembly-CSharp.dll"
    original = dll.read_bytes() + HISTORY_IL
    dll.write_bytes(original)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)

    def locked(*_a, **_k):
        raise PermissionError("in use")
    monkeypatch.setattr(antoolkit, "atomic_write_bytes", locked)
    res = p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")
    assert any("Close the game" in w for w in res.warnings)
    assert dll.read_bytes() == original and (langs / OUTPUT_NAME).exists()
    assert [f.name for f in managed.iterdir()] == ["Assembly-CSharp.dll"]   # nothing left behind


def test_history_fix_after_an_unknown_update(tmp_path):
    root, langs = _game(tmp_path)
    managed = root / "My Game_Data" / "Managed"
    (managed / antoolkit.HISTORY_FIX_BACKUP).write_bytes(b"old version")
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, _memory(tmp_path, {}), "de", {}, "")
    assert any("do not copy it back" in w for w in res.warnings)
