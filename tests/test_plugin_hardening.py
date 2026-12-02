"""Security hardening, correctness and scan-performance tests for plugins/base, plugins/__init__ and rimworld."""
from __future__ import annotations

import os
import stat
import xml.etree.ElementTree as ET
import zipfile

import pytest

import lokingual.plugins as plugins_pkg
import lokingual.plugins.rimworld as rw_mod
from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.core.units import ModInfo, TextUnit
from lokingual.plugins import load_plugins
from lokingual.plugins.base import GameInstall, GamePlugin, free_file, free_path, inside, safe_name
from lokingual.plugins.rimworld import RimWorldPlugin, _SafeXMLParser, _safe_fromstring, _safe_parse, _ver_key


def _make_install(tmp_path, version: str = "1.6.4871"):
    game = tmp_path / "RimWorld"
    (game / "Mods").mkdir(parents=True, exist_ok=True)
    (game / "Version.txt").write_text(version, encoding="utf-8")
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(game), "config_path": str(tmp_path / "cfg")})[0]
    return p, game, inst


def _add_mod(game, folder: str, name: str = "Test Mod", pid: str = "test.mod", files: dict[str, str] | None = None):
    m = game / "Mods" / folder
    (m / "About").mkdir(parents=True, exist_ok=True)
    (m / "About" / "About.xml").write_text(
        f"<ModMetaData><name>{name}</name><packageId>{pid}</packageId></ModMetaData>", encoding="utf-8"
    )
    for rel, content in (files or {}).items():
        dest = m / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    return m


# ------------------------------------------------------------------ 1. Safe XML
def test_safe_xml_rejects_dtd_and_entities_but_parses_normal_xml(tmp_path):
    bomb = b'<!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>'
    with pytest.raises(ET.ParseError, match="DTDs are not allowed"):
        _safe_fromstring(bomb)

    f = tmp_path / "bomb.xml"
    f.write_bytes(bomb)
    with pytest.raises(ET.ParseError, match="DTDs are not allowed"):
        _safe_parse(str(f))

    ext = tmp_path / "ext.xml"
    ext.write_bytes(b'<!DOCTYPE x SYSTEM "file:///etc/passwd"><x/>')
    with pytest.raises(ET.ParseError, match="DTDs are not allowed"):
        _safe_parse(str(ext))

    ok = tmp_path / "ok.xml"
    ok.write_text('<Defs><ThingDef><defName>A</defName><label>Rock &amp; Stone</label></ThingDef></Defs>',
                  encoding="utf-8")
    root = _safe_parse(str(ok)).getroot()
    assert root.findtext("ThingDef/label") == "Rock & Stone"
    assert _safe_fromstring(b"<LanguageData><K>Hi &lt;there&gt;</K></LanguageData>").findtext("K") == "Hi <there>"


def test_safe_xml_guard_stops_after_root_start_tag(tmp_path):
    parser = _SafeXMLParser()
    parser.feed(b'<?xml version="1.0" encoding="utf-8"?>\n<!-- header comment -->\n')
    assert not parser.done and parser.guard_feeds == 1
    parser.feed(b"<Defs><ThingDef><defName>T0</defName><label>item 0</label></ThingDef>")
    assert parser.done and parser.guard_feeds == 2
    for i in range(1, 20):
        parser.feed(f"<ThingDef><defName>T{i}</defName><label>item {i}</label></ThingDef>".encode())
    parser.feed(b"</Defs>")
    el = parser.close()
    assert parser.guard_feeds == 2
    assert len(el) == 20

    # Also verify large single-buffer feed stops slicing once the root start tag is seen
    big = b"<Defs>" + (b"<ThingDef><defName>X</defName><label>hello</label></ThingDef>" * 5000) + b"</Defs>"
    p2 = _SafeXMLParser()
    p2.feed(big)
    root = p2.close()
    assert p2.done and p2.guard_feeds == 1 and len(root) == 5000


