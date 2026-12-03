import os
import xml.etree.ElementTree as ET

import pytest

from lokingual.core.llm import Usage
from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.core.translator import translate
from lokingual.core.units import TextUnit, is_translatable
from lokingual.plugins.rimworld import RimWorldPlugin, split_rule

NOT_TEXT = [
    "iWasSeen_showering_naked_female_(Positive)",
    "Opinion_Self_Breasts_Nipples_Ahegao_Female_(Negative)",
    "@ACI_INBRED_LABEL@",
    "@ACI_KIN_SEEKING_RARE_DESC@",
    "Some_Identifier",
    "ThingDef",
    "PawnKindDefOf",
    "Core.Namespace",
    "[good_opinion]",
    "*[exclaim_oral]* *[exclaim_oral]*",
    "[exclaim_low]!",
    "[DANCER_nameDef] [dida] [dance].",
    "{0}",
    "{0}: {1}",
    "-5%",
    "1.25",
    "true",
    "False",
    "",
    "   ",
    "...",
]
TEXT = [
    "FishnetA", "Nun", "OK", "No", "lewd", "Default", "Defense",
    "Hello {0}",
    "I feel good.",
    "[INITIATOR_nameDef] waved.",
    "[PAWN_nameDef]'s",
    "*[exclaim_oral]* so good *[exclaim_oral]*",
    "{PAWN_gender ? He : She}",
    "drooled over",
    "e.g.",
]


@pytest.mark.parametrize("s", NOT_TEXT)
def test_not_text(s):
    assert not is_translatable(s)


@pytest.mark.parametrize("s", TEXT)
def test_text(s):
    assert is_translatable(s)


@pytest.mark.parametrize("raw, prefix, text", [
    ("r_logentry(INITIATOR_opinion<0)->[bad_opinion]", "r_logentry(INITIATOR_opinion<0)->", "[bad_opinion]"),
    ("counterpart_adj_age(RECIPIENT_age>=INITIATOR_age)->big", "counterpart_adj_age(RECIPIENT_age>=INITIATOR_age)->", "big"),
    ("watched(p=0.5)->drooled over", "watched(p=0.5)->", "drooled over"),
    ("r_logentry->[INITIATOR_nameDef] waved.", "r_logentry->", "[INITIATOR_nameDef] waved."),
    ("x(A_age<=3)(B_flag==true)(C!=2)(p=2)->two conditions -> arrow in text",
     "x(A_age<=3)(B_flag==true)(C!=2)(p=2)->", "two conditions -> arrow in text"),
    ("name -> Bob", "name -> ", "Bob"),
    ("name->", "name->", ""),
    ("no rule here", "", "no rule here"),
])
def test_split_rule(raw, prefix, text):
    assert split_rule(raw) == (prefix, text)
    assert "".join(split_rule(raw)) == raw


ABOUT = '<ModMetaData><name>Rule Mod</name><packageId>rule.mod</packageId></ModMetaData>'
RULES = [
    "r_logentry->[INITIATOR_nameDef] waved.",                  # 0 text
    "r_logentry(INITIATOR_opinion<0)->[bad_opinion]",         # 1 placeholder only
    "counterpart_adj_age(RECIPIENT_age>=INITIATOR_age)->big", # 2 conditional text
    "watched(p=0.5)->drooled over",                           # 3 weighted text
    "exclaim->*[exclaim_oral]* *[exclaim_oral]*",             # 4 placeholder only
    "dance->[DANCER_nameDef] [dida] [dance].",                # 5 placeholder only
    "broken item without arrow",                              # 6 unknown -> verbatim
]
DEFS = ('<Defs><RulePackDef><defName>R_Mix</defName><rulePack><rulesStrings>'
        + "".join(f"<li>{r.replace('<', '&lt;').replace('>', '&gt;')}</li>" for r in RULES)
        + '</rulesStrings></rulePack></RulePackDef>'
        '<ThoughtDef><defName>T_Id</defName><label>iWasSeen_showering_naked_female_(Positive)</label>'
        '<description>@ACI_INBRED_LABEL@</description></ThoughtDef></Defs>')


