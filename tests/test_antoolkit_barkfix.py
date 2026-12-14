"""Tests for the ANToolkit bark fix (barkfix), the shared metadata reader (ilmeta) and the bark texts
of the Unity reader and the plugin."""
from __future__ import annotations

import os
import struct

import pytest

from lokingual.plugins.antoolkit import (
    HISTORY_FIX_BACKUP,
    barkfix,
    ilmeta,
    itemfix,
    translate_template,
    units_from_template,
    unityassets,
)

LS_TOK = struct.pack("<I", 0x04000001)          # LanguageManager.LocalizedStrings (field row 1)
TRY_GET = struct.pack("<I", 0x0A000005)
S_TEXT = struct.pack("<I", 0x04000002)          # LocalizedString.text (field row 2)
TMP = struct.pack("<I", 0x04000020)
B_TEXT = struct.pack("<I", 0x04000021)
USE_QUOTES = struct.pack("<I", 0x04000022)
OP_IMPLICIT = struct.pack("<I", 0x0A000030)
EMPTY = struct.pack("<I", 0x70000001)
SET_TEXT = struct.pack("<I", 0x0A000031)

POPULATE = (b"\x02\x7B" + TMP + b"\x28" + OP_IMPLICIT + b"\x2C\x2B"
            + b"\x03\x7B" + B_TEXT + b"\x0A"
            + b"\x02\x7B" + USE_QUOTES + b"\x2C\x10"
            + b"\x03\x7B" + B_TEXT + b"\x25\x2D\x06\x26\x72" + EMPTY + b"\x0A"
            + b"\x02\x7B" + TMP + b"\x06\x6F" + SET_TEXT
            + b"\x02\x2A")                       # rest of the method
GET = (b"\x00\x7E" + LS_TOK + b"\x02\x12\x01\x6F" + TRY_GET + b"\x2C\x10\x07\x7B" + S_TEXT + b"\x2A")


def _fat(code: bytes, locals_token: int) -> bytes:
    return struct.pack("<HHII", 0x3013, 13, len(code), locals_token) + code


def assembly(*, populate: bytes | None = POPULATE, get: bytes = GET,
             populate_sig: bytes = b"\x07\x01\x0E", get_sig: bytes = b"\x07\x02\x12\x08\x12\x08",
             strings_field: str = "LocalizedStrings", tiny_populate: bool = False) -> bytes:
    """A minimal PE32 assembly: LanguageManager (field LocalizedStrings), Translation.Get,
    Bark.Populate, two StandAloneSig rows and a #Blob heap."""
    strings = bytearray(b"\0")

    def st(text: str) -> int:
        i = len(strings)
        strings.extend(text.encode() + b"\0")
        return i

    blob = bytearray(b"\0")

    def bl(data: bytes) -> int:
        i = len(blob)
        blob.extend(bytes([len(data)]) + data)
        return i

    sig_rows = [bl(populate_sig), bl(get_sig)]
    va, raw = 0x2000, 0x200
    sec = bytearray(b"\0" * 72)
    bodies = [("Get", _fat(get, 0x11000002))]
    types = [("", "<Module>", 1, 1), ("ANToolkit.Localization", "LanguageManager", 1, 1),
             ("ANToolkit.Localization", "Translation", 2, 1)]
    if populate is not None:
        body = (bytes([(len(populate) << 2) | 2]) + populate) if tiny_populate else _fat(populate, 0x11000001)
        bodies.append(("Populate", body))
        types.append(("Asuna.Dialogues", "Bark", 2, 2))
    rvas = []
    for _n, body in bodies:
        while len(sec) % 4:
            sec.append(0)
        rvas.append(va + len(sec))
        sec.extend(body)
    module = struct.pack("<HHHHH", 0, st("Game.dll"), 0, 0, 0)
    typedefs = b"".join(struct.pack("<IHHHHH", 0, st(n), st(ns), 0, f, m) for ns, n, f, m in types)
    fields = struct.pack("<HHH", 0x16, st(strings_field), 0) + struct.pack("<HHH", 0x06, st("text"), 0)
    methods = b"".join(struct.pack("<IHHHHH", rva, 0, 0, st(n), 0, 1) for (n, _b), rva in zip(bodies, rvas))
    sigs = b"".join(struct.pack("<H", r) for r in sig_rows)
    valid = (1 << 0) | (1 << 2) | (1 << 4) | (1 << 6) | (1 << 0x11)
    tables = (struct.pack("<IBBBBQQ", 0, 2, 0, 0, 1, valid, 0)
              + struct.pack("<IIIII", 1, len(types), 2, len(bodies), len(sig_rows))
              + module + typedefs + fields + methods + sigs)
    while len(tables) % 4:
        tables += b"\0"
    while len(strings) % 4:
        strings.append(0)
    while len(blob) % 4:
        blob.append(0)
    version = b"v4.0.30319\0\0"
    hdr_len = 16 + len(version) + 4 + (8 + 4) + (8 + 12) + (8 + 8)
    root = (struct.pack("<IHHII", 0x424A5342, 1, 1, 0, len(version)) + version + struct.pack("<HH", 0, 3)
            + struct.pack("<II", hdr_len, len(tables)) + b"#~\0\0"
            + struct.pack("<II", hdr_len + len(tables), len(strings)) + b"#Strings\0\0\0\0"
            + struct.pack("<II", hdr_len + len(tables) + len(strings), len(blob)) + b"#Blob\0\0\0")
    assert len(root) == hdr_len
    while len(sec) % 4:
        sec.append(0)
    md_rva = va + len(sec)
    sec.extend(root + tables + bytes(strings) + bytes(blob))
    sec[0:16] = struct.pack("<IHHII", 72, 2, 5, md_rva, len(root) + len(tables) + len(strings) + len(blob))

    pe = bytearray(b"\0" * raw)
    pe[0:2] = b"MZ"
    pe[0x3C:0x40] = struct.pack("<I", 0x80)
    pe[0x80:0x84] = b"PE\0\0"
    pe[0x84:0x98] = struct.pack("<HHIIIHH", 0x14C, 1, 0, 0, 0, 224, 0x2102)
    opt = 0x98
    pe[opt:opt + 2] = struct.pack("<H", 0x10B)
    pe[opt + 96 + 14 * 8:opt + 96 + 15 * 8] = struct.pack("<II", va, 72)
    s_hdr = opt + 224
    pe[s_hdr:s_hdr + 40] = b".text\0\0\0" + struct.pack("<IIII", len(sec), va, len(sec), raw) + b"\0" * 16
    return bytes(pe) + bytes(sec)