def test_parse_catches_recursion_error_and_dtd_without_aborting_scan(tmp_path, monkeypatch):
    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "m1", files={
        "Defs/bomb.xml": '<!DOCTYPE x [<!ENTITY a "aaaa">]><Defs>&a;</Defs>',
        "Defs/good.xml": "<Defs><ThingDef><defName>Good</defName><label>Valid item</label></ThingDef></Defs>",
    })
    mod = p.list_mods(inst, {})[0]
    units = p.extract(inst, mod)
    assert [(u.key, u.source) for u in units] == [("Good.label", "Valid item")]

    real_safe = rw_mod._safe_parse
    monkeypatch.setattr(rw_mod, "_safe_parse", lambda path: (_ for _ in ()).throw(RecursionError("deep")))
    assert RimWorldPlugin._parse(str(game / "Mods" / "m1" / "Defs" / "good.xml")) is None
    monkeypatch.setattr(rw_mod, "_safe_parse", real_safe)


# ------------------------------------------------- 2. LoadFolders & version key
def test_load_folders_drops_traversal_drive_absolute_and_normalises_backslash(tmp_path):
    outside = tmp_path / "outside"
    (outside / "Defs").mkdir(parents=True)
    (outside / "Defs" / "secret.xml").write_text(
        "<Defs><ThingDef><defName>Secret</defName><label>Secret label</label></ThingDef></Defs>", encoding="utf-8"
    )
    p, game, inst = _make_install(tmp_path)
    mod_dir = _add_mod(game, "m1", files={
        "LoadFolders.xml": (
            "<loadFolders><v1.6>"
            "<li>../../outside</li>"
            "<li>a/../../outside</li>"
            "<li>/etc</li>"
            r"<li>C:\x</li>"
            r"<li>\1.6\Sub\</li>"
            "<li>escape_link</li>"
            "</v1.6></loadFolders>"
        ),
        "1.6/Sub/Defs/d.xml": "<Defs><ThingDef><defName>SubItem</defName><label>Sub label</label></ThingDef></Defs>",
    })
    # Note: "\1.6\Sub\" starts with backslash -> becomes "/1.6/Sub/" which is absolute and dropped;
    # test "1.6\Sub" explicitly too:
    (mod_dir / "LoadFolders.xml").write_text(
        "<loadFolders><v1.6>"
        "<li>../../outside</li>"
        "<li>/etc</li>"
        r"<li>C:\x</li>"
        r"<li>1.6\Sub</li>"
        "<li>escape_link</li>"
        "</v1.6></loadFolders>",
        encoding="utf-8",
    )
    os.symlink(str(outside), str(mod_dir / "escape_link"))

    folders = p._load_folders(str(mod_dir), "1.6", set())
    assert folders == ["1.6/Sub"]
    mod = p.list_mods(inst, {})[0]
    units = p.extract(inst, mod)
    assert [(u.key, u.source) for u in units] == [("SubItem.label", "Sub label")]


def test_broken_load_folders_falls_back_to_defaults(tmp_path):
    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "m1", files={
        "LoadFolders.xml": "<loadFolders><v1.6><li>broken",
        "Common/Defs/c.xml": "<Defs><ThingDef><defName>FromCommon</defName><label>Common text</label></ThingDef></Defs>",
        "1.6/Defs/v.xml": "<Defs><ThingDef><defName>FromVer</defName><label>Version text</label></ThingDef></Defs>",
    })
    mod = p.list_mods(inst, {})[0]
    units = p.extract(inst, mod)
    assert {(u.key, u.source) for u in units} == {
        ("FromCommon.label", "Common text"),
        ("FromVer.label", "Version text"),
    }
    assert p._load_folders(str(tmp_path / "does_not_exist"), "1.6", set()) == ["", "Common"]