@pytest.fixture
def game(tmp_path):
    g = tmp_path / "RimWorld"
    m = g / "Mods" / "rulemod"
    (m / "About").mkdir(parents=True)
    (m / "Defs").mkdir()
    (g / "Version.txt").write_text("1.6.4871 rev600")
    (m / "About" / "About.xml").write_text(ABOUT)
    (m / "Defs" / "d.xml").write_text(DEFS)
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(g), "config_path": str(tmp_path)})[0]
    mod = p.list_mods(inst, {})[0]
    return p, inst, mod, p.extract(inst, mod)


def test_extract_keeps_every_rule_item(game):
    _, _, _, units = game
    rules = {u.key: u for u in units if u.context == "rule"}
    assert len(rules) == len(RULES)
    flags = [rules[f"R_Mix.rulePack.rulesStrings.{i}"].translatable for i in range(len(RULES))]
    assert flags == [True, False, True, True, False, False, False]
    assert rules["R_Mix.rulePack.rulesStrings.2"].source == "big"
    assert rules["R_Mix.rulePack.rulesStrings.3"].prefix == "watched(p=0.5)->"
    # identifiers outside rule lists are not extracted at all
    assert not any(u.key.startswith("T_Id.") for u in units)


def test_build_writes_complete_list_in_order(game, tmp_path):
    p, inst, mod, units = game
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("big", "groß", TRANSLATED)
    mem.set("[bad_opinion]", "SHOULD NOT APPEAR", TRANSLATED)   # non-text items always keep their source
    res = p.build(inst, {"rulemod": units}, {"rulemod": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and res.entries == 1
    f = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected", "RulePackDef",
                     "RuleMod_RulePackDef.xml")
    lis = [li.text or "" for li in ET.parse(f).getroot().find("R_Mix.rulePack.rulesStrings")]
    expected = list(RULES)
    expected[2] = "counterpart_adj_age(RECIPIENT_age>=INITIATOR_age)->groß"
    assert lis == expected
    assert not os.path.isdir(os.path.join(os.path.dirname(os.path.dirname(f)), "ThoughtDef"))


def test_build_skips_incomplete_list_from_old_scan(game, tmp_path):
    p, inst, mod, units = game
    old = [u for u in units if u.translatable]          # old scans lacked the non-text items
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("big", "groß", TRANSLATED)
    res = p.build(inst, {"rulemod": old}, {"rulemod": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and res.entries == 0


def test_memory_ignores_non_translatable(game, tmp_path):
    _, _, _, units = game
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.sync(units)
    assert sorted(mem.pending(units, "m")) == sorted(["[INITIATOR_nameDef] waved.", "big", "drooled over"])
    assert sum(mem.counts(units).values()) == 3
    assert all(u.uid not in mem.units for u in units if not u.translatable)


class FakeProvider:
    def __init__(self):
        self.payloads = []

    def chat(self, model, system, user):
        self.payloads.append(user)
        return "\n".join(l.split("\t")[0] + "\tX " + l.split("\t")[1] for l in user.splitlines()), Usage(1, 1)


def test_non_translatable_never_reaches_llm(tmp_path):
    units = [TextUnit("m", "def", "A.rulesStrings.0", "Good morning", "r->", "rule"),
             TextUnit("m", "def", "A.rulesStrings.1", "[good_opinion]", "r->", "rule", translatable=False),
             TextUnit("m", "def", "A.rulesStrings.2", "full_identifier_text", "", "rule", translatable=False)]
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    prov = FakeProvider()
    st = translate(units, mem, prov, ["m"], language="German", log=lambda *_: None)
    wire = "\n".join(prov.payloads)
    assert st.ok == 1 and "Good morning" in wire
    assert "good_opinion" not in wire and "full_identifier_text" not in wire


def test_old_scan_dict_loads():
    d = {"mod_id": "m", "kind": "def", "key": "k", "source": "Hi", "prefix": "", "context": "label",
         "extra": {"type": "ThingDef"}}
    u = TextUnit.from_dict(d)
    assert u.translatable is True
    assert TextUnit.from_dict(u.to_dict()) == u
    assert TextUnit.from_dict(dict(d, translatable=False, unknown_future_field=1)).translatable is False


def test_stale_full_rule_entry_does_not_crash(game, tmp_path):
    p, inst, mod, units = game
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("watched(p=0.5)->drooled over", "beobachtet(p=0.5)->sabberte", TRANSLATED)   # old unsplit entry
    mem.sync(units)
    assert "drooled over" in mem.pending(units, "m")
    res = p.build(inst, {"rulemod": units}, {"rulemod": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and res.entries == 0


def test_workspace_ignores_non_translatable(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    from lokingual.core.config import Config
    from lokingual.core.workspace import Workspace
    g = tmp_path / "RimWorld"
    m = g / "Mods" / "rulemod"
    (m / "Defs").mkdir(parents=True)
    (m / "About").mkdir()
    (g / "Version.txt").write_text("1.6.4871 rev600")
    (m / "About" / "About.xml").write_text(ABOUT)
    (m / "Defs" / "d.xml").write_text(DEFS)
    c = Config(str(tmp_path / "config" / "lokingual" / "config.json"))
    c.game("rimworld")["added"] = True
    c.game("rimworld")["game_path"] = str(g)
    c.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    ws = Workspace(c, "rimworld")
    ws.scan()
    ws._scan = None                                   # reload from scan.json
    (row,) = ws.status()
    assert row.total == 3 and row.todo == 3
    assert ws.total_todo()[0] == 3
    assert sorted(r["source"] for r in ws.strings()) == sorted(["[INITIATOR_nameDef] waved.", "big", "drooled over"])


# ------------------------------------------------------------ booleans in rules
@pytest.mark.parametrize("s", ["True", "false", "TRUE"])
def test_bool_is_word_in_rule_items_only(s):
    assert is_translatable(s, rule=True)
    assert not is_translatable(s)


@pytest.mark.parametrize("s", ["Mr.Smith", "Dr.Who"])
def test_dotted_title_is_text(s):
    assert is_translatable(s)


def _mod(tmp_path, files: dict, name="mod", about=ABOUT, game=None):
    g = game or tmp_path / "RimWorld"
    g.mkdir(exist_ok=True)
    (g / "Version.txt").write_text("1.6.4871 rev600")
    m = g / "Mods" / name
    (m / "About").mkdir(parents=True)
    (m / "About" / "About.xml").write_text(about)
    for rel, text in files.items():
        (m / rel).parent.mkdir(parents=True, exist_ok=True)
        (m / rel).write_text(text)
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(g), "config_path": str(tmp_path)})[0]
    mod = next(x for x in p.list_mods(inst, {}) if x.mod_id == name)
    return p, inst, mod, p.extract(inst, mod)


def _rules(units, prefix):
    rs = sorted((u for u in units if u.key.startswith(prefix)), key=lambda u: int(u.key.rsplit(".", 1)[1]))
    assert [u.key for u in rs] == [f"{prefix}{i}" for i in range(len(rs))]
    return [u.prefix + u.source for u in rs]


def test_boolean_rule_item_extracted_as_text(tmp_path):
    defs = ('<Defs><RulePackDef><defName>Luxandra_Deviant_FactionNameMaker</defName><rulePack><rulesStrings>'
            '<li>r_name->The [adj] [group]</li><li>adj->True</li><li>adj->False</li><li>group->Order</li>'
            '</rulesStrings></rulePack></RulePackDef>'
            '<ThingDef><defName>X</defName><label>true</label><description>Nice thing.</description></ThingDef></Defs>')
    *_, units = _mod(tmp_path, {"Defs/d.xml": defs})
    by = {u.key: u for u in units}
    adj = by["Luxandra_Deviant_FactionNameMaker.rulePack.rulesStrings.1"]
    assert adj.source == "True" and adj.prefix == "adj->" and adj.translatable
    assert by["Luxandra_Deviant_FactionNameMaker.rulePack.rulesStrings.2"].translatable
    assert "X.label" not in by and "X.description" in by       # plain field: boolean is not text


# ----------------------------------------------------------------- inheritance
INHERIT = '''<Defs>
  <RulePackDef Name="Base" Abstract="True"><rulePack><rulesStrings>
    <li>a->one</li><li>b->two</li></rulesStrings></rulePack></RulePackDef>
  <RulePackDef Name="Mid" ParentName="Base" Abstract="True"><rulePack><rulesStrings>
    <li>c->three</li></rulesStrings></rulePack><description>mid text</description></RulePackDef>
  <RulePackDef ParentName="Base"><defName>R_Append</defName><rulePack><rulesStrings>
    <li>c->three</li></rulesStrings></rulePack></RulePackDef>
  <RulePackDef ParentName="Base"><defName>R_Replace</defName><rulePack><rulesStrings Inherit="False">
    <li>z->only</li></rulesStrings></rulePack></RulePackDef>
  <RulePackDef ParentName="Mid"><defName>R_Multi</defName><rulePack><rulesStrings>
    <li>d->four</li></rulesStrings></rulePack></RulePackDef>
  <RulePackDef ParentName="Base"><defName>R_None</defName></RulePackDef>
  <ThingDef Name="BaseThing" Abstract="True"><label>parent label</label><description>parent desc</description>
    <stages><li><label>stage one</label></li></stages></ThingDef>
  <ThingDef ParentName="BaseThing"><defName>T_Child</defName><label>child label</label>
    <stages><li><label>stage two</label></li></stages></ThingDef>
</Defs>'''


@pytest.fixture
def inherit(tmp_path):
    return _mod(tmp_path, {"Defs/d.xml": INHERIT})


def test_inherited_list_is_appended(inherit):
    units = inherit[3]
    assert _rules(units, "R_Append.rulePack.rulesStrings.") == ["a->one", "b->two", "c->three"]
    assert _rules(units, "R_None.rulePack.rulesStrings.") == ["a->one", "b->two"]


def test_inherit_false_replaces_list(inherit):
    assert _rules(inherit[3], "R_Replace.rulePack.rulesStrings.") == ["z->only"]


def test_multi_level_inheritance(inherit):
    units = inherit[3]
    assert _rules(units, "R_Multi.rulePack.rulesStrings.") == ["a->one", "b->two", "c->three", "d->four"]
    assert {u.key: u.source for u in units}["R_Multi.description"] == "mid text"
    assert not any(u.key.startswith(("Base.", "Mid.")) for u in units)


def test_child_overrides_leaf_and_inherits_rest(inherit):
    got = {u.key: u.source for u in inherit[3] if u.key.startswith("T_Child.")}
    assert got == {"T_Child.label": "child label", "T_Child.description": "parent desc",
                   "T_Child.stages.0.label": "stage one", "T_Child.stages.1.label": "stage two"}


def test_build_list_matches_resolved_list(inherit, tmp_path):
    p, inst, mod, units = inherit
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("three", "drei", TRANSLATED)
    mem.set("four", "vier", TRANSLATED)
    res = p.build(inst, {"mod": units}, {"mod": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == []
    f = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected", "RulePackDef",
                     "RuleMod_RulePackDef.xml")
    root = ET.parse(f).getroot()
    for dn in ("R_Append", "R_Multi"):
        resolved = [u.prefix + (mem.translation(u.source) or u.source)
                    for u in sorted((u for u in units if u.key.startswith(f"{dn}.rulePack.rulesStrings.")),
                                    key=lambda u: int(u.key.rsplit(".", 1)[1]))]
        assert [li.text for li in root.find(f"{dn}.rulePack.rulesStrings")] == resolved
    assert [li.text for li in root.find("R_Multi.rulePack.rulesStrings")] == ["a->one", "b->two", "c->drei", "d->vier"]
    assert root.find("R_Replace.rulePack.rulesStrings") is None        # nothing translated there


# ------------------------------------------------------------------ duplicates
def _dup(rules):
    return ('<Defs><RulePackDef><defName>R_Dup</defName><rulePack><rulesStrings>'
            + "".join(f"<li>{r}</li>" for r in rules) + '</rulesStrings></rulePack>'
            '<description>' + rules[0] + ' desc</description></RulePackDef></Defs>')


# Inside ONE mod RimWorld keeps the FIRST definition in its load order
# (DefDatabase.AddAllInMods logs "Mod X has multiple ...s named Y. Skipping."). The load order
# walks the load folders most specific first (ModContentPack.foldersToLoadDescendingOrder:
# version folder, then Common, then the root), files sorted by path inside each folder.
def test_duplicate_def_first_file_wins(tmp_path):
    *_, units = _mod(tmp_path, {"Defs/a.xml": _dup(["x->old1", "x->old2", "x->old3"]),
                                "Defs/sub/b.xml": _dup(["x->new1"])})
    assert _rules(units, "R_Dup.rulePack.rulesStrings.") == ["x->old1", "x->old2", "x->old3"]
    assert [u.source for u in units if u.key == "R_Dup.description"] == ["x->old1 desc"]


def test_duplicate_def_version_folder_wins(tmp_path):
    *_, units = _mod(tmp_path, {"1.6/Defs/a.xml": _dup(["x->late"]),
                                "Defs/a.xml": _dup(["x->early1", "x->early2"])})   # same path: replaced
    assert _rules(units, "R_Dup.rulePack.rulesStrings.") == ["x->late"]
    (tmp_path / "b").mkdir()
    *_, units = _mod(tmp_path / "b", {"1.6/Defs/z.xml": _dup(["x->late"]),
                                      "Defs/a.xml": _dup(["x->early1", "x->early2"])})
    assert _rules(units, "R_Dup.rulePack.rulesStrings.") == ["x->late"]   # version folder is read first


ABOUT2 = '<ModMetaData><name>Other Mod</name><packageId>other.mod</packageId></ModMetaData>'


def _mods_config(tmp_path, *pids):
    (tmp_path / "Config").mkdir(exist_ok=True)
    (tmp_path / "Config" / "ModsConfig.xml").write_text(
        "<ModsConfigData><activeMods>" + "".join(f"<li>{p}</li>" for p in pids) + "</activeMods></ModsConfigData>")


def _two_mods(tmp_path):
    p, inst, m1, u1 = _mod(tmp_path, {"Defs/d.xml": _dup(["x->a1", "x->a2"])}, "mod1")
    *_, m2, u2 = _mod(tmp_path, {"Defs/d.xml": _dup(["x->b1", "x->b2", "x->b3"])}, "mod2", ABOUT2,
                      game=tmp_path / "RimWorld")
    return p, inst, {"mod1": u1, "mod2": u2}, {"mod1": m1, "mod2": m2}


def _built(res, typ="RulePackDef"):
    d = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected", typ)
    return {f: ET.parse(os.path.join(d, f)).getroot() for f in sorted(os.listdir(d))} if os.path.isdir(d) else {}


# Across mods the LAST loaded definition replaces the others (DefDatabase.AddDef), so only
# that mod's list/keys are written - never items spliced from several mods.
def test_build_last_loaded_mod_owns_duplicate_def(tmp_path):
    p, inst, units, mods = _two_mods(tmp_path)         # no ModsConfig: folder order, mod2 last
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for s in ("a2", "b1", "b3", "x->a1 desc", "x->b1 desc"):
        mem.set(s, s.upper(), TRANSLATED)
    res = p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == []
    files = _built(res)
    assert list(files) == ["OtherMod_RulePackDef.xml"]
    root = files["OtherMod_RulePackDef.xml"]
    assert [li.text for li in root.find("R_Dup.rulePack.rulesStrings")] == ["x->B1", "x->b2", "x->B3"]
    assert root.findtext("R_Dup.description") == "X->B1 DESC"


def test_build_owner_without_translation_writes_nothing(tmp_path):
    p, inst, units, mods = _two_mods(tmp_path)
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("a2", "A2", TRANSLATED)                    # only the replaced (earlier) mod is translated
    res = p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and _built(res) == {}


def test_build_owner_follows_mods_config_order(tmp_path):
    p, inst, units, mods = _two_mods(tmp_path)
    _mods_config(tmp_path, "ludeon.rimworld", "other.mod", "rule.mod")   # mod1 (rule.mod) loads last
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for s in ("a2", "b1", "b3"):
        mem.set(s, s.upper(), TRANSLATED)
    res = p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "bk"))
    files = _built(res)
    assert list(files) == ["RuleMod_RulePackDef.xml"]
    assert [li.text for li in files["RuleMod_RulePackDef.xml"].find("R_Dup.rulePack.rulesStrings")] == ["x->a1", "x->A2"]


def test_packages_load_order(tmp_path):
    p, inst, *_ = _two_mods(tmp_path)
    core = tmp_path / "RimWorld" / "Data" / "Core" / "Defs"
    core.mkdir(parents=True)
    dlc = tmp_path / "RimWorld" / "Data" / "Biotech" / "About"
    dlc.mkdir(parents=True)
    (dlc / "About.xml").write_text("<ModMetaData><packageId>Ludeon.RimWorld.Biotech</packageId></ModMetaData>")
    order = [(os.path.basename(x.path), x.active) for x in p._packages(inst)]
    assert order == [("Core", True), ("Biotech", True), ("mod1", False), ("mod2", False)]
    _mods_config(tmp_path, "brrainz.harmony", "ludeon.rimworld", "other.mod", "rule.mod")
    order = [(os.path.basename(x.path), x.active) for x in p._packages(inst)]
    # active packages in ModsConfig order; inactive ones (never loaded) after them
    assert order == [("Core", True), ("mod2", True), ("mod1", True), ("Biotech", False)]


# ---------------------------------------------------- inheritance across packages
CORE = '''<Defs>
  <ThingDef Name="ThingBase" Abstract="True"><comps><li Class="CompProperties_Forbiddable" /></comps></ThingDef>
  <ThingDef Name="ResourceBase" ParentName="ThingBase" Abstract="True">
    <comps><li><compClass>CompColorable</compClass></li></comps></ThingDef>
  <HediffDef Name="StagedBase" Abstract="True"><stages><li><label>core stage</label></li></stages></HediffDef>
</Defs>'''
HEART = '''<Defs>
  <ThingDef ParentName="ResourceBase"><defName>Luxandra_HeartOfLust</defName><label>heart of lust</label>
    <comps><li Class="CompProperties_Usable"><useLabel>Consume the heart</useLabel></li></comps></ThingDef>
  <HediffDef ParentName="StagedBase"><defName>H_Child</defName>
    <stages><li><label>mod stage</label></li></stages></HediffDef>
  <ThingDef ParentName="OtherBase"><defName>T_Other</defName><comps><li><useLabel>other use</useLabel></li></comps></ThingDef>
</Defs>'''
BASEMOD = '''<Defs><ThingDef Name="OtherBase" Abstract="True"><comps><li><compClass>A</compClass></li>
  <li><compClass>B</compClass></li></comps></ThingDef></Defs>'''
OVERRIDE = '''<Defs><ThingDef Name="ResourceBase" Abstract="True"><comps><li><compClass>A</compClass></li>
  <li><compClass>B</compClass></li><li><compClass>C</compClass></li></comps></ThingDef></Defs>'''


@pytest.fixture
def ext_game(tmp_path):
    g = tmp_path / "RimWorld"
    (g / "Data" / "Core" / "Defs").mkdir(parents=True)
    (g / "Data" / "Core" / "Defs" / "core.xml").write_text(CORE)
    _mod(tmp_path, {"Defs/b.xml": BASEMOD}, "basemod",
         '<ModMetaData><name>Base Mod</name><packageId>base.mod</packageId></ModMetaData>', game=g)
    return _mod(tmp_path, {"Defs/h.xml": HEART}, "heart", game=g)


def test_parent_from_core_shifts_list_indices(ext_game):
    by = {u.key: u.source for u in ext_game[3]}
    # Core's two inherited comps come first: Forbiddable (ThingBase), CompColorable (ResourceBase)
    assert by["Luxandra_HeartOfLust.comps.2.useLabel"] == "Consume the heart"
    assert "Luxandra_HeartOfLust.comps.0.useLabel" not in by
    assert by["H_Child.stages.0.label"] == "core stage" and by["H_Child.stages.1.label"] == "mod stage"


def test_parent_from_other_mod(ext_game):
    by = {u.key: u.source for u in ext_game[3]}
    assert by["T_Other.comps.2.useLabel"] == "other use"


def test_parent_overridden_by_later_mod(tmp_path, ext_game):
    g = tmp_path / "RimWorld"
    _mod(tmp_path, {"Defs/o.xml": OVERRIDE}, "override",
         '<ModMetaData><name>Override</name><packageId>override.mod</packageId></ModMetaData>', game=g)
    p, inst, mod, _ = ext_game
    _mods_config(tmp_path, "ludeon.rimworld", "base.mod", "override.mod", "rule.mod")
    by = {u.key: u.source for u in p.extract(inst, mod)}
    assert by["Luxandra_HeartOfLust.comps.3.useLabel"] == "Consume the heart"     # 3 comps of the override
    _mods_config(tmp_path, "ludeon.rimworld", "base.mod", "rule.mod")            # override inactive: gap filler only
    by = {u.key: u.source for u in p.extract(inst, mod)}
    assert by["Luxandra_HeartOfLust.comps.2.useLabel"] == "Consume the heart"


def test_own_name_beats_pool(tmp_path):
    g = tmp_path / "RimWorld"
    (g / "Data" / "Core" / "Defs").mkdir(parents=True)
    (g / "Data" / "Core" / "Defs" / "core.xml").write_text(CORE)
    own = HEART.replace("<Defs>", '<Defs><ThingDef Name="ResourceBase" Abstract="True"><label>x</label></ThingDef>', 1)
    *_, units = _mod(tmp_path, {"Defs/h.xml": own}, "heart", game=g)
    assert {u.key: u.source for u in units}["Luxandra_HeartOfLust.comps.0.useLabel"] == "Consume the heart"


def test_build_uses_resolved_core_indices(ext_game, tmp_path):
    p, inst, mod, units = ext_game
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set("Consume the heart", "Das Herz verzehren", TRANSLATED)
    res = p.build(inst, {"heart": units}, {"heart": mod}, mem, "de", {}, str(tmp_path / "bk"))
    root = _built(res, "ThingDef")["RuleMod_ThingDef.xml"]
    assert root.findtext("Luxandra_HeartOfLust.comps.2.useLabel") == "Das Herz verzehren"


def test_pool_is_cached_across_extract_calls(ext_game, tmp_path, monkeypatch):
    p, inst, mod, _ = ext_game
    parsed = []
    real = RimWorldPlugin._parse
    monkeypatch.setattr(p, "_parse", lambda f: parsed.append(f) or real(f))
    p.begin_scan(inst, {})
    p.extract(inst, mod)
    first = len(parsed)
    assert any(f.endswith("core.xml") for f in parsed) and any(f.endswith("b.xml") for f in parsed)
    parsed.clear()
    base = next(m for m in p.list_mods(inst, {}) if m.mod_id == "basemod")
    p.extract(inst, base)
    p.extract(inst, mod)
    assert sorted(os.path.basename(f) for f in parsed) == ["b.xml", "h.xml"]    # only each mod's own file
    parsed.clear()
    p.begin_scan(inst, {})                                                     # a new scan re-reads everything
    p.extract(inst, mod)
    assert len(parsed) == first


# ------------------------------------------- RimWorld GetBestParentFor and load order
from lokingual.plugins.rimworld import NamePool, RimWorldPlugin as _RW


def _node(name):
    import xml.etree.ElementTree as _ET
    return _ET.fromstring(f'<ThingDef Name="{name}" Abstract="True"/>')


def test_best_parent_is_latest_not_after_asking_package():
    core, b = _node("Base"), _node("Base")
    pool = NamePool(own={"core": {"Base": core}, "a": {}, "b": {"Base": b}},
                    order={"core": 0, "a": 1, "b": 2}, origin={})
    assert pool.best("Base", "a") is core          # B loads after A: A's children still see Core's parent
    assert pool.best("Base", "c_unknown") is b      # unknown/inactive asker: resolved as if last
    pool.order["c"] = 3; pool.own["c"] = {}
    assert pool.best("Base", "c") is b              # C loads after B: B's override applies


def test_inactive_parent_only_as_fallback():
    act, ina = _node("Base"), _node("Base")
    pool = NamePool(own={"act": {"Base": act}, "ina": {"Base": ina}}, order={"act": 0, "ina": None}, origin={})
    assert pool.best("Base", "x") is act
    only = NamePool(own={"ina": {"Only": ina}}, order={"ina": None}, origin={})
    assert only.best("Only", "x") is ina


def test_lowercase_loadfolders_is_used(tmp_path):
    mod = tmp_path / "m"
    (mod / "1.6" / "Special").mkdir(parents=True)
    (mod / "loadFolders.xml").write_text("<loadFolders><v1.6><li>1.6/Special</li></v1.6></loadFolders>")
    assert _RW()._load_folders(str(mod), "1.6", set()) == ["1.6/Special"]


def test_active_mod_owns_def_over_inactive(tmp_path):
    p, inst, units, mods = _two_mods(tmp_path)
    _mods_config(tmp_path, "ludeon.rimworld", "rule.mod")          # mod2 (other.mod) is inactive
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for s in ("a1", "b1"):
        mem.set(s, s.upper(), TRANSLATED)
    files = _built(p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "bk")))
    assert list(files) == ["RuleMod_RulePackDef.xml"]               # never the inactive mod's list


def test_deploy_warns_when_translation_mod_inactive_or_too_early(tmp_path):
    p, inst, units, mods = _two_mods(tmp_path)
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for s in ("a1", "b1"):
        mem.set(s, s.upper(), TRANSLATED)
    _mods_config(tmp_path, "ludeon.rimworld", "rule.mod", "other.mod")          # Lokingual mod not active
    res = p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "bk"))
    assert res.warnings and "not active" in res.warnings[0]
    _mods_config(tmp_path, "ludeon.rimworld", "lokingual.de", "rule.mod", "other.mod")   # active but too early
    res = p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "bk"))
    assert res.warnings and "loads before" in res.warnings[0]
    _mods_config(tmp_path, "ludeon.rimworld", "rule.mod", "other.mod", "lokingual.de")   # correct
    assert p.build(inst, units, mods, mem, "de", {}, str(tmp_path / "bk")).warnings == []


