"""Export of translations per package (author folder, standalone mod, exchange file) on a fake install."""
import json
import os
import xml.etree.ElementTree as ET
import zipfile

import pytest

from lokingual.core.exchange import (animal_sex_hits, credit_stats, done_entries, import_translations,
                                     read_exchange_file)
from lokingual.core.memory import REVIEWED, TRANSLATED, TranslationMemory
from lokingual.plugins.base import permission_lines, safe_name
from lokingual.plugins.rimworld import RimWorldPlugin

ABOUT = '''<ModMetaData><name>Test Mod</name><packageId>Test.Mod_X</packageId><author>Jane</author>
<url>https://steamcommunity.com/sharedfiles/filedetails/?id=1</url>
<supportedVersions><li>1.5</li><li>1.6</li></supportedVersions>
<description>A test mod.
Translations are welcome, please ask for permission first.
Nothing else here.</description></ModMetaData>'''
DEFS = '''<Defs>
  <ThoughtDef><defName>T_A</defName><stages><li><label>happy</label><description>I feel good.</description></li></stages></ThoughtDef>
  <RulePackDef><defName>R_Test</defName><rulePack><rulesStrings>
    <li>r_logentry->[INITIATOR_nameDef] waved.</li><li>name->Bob</li></rulesStrings></rulePack></RulePackDef>
</Defs>'''
KEYED_A = '<LanguageData><TM_Hello>Hello {0}</TM_Hello></LanguageData>'
KEYED_B = '<LanguageData><TM_Bye>Bye &amp; see you</TM_Bye></LanguageData>'
OTHER_ABOUT = '<ModMetaData><name>Other Mod</name><packageId>other.mod</packageId></ModMetaData>'
OTHER_DEFS = '<Defs><ThoughtDef><defName>T_O</defName><label>other label</label></ThoughtDef></Defs>'

TRANSLATIONS = {"happy": "froh", "Hello {0}": "Hallo {0}", "[INITIATOR_nameDef] waved.": "[INITIATOR_nameDef] winkte.",
                "Bye & see you": "Tschüss & bis bald"}


def make_game(tmp_path, loadfolders=None):
    game = tmp_path / "RimWorld"
    (game / "Version.txt").parent.mkdir(parents=True)
    (game / "Version.txt").write_text("1.6.4871 rev600")
    m = game / "Mods" / "testmod"
    (m / "About").mkdir(parents=True)
    (m / "About" / "About.xml").write_text(ABOUT)
    (m / "About" / "LICENSE.txt").write_text("CC BY-NC")
    (m / "1.6" / "Defs").mkdir(parents=True)
    (m / "1.6" / "Defs" / "d.xml").write_text(DEFS)
    keyed = m / "Languages" / "English" / "Keyed"
    (keyed / "Sub").mkdir(parents=True)
    (keyed / "a.xml").write_text(KEYED_A)
    (keyed / "Sub" / "b.xml").write_text(KEYED_B)
    if loadfolders:
        (m / "LoadFolders.xml").write_text(loadfolders)
    o = game / "Mods" / "other"
    (o / "About").mkdir(parents=True)
    (o / "About" / "About.xml").write_text(OTHER_ABOUT)
    (o / "Defs").mkdir()
    (o / "Defs" / "d.xml").write_text(OTHER_DEFS)
    return game


@pytest.fixture
def setup(tmp_path):
    game = make_game(tmp_path)
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(game), "config_path": str(tmp_path / "cfg")})[0]
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for src, dst in TRANSLATIONS.items():
        mem.set(src, dst, TRANSLATED, "model-a", "prov")
    mem.review("I feel good.", "Mir geht es gut.")
    return p, inst, mods, units, mem, tmp_path


def files_under(path):
    return sorted(os.path.relpath(os.path.join(dp, f), path) for dp, _, fn in os.walk(path) for f in fn)


def test_author_folder(setup):
    p, inst, mods, units, mem, tmp = setup
    dest = tmp / "out"
    paths = p.export(inst, units, mods, mem, "de", ["testmod"], "author_folder", str(dest))
    assert paths == [str(dest / "Test Mod")]
    lang = os.path.join("Languages", "German (Deutsch)")
    assert files_under(paths[0]) == sorted([
        "CREDITS.txt",
        os.path.join(lang, "DefInjected", "RulePackDef", "TestMod_RulePackDef.xml"),
        os.path.join(lang, "DefInjected", "ThoughtDef", "TestMod_ThoughtDef.xml"),
        os.path.join(lang, "Keyed", "a.xml"),
        os.path.join(lang, "Keyed", "Sub", "b.xml")])
    root = os.path.join(paths[0], lang)
    assert ET.parse(os.path.join(root, "Keyed", "Sub", "b.xml")).getroot().find("TM_Bye").text == "Tschüss & bis bald"
    rules = ET.parse(os.path.join(root, "DefInjected", "RulePackDef", "TestMod_RulePackDef.xml")).getroot()
    assert [li.text for li in rules.find("R_Test.rulePack.rulesStrings")] == \
        ["r_logentry->[INITIATOR_nameDef] winkte.", "name->Bob"]          # complete list, untranslated kept
    thoughts = ET.parse(os.path.join(root, "DefInjected", "ThoughtDef", "TestMod_ThoughtDef.xml")).getroot()
    assert thoughts.find("T_A.stages.0.description").text == "Mir geht es gut."
    # nothing besides the export in dest; the other package was not exported
    assert os.listdir(dest) == ["Test Mod"]
    # a second export replaces the earlier Lokingual export in place
    assert p.export(inst, units, mods, mem, "de", ["testmod"], "author_folder", str(dest)) == paths
    assert os.listdir(dest) == ["Test Mod"]


