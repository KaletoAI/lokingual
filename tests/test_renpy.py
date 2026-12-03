"""Ren'Py plugin: compiled scripts are made up here (pickled stand-ins under Ren'Py's module names)."""
from __future__ import annotations

import os
import pickle
import struct
import sys
import types
import zlib

import pytest

from lokingual.plugins.renpy import OUTPUT_NAME, RenPyPlugin
from lokingual.plugins.renpy.rpyc import RpycError, encode_say_string, load_rpyc, read_rpa_index, say_code


# ------------------------------------------------------------------ fake Ren'Py classes
def _fake_renpy():
    """Classes named like Ren'Py's, pickled the way Ren'Py's are: protocol 2 (NEWOBJ opcode), node
    state as ``(None, slots)``, ``PyCode`` state as a tuple, ``PyExpr`` via ``__getnewargs__``."""
    mod_ast = types.ModuleType("renpy.ast")
    mod_sl = types.ModuleType("renpy.sl2.slast")

    class _N:
        def __init__(self, **kw):
            self.__dict__.update(kw)

        def __getstate__(self):
            return (None, dict(self.__dict__))

    classes = {}
    for name in ("Say", "TranslateSay", "Translate", "EndTranslate", "Menu", "Define", "UserStatement",
                 "Label", "TranslateString", "Init", "Python", "ArgumentInfo"):
        cls = type(name, (_N,), {"__module__": "renpy.ast", "__qualname__": name})
        setattr(mod_ast, name, cls)
        classes[name] = cls

    class PyCode(_N):
        def __getstate__(self):
            return (1, self.source, ("game/x.rpy", 1), "exec", 3)

    PyCode.__module__ = "renpy.ast"
    PyCode.__qualname__ = "PyCode"
    mod_ast.PyCode = PyCode
    classes["PyCode"] = PyCode
    sl = type("SLDisplayable", (_N,), {"__module__": "renpy.sl2.slast", "__qualname__": "SLDisplayable"})
    mod_sl.SLDisplayable = sl
    classes["SLDisplayable"] = sl

    class PyExpr(str):
        def __new__(cls, s, filename="f.rpy", linenumber=1):
            self = str.__new__(cls, s)
            self.filename, self.linenumber = filename, linenumber
            return self

        def __getnewargs__(self):
            return (str(self), self.filename, self.linenumber)

    PyExpr.__module__ = "renpy.ast"
    PyExpr.__qualname__ = "PyExpr"
    mod_ast.PyExpr = PyExpr
    classes["PyExpr"] = PyExpr
    return mod_ast, mod_sl, classes


@pytest.fixture()
def R(monkeypatch):
    mod_ast, mod_sl, classes = _fake_renpy()
    pkg = types.ModuleType("renpy")
    pkg.ast = mod_ast
    sl2 = types.ModuleType("renpy.sl2")
    sl2.slast = mod_sl
    for name, mod in (("renpy", pkg), ("renpy.ast", mod_ast), ("renpy.sl2", sl2), ("renpy.sl2.slast", mod_sl)):
        monkeypatch.setitem(sys.modules, name, mod)
    return types.SimpleNamespace(**classes)


def rpyc_bytes(stmts) -> bytes:
    payload = zlib.compress(pickle.dumps(({"version": 5003000, "key": "x"}, stmts), protocol=2))
    header_len = 10 + 12 * 3
    s1 = s2 = payload
    out = b"RENPY RPC2"
    out += struct.pack("<III", 1, header_len, len(s1))
    out += struct.pack("<III", 2, header_len + len(s1), len(s2))
    out += struct.pack("<III", 0, 0, 0)
    return out + s1 + s2


def write_rpa(path, files: dict[str, bytes], key=0x42424242) -> None:
    body, index, pos = b"", {}, 34
    for name, data in files.items():
        # a prefix, as old archives have: protocol 2 stores bytes via _codecs.encode
        index[name] = [(pos ^ key, (len(data)) ^ key, data[:4])]
        data = data[4:]
        body += data
        pos += len(data)
    with open(path, "wb") as f:
        f.write(b"RPA-3.0 %016x %08x\n" % (pos, key))
        f.write(body)
        f.write(zlib.compress(pickle.dumps(index, protocol=2)))