def test_workspace_scan_keeps_cache_and_has_scan_loads_once(tmp_path, monkeypatch):
    import json
    from lokingual.core.config import Config
    from lokingual.core.workspace import Workspace

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    g = tmp_path / "RimWorld"
    m = g / "Mods" / "rulemod"
    empty_mod = g / "Mods" / "emptymod"
    (m / "Defs").mkdir(parents=True)
    (m / "About").mkdir()
    (empty_mod / "About").mkdir(parents=True)
    (g / "Version.txt").write_text("1.6.4871 rev600")
    (m / "About" / "About.xml").write_text(ABOUT)
    (m / "Defs" / "d.xml").write_text(DEFS)
    (empty_mod / "About" / "About.xml").write_text('<ModMetaData><name>Empty</name><packageId>e.m</packageId></ModMetaData>')

    c = Config(str(tmp_path / "config" / "lokingual" / "config.json"))
    c.game("rimworld")["added"] = True
    c.game("rimworld")["game_path"] = str(g)
    c.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    ws = Workspace(c, "rimworld")
    assert ws.has_scan is False

    ws._costs["stale_key"] = 99
    ws.scan()
    # scan() keeps _scan populated with only mods that have translatable units, and clears _costs/_rules
    assert ws._scan is not None
    assert list(ws._scan[0]) == ["rulemod"]
    assert ws._costs == {} and ws._rules is None
    assert ws.has_scan is True

    # Fresh Workspace: has_scan parses scan.json once and caches it for subsequent load_scan/status calls
    ws2 = Workspace(c, "rimworld")
    assert ws2._scan is None
    loads = []
    real_load = json.load
    monkeypatch.setattr(json, "load", lambda f, *a, **k: loads.append(1) or real_load(f, *a, **k))
    assert ws2.has_scan is True
    assert ws2._scan is not None and len(loads) == 1
    assert len(ws2.status()) == 1
    assert len(loads) == 1