def test_author_folder_does_not_replace_foreign_folder(setup):
    p, inst, mods, units, mem, tmp = setup
    dest = tmp / "out"
    (dest / "Test Mod").mkdir(parents=True)
    (dest / "Test Mod" / "keep.txt").write_text("mine")
    paths = p.export(inst, units, mods, mem, "de", ["testmod"], "author_folder", str(dest))
    assert paths == [str(dest / "Test Mod (2)")]
    assert (dest / "Test Mod" / "keep.txt").read_text() == "mine"


def test_author_folder_respects_loadfolders_without_root(tmp_path):
    game = make_game(tmp_path, "<loadFolders><v1.6><li>Common</li><li>1.6</li></v1.6></loadFolders>")
    m = game / "Mods" / "testmod"
    (m / "Common" / "Languages" / "English" / "Keyed").mkdir(parents=True)
    (m / "Common" / "Languages" / "English" / "Keyed" / "c.xml").write_text(KEYED_A)
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(game), "config_path": str(tmp_path / "cfg")})[0]
    mods = {x.mod_id: x for x in p.list_mods(inst, {})}
    units = {"testmod": p.extract(inst, mods["testmod"])}
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Hello {0}", "Hallo {0}", TRANSLATED, "m")
    out = p.export(inst, units, mods, mem, "de", ["testmod"], "author_folder", str(tmp_path / "out"))
    assert os.path.isfile(os.path.join(out[0], "Common", "Languages", "German (Deutsch)", "Keyed", "c.xml"))


def test_standalone_mod_and_zip(setup):
    p, inst, mods, units, mem, tmp = setup
    dest = tmp / "out"
    paths = p.export(inst, units, mods, mem, "de", ["testmod"], "standalone_mod", str(dest))
    assert paths == [str(dest / "Test Mod German translation")]
    about = ET.parse(os.path.join(paths[0], "About", "About.xml")).getroot()
    assert about.findtext("packageId") == "lokingual.de.test.modx"
    assert [li.text for li in about.find("supportedVersions")] == ["1.5", "1.6"]
    assert [li.text for li in about.find("loadAfter")] == ["test.mod_x"]
    assert about.find("modDependencies/li/packageId").text == "test.mod_x"
    assert "Jane" in about.findtext("description")
    assert os.path.isfile(os.path.join(paths[0], "Languages", "German (Deutsch)", "Keyed", "TestMod.xml"))
    assert os.path.isfile(os.path.join(paths[0], "CREDITS.txt"))

    zdest = tmp / "zipout"
    zpaths = p.export(inst, units, mods, mem, "de", ["testmod"], "standalone_mod", str(zdest), zip=True)
    assert zpaths == [str(zdest / "Test Mod German translation.zip")]
    assert os.listdir(zdest) == ["Test Mod German translation.zip"]        # no staging leftovers
    with zipfile.ZipFile(zpaths[0]) as z:
        names = z.namelist()
    assert "Test Mod German translation/About/About.xml" in names
    assert "Test Mod German translation/CREDITS.txt" in names
    # exporting again overwrites our own ZIP instead of adding "(2)"
    assert p.export(inst, units, mods, mem, "de", ["testmod"], "standalone_mod", str(zdest), zip=True) == zpaths


def test_package_id_sanitised():
    pid = RimWorldPlugin.export_package_id("pt-br", "Some..Author.My-Mod_Name" + "x" * 80)
    assert pid.startswith("lokingual.ptbr.some.author.mymodname") and len(pid) <= 60
    assert ".." not in pid and not pid.endswith(".")


def test_credits_content(setup):
    p, inst, mods, units, mem, tmp = setup
    out = p.export(inst, units, mods, mem, "de", ["testmod"], "author_folder", str(tmp / "out"))
    text = open(os.path.join(out[0], "CREDITS.txt"), encoding="utf-8").read()
    assert "Test Mod" in text and "Jane" in text and "test.mod_x" in text
    assert "https://steamcommunity.com/sharedfiles/filedetails/?id=1" in text
    assert "Machine translated with Lokingual (models: model-a), reviewed by a human: 20 %" in text
    assert "Date: " in text