# ------------------------------------------------------------------ ilmeta
def test_ilmeta_reads_signatures_and_bodies():
    data = assembly()
    asm = ilmeta.Assembly(data)
    pop = asm.method(barkfix.BARK, "Populate")
    get = asm.method(barkfix.TRANSLATION, "Get")
    assert pop.fat and pop.locals_token == 0x11000001 and data[pop.start:pop.end] == POPULATE
    assert asm.local_sig(pop.locals_token) == b"\x07\x01\x0E"
    assert asm.local_sig(get.locals_token) == b"\x07\x02\x12\x08\x12\x08"
    assert asm.field_token(barkfix.LANGUAGE_MANAGER, "LocalizedStrings") == 0x04000001
    assert asm.method(("Nope", "Nothing"), "Populate") is None
    with pytest.raises(ilmeta.Bad):
        asm.local_sig(0x11000003)
    with pytest.raises(ilmeta.Bad):
        asm.local_sig(0x06000001)


# ------------------------------------------------------------------ barkfix
def test_barkfix_patches_once_and_keeps_size():
    data = assembly()
    new, state = barkfix.patch(data)
    assert state == "patched" and len(new) == len(data)
    pop = ilmeta.Assembly(new).method(barkfix.BARK, "Populate")
    assert pop.locals_token == 0x11000002                       # Translation.Get's locals
    code = new[pop.start:pop.end]
    assert code[barkfix.SIZE:] == POPULATE[barkfix.SIZE:]       # the rest of the method is untouched
    assert b"\x7E" + LS_TOK in code and b"\x6F" + TRY_GET in code and b"\x7B" + S_TEXT in code
    assert code.count(b"\x6F" + SET_TEXT) == 1 and OP_IMPLICIT not in code[:barkfix.SIZE]
    assert barkfix.patch(new) == (new, "already")
    diff = [i for i, (a, b) in enumerate(zip(data, new)) if a != b]
    assert all(pop.header <= i < pop.start + barkfix.SIZE for i in diff)


def test_barkfix_leaves_unexpected_code_alone():
    assert barkfix.patch(assembly(populate=None))[1] == "absent"
    for data in (
        assembly(populate=POPULATE.replace(b"\x2C\x10", b"\x2C\x11")),          # other code
        assembly(populate_sig=b"\x07\x02\x0E\x0E"),                              # two locals
        assembly(get_sig=b"\x07\x01\x0E"),                                       # Get has other locals
        assembly(get=GET.replace(LS_TOK, struct.pack("<I", 0x04000009))),        # other dictionary
        assembly(strings_field="Other"),
        assembly(tiny_populate=True),
        assembly(get=b"\x2A"),
        assembly(get=GET.replace(S_TEXT, struct.pack("<I", 0x04000001))),        # not the field "text"
        assembly(get_sig=b"\x07\x02\x12\x08\x12\x09"),                         # two different types
    ):
        assert barkfix.patch(data) == (data, "unknown")
    assert barkfix.patch(b"not a dll") == (b"not a dll", "unknown")
    data = assembly()
    for cut in range(0, len(data), 5):
        assert barkfix.patch(data[:cut])[1] in ("unknown", "absent")
    half = bytearray(barkfix.patch(data)[0])                     # patched code, original locals
    pop = ilmeta.Assembly(data).method(barkfix.BARK, "Populate")
    half[pop.locals_at:pop.locals_at + 4] = struct.pack("<I", 0x11000001)
    assert barkfix.patch(bytes(half))[1] == "unknown"


