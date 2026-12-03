"""Sentence lists: lists of plain <li> strings (Nudity Matters More <opinionTexts>, <texts>, <tips> ...)."""
import os
import xml.etree.ElementTree as ET
import zipfile

from lokingual.core.exchange import read_exchange_file
from lokingual.core.fsutil import long_path
from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.plugins.rimworld import RimWorldPlugin

ABOUT = '<ModMetaData><name>Opinions</name><packageId>test.opinions</packageId></ModMetaData>'
OPINIONS = [
    "As I caught sight of {PAWN_nameShortPossessive} unclothed form, I blushed.",
    "Its just there, what to say more?",
    "[good_opinion]",                                   # tag only -> kept verbatim
    "Nice.",
]
DEFS = ('<Defs>'
        '<NudityMattersMore_opinions.OpinionDef_Situational>'
        '<defName>Opinion_Test</defName><opinionTexts>'
        + "".join(f"<li>{t}</li>" for t in OPINIONS)
        + '</opinionTexts></NudityMattersMore_opinions.OpinionDef_Situational>'
        # a list of defNames is no sentence list
        '<ThingDef><defName>Thing_A</defName><label>thing</label>'
        '<thingCategories><li>Apparel</li><li>Weapons</li></thingCategories>'
        '<tradeTags><li>Some tag with space</li></tradeTags>'
        # known text list inside a mod extension, one item is an identifier
        '<modExtensions><li Class="Some.Ext"><texts><li>First line of text.</li><li>Second line here.</li>'
        '<li>Third one too.</li><li>Fourth is fine.</li><li>X_Id</li></texts>'
        # unknown lists are never taken, even if they look like text (paths, names, def references)
        '<things><li>Thing_A</li><li>Thing_B</li><li>A real sentence.</li></things>'
        '<lines><li>First line of text.</li><li>Second line here.</li></lines>'
        '<graphicPaths><li>Things/Item/Foo Bar</li><li>Things/Item/Baz Qux</li></graphicPaths>'
        '<allowedPawnNames><li>John Smith</li><li>Jane Doe</li></allowedPawnNames>'
        '<soundDefs><li>Sound Foo</li></soundDefs></li></modExtensions>'
        '</ThingDef>'
        # inherited sentence list: parent items come first
        '<TipSetDef Name="BaseTips" Abstract="True"><tips><li>Parent tip one.</li><li>Parent tip two.</li></tips>'
        '</TipSetDef>'
        '<TipSetDef ParentName="BaseTips"><defName>Tips_Child</defName><tips><li>Child tip.</li></tips></TipSetDef>'
        '<RulePackDef><defName>R_Keep</defName><rulePack><rulesStrings><li>r_logentry->Hello there.</li>'
        '</rulesStrings></rulePack></RulePackDef>'
        '</Defs>')


def _setup(tmp_path, defs=DEFS):
    g = tmp_path / "RimWorld"
    m = g / "Mods" / "opinions"
    (m / "About").mkdir(parents=True)
    (m / "Defs").mkdir()
    (g / "Version.txt").write_text("1.6.4871 rev600")
    (m / "About" / "About.xml").write_text(ABOUT)
    (m / "Defs" / "d.xml").write_text(defs)
    p = RimWorldPlugin()
    inst = p.detect({"game_path": str(g), "config_path": str(tmp_path)})[0]
    mod = p.list_mods(inst, {})[0]
    return p, inst, mod, p.extract(inst, mod)


def _items(units, base):
    us = sorted((u for u in units if u.key.startswith(base + ".")), key=lambda u: int(u.key.rsplit(".", 1)[1]))
    assert [u.key for u in us] == [f"{base}.{i}" for i in range(len(us))]
    return us


def test_opinion_texts_extracted(tmp_path):
    *_, units = _setup(tmp_path)
    us = _items(units, "Opinion_Test.opinionTexts")
    assert [u.source for u in us] == OPINIONS
    assert [u.translatable for u in us] == [True, True, False, True]
    assert all(u.context == "list" and u.extra["list"] and u.prefix == "" for u in us)
    assert us[0].extra["type"] == "NudityMattersMore_opinions.OpinionDef_Situational"
    assert us[0].extra["defName"] == "Opinion_Test"


