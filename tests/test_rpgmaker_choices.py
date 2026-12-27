"""Choice conditions, typed "\\n" breaks and "[Word]" names of RPG Maker games."""
from __future__ import annotations

import json

import pytest

from lokingual.core.masking import placeholder_problem, placeholders_ok
from lokingual.core.memory import FAILED, TRANSLATED, TranslationMemory
from lokingual.core.migration import migrate_legacy
from lokingual.core.translator import check_line_reason
from lokingual.core.workspace import _line_ok
from lokingual.plugins.rpgmaker import RpgMakerPlugin
from lokingual.plugins.rpgmaker.codes import (
    encode, fix_typed_breaks, split_conditions, strip_translated_conditions,
)

from test_rpgmaker import _cmd, _make_plain_mv_game


@pytest.mark.parametrize("raw, text, cond", [
    ("Greet herif(s[12]&&!s[13])", "Greet her", "if(s[12]&&!s[13])"),
    ("Let's go if(v[9]>=2)", "Let's go", " if(v[9]>=2)"),
    ("Do it en((s[1]||s[2])&&v[3]==0)", "Do it", " en((s[1]||s[2])&&v[3]==0)"),
    ("Go if(s[1]) en(s[2])", "Go", " if(s[1]) en(s[2])"),
    ("Again? if(!s[62]&&s\n[61])", "Again?", " if(!s[62]&&s\n[61])"),
    ("Leave if(you want)", "Leave if(you want)", ""),
    ("Open(large)", "Open(large)", ""),
])
def test_split_conditions(raw, text, cond):
    assert split_conditions(raw) == (text, cond)


@pytest.mark.parametrize("dst, cond, want", [
    ("Grüß sie, wenn (s[12]&&!s[13])", "if(s[12]&&!s[13])", "Grüß sie"),
    ("Bescheid, wenn Vollmond istif(s[4])", "if(s[4])", "Bescheid, wenn Vollmond ist"),
    ("Nein, wenn(!s[51])", " en(!s[51])", "Nein"),
    ("Grüß sie (s[1])", "if(s[1])", None),
    ("Grüß sie if(s[2])", "if(s[1])", None),
])
def test_strip_translated_conditions(dst, cond, want):
    assert strip_translated_conditions(dst, cond) == want


def test_fix_typed_breaks():
    raw = "\\n<Anna>「Oh.\\nFarmers\\nsay that?\\nI see"
    assert fix_typed_breaks(raw, " ") == "\\n<Anna>「Oh. Farmers say that? I see"
    for same in ("\\n<Anna>Hi", "\\nc<Anna>Hi", "\\N[2] and \\n[3]", "a\\nw b", "\\\\nFoo", "\\nC[2]x"):
        assert fix_typed_breaks(same) == same


def test_plain_brackets():
    src, dst = "Old Spear [Fire]", "Alter Speer [Feuer]"
    assert not placeholders_ok(src, dst)                       # other games: a placeholder
    assert placeholders_ok(src, dst, True) and placeholder_problem(src, dst, True) == ""
    assert placeholders_ok(src, "Alter Speer [Fire]", True)
    assert not placeholders_ok(src, "Alter Speer", True)
    assert not placeholders_ok("{C[2]}Sword [Ice]", "{C[3]}Schwert [Eis]", True)
    assert not placeholders_ok("Sword [Lv_2] [Ice]", "Schwert [St_2] [Eis]", True)
    assert _line_ok(src, dst, True) and not _line_ok(src, dst)


def test_conditions_survive_build_and_migration(tmp_path):
    old = "Greet herif(s[12]&&!s[13])"
    root = _make_plain_mv_game(tmp_path, [
        _cmd(102, [old, "Leave", "\\n<Anna>「Oh.\\nFarmers\\nsay that?"], -1, -1, 2, 0),
    ])
    p = RpgMakerPlugin()
    inst = p.detect({"game_path": str(root)})[0]
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    choices = [u for v in units.values() for u in v if u.kind == "choice"]
    assert [u.source for u in choices] == ["Greet her", "Leave", "{n}<Anna>「Oh. Farmers say that?"]

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    mem.set(encode(old), "Grüß sie, wenn(s[12]&&!s[13])", TRANSLATED, "m")
    mem.set("Leave", None, FAILED, "m")
    assert migrate_legacy(choices, mem, p, check_line_reason).migrated == 1
    assert mem.translation("Greet her") == "Grüß sie"
    p.build(inst, units, mods, mem, "de", {})
    data = json.loads((root / "data" / "Map001.json").read_text(encoding="utf-8"))
    cmds = data["events"][1]["pages"][0]["list"]
    assert next(c for c in cmds if c["code"] == 102)["parameters"][0][:2] == \
        ["Grüß sieif(s[12]&&!s[13])", "Leave"]

    # the same text, but the game's condition changed since the scan: never write the old one
    choices[0].extra["conditions"] = "if(s[1])"
    res = p.build(inst, units, mods, mem, "de", {})
    assert any("scan again" in w for w in res.warnings)