def test_barkfix_and_itemfix_on_the_same_assembly():
    data = assembly()
    assert itemfix.patch(data)[1] == "absent"
    new, _ = barkfix.patch(data)
    assert itemfix.patch(new)[1] == "absent"


# ------------------------------------------------------------------ bark texts
def _fsm(actions: list[tuple[str, list[tuple[str, int, int]]]], strings: list[dict]) -> dict:
    names, starts, p_names, p_types, p_pos = [], [], [], [], []
    for name, params in actions:
        names.append(name)
        starts.append(len(p_names))
        for pn, pt, pp in params:
            p_names.append(pn)
            p_types.append(pt)
            p_pos.append(pp)
    return {"fsm": {"states": [{"actionData": {
        "actionNames": names, "actionStartIndex": starts, "paramName": p_names,
        "paramDataType": p_types, "paramDataPos": p_pos, "fsmStringParams": strings}}]}}


def test_fsm_barks_only_text_of_bark_actions():
    strings = [{"useVariable": 0, "value": "Not a bark"}, {"useVariable": 0, "value": "Hello there!"},
               {"useVariable": 1, "value": "VariableName"}, {"useVariable": 0, "value": "Over here!"},
               {"useVariable": 0, "value": "  "}]
    obj = _fsm([
        ("Asuna.PlayMakerExtension.PMA_StartDialogue", [("Text", 18, 0)]),
        ("Asuna.Dialogues.BarkCharacter", [("Character", 24, 0), ("Text", 18, 1), ("Other", 18, 0)]),
        ("Asuna.Dialogues.BarkCharacter", [("Text", 18, 2)]),
        ("PMA_BarkAtTransform", [("Text", 18, 3), ("Text", 4, 0)]),
        ("Asuna.Dialogues.BarkCharacter", [("Text", 18, 4), ("Text", 18, 99)]),
    ], strings)
    assert unityassets.fsm_barks(obj) == ["Hello there!", "Over here!"]
    assert unityassets.fsm_barks({}) == [] and unityassets.fsm_barks({"fsm": {"states": [{}]}}) == []


def test_code_barks_found_as_us_strings(tmp_path):
    managed = tmp_path / "Managed"
    managed.mkdir()
    long_text = "x" * 70                                        # 141 bytes: two-byte length
    raw1 = unityassets.CODE_BARKS[0].encode("utf-16-le")
    raw2 = long_text.encode("utf-16-le")
    us = bytes([len(raw1) + 1]) + raw1 + b"\0" + bytes([0x80 | (len(raw2) + 1) >> 8, (len(raw2) + 1) & 0xFF]) + raw2
    (managed / "Assembly-CSharp.dll").write_bytes(b"MZ" + us)
    assert unityassets.code_barks(str(managed)) == [unityassets.CODE_BARKS[0]]
    assert unityassets.code_barks(str(tmp_path / "missing")) == []


def test_barks_in_template_units_and_output():
    texts = {"strings": [{"Identifier": "HUD.Credits", "originalText": "Credits"}],
             "barks": ["Found me!", "HUD.Credits", "Found me!", "", "Squirrel!"]}
    tpl, _tmp = unityassets.template_from_texts(texts)
    ls = tpl["LocalizedStrings"]
    assert [x["Identifier"] for x in ls] == ["HUD.Credits", "Found me!", "Squirrel!"]
    assert all(x.get(unityassets.BARK_KEY) for x in ls[1:]) and unityassets.BARK_KEY not in ls[0]

    units = units_from_template(tpl)
    barks = [u for u in units["dialogue"] if u.kind == "bark"]
    assert [(u.key, u.context) for u in barks] == [("Found me!", "speech bubble"), ("Squirrel!", "speech bubble")]
    assert [u.kind for u in units["interface"]] == ["string"]

    out, n = translate_template(tpl, lambda raw: {"Squirrel!": "Eichhörnchen!"}.get(raw))
    assert n == 1
    assert out["LocalizedStrings"][1:] == [
        {"Identifier": "Found me!", "originalText": "Found me!", "text": "Found me!"},
        {"Identifier": "Squirrel!", "originalText": "Squirrel!", "text": "Eichhörnchen!"}]
    assert unityassets.BARK_KEY in tpl["LocalizedStrings"][1]   # the template itself is unchanged