def tsay(R, ident, who, what, lang=None, **kw):
    fields = dict(identifier=ident, who=who, what=what, language=lang, attributes=None, temporary_attributes=None,
                  interact=True, with_=None, arguments=None, explicit_identifier=False, alternate=None,
                  filename="game/script.rpy", linenumber=3)
    fields.update(kw)
    return R.TranslateSay(**fields)


def make_game(tmp_path, R, *, in_archive=False, tl_german=False):
    root = tmp_path / "MyVN-1.0-pc"
    game = root / "game"
    game.mkdir(parents=True)
    (root / "renpy").mkdir()
    (root / "renpy" / "vc_version.py").write_text("version = '8.1.3.23091805'\n")
    say_old = R.Say(who="e", what="Old style  line \"quoted\"", attributes=("happy",), temporary_attributes=None,
                    interact=True, with_="dissolve", arguments=None)
    voice = R.UserStatement(line='voice "audio/v1.ogg"')
    stmts = [
        R.Define(store="store", varname="e", operator="=", index=None,
                 code=R.PyCode(source=R.PyExpr('Character("Eileen", color="#c8ffc8")'))),
        R.Define(store="store.config", varname="name", operator="=", index=None,
                 code=R.PyCode(source=R.PyExpr('_("My Visual Novel")'))),
        R.Label(name="start", block=[
            tsay(R, "start_1a2b3c4d", "e", "Hello [player]!\nNice to meet you."),
            tsay(R, "start_5e6f7a8b", '"Driver"', "{i}Where to?{/i}"),
            R.Translate(identifier="start_9c0d1e2f", language=None, alternate=None, block=[voice, say_old],
                        filename="game/script.rpy", linenumber=9),
            R.EndTranslate(),
            R.Menu(items=[("Go left", "True", []), ("Go right", "True", [])]),
            tsay(R, "start_00000001", None, "..."),
        ]),
        R.SLDisplayable(children=[], keyword=[("text", R.PyExpr('_("Start Game")'))]),
        R.Python(code=R.PyCode(source=R.PyExpr('renpy.notify(_("Saved."))'))),
    ]
    data = rpyc_bytes(stmts)
    if in_archive:
        write_rpa(game / "scripts.rpa", {"script.rpyc": data})
    else:
        (game / "script.rpyc").write_bytes(data)
    if tl_german:
        tl = [
            tsay(R, "start_1a2b3c4d", "e", "Hallo [player]!\nSchön, dich zu treffen.", lang="german"),
            R.TranslateString(language="german", old="Go left", new="Nach links"),
        ]
        (game / "tl" / "german").mkdir(parents=True)
        (game / "tl" / "german" / "script.rpyc").write_bytes(rpyc_bytes(tl))
    return root


class Mem:
    def __init__(self, table=None, prefix="DE: "):
        self.table, self.prefix = table, prefix

    def translation(self, s):
        if self.table is not None:
            return self.table.get(s)
        return self.prefix + s


def _scan(p, inst, settings=None):
    mods = {m.mod_id: m for m in p.list_mods(inst, settings or {})}
    return mods, {k: p.extract(inst, m, settings or {}) for k, m in mods.items()}


# ------------------------------------------------------------------ tests
def test_plugin_registered():
    from lokingual.plugins import load_plugins
    assert isinstance(load_plugins()["renpy"], RenPyPlugin)


def test_probe_and_find(tmp_path, R):
    root = make_game(tmp_path, R)
    p = RenPyPlugin()
    inst = p.probe(str(root))
    assert inst and inst.path == os.path.realpath(root) and inst.version == "8.1.3.23091805"
    assert p.probe(str(root / "game")).path == inst.path            # the game folder works too
    assert p.probe(str(tmp_path)) is None
    assert [i.path for i in p.find_installs(str(tmp_path))] == [inst.path]
    assert p.detect({"game_path": str(root)})[0].path == inst.path


