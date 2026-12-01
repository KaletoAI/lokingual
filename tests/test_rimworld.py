import os
import xml.etree.ElementTree as ET

from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.plugins.base import GameInstall
from lokingual.plugins.rimworld import RimWorldPlugin

ABOUT = '<ModMetaData><name>Test Mod</name><packageId>test.mod</packageId></ModMetaData>'
DEFS = '''<Defs>
  <ThoughtDef Name="BaseT" Abstract="True"><label>inherited label</label></ThoughtDef>
  <ThoughtDef ParentName="BaseT"><defName>T_Child</defName>
    <stages><li><label>happy</label><description>I feel good.</description></li></stages></ThoughtDef>
  <RulePackDef><defName>R_Test</defName><rulePack><rulesStrings>
    <li>r_logentry->[INITIATOR_nameDef] waved.</li><li>name->Bob</li></rulesStrings></rulePack></RulePackDef>
</Defs>'''
KEYED = '<LanguageData><TM_Hello>Hello {0}</TM_Hello><TM_Id>Some_Identifier</TM_Id></LanguageData>'


def make_game(tmp_path):
    game = tmp_path / "RimWorld"
    (game / "Mods" / "testmod" / "About").mkdir(parents=True)
    (game / "Version.txt").write_text("1.6.4871 rev600")
    m = game / "Mods" / "testmod"
    (m / "About" / "About.xml").write_text(ABOUT)
    (m / "1.6" / "Defs").mkdir(parents=True)
    (m / "1.6" / "Defs" / "d.xml").write_text(DEFS)
    (m / "Languages" / "English" / "Keyed").mkdir(parents=True)
    (m / "Languages" / "English" / "Keyed" / "k.xml").write_text(KEYED)
    return game


def test_extract_and_build(tmp_path):
    game = make_game(tmp_path)
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(game), "config_path": str(tmp_path)})[0]
    mods = p.list_mods(inst, {})
    assert [m.name for m in mods] == ["Test Mod"]
    units = p.extract(inst, mods[0])
    got = {(u.key, u.source, u.prefix) for u in units}
    assert ("T_Child.label", "inherited label", "") in got
    assert ("T_Child.stages.0.description", "I feel good.", "") in got
    assert ("R_Test.rulePack.rulesStrings.0", "[INITIATOR_nameDef] waved.", "r_logentry->") in got
    assert ("TM_Hello", "Hello {0}", "") in got
    assert not any(u.source == "Some_Identifier" for u in units)

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for src, dst in {"inherited label": "geerbtes Label", "Hello {0}": "Hallo {0}",
                     "[INITIATOR_nameDef] waved.": "[INITIATOR_nameDef] winkte."}.items():
        mem.set(src, dst, TRANSLATED)
    res = p.build(inst, {"testmod": units}, {"testmod": mods[0]}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and res.entries == 3
    lang = os.path.join(res.output_path, "Languages", "German (Deutsch)")
    keyed = ET.parse(os.path.join(lang, "Keyed", "TestMod.xml")).getroot()
    assert keyed.find("TM_Hello").text == "Hallo {0}"
    rules = ET.parse(os.path.join(lang, "DefInjected", "RulePackDef", "TestMod_RulePackDef.xml")).getroot()
    lis = [li.text for li in rules.find("R_Test.rulePack.rulesStrings")]
    assert lis == ["r_logentry->[INITIATOR_nameDef] winkte.", "name->Bob"]   # untranslated item kept
    # second build makes a backup
    res2 = p.build(inst, {"testmod": units}, {"testmod": mods[0]}, mem, "de", {}, str(tmp_path / "bk"))
    assert res2.backup_path and os.path.isdir(res2.backup_path)