def test_version_ordering_1_6_vs_1_10(tmp_path):
    assert _ver_key("1.6") < _ver_key("1.10")
    assert _ver_key("v1.9") < _ver_key("v1.10")

    # Without LoadFolders.xml (directory scan)
    p6, game6, inst6 = _make_install(tmp_path / "g6", version="1.6.1000")
    _add_mod(game6, "m", files={
        "1.6/Defs/d.xml": "<Defs><ThingDef><defName>T</defName><label>six text</label></ThingDef></Defs>",
        "1.10/Defs/d.xml": "<Defs><ThingDef><defName>T</defName><label>ten text</label></ThingDef></Defs>",
    })
    m6 = p6.list_mods(inst6, {})[0]
    assert [(u.key, u.source) for u in p6.extract(inst6, m6)] == [("T.label", "six text")]

    p10, game10, inst10 = _make_install(tmp_path / "g10", version="1.10.2000")
    _add_mod(game10, "m", files={
        "1.6/Defs/d.xml": "<Defs><ThingDef><defName>T</defName><label>six text</label></ThingDef></Defs>",
        "1.10/Defs/d.xml": "<Defs><ThingDef><defName>T</defName><label>ten text</label></ThingDef></Defs>",
    })
    m10 = p10.list_mods(inst10, {})[0]
    assert [(u.key, u.source) for u in p10.extract(inst10, m10)] == [("T.label", "ten text")]

    # With LoadFolders.xml fallback tags (<v1.6> vs <v1.10>, and game at 1.6 vs 1.11)
    p_lf, game_lf, inst_lf6 = _make_install(tmp_path / "glf", version="1.6.0")
    mod_lf = _add_mod(game_lf, "m", files={
        "LoadFolders.xml": "<loadFolders><v1.6><li>1.6</li></v1.6><v1.10><li>1.10</li></v1.10></loadFolders>",
        "1.6/Defs/d.xml": "<Defs><ThingDef><defName>T</defName><label>six lf</label></ThingDef></Defs>",
        "1.10/Defs/d.xml": "<Defs><ThingDef><defName>T</defName><label>ten lf</label></ThingDef></Defs>",
    })
    assert p_lf._load_folders(str(mod_lf), "1.6", set()) == ["1.6"]
    assert p_lf._load_folders(str(mod_lf), "1.10", set()) == ["1.10"]
    assert p_lf._load_folders(str(mod_lf), "1.11", set()) == ["1.10"]


# ------------------------------------ 3. Def type names, invalid keys & control chars
def test_invalid_defname_skipped_with_warning_and_other_mods_still_build(tmp_path):
    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "badmod", name="Bad Mod", pid="bad.mod", files={
        "Defs/d.xml": (
            "<Defs>"
            "<ThingDef><defName>9mm Bullet</defName><label>Nine mm bullet</label></ThingDef>"
            "<RulePackDef><defName>9mm Rules</defName><rulePack><rulesStrings>"
            "<li>r_logentry->Shot fired.</li></rulesStrings></rulePack></RulePackDef>"
            "</Defs>"
        )
    })
    _add_mod(game, "goodmod", name="Good Mod", pid="good.mod", files={
        "Defs/d.xml": "<Defs><ThingDef><defName>GoodGun</defName><label>Good rifle</label></ThingDef></Defs>"
    })
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Nine mm bullet", "Neun-mm-Kugel", TRANSLATED)
    mem.set("Shot fired.", "Schuss abgefeuert.", TRANSLATED)
    mem.set("Good rifle", "Gutes Gewehr", TRANSLATED)

    res = p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == []
    assert res.entries == 1
    assert res.mods == [("Good Mod", 1)]
    assert any("9mm Bullet" in w for w in res.warnings)
    assert any("9mm Rules" in w for w in res.warnings)
    built = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected", "ThingDef",
                         "GoodMod_ThingDef.xml")
    assert _safe_parse(built).getroot().findtext("GoodGun.label") == "Gutes Gewehr"


