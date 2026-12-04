"""Font coverage: cmap reading (TTF, TTC, WOFF), checks, suggestions, Ren'Py replacement font."""
import os

import pytest

from fontutil import ttc, ttf, woff
from lokingual.core import fonts

LATIN = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.,!?'\" "
GERMAN = LATIN + "äöüÄÖÜß"


@pytest.mark.parametrize("make", [ttf, woff, lambda c: ttc(c, "xyz")])
def test_read_cmap(tmp_path, make):
    p = tmp_path / "f.bin"
    p.write_bytes(make(GERMAN + "😀"))
    cps = fonts.cmap_of_file(str(p))
    assert {ord(c) for c in GERMAN + "😀"} <= cps and ord("Ж") not in cps
    assert fonts.cmap_of_bytes(make(GERMAN)) >= {ord("ß")}


def test_unreadable_fonts(tmp_path):
    for data, msg in ((b"wOF2" + b"\0" * 60, "WOFF2"), (b"hello world", "not a font"), (ttf("ab")[:30], None)):
        with pytest.raises(fonts.FontError, match=msg):
            fonts.cmap_of_bytes(data)


def test_check_and_used_chars():
    needed = fonts.used_chars(["Schön!", "Grüße\n", "ok x"])
    assert needed["ö"] == 1 and needed["ü"] == 1 and "\n" not in needed and " " not in needed
    reps = fonts.check([("latin", lambda: {ord(c) for c in LATIN}),
                        ("german", lambda: {ord(c) for c in GERMAN}),
                        ("bad", lambda: (_ for _ in ()).throw(fonts.FontError("broken")))], needed)
    assert set(reps[0].missing) == {"ö", "ü", "ß"} and reps[1].ok and reps[2].error == "broken"
    assert "3 character(s) missing" in reps[0].summary() and reps[2].summary().startswith("not checked")


def test_find_and_suggest(tmp_path):
    d = tmp_path / "fonts"
    (d / "sub").mkdir(parents=True)
    (d / "DejaVuSans.ttf").write_bytes(ttf(GERMAN))
    (d / "DejaVuSans-Bold.ttf").write_bytes(ttf(GERMAN))
    (d / "sub" / "Fancy.ttf").write_bytes(ttf(LATIN))
    (d / "Weird.otf").write_bytes(ttf(GERMAN))
    (d / "note.txt").write_text("x")
    assert fonts.find_font_files(str(d)) == ["DejaVuSans-Bold.ttf", "DejaVuSans.ttf", "Weird.otf",
                                             os.path.join("sub", "Fancy.ttf")]
    got = fonts.suggest_fonts("äß", dirs=[str(d)])
    assert [os.path.basename(p) for p in got] == ["DejaVuSans.ttf", "Weird.otf", "DejaVuSans-Bold.ttf"]


def test_font_warning_wording():
    from lokingual.core.workspace import Workspace
    a = fonts.FontReport("game/a.ttf", {"ß": 3, "ä": 9})
    b = fonts.FontReport("game/b.ttf")
    w = Workspace.font_warning([a, b])
    assert w.startswith("1 of the game's 2 font(s)") and "(ä ß)" in w and "replacement font" in w
    assert "replacement" not in Workspace.font_warning([a, b], replaceable=False)
    assert Workspace.font_warning([b]) == ""
    assert Workspace.font_warning([fonts.FontReport("Replacement: x.ttf"), a]) == ""     # the replacement decides
    assert "replacement font lacks" in Workspace.font_warning([fonts.FontReport("Replacement: x.ttf", {"ß": 1})])


def test_rpgmaker_font_sources(tmp_path):
    from test_rpgmaker import make_mz_inplace_game
    from lokingual.plugins.rpgmaker import RpgMakerPlugin
    root = make_mz_inplace_game(tmp_path)
    (root / "fonts").mkdir(exist_ok=True)
    (root / "fonts" / "mplus-1m-regular.woff").write_bytes(woff(LATIN))
    p = RpgMakerPlugin()
    inst = p.detect({"game_path": str(root)})[0]
    srcs = dict(p.font_sources(inst))
    assert list(srcs) == ["fonts/mplus-1m-regular.woff"]
    assert ord("a") in srcs["fonts/mplus-1m-regular.woff"]()


def test_crafted_cmap_is_fast_and_bounded():
    import struct
    import time
    n = 50_000
    f12 = struct.pack(">HHIII", 12, 0, 16 + 12 * n, 0, n) + struct.pack(">III", 0, 0x10FFFF, 1) * n
    t = time.monotonic()
    assert len(fonts._parse_cmap(struct.pack(">HHHHI", 0, 1, 3, 10, 12) + f12)) == 0x110000
    assert time.monotonic() - t < 3
    k = 30_000                                   # format 4 with indexed lookups over and over
    f4 = (struct.pack(">HHHHHHH", 4, 0, 0, 2 * k, 0, 0, 0) + struct.pack(f">{k}H", *[0xFFFE] * k) + b"\0\0"
          + struct.pack(f">{k}H", *[0] * k) + struct.pack(f">{k}h", *[0] * k) + struct.pack(f">{k}H", *[2] * k))
    with pytest.raises(fonts.FontError):
        fonts._parse_cmap(struct.pack(">HHHHI", 0, 1, 3, 1, 12) + f4)


def test_collection_reads_first_font(tmp_path):
    assert ord("ß") not in fonts.cmap_of_bytes(ttc("abc", GERMAN))