@pytest.mark.parametrize("in_archive", [False, True])
def test_extract(tmp_path, R, in_archive):
    root = make_game(tmp_path, R, in_archive=in_archive)
    p = RenPyPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    assert mods["dialogue"].name == "My Visual Novel – Dialogue"
    dia = {u.key: u for u in units["dialogue"]}
    assert dia["start_1a2b3c4d"].source == "Hello [player]!\nNice to meet you."
    assert dia["start_1a2b3c4d"].extra["speaker"] == "Eileen"
    assert dia["start_5e6f7a8b"].extra["speaker"] == "Driver"
    assert dia["start_5e6f7a8b"].extra["context"] == "Eileen: Hello [player]! Nice to meet you."
    assert dia["start_9c0d1e2f"].source == 'Old style  line "quoted"'
    assert not dia["start_00000001"].translatable
    strings = {u.key: u for u in units["strings"]}
    assert strings["Eileen"].kind == "name" and strings["Driver"].kind == "name"
    assert "context" not in strings["Eileen"].extra
    assert strings["Go left"].kind == "menu"
    assert {"Start Game", "Saved.", "My Visual Novel"} <= set(strings)
    assert p.source_languages(inst) == ["Original"]
    assert p.source_language(inst, {}) == "English"


def test_tl_language_as_source(tmp_path, R):
    root = make_game(tmp_path, R, tl_german=True)
    p = RenPyPlugin()
    inst = p.probe(str(root))
    assert p.source_languages(inst) == ["Original", "german"]
    assert p.source_language(inst, {"source_language": "german"}) == "German"
    _mods, units = _scan(p, inst, {"source_language": "german"})
    dia = {u.key: u for u in units["dialogue"]}
    assert dia["start_1a2b3c4d"].source.startswith("Hallo")
    assert dia["start_1a2b3c4d"].extra["source_lang"] == "german"
    assert dia["start_9c0d1e2f"].extra["source_lang"] == "Original"      # missing in tl: original text
    assert {u.key: u.source for u in units["strings"]}["Go left"] == "Nach links"
    with pytest.raises(ValueError):
        p.list_mods(inst, {"source_language": "klingon"})


def test_build(tmp_path, R):
    root = make_game(tmp_path, R)
    p = RenPyPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    table = {"Hello [player]!\nNice to meet you.": "Hallo [player]!\r\nSchön, dich zu sehen.",
             'Old style  line "quoted"': 'Alter  Stil "zitiert"',
             "Go left": "Nach links", "Eileen": "Eileen", "Saved.": "Gespeichert.\u2028Ok"}
    res = p.build(inst, units, mods, Mem(table), "de", {}, str(tmp_path / "backup"))
    out = root / "game" / "tl" / "german" / OUTPUT_NAME
    assert res.output_path == str(out) and res.entries == 4 and not res.warnings
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# Generated by Lokingual.")
    assert 'translate german start_1a2b3c4d:\n    e "Hallo [player]!\\nSchön, dich zu sehen."' in text
    # the whole translate block: voice line, attributes, escaped quotes, protected double space, with clause
    assert ('translate german start_9c0d1e2f:\n    voice "audio/v1.ogg"\n'
            '    e happy "Alter \\ Stil \\"zitiert\\"" with dissolve') in text
    assert 'old "Go left"\n    new "Nach links"' in text
    assert 'new "Gespeichert. Ok"' in text
    assert 'old "Eileen"' not in text                              # unchanged: nothing to write
    assert "start_5e6f7a8b" not in text                             # not translated yet
    assert "_preferences.language = \"german\"" in text and "shift_K_l" in text
    # rebuild: the old file goes to the backup, a stale .rpyc is removed
    (out.parent / (OUTPUT_NAME + "c")).write_bytes(b"old")
    res2 = p.build(inst, units, mods, Mem(table), "de", {}, str(tmp_path / "backup"))
    assert res2.backup_path and os.path.isfile(res2.backup_path)
    assert not (out.parent / (OUTPUT_NAME + "c")).exists()
    # our own output is no source language
    assert p.source_languages(inst) == ["Original"]