def test_control_chars_stripped_in_translations(tmp_path):
    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "m1", files={
        "Defs/d.xml": "<Defs><ThingDef><defName>Bell</defName><label>Ring bell</label></ThingDef></Defs>",
        "Languages/English/Keyed/k.xml": "<LanguageData><K_Bell>Keyed bell</K_Bell></LanguageData>",
    })
    mod = p.list_mods(inst, {})[0]
    units = {"m1": p.extract(inst, mod)}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Ring bell", "Klingel\x07\x00\x0b\x1f\tweiter\nhier", TRANSLATED)
    mem.set("Keyed bell", "Taste\x07ok", TRANSLATED)

    res = p.build(inst, units, {"m1": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == []
    def_xml = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected", "ThingDef",
                           "TestMod_ThingDef.xml")
    keyed_xml = os.path.join(res.output_path, "Languages", "German (Deutsch)", "Keyed", "TestMod.xml")
    assert _safe_parse(def_xml).getroot().findtext("Bell.label") == "Klingel\tweiter\nhier"
    assert _safe_parse(keyed_xml).getroot().findtext("K_Bell") == "Tasteok"

    out = p.export(inst, units, {"m1": mod}, mem, "de", ["m1"], "author_folder", str(tmp_path / "exp"))
    assert len(out) == 1


def test_namespaced_def_and_keyed_produce_nothing_outside_definjected(tmp_path):
    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "nsmod", files={
        "Defs/d.xml": (
            '<Defs>'
            '<ThingDef xmlns="../../evil"><defName>Evil</defName><label>Evil label</label></ThingDef>'
            '<ThingDef><defName>Safe</defName><label>Safe label</label></ThingDef>'
            '</Defs>'
        ),
        "Languages/English/Keyed/k.xml": (
            '<LanguageData><EvilKey xmlns="../../evil">Evil keyed</EvilKey>'
            '<SafeKey>Safe keyed</SafeKey></LanguageData>'
        ),
    })
    mod = p.list_mods(inst, {})[0]
    extracted = p.extract(inst, mod)
    assert {(u.key, u.source) for u in extracted} == {("Safe.label", "Safe label"), ("SafeKey", "Safe keyed")}

    # Even if a pre-existing scan has a namespaced type, _render skips it with a warning and writes nothing outside
    crafted = extracted + [
        TextUnit("nsmod", "def", "Evil.label", "Evil label", "", "label", {"type": "{../../evil}ThingDef", "defName": "Evil"})
    ]
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Evil label", "Böse", TRANSLATED)
    mem.set("Safe label", "Sicher", TRANSLATED)
    res = p.build(inst, {"nsmod": crafted}, {"nsmod": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == []
    assert any("{../../evil}ThingDef" in w for w in res.warnings)
    lang_root = os.path.join(res.output_path, "Languages", "German (Deutsch)")
    for dp, _, fn in os.walk(res.output_path):
        for f in fn:
            full = os.path.join(dp, f)
            assert inside(full, res.output_path)
            if f.endswith("_ThingDef.xml"):
                assert inside(full, os.path.join(lang_root, "DefInjected"))


def test_keyed_tags_with_dots_and_hyphens_extracted_built_and_exported(tmp_path):
    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "vfemod", name="VFE Mod", pid="vfe.mod", files={
        "Languages/English/Keyed/vfe.xml": (
            "<LanguageData>"
            "<VFE.SomeKey>Hello</VFE.SomeKey>"
            "<Mod_Key-Name>Welcome friend</Mod_Key-Name>"
            "</LanguageData>"
        ),
    })
    mod = p.list_mods(inst, {})[0]
    units = p.extract(inst, mod)
    assert {(u.key, u.source) for u in units} == {
        ("VFE.SomeKey", "Hello"),
        ("Mod_Key-Name", "Welcome friend"),
    }
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Hello", "Hallo", TRANSLATED)
    mem.set("Welcome friend", "Willkommen Freund", TRANSLATED)

    res = p.build(inst, {"vfemod": units}, {"vfemod": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and res.warnings == []
    keyed_file = os.path.join(res.output_path, "Languages", "German (Deutsch)", "Keyed", "VFEMod.xml")
    built_root = _safe_parse(keyed_file).getroot()
    assert built_root.findtext("VFE.SomeKey") == "Hallo"
    assert built_root.findtext("Mod_Key-Name") == "Willkommen Freund"

    out = p.export(inst, {"vfemod": units}, {"vfemod": mod}, mem, "de", ["vfemod"],
                   "author_folder", str(tmp_path / "exp"))
    exp_keyed = os.path.join(out[0], "Languages", "German (Deutsch)", "Keyed", "vfe.xml")
    assert _safe_parse(exp_keyed).getroot().findtext("VFE.SomeKey") == "Hallo"


# ------------------------------------ 4. Writes stay inside & symlink traversal
def test_symlinks_inside_mod_extracted_and_outside_mod_skipped(tmp_path):
    outside = tmp_path / "outside"
    (outside / "Defs").mkdir(parents=True)
    secret_xml = outside / "Defs" / "secret.xml"
    secret_xml.write_text("<Defs><ThingDef><defName>Leak</defName><label>Leaked secret</label></ThingDef></Defs>",
                          encoding="utf-8")

    p, game, inst = _make_install(tmp_path)
    # Mod 1: load folder 1.6 -> 1.5 inside the mod IS extracted; file/subdir symlinks outside the mod are NOT
    m_in = _add_mod(game, "inmod", name="In Mod", pid="in.mod", files={
        "1.5/Defs/v.xml": "<Defs><ThingDef><defName>InVer</defName><label>Inside symlinked ver</label></ThingDef></Defs>",
        "Defs/ok.xml": "<Defs><ThingDef><defName>Ok</defName><label>Ok text</label></ThingDef></Defs>",
    })
    os.symlink(str(m_in / "1.5"), str(m_in / "1.6"))
    os.symlink(str(secret_xml), str(m_in / "Defs" / "leak.xml"))
    os.symlink(str(outside / "Defs"), str(m_in / "Defs" / "linked_sub"))

    # Mod 2: load folder 1.6 -> outside folder is NOT extracted
    m_out = _add_mod(game, "outmod", name="Out Mod", pid="out.mod", files={
        "Defs/base.xml": "<Defs><ThingDef><defName>BaseOnly</defName><label>Base text</label></ThingDef></Defs>",
    })
    os.symlink(str(outside), str(m_out / "1.6"))

    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    assert {(u.key, u.source) for u in p.extract(inst, mods["inmod"])} == {
        ("InVer.label", "Inside symlinked ver"),
        ("Ok.label", "Ok text"),
    }
    assert [(u.key, u.source) for u in p.extract(inst, mods["outmod"])] == [("BaseOnly.label", "Base text")]


def test_build_and_export_reject_paths_outside_root(tmp_path, monkeypatch):
    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "m1", files={
        "Defs/d.xml": "<Defs><ThingDef><defName>A</defName><label>Hello world</label></ThingDef></Defs>",
    })
    mod = p.list_mods(inst, {})[0]
    units = {"m1": p.extract(inst, mod)}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Hello world", "Hallo Welt", TRANSLATED)

    # Base exchange export with traversal in lang
    with pytest.raises(ValueError):
        p.export(inst, units, {"m1": mod}, mem, "../../escape", ["m1"], "lokingual_file", str(tmp_path / "out"))

    # Defence-in-depth if _render ever returned a relative path with ..
    monkeypatch.setattr(
        p, "_render",
        lambda *a, **k: ({"../../escape.xml": '<?xml version="1.0"?><LanguageData/>'}, [("Test Mod", 1)], 1),
    )
    with pytest.raises(ValueError):
        p.build(inst, units, {"m1": mod}, mem, "de", {}, str(tmp_path / "bk"))
    with pytest.raises(ValueError):
        p.export(inst, units, {"m1": mod}, mem, "de", ["m1"], "author_folder", str(tmp_path / "out"))
    assert not (tmp_path / "escape.xml").exists()


# ----------------------------------------------------- 5. Target folder name
def test_target_dir_name_sanitises_and_handles_braces(tmp_path, monkeypatch):
    assert RimWorldPlugin.target_dir_name({"target_mod": "../evil", "_lang": "de"}) == ".._evil"
    assert RimWorldPlugin.target_dir_name({"target_mod": "{language}", "_lang": "de"}) == "{language}"
    assert RimWorldPlugin.target_dir_name({"target_mod": "{unclosed", "_lang": "fr"}) == "{unclosed"
    assert RimWorldPlugin.target_dir_name({"target_mod": "..", "_lang": "fr"}) == "Lokingual-fr"
    assert RimWorldPlugin.target_dir_name({"target_mod": ".", "_lang": "de"}) == "Lokingual-de"
    assert RimWorldPlugin.target_dir_name({"target_mod": "   ", "_lang": "de"}) == "Lokingual-de"

    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "m1", files={
        "Defs/d.xml": "<Defs><ThingDef><defName>A</defName><label>Hello world</label></ThingDef></Defs>",
    })
    mod = p.list_mods(inst, {})[0]
    units = {"m1": p.extract(inst, mod)}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Hello world", "Hallo Welt", TRANSLATED)

    for tm in ("../evil", "{language}", ".."):
        res = p.build(inst, units, {"m1": mod}, mem, "de", {"target_mod": tm}, str(tmp_path / "bk"))
        assert inside(res.output_path, str(game / "Mods"))
        assert os.path.realpath(res.output_path) != os.path.realpath(str(game / "Mods"))

    # Symlink target escaping Mods is refused
    outside = tmp_path / "outside_target"
    outside.mkdir()
    os.symlink(str(outside), str(game / "Mods" / "SymTarget"))
    with pytest.raises(ValueError):
        p.build(inst, units, {"m1": mod}, mem, "de", {"target_mod": "SymTarget"}, str(tmp_path / "bk"))

    monkeypatch.setattr(RimWorldPlugin, "target_dir_name", staticmethod(lambda _s: ".."))
    with pytest.raises(ValueError):
        p.build(inst, units, {"m1": mod}, mem, "de", {}, str(tmp_path / "bk"))


# ---------------------------------------------- 6. Backup collisions in build()
def test_build_backups_in_same_second_do_not_collide(tmp_path, monkeypatch):
    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "m1", files={
        "Defs/d.xml": "<Defs><ThingDef><defName>A</defName><label>Hello world</label></ThingDef></Defs>",
    })
    mod = p.list_mods(inst, {})[0]
    units = {"m1": p.extract(inst, mod)}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Hello world", "Hallo Welt", TRANSLATED)

    monkeypatch.setattr(rw_mod.time, "strftime", lambda _fmt: "20261202-120000")
    bk = tmp_path / "bk"
    r1 = p.build(inst, units, {"m1": mod}, mem, "de", {}, str(bk))
    r2 = p.build(inst, units, {"m1": mod}, mem, "de", {}, str(bk))
    r3 = p.build(inst, units, {"m1": mod}, mem, "de", {}, str(bk))
    r4 = p.build(inst, units, {"m1": mod}, mem, "de", {}, str(bk))

    assert r1.backup_path == ""
    assert r2.backup_path == str(bk / "20261202-120000")
    assert r3.backup_path == str(bk / "20261202-120000.2")
    assert r4.backup_path == str(bk / "20261202-120000.3")
    for b in (r2.backup_path, r3.backup_path, r4.backup_path):
        assert os.path.isdir(os.path.join(b, "DefInjected"))
        assert not os.path.exists(os.path.join(b, "German (Deutsch)"))


