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


CLASS_DEFS = '''<Defs>
  <Def Name="BaseOpinion" Class="Ns.OpinionDef" Abstract="True"><label>base</label></Def>
  <Def Class="Ns.OpinionDef"><defName>Op_Direct</defName><label>direct label</label></Def>
  <Def ParentName="BaseOpinion"><defName>Op_Inherited</defName><label>inherited class</label></Def>
  <Def><defName>Op_NoClass</defName><label>no class label</label></Def>
  <ThingDef Class="Ns.SpecialThing"><defName>T_Special</defName><label>special thing</label></ThingDef>
</Defs>'''


def test_def_with_class_attribute_uses_the_class_as_def_type(tmp_path):
    """<Def Class="Ns.X"> is registered by RimWorld under Ns.X: its DefInjected folder must be
    named after the class (DefInjected/Def/ is never loaded). Elements with a specific tag keep it."""
    game = make_game(tmp_path)
    (game / "Mods" / "testmod" / "1.6" / "Defs" / "d.xml").write_text(CLASS_DEFS)
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(game), "config_path": str(tmp_path)})[0]
    mods = p.list_mods(inst, {})
    units = [u for u in p.extract(inst, mods[0]) if u.kind == "def"]
    types = {u.extra["defName"]: u.extra["type"] for u in units}
    assert types == {"Op_Direct": "Ns.OpinionDef", "Op_Inherited": "Ns.OpinionDef", "Op_NoClass": "Def",
                     "T_Special": "ThingDef"}

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for src in ("direct label", "inherited class", "no class label", "special thing"):
        mem.set(src, src.upper(), TRANSLATED)
    res = p.build(inst, {"testmod": units}, {"testmod": mods[0]}, mem, "de", {}, str(tmp_path / "bk"))
    lang = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected")
    op = ET.parse(os.path.join(lang, "Ns.OpinionDef", "TestMod_Ns.OpinionDef.xml")).getroot()
    assert op.find("Op_Direct.label").text == "DIRECT LABEL"
    assert op.find("Op_Inherited.label").text == "INHERITED CLASS"
    assert os.path.isfile(os.path.join(lang, "ThingDef", "TestMod_ThingDef.xml"))
    assert any("without a Class attribute" in w for w in res.warnings)


def test_rimworld_source_language_and_unit_extra_context(tmp_path):
    game = make_game(tmp_path)
    long_label = "L" * 80
    extra_defs = f'''<Defs>
      <ThingDef><defName>Steel</defName><label>steel</label><description>Strong metal.</description></ThingDef>
      <ThingDef><defName>LongThing</defName><label>{long_label}</label><description>Desc.</description></ThingDef>
      <ThoughtDef><defName>T_NoTop</defName><stages><li><label>stage mood</label></li></stages></ThoughtDef>
      <Def Class="Ns.CustomDef"><defName>C_One</defName><label>custom</label><description>Custom desc.</description></Def>
    </Defs>'''
    (game / "Mods" / "testmod" / "1.6" / "Defs" / "extra.xml").write_text(extra_defs)
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(game), "config_path": str(tmp_path)})[0]
    assert p.source_language(inst, {}) == "English"

    units = {u.key: u for u in p.extract(inst, p.list_mods(inst, {})[0])}
    # Keyed unit keeps category context="ui" and sets extra["context"]
    assert units["TM_Hello"].context == "ui"
    assert units["TM_Hello"].extra["context"] == "UI text, key TM_Hello"

    # Def with label: label unit itself omits ": <label>", other fields include it
    assert units["Steel.label"].context == "label"
    assert units["Steel.label"].extra["context"] == "ThingDef Steel, field label"
    assert units["Steel.description"].context == "description"
    assert units["Steel.description"].extra["context"] == "ThingDef Steel: steel, field description"

    # Inherited label from BaseT on T_Child
    assert units["T_Child.label"].extra["context"] == "ThoughtDef T_Child, field label"
    assert units["T_Child.stages.0.label"].extra["context"] == "ThoughtDef T_Child: inherited label, field stages.0.label"
    assert (units["T_Child.stages.0.description"].extra["context"]
            == "ThoughtDef T_Child: inherited label, field stages.0.description")

    # Long label cut to 60 chars
    assert (units["LongThing.description"].extra["context"]
            == f"ThingDef LongThing: {'L' * 60}, field description")

    # Defs without a top-level label omit ": <label>" (nested stage label is not the def label)
    assert units["T_NoTop.stages.0.label"].extra["context"] == "ThoughtDef T_NoTop, field stages.0.label"
    assert units["R_Test.rulePack.rulesStrings.0"].context == "rule"
    assert (units["R_Test.rulePack.rulesStrings.0"].extra["context"]
            == "RulePackDef R_Test, field rulePack.rulesStrings.0")

    # <Def Class="..."> uses resolved class name as DefType
    assert units["C_One.label"].extra["context"] == "Ns.CustomDef C_One, field label"
    assert units["C_One.description"].extra["context"] == "Ns.CustomDef C_One: custom, field description"


def test_deeply_nested_def_is_skipped_without_aborting_other_defs(tmp_path):
    game = make_game(tmp_path)
    deep_tree = "<a>" * 3000 + "<label>unreachable deep label</label>" + "</a>" * 3000
    deep_xml = (
        "<Defs>"
        "<ThingDef><defName>Before_Deep</defName><label>before deep</label></ThingDef>"
        f"<ThingDef><defName>Too_Deep</defName><label>partial label</label>{deep_tree}</ThingDef>"
        f'<ThingDef Name="DeepParent" Abstract="True">{deep_tree}</ThingDef>'
        '<ThingDef ParentName="DeepParent"><defName>Child_Of_Deep</defName><label>child deep</label></ThingDef>'
        "<ThingDef><defName>After_Deep</defName><label>after deep</label></ThingDef>"
        "</Defs>"
    )
    (game / "Mods" / "testmod" / "1.6" / "Defs" / "deep.xml").write_text(deep_xml, encoding="utf-8")
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(game), "config_path": str(tmp_path)})[0]
    mod = p.list_mods(inst, {})[0]
    units = {u.key: u.source for u in p.extract(inst, mod)}
    assert units["Before_Deep.label"] == "before deep"
    assert units["After_Deep.label"] == "after deep"
    assert units["T_Child.label"] == "inherited label"
    assert units["TM_Hello"] == "Hello {0}"
    assert not any(k.startswith(("Too_Deep.", "Child_Of_Deep.")) for k in units)