def test_build_refuses_foreign_file_and_uses_separate_language(tmp_path, R):
    root = make_game(tmp_path, R, tl_german=True)
    p = RenPyPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, Mem(), "de", {}, "")
    assert res.output_path.endswith(os.path.join("tl", "german_lokingual", OUTPUT_NAME))
    assert res.warnings and "german_lokingual" in res.warnings[0]
    assert "translate german_lokingual start_1a2b3c4d:" in open(res.output_path, encoding="utf-8").read()
    foreign = root / "game" / "tl" / "french" / OUTPUT_NAME
    foreign.parent.mkdir(parents=True)
    foreign.write_text("# someone else's file\n")
    with pytest.raises(ValueError, match="not written by Lokingual"):
        p.build(inst, units, mods, Mem(), "fr", {}, "")
    with pytest.raises(ValueError):
        p.build(inst, units, mods, Mem(), "../x", {}, "")


def test_build_skips_unsafe_identifier_and_statements(tmp_path, R):
    root = tmp_path / "G"
    (root / "game").mkdir(parents=True)
    (root / "renpy").mkdir()
    stmts = [tsay(R, "bad\nid", None, "Line one here."),
             R.Translate(identifier="ok_1", language=None, block=[
                 R.UserStatement(line='voice "a.ogg"\ninit python:'),
                 R.Say(who=None, what="Line two here.", attributes=None, temporary_attributes=None,
                       interact=True, with_=None, arguments=None)]),
             tsay(R, "ok_2", None, "Line three here.")]
    (root / "game" / "s.rpyc").write_bytes(rpyc_bytes(stmts))
    p = RenPyPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, Mem(), "de", {}, "")
    text = open(res.output_path, encoding="utf-8").read()
    assert "ok_2" in text and "bad" not in text
    assert 'translate german ok_1:\n    "DE: Line two here."' in text          # the odd statement is left out
    assert "init python" not in text.split("translate german", 1)[1]
    assert any("1 dialogue line(s)" in w for w in res.warnings)
    assert any("1 statement(s)" in w for w in res.warnings)


def test_rpy_only_game_explains(tmp_path):
    root = tmp_path / "G"
    (root / "game").mkdir(parents=True)
    (root / "renpy").mkdir()
    (root / "game" / "script.rpy").write_text('label start:\n    "Hi"\n')
    p = RenPyPlugin()
    inst = p.probe(str(root))
    with pytest.raises(ValueError, match="start the game once"):
        p.list_mods(inst, {})


def test_unpickler_refuses_code(tmp_path):
    class Evil:
        def __reduce__(self):
            return (os.system, ("echo pwned",))

    raw = zlib.compress(pickle.dumps(({}, [Evil()]), protocol=2))
    with pytest.raises(RpycError, match="forbidden"):
        load_rpyc(b"RENPY RPC2" + struct.pack("<III", 1, 34, len(raw)) + struct.pack("<III", 0, 0, 0) + raw)
    arc = tmp_path / "a.rpa"
    idx = zlib.compress(pickle.dumps({"x.rpyc": Evil()}, protocol=2))
    arc.write_bytes(b"RPA-3.0 %016x 00000000\n" % 34 + idx)
    with pytest.raises(RpycError, match="forbidden"):
        read_rpa_index(str(arc))
    with pytest.raises(RpycError):
        load_rpyc(b"RENPY RPC2" + struct.pack("<III", 1, 34, 5) + struct.pack("<III", 0, 0, 0) + b"xxxxx")