# ---------------------------------------- 7. free_path & (2) reuse & symlinks
def test_free_path_reuses_numbered_lokingual_export_and_skips_symlinks(tmp_path):
    assert free_file is free_path

    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "m1", name="Test Mod", pid="test.mod", files={
        "Defs/d.xml": "<Defs><ThingDef><defName>A</defName><label>Hello world</label></ThingDef></Defs>",
    })
    mod = p.list_mods(inst, {})[0]
    units = {"m1": p.extract(inst, mod)}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Hello world", "Hallo Welt", TRANSLATED)

    # Folder export: "Test Mod" is foreign -> writes "Test Mod (2)", re-export reuses "Test Mod (2)"
    dest = tmp_path / "out"
    (dest / "Test Mod").mkdir(parents=True)
    (dest / "Test Mod" / "foreign.txt").write_text("keep", encoding="utf-8")
    first = p.export(inst, units, {"m1": mod}, mem, "de", ["m1"], "author_folder", str(dest))
    second = p.export(inst, units, {"m1": mod}, mem, "de", ["m1"], "author_folder", str(dest))
    assert first == [str(dest / "Test Mod (2)")]
    assert second == [str(dest / "Test Mod (2)")]
    assert not (dest / "Test Mod (3)").exists()

    # Zip export: foreign .zip at base -> writes " (2).zip", re-export reuses " (2).zip"
    zdest = tmp_path / "zout"
    zdest.mkdir()
    base_zip = zdest / "Test Mod German translation.zip"
    base_zip.write_bytes(b"not our zip")
    zf1 = p.export(inst, units, {"m1": mod}, mem, "de", ["m1"], "standalone_mod", str(zdest), zip=True)
    zf2 = p.export(inst, units, {"m1": mod}, mem, "de", ["m1"], "standalone_mod", str(zdest), zip=True)
    assert zf1 == [str(zdest / "Test Mod German translation (2).zip")]
    assert zf2 == zf1
    assert not (zdest / "Test Mod German translation (3).zip").exists()

    # Symlinks (even dangling or pointing to an earlier export) are treated as occupied, never ours
    sdest = tmp_path / "sout"
    sdest.mkdir()
    os.symlink(str(dest / "Test Mod (2)"), str(sdest / "Test Mod"))
    os.symlink(str(tmp_path / "dangling"), str(sdest / "Test Mod (2)"))
    assert free_path(str(sdest / "Test Mod"), lambda _p: True, folder=True) == str(sdest / "Test Mod (3)")

    # Extension semantics: folders (none), .zip (.zip), files (from first dot)
    ext_dir = tmp_path / "ext"
    (ext_dir / "My.Mod").mkdir(parents=True)
    (ext_dir / "My.Mod.zip").write_bytes(b"x")
    (ext_dir / "My.de.lokingual.json").write_text("x", encoding="utf-8")
    assert free_path(str(ext_dir / "My.Mod"), lambda _p: False) == str(ext_dir / "My.Mod (2)")
    assert free_path(str(ext_dir / "My.Mod.zip"), lambda _p: False) == str(ext_dir / "My.Mod (2).zip")
    assert free_path(str(ext_dir / "My.de.lokingual.json"), lambda _p: False) == str(ext_dir / "My (2).de.lokingual.json")