def test_credit_stats_unknown_model():
    models, pct = credit_stats([{"status": TRANSLATED, "model": ""}, {"status": REVIEWED, "model": "human"},
                                {"status": TRANSLATED, "model": "m"}, {"status": TRANSLATED, "model": "m"}])
    assert models == ["m", "unknown"] and pct == 25


def test_skips_packages_without_translation(setup):
    p, inst, mods, units, mem, tmp = setup
    logs = []
    out = p.export(inst, units, mods, mem, "de", ["other"], "standalone_mod", str(tmp / "out"), log=logs.append)
    assert out == [] and any("nothing translated" in m for m in logs)
    assert os.listdir(tmp / "out") == []
    with pytest.raises(ValueError):
        p.export(inst, units, mods, mem, "de", ["missing"], "author_folder", str(tmp / "out"))
    with pytest.raises(ValueError):
        p.export(inst, units, mods, mem, "xx", ["testmod"], "author_folder", str(tmp / "out"))
    with pytest.raises(ValueError):
        p.export(inst, units, mods, mem, "de", ["testmod"], "bogus", str(tmp / "out"))


def test_lokingual_file_round_trip(setup):
    p, inst, mods, units, mem, tmp = setup
    mem.set("other label", None, "failed", "bad-model")
    out = p.export(inst, units, mods, mem, "de", ["testmod"], "lokingual_file", str(tmp / "out"))
    assert out == [str(tmp / "out" / "Test Mod.de.lokingual.json")]
    data = read_exchange_file(out[0])
    assert data["format"] == "lokingual-translations" and data["version"] == 1
    assert data["game"] == "rimworld" and data["lang"] == "de"
    assert data["package"] == {"id": "testmod", "name": "Test Mod", "author": "Jane",
                               "url": "https://steamcommunity.com/sharedfiles/filedetails/?id=1",
                               "package_id": "test.mod_x"}
    got = {e["source"]: e for e in data["entries"]}
    assert set(got) == set(TRANSLATIONS) | {"I feel good."}             # only translated/reviewed
    assert got["I feel good."]["status"] == "reviewed" and got["happy"]["model"] == "model-a"

    fresh = TranslationMemory(str(tmp / "fresh.json"), "de")
    fresh.review("happy", "glücklich")                                   # never replaced by an import
    assert import_translations(fresh, out[0]) == 4
    assert fresh.translation("happy") == "glücklich"
    assert fresh.translation("Hello {0}") == "Hallo {0}"
    e = fresh.get("I feel good.")
    assert e["status"] == TRANSLATED and e["provider"] == "import"
    assert fresh.get("Hello {0}")["model"] == "model-a"
    assert import_translations(fresh, out[0]) == 0                       # idempotent
    assert done_entries(units["testmod"], fresh)

    with pytest.raises(ValueError):
        import_translations(TranslationMemory(str(tmp / "fr.json"), "fr"), out[0])
    bad = tmp / "bad.json"
    bad.write_text(json.dumps({"format": "other"}))
    with pytest.raises(ValueError):
        import_translations(fresh, str(bad))
    bad.write_text("{nope")
    with pytest.raises(ValueError):
        import_translations(fresh, str(bad))


def test_export_hints(setup):
    p, inst, mods, units, mem, tmp = setup
    h = p.export_hints(mods["testmod"])
    assert h["author"] == "Jane" and h["url"].startswith("https://steamcommunity.com")
    assert h["license_files"] == ["About/LICENSE.txt"]
    assert h["license_lines"] == ["Translations are welcome, please ask for permission first."]


def test_helpers():
    assert safe_name('a<b>:c"d/e\\f|g?h*. ') == "a_b__c_d_e_f_g_h_"
    assert permission_lines("x\nAll rights reserved.\nfoo") == ["All rights reserved."]


@pytest.mark.parametrize("name, sources, hit", [
    ("Bestiality Pack", [], True),
    ("Mod", ["Pawn has a zoophile trait."], True),
    ("Mod", ["She had sex with an animal."], True),
    ("Mod", ["The animal was raped."], True),
    ("Mod", ["Lovin' with a beast."], True),
    ("Mod", ["Animal sex: male"], False),                 # gender, not sexual content
    ("Mod", ["Animals can be tamed."], False),
    ("Mod", ["Sexual content between colonists."], False),
    ("Mod", ["Cumulative animal damage."], False),
])
def test_animal_sex_heuristic(name, sources, hit):
    assert bool(animal_sex_hits(name, sources)) is hit