def test_say_code_and_quoting(R):
    from lokingual.plugins.renpy.rpyc import say_fields
    s = R.TranslateSay(who="e", what="x", attributes=("a", "b"), temporary_attributes=("c",), interact=False,
                       identifier="lbl_1", explicit_identifier=True, with_="fade", arguments=None)
    node = load_rpyc(rpyc_bytes([s]))[0]
    assert say_code(say_fields(node), 'Hi  "you"\\') == 'e a b @ c "Hi \\ \\"you\\"\\\\" nointeract id lbl_1 with fade'
    assert encode_say_string("a\nb") == '"a\\nb"'


def _game_with(tmp_path, R, stmts, name="G"):
    root = tmp_path / name
    (root / "game").mkdir(parents=True)
    (root / "renpy").mkdir()
    (root / "game" / "s.rpyc").write_bytes(rpyc_bytes(stmts))
    return root


def test_strings_block_is_python_literal(tmp_path, R):
    """``translate strings`` values are evaluated as Python: a double space must stay a double space."""
    import ast
    root = _game_with(tmp_path, R, [R.Menu(items=[("Save  game\\now", "True", [])])])
    p = RenPyPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, Mem({"Save  game\\now": "Spiel  speichern\tjetzt"}), "de", {}, "")
    lines = open(res.output_path, encoding="utf-8").read().splitlines()
    old = next(line for line in lines if line.startswith("    old "))
    new = next(line for line in lines if line.startswith("    new "))
    assert ast.literal_eval(old[8:]) == "Save  game\\now"
    assert ast.literal_eval(new[8:]) == "Spiel  speichern\tjetzt"


def test_archive_precedence_and_nested_archives(tmp_path, R):
    root = tmp_path / "G"
    game = root / "game"
    (game / "extras").mkdir(parents=True)
    (root / "renpy").mkdir()
    write_rpa(game / "archive.rpa", {"s.rpyc": rpyc_bytes([tsay(R, "a_1", None, "Old text here.")])})
    write_rpa(game / "patch.rpa", {"s.rpyc": rpyc_bytes([tsay(R, "a_2", None, "Patched text here.")])})
    write_rpa(game / "extras" / "unused.rpa", {"u.rpyc": rpyc_bytes([tsay(R, "u_1", None, "Never loaded.")])})
    p = RenPyPlugin()
    _mods, units = _scan(p, p.probe(str(root)))
    assert [u.key for u in units["dialogue"]] == ["a_2"]           # Ren'Py: the last archive wins


def test_stale_rpyc_is_left_out(tmp_path, R):
    import hashlib
    root = _game_with(tmp_path, R, [tsay(R, "s_1", None, "Compiled line here.")])
    rpyc = root / "game" / "s.rpyc"
    (root / "game" / "s.rpy").write_text('label start:\n    "Compiled line here."\n')
    rpyc.write_bytes(rpyc.read_bytes() + hashlib.md5((root / "game" / "s.rpy").read_bytes()).digest())
    p = RenPyPlugin()
    assert [u.key for u in _scan(p, p.probe(str(root)))[1]["dialogue"]] == ["s_1"]
    (root / "game" / "s.rpy").write_text('label start:\n    "Edited line."\n')   # Ren'Py would recompile
    p = RenPyPlugin()
    with pytest.raises(ValueError, match="start the game once"):
        p.list_mods(p.probe(str(root)), {})


def test_shipped_language_detection(tmp_path, R):
    # a tl folder with only .rpy files, and a translate block inside the main scripts
    root = _game_with(tmp_path, R, [tsay(R, "x_1", None, "Hello there."),
                                    R.TranslateString(language="french", old="Hello there.", new="Salut.")])
    (root / "game" / "tl" / "german").mkdir(parents=True)
    (root / "game" / "tl" / "german" / "s.rpy").write_text("translate german strings:\n")
    p = RenPyPlugin()
    inst = p.probe(str(root))
    assert p.source_languages(inst) == ["Original"]                  # nothing compiled to read from
    mods, units = _scan(p, inst)
    assert "german_lokingual" in p.build(inst, units, mods, Mem(), "de", {}, "").output_path
    assert "french_lokingual" in p.build(inst, units, mods, Mem(), "fr", {}, "").output_path