# ---------------------------------------------- 8. Zip guard in _is_lokingual_export
def test_zip_guard_rejects_oversized_credits_too_many_entries_and_symlinks(tmp_path):
    base = "Test Mod"
    marker = "Machine translated with Lokingual\n"

    big_zip = tmp_path / "big.zip"
    with zipfile.ZipFile(big_zip, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{base}/CREDITS.txt", marker + ("x" * 2_100_000))
        z.writestr(f"{base}/Languages/German (Deutsch)/Keyed/a.xml", "<LanguageData/>")
    assert RimWorldPlugin._is_lokingual_export(str(big_zip), base) is False

    many_zip = tmp_path / "many.zip"
    with zipfile.ZipFile(many_zip, "w", zipfile.ZIP_STORED) as z:
        z.writestr(f"{base}/CREDITS.txt", marker)
        for i in range(10_001):
            z.writestr(f"{base}/Languages/German (Deutsch)/Keyed/f{i}.xml", "")
    assert RimWorldPlugin._is_lokingual_export(str(many_zip), base) is False

    sym_member_zip = tmp_path / "sym_member.zip"
    with zipfile.ZipFile(sym_member_zip, "w") as z:
        z.writestr(f"{base}/CREDITS.txt", marker)
        zi = zipfile.ZipInfo(f"{base}/Languages/German (Deutsch)/Keyed/link.xml")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(zi, "/etc/passwd")
    assert RimWorldPlugin._is_lokingual_export(str(sym_member_zip), base) is False

    valid_zip = tmp_path / "valid.zip"
    with zipfile.ZipFile(valid_zip, "w") as z:
        z.writestr(f"{base}/CREDITS.txt", marker)
        z.writestr(f"{base}/Languages/German (Deutsch)/Keyed/a.xml", "<LanguageData/>")
    assert RimWorldPlugin._is_lokingual_export(str(valid_zip), base) is True

    link_to_valid = tmp_path / "link.zip"
    os.symlink(str(valid_zip), str(link_to_valid))
    assert RimWorldPlugin._is_lokingual_export(str(link_to_valid), base) is False


# ---------------------------------------------------- 9. Scan performance
def test_about_and_mods_config_parsed_at_most_once_across_extract_calls(tmp_path, monkeypatch):
    p, game, inst = _make_install(tmp_path)
    (game / "Data" / "Core" / "Defs").mkdir(parents=True)
    (game / "Data" / "Core" / "Defs" / "c.xml").write_text("<Defs/>", encoding="utf-8")
    (game / "Data" / "Biotech" / "About").mkdir(parents=True)
    (game / "Data" / "Biotech" / "About" / "About.xml").write_text(
        "<ModMetaData><packageId>ludeon.rimworld.biotech</packageId></ModMetaData>", encoding="utf-8"
    )
    for i in range(3):
        _add_mod(game, f"mod{i}", name=f"Mod {i}", pid=f"author.mod{i}", files={
            "Defs/d.xml": f"<Defs><ThingDef><defName>T_{i}</defName><label>Label {i}</label></ThingDef></Defs>"
        })
    cfg_dir = tmp_path / "cfg" / "Config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "ModsConfig.xml").write_text(
        "<ModsConfigData><activeMods><li>ludeon.rimworld</li><li>author.mod0</li>"
        "<li>author.mod1</li></activeMods></ModsConfigData>",
        encoding="utf-8",
    )

    parsed: list[str] = []
    real_safe_parse = rw_mod._safe_parse

    def counting_parse(path: str):
        parsed.append(path)
        return real_safe_parse(path)

    monkeypatch.setattr(rw_mod, "_safe_parse", counting_parse)

    mods = p.list_mods(inst, {"only_active": True})
    assert [m.mod_id for m in mods] == ["mod0", "mod1"]
    assert sum(1 for x in parsed if x.endswith("ModsConfig.xml")) == 1

    parsed.clear()
    p.begin_scan(inst, {})
    all_mods = p.list_mods(inst, {})
    for m in all_mods:
        p.extract(inst, m)
    for m in all_mods:
        p.extract(inst, m)

    about_counts: dict[str, int] = {}
    for x in parsed:
        if x.endswith("About.xml"):
            about_counts[x] = about_counts.get(x, 0) + 1
    assert len(about_counts) == 4  # Biotech + 3 mods
    assert all(c == 1 for c in about_counts.values()), about_counts
    assert sum(1 for x in parsed if x.endswith("ModsConfig.xml")) == 1

    # _def_owners returns {} immediately when len(units) <= 1 without calling _packages
    monkeypatch.setattr(p, "_packages", lambda _i: (_ for _ in ()).throw(AssertionError("_packages called")))
    assert p._def_owners(inst, {}, {}) == {}
    assert p._def_owners(inst, {"mod0": []}, {"mod0": all_mods[0]}) == {}