def test_non_text_lists_not_extracted(tmp_path):
    *_, units = _setup(tmp_path)
    keys = {u.key for u in units}
    for tag in ("thingCategories", "tradeTags", "things", "lines", "graphicPaths", "allowedPawnNames", "soundDefs"):
        assert not any(f".{tag}." in k for k in keys), tag
    assert "Thing_A.label" in keys


def test_mixed_list_in_mod_extension(tmp_path):
    *_, units = _setup(tmp_path)
    us = _items(units, "Thing_A.modExtensions.0.texts")
    assert len(us) == 5 and [u.translatable for u in us] == [True, True, True, True, False]


def test_inherited_list_indices(tmp_path):
    *_, units = _setup(tmp_path)
    assert [u.source for u in _items(units, "Tips_Child.tips")] == ["Parent tip one.", "Parent tip two.", "Child tip."]


def test_rule_lists_unchanged(tmp_path):
    *_, units = _setup(tmp_path)
    (u,) = [u for u in units if u.key.startswith("R_Keep.")]
    assert u.context == "rule" and u.prefix == "r_logentry->" and "list" not in u.extra


def _mem(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set(OPINIONS[1], "Es ist einfach da, was soll man mehr sagen?", TRANSLATED)
    mem.set("[good_opinion]", "SHOULD NOT APPEAR", TRANSLATED)
    mem.set("Child tip.", "Kind-Tipp.", TRANSLATED)
    return mem


def test_list_items_are_injected_one_by_one(tmp_path):
    """RimWorld refuses whole-list injection (<X.opinionTexts><li>…) for fields without
    [TranslationCanChangeCount] – most mod fields. Each translated item gets its own key
    (<X.opinionTexts.1>); untranslated items are left out and stay in the original."""
    p, inst, mod, units = _setup(tmp_path)
    mem = _mem(tmp_path)
    res = p.build(inst, {"opinions": units}, {"opinions": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and res.entries == 2
    di = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected")
    typ = "NudityMattersMore_opinions.OpinionDef_Situational"
    root = ET.parse(long_path(os.path.join(di, typ, f"Opinions_{typ}.xml"))).getroot()  # > 260 chars on Windows
    assert [(e.tag, e.text) for e in root] == [("Opinion_Test.opinionTexts.1",
                                                "Es ist einfach da, was soll man mehr sagen?")]
    assert root.find("Opinion_Test.opinionTexts") is None                # never the whole-list form
    tips = ET.parse(long_path(os.path.join(di, "TipSetDef", "Opinions_TipSetDef.xml"))).getroot()
    assert [(e.tag, e.text) for e in tips] == [("Tips_Child.tips.2", "Kind-Tipp.")]
    assert not os.path.isdir(os.path.join(di, "ThingDef"))            # nothing translated there


def test_item_of_incomplete_list_is_still_injected(tmp_path):
    """Index keys need no complete list: a scan missing other items still writes the translated one."""
    p, inst, mod, units = _setup(tmp_path)
    partial = [u for u in units if u.key != "Opinion_Test.opinionTexts.3"]
    res = p.build(inst, {"opinions": partial}, {"opinions": mod}, _mem(tmp_path), "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and res.entries == 2


def test_export_formats_include_lists(tmp_path):
    p, inst, mod, units = _setup(tmp_path)
    mem = _mem(tmp_path)
    args = (inst, {"opinions": units}, {"opinions": mod}, mem, "de", ["opinions"])
    (folder,) = p.export(*args, "author_folder", str(tmp_path / "a"))
    typ = "NudityMattersMore_opinions.OpinionDef_Situational"
    f = os.path.join(folder, "Languages", "German (Deutsch)", "DefInjected", typ, f"Opinions_{typ}.xml")
    assert ET.parse(long_path(f)).getroot().find("Opinion_Test.opinionTexts.1").text.startswith("Es ist einfach da")
    (z,) = p.export(*args, "standalone_mod", str(tmp_path / "s"), zip=True)
    with zipfile.ZipFile(z) as zf:
        assert any(n.endswith("Opinions_TipSetDef.xml") and "Kind-Tipp." in zf.read(n).decode() for n in zf.namelist())
    (js,) = p.export(*args, "lokingual_file", str(tmp_path / "j"))
    srcs = {e["source"] for e in read_exchange_file(js)["entries"]}
    assert OPINIONS[1] in srcs and "Child tip." in srcs and "[good_opinion]" not in srcs
