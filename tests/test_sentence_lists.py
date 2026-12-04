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


def _patch_ops(path):
    """[(Class, xpath, field, [li texts])] of a Lokingual patch file (plain Replace/Add, simple paths)."""
    ops = []
    for op in ET.parse(long_path(path)).getroot():
        assert op.get("Class") in ("PatchOperationReplace", "PatchOperationAdd") and op.findtext("success") == "Always"
        xpath = op.findtext("xpath")
        assert "|" not in xpath and "@" not in xpath           # simple paths: fast in RimWorld 1.7
        (val,) = list(op.find("value"))
        assert val.get("Inherit") == "False"
        ops.append((op.get("Class"), xpath, val.tag, [li.text for li in val]))
    return ops


def _apply(defs_xml: str, patch_files) -> str:
    """Apply Lokingual's Replace/Add operations to raw def XML like RimWorld does (before inheritance)."""
    root = ET.fromstring(defs_xml)
    for path in patch_files:
        for op in ET.parse(long_path(path)).getroot():
            xp = op.findtext("xpath")
            assert xp.startswith("/Defs/")
            (val,) = list(op.find("value"))
            if op.get("Class") == "PatchOperationAdd":
                for d in root.findall("./" + xp[len("/Defs/"):]):
                    d.append(val)
            else:
                parent_path, _, last = ("./" + xp[len("/Defs/"):]).rpartition("/")
                for parent in root.findall(parent_path):
                    for i, child in enumerate(list(parent)):
                        if child.tag == last:
                            parent.remove(child)
                            parent.insert(i, val)
    return ET.tostring(root, encoding="unicode")