# ---------------------------------------------- 10. Twin display names in build
def test_build_load_after_records_only_actually_written_mod_id(tmp_path):
    p, game, inst = _make_install(tmp_path)
    _add_mod(game, "m1", name="Same Name", pid="pkg.one", files={
        "Defs/d.xml": "<Defs><ThingDef><defName>A</defName><label>First mod text</label></ThingDef></Defs>"
    })
    _add_mod(game, "m2", name="Same Name", pid="pkg.two", files={
        "Defs/d.xml": "<Defs><ThingDef><defName>B</defName><label>Second mod text</label></ThingDef></Defs>"
    })
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("First mod text", "Erster Text", TRANSLATED)

    res = p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "bk"))
    about = _safe_parse(os.path.join(res.output_path, "About", "About.xml")).getroot()
    assert [li.text for li in about.findall("loadAfter/li")] == ["pkg.one"]


# ---------------------------------------------- 11. load_plugins resilience
def test_load_plugins_isolates_errors_and_skips_non_subclasses(monkeypatch, capsys):
    class GoodPlugin(GamePlugin):
        id = "dummy"
        name = "Dummy"

        def detect(self, settings):
            return []

        def list_mods(self, install, settings):
            return []

        def extract(self, install, mod):
            return []

        def build(self, install, units, mods, memory, lang, settings, backup_dir):
            raise NotImplementedError

    class NotASubclass:
        id = "bad_cls"

    class FakeEP:
        def __init__(self, name, loader):
            self.name = name
            self._loader = loader

        def load(self):
            return self._loader()

    eps = [
        FakeEP("broken_ep", lambda: (_ for _ in ()).throw(RuntimeError("boom in load"))),
        FakeEP("not_subclass_ep", lambda: NotASubclass),
        FakeEP("not_type_ep", lambda: "just a string"),
        FakeEP("good_ep", lambda: GoodPlugin),
    ]
    monkeypatch.setattr(plugins_pkg, "entry_points", lambda group: eps)
    found = load_plugins()
    assert "dummy" in found and isinstance(found["dummy"], GoodPlugin)
    assert "rimworld" in found
    assert "bad_cls" not in found

    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(err_lines) == 3
    assert any("broken_ep" in line and "boom in load" in line for line in err_lines)
    assert any("not_subclass_ep" in line for line in err_lines)
    assert any("not_type_ep" in line for line in err_lines)


# -------------------------------------- 12. safe_name Windows reserved names
@pytest.mark.parametrize("raw, expected", [
    ("CON", "_CON"),
    ("con", "_con"),
    ("PRN", "_PRN"),
    ("aux.txt", "_aux.txt"),
    ("NUL.de.lokingual.json", "_NUL.de.lokingual.json"),
    ("COM1", "_COM1"),
    ("com9.xml", "_com9.xml"),
    ("LPT1", "_LPT1"),
    ("lpt9.zip", "_lpt9.zip"),
    ("COM0", "COM0"),
    ("COM10", "COM10"),
    ("LPT0", "LPT0"),
    ("Console", "Console"),
    ("normal.con.txt", "normal.con.txt"),
])
def test_safe_name_windows_reserved(raw, expected):
    assert safe_name(raw) == expected