# ------------------------------------------------------------------ real game (read-only)
def test_neon_nights_real_dll_barkfix():
    game = os.environ.get("LOKINGUAL_NEON_NIGHTS")
    if not game:
        pytest.skip("set LOKINGUAL_NEON_NIGHTS to the game folder")
    managed = os.path.join(game, "Third Crisis Neon Nights_Data", "Managed")
    path = os.path.join(managed, HISTORY_FIX_BACKUP)
    if not os.path.isfile(path):
        path = os.path.join(managed, "Assembly-CSharp.dll")
    with open(path, "rb") as f:
        data = f.read()
    if barkfix.patch(data)[1] == "already":
        pytest.skip("only a patched DLL is available")
    new, state = barkfix.patch(data)
    assert state == "patched" and len(new) == len(data)
    assert barkfix.patch(new) == (new, "already")
    both, _ = itemfix.patch(new)
    assert barkfix.patch(both)[1] == "already"
    assert len(unityassets.code_barks(managed)) == len(unityassets.CODE_BARKS)


# ------------------------------------------------------------------ build integration
def test_fixed_build_applies_barkfix_with_the_menu(tmp_path, monkeypatch):
    from test_antoolkit_itemfix import _fixed_setup

    def fake_bark(data: bytes) -> tuple[bytes, str]:
        if b"BARKSITE" in data:
            return data.replace(b"BARKSITE", b"BARKDONE"), "patched"
        return data, "already" if b"BARKDONE" in data else "absent"
    monkeypatch.setattr(barkfix, "patch", fake_bark)
    dll, build = _fixed_setup(tmp_path, monkeypatch, tail=b"BARKSITE")
    original = dll.read_bytes()
    build()
    backup = dll.parent / HISTORY_FIX_BACKUP
    patched = dll.read_bytes()
    assert backup.read_bytes() == original and b"BARKDONE" in patched
    assert "Deutsch (Lokingual)".ljust(56).encode("utf-16-le") in patched
    dll.write_bytes(patched.replace(b"BARKDONE", b"BARKSITE"))   # an older build without the bark fix
    build()
    assert dll.read_bytes() == patched and backup.read_bytes() == original


def test_pristine_and_stale_with_three_fixes():
    from lokingual.plugins import antoolkit
    assert antoolkit._pristine("unknown", "patched", "absent")
    assert not antoolkit._pristine("unknown", "patched", "already")
    assert not antoolkit._pristine("unknown", "absent", "unknown")
    assert antoolkit._pristine("patched", "already", "already")
    assert not antoolkit._pristine("renamed", "patched", "patched")
    assert not antoolkit._stale_backup("unknown", ("absent", "already"), True)
    assert antoolkit._stale_backup("unknown", ("absent", "unknown"), True)


def test_fsm_barks_fed_from_variables():
    strings = [{"useVariable": 0, "name": "", "value": "Arf!"}, {"useVariable": 0, "name": "", "value": "Woof!"},
               {"useVariable": 1, "name": "Bark Text", "value": ""},
               {"useVariable": 0, "name": "Bark Text", "value": ""}]      # a name alone means a variable
    srs = "HutongGames.PlayMaker.Actions.SelectRandomString"
    fed = _fsm([(srs, [("strings", 12, 0), ("", 18, 0), ("", 18, 1), ("storeString", 18, 2)]),
                ("PMA_BarkAtTransform", [("Text", 18, 3)])], strings)
    fed["fsm"]["variables"] = {"arrayVariables": [{"name": "Barks", "stringValues": ["I wish that were me.", ""]}]}
    assert unityassets.fsm_barks(fed) == ["Arf!", "Woof!", "I wish that were me."]

    plain = _fsm([(srs, [("", 18, 0)]), ("PMA_BarkAtTransform", [("Text", 18, 1)])], strings)
    plain["fsm"]["variables"] = fed["fsm"]["variables"]
    assert unityassets.fsm_barks(plain) == ["Woof!"]                   # no variable bark: no feeders, no arrays
    assert "SPEEEEED!" in unityassets.CODE_BARKS


def test_fixed_build_warns_when_the_bark_fix_does_not_fit(tmp_path, monkeypatch):
    from test_antoolkit_itemfix import _fixed_setup
    monkeypatch.setattr(barkfix, "patch", lambda data: (data, "unknown"))
    _dll, build = _fixed_setup(tmp_path, monkeypatch)
    assert any("Speech bubbles (barks) stay English" in w for w in build().warnings)
    monkeypatch.setattr(barkfix, "patch", lambda data: (data, "absent"))
    assert not any("barks" in w for w in build().warnings)