def _roundtrip(tmp_path, defs, mem):
    """Build, apply the patches to the raw defs, scan the patched mod again: the resolved lists."""
    p, inst, mod, units = _setup(tmp_path, defs)
    res = p.build(inst, {"opinions": units}, {"opinions": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == []
    pdir = os.path.join(res.output_path, "Patches")
    files = [os.path.join(pdir, f) for f in os.listdir(pdir)] if os.path.isdir(pdir) else []
    patched = tmp_path / "patched"
    p2, inst2, mod2, units2 = _setup(patched, _apply(defs, files))
    lists = {}
    for u in units2:
        if u.extra.get("list"):
            base, _, i = u.key.rpartition(".")
            lists.setdefault(base, {})[int(i)] = u.source
    return res, files, {b: [d[i] for i in sorted(d)] for b, d in lists.items()}


def test_lists_are_written_as_patches(tmp_path):
    """RimWorld refuses whole-list injection for fields without [TranslationCanChangeCount], and
    ~100,000 item-by-item injections (<X.opinionTexts.N>) take minutes to load in RimWorld 1.7.
    Sentence lists therefore become XML patches with simple paths: the complete resolved list
    (untranslated and non-text items keep their source) with Inherit="False"."""
    p, inst, mod, units = _setup(tmp_path)
    mem = _mem(tmp_path)
    res = p.build(inst, {"opinions": units}, {"opinions": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and res.entries == 2
    di = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected")
    typ = "NudityMattersMore_opinions.OpinionDef_Situational"
    assert not os.path.isdir(os.path.join(di, typ))                    # no indexed injections any more
    ops = _patch_ops(os.path.join(res.output_path, "Patches", "Lokingual_Opinions.xml"))
    assert ("PatchOperationReplace", f'/Defs/{typ}[defName="Opinion_Test"]/opinionTexts', "opinionTexts",
            [OPINIONS[0], "Es ist einfach da, was soll man mehr sagen?", "[good_opinion]", "Nice."]) in ops


def test_patch_roundtrip_gives_the_translated_resolved_lists(tmp_path):
    defs = ('<Defs>'
            '<TipSetDef Name="BaseTips" Abstract="True"><tips><li>Parent tip one.</li><li>Parent tip two.</li></tips></TipSetDef>'
            # own list appended to the parent's: replaced by the full list, must not double the parent items
            '<TipSetDef ParentName="BaseTips"><defName>Own</defName><tips><li>Child tip.</li></tips></TipSetDef>'
            # list entirely inherited: added to the def itself
            '<TipSetDef ParentName="BaseTips"><defName>Inh</defName></TipSetDef>'
            # <Def Class=...> whose Class comes from the parent
            '<Def Name="DB" Class="My.OpDef" Abstract="True"><opinionTexts><li>Base line here.</li></opinionTexts></Def>'
            '<Def ParentName="DB"><defName>ClassInh</defName><opinionTexts><li>Own line here.</li></opinionTexts></Def>'
            # nested list in a def without parent: raw index = resolved index
            '<ThingDef><defName>Nest</defName><modExtensions><li Class="X.Ext"><texts><li>Nested line one.</li>'
            '<li>Nested line two.</li></texts></li></modExtensions></ThingDef>'
            '</Defs>')
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for en, de in {"Parent tip one.": "Eltern-Tipp eins.", "Child tip.": "Kind-Tipp.", "Base line here.": "Basiszeile.",
                   "Own line here.": "Eigene Zeile.", "Nested line one.": "Verschachtelt eins."}.items():
        mem.set(en, de, TRANSLATED)
    res, files, lists = _roundtrip(tmp_path, defs, mem)
    assert lists["Own.tips"] == ["Eltern-Tipp eins.", "Parent tip two.", "Kind-Tipp."]     # not 5 items
    assert lists["Inh.tips"] == ["Eltern-Tipp eins.", "Parent tip two."]
    assert lists["ClassInh.opinionTexts"] == ["Basiszeile.", "Eigene Zeile."]
    assert lists["Nest.modExtensions.0.texts"] == ["Verschachtelt eins.", "Nested line two."]
    ops = [o for f in files for o in _patch_ops(f)]
    assert any(o[0] == "PatchOperationAdd" and o[1] == '/Defs/TipSetDef[defName="Inh"]' for o in ops)
    assert any(o[1] == '/Defs/Def[defName="ClassInh"]/opinionTexts' for o in ops)
    assert any(o[1] == '/Defs/ThingDef[defName="Nest"]/modExtensions/li[1]/texts' for o in ops)


def test_unsafe_lists_fall_back_to_item_injection(tmp_path):
    """Nested lists of a def with a parent (raw li index may differ), lists with MayRequire items and
    defNames with surrounding whitespace are not patched but injected item by item."""
    defs = ('<Defs>'
            '<ThingDef Name="PT" Abstract="True"><modExtensions><li Class="P.Ext"><texts><li>Parent ext line.</li>'
            '</texts></li></modExtensions></ThingDef>'
            '<ThingDef ParentName="PT"><defName>Kid</defName><modExtensions><li Class="K.Ext"><texts>'
            '<li>Kid ext line.</li></texts></li></modExtensions></ThingDef>'
            '<TipSetDef><defName>MR</defName><tips><li MayRequire="some.mod">Optional tip.</li><li>Plain tip.</li></tips></TipSetDef>'
            '<TipSetDef><defName> Spaced </defName><tips><li>Spaced tip.</li></tips></TipSetDef>'
            '</Defs>')
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    for en in ("Kid ext line.", "Plain tip.", "Spaced tip."):
        mem.set(en, "DE " + en, TRANSLATED)
    res, files, lists = _roundtrip(tmp_path, defs, mem)
    assert not any(o for f in files for o in _patch_ops(f))
    di = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected")
    keys = {e.tag for t in os.listdir(di) for f in os.listdir(os.path.join(di, t))
            for e in ET.parse(long_path(os.path.join(di, t, f))).getroot()}
    assert {"Kid.modExtensions.1.texts.0", "MR.tips.1", "Spaced.tips.0"} <= keys


def test_mods_with_the_same_prefix_share_one_patch_file(tmp_path):
    p, inst, mod, units = _setup(tmp_path)
    import copy
    mod2 = copy.copy(mod); mod2.mod_id = "opinions2"
    units2 = [copy.copy(u) for u in units]
    for u in units2:
        u.mod_id = "opinions2"
        u.extra = dict(u.extra, defName="Opinion_Test2") if u.extra.get("defName") == "Opinion_Test" else u.extra
        u.key = u.key.replace("Opinion_Test.", "Opinion_Test2.")
    res = p.build(inst, {"opinions": units, "opinions2": units2}, {"opinions": mod, "opinions2": mod2},
                  _mem(tmp_path), "de", {}, str(tmp_path / "bk"))
    ops = _patch_ops(os.path.join(res.output_path, "Patches", "Lokingual_Opinions.xml"))
    assert {o[1].split('"')[1] for o in ops} >= {"Opinion_Test", "Opinion_Test2"}


def test_incomplete_list_falls_back_to_item_injection(tmp_path):
    """A scan missing items (older version) cannot give a complete list: the translated items
    are injected one by one instead of being dropped."""
    p, inst, mod, units = _setup(tmp_path)
    partial = [u for u in units if u.key != "Opinion_Test.opinionTexts.3"]
    res = p.build(inst, {"opinions": partial}, {"opinions": mod}, _mem(tmp_path), "de", {}, str(tmp_path / "bk"))
    assert res.errors == [] and res.entries == 2
    typ = "NudityMattersMore_opinions.OpinionDef_Situational"
    f = os.path.join(res.output_path, "Languages", "German (Deutsch)", "DefInjected", typ, f"Opinions_{typ}.xml")
    assert ET.parse(long_path(f)).getroot().find("Opinion_Test.opinionTexts.1") is not None


def test_rebuild_replaces_patches_and_backs_them_up(tmp_path):
    p, inst, mod, units = _setup(tmp_path)
    mem = _mem(tmp_path)
    first = p.build(inst, {"opinions": units}, {"opinions": mod}, mem, "de", {}, str(tmp_path / "bk"))
    assert "every game language" in open(os.path.join(first.output_path, "About", "About.xml"), encoding="utf-8").read()
    second = p.build(inst, {"opinions": units}, {"opinions": mod}, TranslationMemory(str(tmp_path / "e.json"), "de"),
                     "de", {}, str(tmp_path / "bk"))
    assert not os.path.isdir(os.path.join(second.output_path, "Patches"))      # nothing translated: no patches
    assert os.path.isfile(os.path.join(second.backup_path, "_Patches", "Lokingual_Opinions.xml"))
    assert not os.path.isdir(os.path.join(first.output_path, "Patches.building"))
    about = open(os.path.join(first.output_path, "About", "About.xml"), encoding="utf-8").read()
    assert "every game language" not in about                                  # no patches any more: no note


def test_export_formats_include_lists(tmp_path):
    p, inst, mod, units = _setup(tmp_path)
    mem = _mem(tmp_path)
    args = (inst, {"opinions": units}, {"opinions": mod}, mem, "de", ["opinions"])
    (folder,) = p.export(*args, "author_folder", str(tmp_path / "a"))
    typ = "NudityMattersMore_opinions.OpinionDef_Situational"
    f = os.path.join(folder, "Languages", "German (Deutsch)", "DefInjected", typ, f"Opinions_{typ}.xml")
    assert ET.parse(long_path(f)).getroot().find("Opinion_Test.opinionTexts.1").text.startswith("Es ist einfach da")
    (z,) = p.export(*args, "standalone_mod", str(tmp_path / "s"), zip=True)
    with zipfile.ZipFile(z) as zf:                 # standalone mods ship sentence lists as patches
        assert any("/Patches/" in n and "Kind-Tipp." in zf.read(n).decode() for n in zf.namelist())
        assert any(n.endswith("CREDITS.txt") and "every game language" in zf.read(n).decode() for n in zf.namelist())
    (again,) = p.export(*args, "standalone_mod", str(tmp_path / "s"), zip=True)   # own earlier export: replaced
    assert again == z and len(os.listdir(tmp_path / "s")) == 1
    (js,) = p.export(*args, "lokingual_file", str(tmp_path / "j"))
    srcs = {e["source"] for e in read_exchange_file(js)["entries"]}
    assert OPINIONS[1] in srcs and "Child tip." in srcs and "[good_opinion]" not in srcs