def test_unicode_identifier(tmp_path, R):
    root = _game_with(tmp_path, R, [tsay(R, "начало_1a2b3c4d", None, "Привет, мир!")])
    p = RenPyPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, Mem(), "de", {}, "")
    assert "translate german начало_1a2b3c4d:" in open(res.output_path, encoding="utf-8").read()
    assert not res.warnings


def test_unsafe_say_parts_are_not_copied(tmp_path, R):
    root = _game_with(tmp_path, R, [
        tsay(R, "w_1", '$ renpy.notify("x") #', "Who is code."),
        tsay(R, "w_2", "e", "With is code.", with_='renpy.notify("x")'),
        tsay(R, "w_3", "e", "Fine line here.", with_="Dissolve(0.5)"),
    ])
    p = RenPyPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, Mem(), "de", {}, "")
    text = open(res.output_path, encoding="utf-8").read()
    assert 'e "DE: Fine line here." with Dissolve(0.5)' in text
    assert "w_1" not in text and "w_2" not in text and "notify" not in text


def test_multi_segment_archive_entry(tmp_path):
    from lokingual.plugins.renpy.rpyc import read_rpa_file
    arc = tmp_path / "a.rpa"
    key = 0x1234
    body = b"hello world"
    idx = {"x.rpyc": [(34 ^ key, 5 ^ key), ((34 + 5) ^ key, 6 ^ key)]}
    arc.write_bytes(b"RPA-3.0 %016x %08x\n" % (34 + len(body), key) + body + zlib.compress(pickle.dumps(idx, 2)))
    index = read_rpa_index(str(arc))
    assert read_rpa_file(str(arc), index["x.rpyc"]) == b"hello world"


@pytest.mark.parametrize("payload", [
    b"\x80\x02c__builtin__\nbytes\nJ\x00\x00\x00\x08\x85R.",                 # bytes(2**27)
    b"\x80\x02c__builtin__\nlist\nc__builtin__\nbytes\nK\x10\x85R\x85R.",      # list(bytes(16))
    b"\x80\x02c__builtin__\nstr\nK\x01\x85R.",                                 # str(1)
    b"\x80\x02ccopyreg\n_reconstructor\n}X\x01\x00\x00\x00aK\x01sb.",         # BUILD on a helper
    b"\x80\x02crenpy.ast\nSay\n}X\x01\x00\x00\x00aK\x01sb.",                  # BUILD on a stub class
])
def test_unpickler_refuses_gadgets(payload):
    from lokingual.plugins.renpy.rpyc import _unpickle
    with pytest.raises(RpycError):
        _unpickle(payload)


def _crashing_pickle(depth=3_000_000) -> bytes:
    """A dict whose key is a tuple nested ``depth`` times: hashing it overflows CPython's C stack."""
    return b"\x80\x02}" + b")" + b"\x85" * depth + b"K\x01s."


def test_crashing_script_does_not_take_lokingual_down(tmp_path, R):
    root = tmp_path / "G"
    (root / "game").mkdir(parents=True)
    (root / "renpy").mkdir()
    raw = zlib.compress(_crashing_pickle())
    (root / "game" / "s.rpyc").write_bytes(b"RENPY RPC2" + struct.pack("<III", 1, 34, len(raw))
                                           + struct.pack("<III", 0, 0, 0) + raw)
    p = RenPyPlugin()
    with pytest.raises(ValueError, match="crashed|failed"):
        p.list_mods(p.probe(str(root)), {})
    assert p.probe(str(root)) is not None                       # still here


def test_reader_time_limit(tmp_path, R):
    from lokingual.plugins.renpy import isolate
    root = make_game(tmp_path, R)
    with pytest.raises(isolate.ScanError, match="longer than"):
        isolate.run("game", str(root), timeout=0.001)
    assert isolate.run("game", str(root))["title"] == "My Visual Novel"
