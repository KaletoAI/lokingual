"""Tests for the ANToolkit item text fix (itemfix): method body parsing, the size-preserving IL
replacement, its integration into both build modes, and (gated) the real game assemblies."""
from __future__ import annotations

import os
import struct

import pytest

from lokingual.plugins import antoolkit
from lokingual.plugins.antoolkit import HISTORY_FIX_BACKUP, ANToolkitPlugin, ilmeta, itemfix, menuname

from test_antoolkit import HISTORY_IL, _game, _memory as _memory_custom, _scan
from test_antoolkit_unity import _fixed_game, _memory as _memory_fixed, _mock_isolate

NAME_OLD = b"\x7B" + struct.pack("<I", 0x04000010)
NAME_NEW = b"\x6F" + struct.pack("<I", 0x06000020)
DESC_OLD = b"\x7B" + struct.pack("<I", 0x04000011)
DESC_NEW = b"\x6F" + struct.pack("<I", 0x06000021)


# ------------------------------------------------------------------ method bodies
def test_tiny_and_fat_method_headers():
    code = b"\x02" + NAME_OLD + b"\x2A"               # ldarg.0; ldfld; ret
    tiny = b"\xFF" * 3 + bytes([(len(code) << 2) | 2]) + code + b"\xEE"
    def method_code_range(d, off):
        body = ilmeta.method_body(d, off)
        return None if body is None else (body.start, body.end)
    assert method_code_range(tiny, 3) == (4, 4 + len(code))
    fat = (b"\x00" * 5 + struct.pack("<HHI", 0x3013, 8, len(code)) + b"\x00" * 4 + code)
    assert method_code_range(fat, 5) == (17, 17 + len(code))
    assert method_code_range(fat[:-1], 5) is None           # code runs past the end
    assert method_code_range(b"\x00\x01", 0) is None        # neither tiny nor fat
    assert method_code_range(b"\x06", 5) is None            # offset outside


# ------------------------------------------------------------------ replacement
def _body(*parts: bytes) -> bytes:
    return b"\x00" * 8 + b"\x02".join(parts) + b"\x2A" + b"\x00" * 8


def test_replace_states():
    data = _body(NAME_OLD, DESC_OLD) + _body(NAME_OLD)
    split = len(_body(NAME_OLD, DESC_OLD))
    sites = [(0, split, [(NAME_OLD, NAME_NEW, 1), (DESC_OLD, DESC_NEW, 1)]),
             (split, len(data), [(NAME_OLD, NAME_NEW, 1)])]
    new, state = itemfix._replace(data, sites)
    assert state == "patched" and len(new) == len(data)
    assert new == data.replace(NAME_OLD, NAME_NEW).replace(DESC_OLD, DESC_NEW)
    assert sum(a != b for a, b in zip(data, new)) <= 3 * 5
    assert itemfix._replace(new, sites) == (new, "already")

    mixed = data[:split] + new[split:]                                  # one method done, one not
    assert itemfix._replace(mixed, sites) == (new, "updated")
    odd = data[:split] + data[split:].replace(NAME_OLD, DESC_NEW)        # neither original nor done
    assert itemfix._replace(odd, sites) == (odd, "unknown")
    twice = _body(NAME_OLD, NAME_OLD, DESC_OLD)                         # more sites than expected
    assert itemfix._replace(twice, [(0, len(twice), sites[0][2])]) == (twice, "unknown")
    assert itemfix._replace(data, []) == (data, "absent")


def test_patch_never_raises_on_bad_input():
    assert itemfix.patch(b"not a dll") == (b"not a dll", "unknown")
    assert itemfix.targets(b"not a dll") is None
    pe = b"MZ" + b"\x00" * 58 + struct.pack("<I", 64) + b"PE\0\0" + b"\x00" * 10
    assert itemfix.patch(pe)[1] == "unknown"                            # truncated headers
    assert itemfix.patch(b"")[1] == "unknown"


# ------------------------------------------------------------------ synthetic assembly
def _assembly(*, popups: bool = True, duplicate_item: bool = False, fat: bool = False,
              extra_heap_data: bool = False) -> bytes:
    """A minimal PE32 with a CLI header, #~ (Module, TypeDef, Field, MethodDef) and #Strings,
    shaped like the game's Assembly-CSharp: field 1 Name, 2 Description; methods 1
    get_TranslatedName, 2 get_TranslatedDescription, 3 ItemsToString, 4/5 the two Populate."""
    strings = bytearray(b"\0")

    def st(text: str) -> int:
        i = len(strings)
        strings.extend(text.encode() + b"\0")
        return i

    name_tok, desc_tok = struct.pack("<I", 0x04000001), struct.pack("<I", 0x04000002)
    bodies = [b"\x02\x7B" + name_tok + b"\x2A", b"\x02\x7B" + desc_tok + b"\x2A",
              b"\x00\x02\x7B" + name_tok + b"\x26\x2A",
              b"\x02\x7B" + name_tok + b"\x26\x02\x7B" + desc_tok + b"\x26\x2A",
              b"\x02\x7B" + name_tok + b"\x26\x2A"]
    methods = [("get_TranslatedName", 0), ("get_TranslatedDescription", 1), ("ItemsToString", 2)]
    types = [("", "<Module>", 1, 1), ("Asuna.Items", "Item", 1, 1)]
    if popups:
        methods += [("Populate", 3), ("Populate", 4)]
        types += [("ANToolkit.UI", "ItemPopup", 3, 4), ("ANToolkit.UI", "ItemPopupNotification", 3, 5)]
    if duplicate_item:
        types.append(("Asuna.Items", "Item", 3, len(methods) + 1))

    va, raw = 0x2000, 0x200
    sec = bytearray(b"\0" * 72)                                         # CLI header first
    rvas = []
    for _name, b in methods:
        while len(sec) % 4:
            sec.append(0)
        rvas.append(va + len(sec))
        code = bodies[b]
        if fat:
            sec.extend(struct.pack("<HHI", 0x3003, 8, len(code)) + b"\0" * 4 + code)
        else:
            sec.extend(bytes([(len(code) << 2) | 2]) + code)
    module = struct.pack("<HHHHH", 0, st("Game.dll"), 0, 0, 0)
    typedefs = b"".join(struct.pack("<IHHHHH", 0, st(n), st(ns), 0, f, m) for ns, n, f, m in types)
    fields = struct.pack("<HHH", 0, st("Name"), 0) + struct.pack("<HHH", 0, st("Description"), 0)
    methoddefs = b"".join(struct.pack("<IHHHHH", rva, 0, 0, st(n), 0, 1)
                          for (n, _b), rva in zip(methods, rvas))
    heaps = 0x40 if extra_heap_data else 0
    tables = (struct.pack("<IBBBBQQ", 0, 2, 0, heaps, 1, (1 << 0) | (1 << 2) | (1 << 4) | (1 << 6), 0)
              + struct.pack("<IIII", 1, len(types), 2, len(methods))
              + (b"\0" * 4 if extra_heap_data else b"")
              + module + typedefs + fields + methoddefs)
    while len(tables) % 4:
        tables += b"\0"
    while len(strings) % 4:
        strings.append(0)
    version = b"v4.0.30319\0\0"
    hdr_len = 16 + len(version) + 4 + (8 + 4) + (8 + 12)
    root = (struct.pack("<IHHII", 0x424A5342, 1, 1, 0, len(version)) + version + struct.pack("<HH", 0, 2)
            + struct.pack("<II", hdr_len, len(tables)) + b"#~\0\0"
            + struct.pack("<II", hdr_len + len(tables), len(strings)) + b"#Strings\0\0\0\0")
    assert len(root) == hdr_len
    while len(sec) % 4:
        sec.append(0)
    md_rva = va + len(sec)
    sec.extend(root + tables + bytes(strings))
    sec[0:16] = struct.pack("<IHHII", 72, 2, 5, md_rva, len(root) + len(tables) + len(strings))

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


def test_synthetic_assembly_is_parsed_and_patched():
    for fat in (False, True):
        data = _assembly(fat=fat)
        assert itemfix.targets(data) == ["ItemPopup.Populate", "ItemPopupNotification.Populate",
                                         "Item.ItemsToString"]
        new, state = itemfix.patch(data)
        assert state == "patched" and len(new) == len(data)
        g_name = b"\x6F" + struct.pack("<I", 0x06000001)
        g_desc = b"\x6F" + struct.pack("<I", 0x06000002)
        assert new.count(g_name) == 3 and new.count(g_desc) == 1
        # the getters themselves keep reading the fields
        assert new.count(b"\x7B" + struct.pack("<I", 0x04000001)) == 1
        assert new.count(b"\x7B" + struct.pack("<I", 0x04000002)) == 1
        assert itemfix.patch(new) == (new, "already")


def test_synthetic_assembly_variants():
    third_crisis = _assembly(popups=False)
    assert itemfix.targets(third_crisis) == ["Item.ItemsToString"]
    assert itemfix.patch(third_crisis)[1] == "patched"
    assert itemfix.targets(_assembly(extra_heap_data=True)) == [
        "ItemPopup.Populate", "ItemPopupNotification.Populate", "Item.ItemsToString"]
    dup = _assembly(duplicate_item=True)
    assert itemfix.targets(dup) is None and itemfix.patch(dup) == (dup, "unknown")
    data = _assembly()
    for cut in range(0, len(data), 7):                                  # never raises on truncation
        assert itemfix.patch(data[:cut])[1] in ("unknown", "absent")


# ------------------------------------------------------------------ build integration
SITE, DONE = b"ITEMSITE", b"ITEMDONE"


def _fake_itemfix(data: bytes) -> tuple[bytes, str]:
    if SITE in data:
        return data.replace(SITE, DONE), "patched"
    return data, "already" if DONE in data else "absent"


def test_fixed_mode_item_fix_backup_and_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(itemfix, "patch", _fake_itemfix)
    root, data_dir, dll = _fixed_game(tmp_path)
    original = dll.read_bytes() + SITE
    dll.write_bytes(original)
    calls = _mock_isolate(monkeypatch)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    mem = _memory_fixed(tmp_path, {"Settings": "Einstellungen"})

    p.build(inst, units, mods, mem, "de", {}, "")
    backup = dll.parent / HISTORY_FIX_BACKUP
    assert backup.read_bytes() == original                              # a) pristine game
    patched = dll.read_bytes()
    assert DONE in patched and "Deutsch (Lokingual)".ljust(56).encode("utf-16-le") in patched

    # b) an older Lokingual build: menu renamed already, the item fix is new
    older = patched.replace(DONE, SITE)
    dll.write_bytes(older)
    res = p.build(inst, units, mods, mem, "de", {}, "")   # rereads: the test changed the DLL
    assert dll.read_bytes() == patched and backup.read_bytes() == original
    assert not any("could not" in w for w in res.warnings)
    runs = len(calls)

    # c) the build that only wrote the item fix refreshed the cache: no new reader run
    p.list_mods(inst, {})
    p.extract(inst, mods["dialogue"])
    assert len(calls) == runs


def test_fixed_mode_item_fix_without_menu_entry(tmp_path, monkeypatch):
    """An unknown menu entry still gets the item fix, and a warning for the menu."""
    monkeypatch.setattr(itemfix, "patch", _fake_itemfix)
    root, data_dir, dll = _fixed_game(tmp_path, entries=["Something else"])
    original = dll.read_bytes() + SITE
    dll.write_bytes(original)
    _mock_isolate(monkeypatch)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}
    res = p.build(inst, units, mods, _memory_fixed(tmp_path, {}), "de", {}, "")
    assert any("differs from the expected Spanish menu entry" in w for w in res.warnings)
    assert DONE in dll.read_bytes()
    assert (dll.parent / HISTORY_FIX_BACKUP).read_bytes() == original


def test_custom_mode_item_fix_with_history_fix(tmp_path, monkeypatch):
    monkeypatch.setattr(itemfix, "patch", _fake_itemfix)
    root, _langs = _game(tmp_path)
    dll = root / "My Game_Data" / "Managed" / "Assembly-CSharp.dll"
    original = dll.read_bytes() + HISTORY_IL + SITE
    dll.write_bytes(original)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    p.build(inst, units, mods, _memory_custom(tmp_path, {}), "de", {}, "")
    backup = dll.parent / HISTORY_FIX_BACKUP
    assert backup.read_bytes() == original
    patched = dll.read_bytes()
    assert DONE in patched and HISTORY_IL not in patched

    # history fix from an older build, item fix new: written without touching the backup
    from lokingual.plugins.antoolkit import historyfix
    hist_only, _ = historyfix.patch(original)
    dll.write_bytes(hist_only)
    p.build(inst, units, mods, _memory_custom(tmp_path, {}), "de", {}, "")
    assert dll.read_bytes() == patched and backup.read_bytes() == original


def test_custom_mode_item_fix_alone_when_history_code_differs(tmp_path, monkeypatch):
    monkeypatch.setattr(itemfix, "patch", _fake_itemfix)
    root, _langs = _game(tmp_path)
    dll = root / "My Game_Data" / "Managed" / "Assembly-CSharp.dll"
    original = dll.read_bytes() + SITE
    dll.write_bytes(original)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, _memory_custom(tmp_path, {}), "de", {}, "")
    assert any("not applied" in w for w in res.warnings)
    assert DONE in dll.read_bytes()
    assert (dll.parent / HISTORY_FIX_BACKUP).read_bytes() == original


def test_custom_mode_failed_dll_write_leaves_no_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(itemfix, "patch", _fake_itemfix)
    root, _langs = _game(tmp_path)
    managed = root / "My Game_Data" / "Managed"
    dll = managed / "Assembly-CSharp.dll"
    original = dll.read_bytes() + SITE
    dll.write_bytes(original)
    real = antoolkit.atomic_write_bytes

    def fail_on_dll(path, data):
        if str(path).endswith("Assembly-CSharp.dll"):
            raise PermissionError("in use")
        real(path, data)
    monkeypatch.setattr(antoolkit, "atomic_write_bytes", fail_on_dll)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, _memory_custom(tmp_path, {}), "de", {}, "")
    assert any("Close the game" in w for w in res.warnings)
    assert dll.read_bytes() == original
    assert [f.name for f in managed.iterdir()] == ["Assembly-CSharp.dll"]


# ------------------------------------------------------------------ real games (read-only)
def _real_dll(env: str, data_dir: str) -> bytes:
    game = os.environ.get(env)
    if not game:
        pytest.skip(f"set {env} to the game folder")
    managed = os.path.join(game, data_dir, "Managed")
    path = os.path.join(managed, HISTORY_FIX_BACKUP)
    if not os.path.isfile(path):
        path = os.path.join(managed, "Assembly-CSharp.dll")
    with open(path, "rb") as f:
        return f.read()


def _changed_sites(a: bytes, b: bytes) -> int:
    diffs = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    return len({i for i in diffs if a[i] == 0x7B and b[i] == 0x6F})


def test_neon_nights_real_dll():
    data = _real_dll("LOKINGUAL_NEON_NIGHTS", "Third Crisis Neon Nights_Data")
    assert itemfix.targets(data) == ["ItemPopup.Populate", "ItemPopupNotification.Populate",
                                     "Item.ItemsToString"]
    if itemfix.patch(data)[1] == "already":
        pytest.skip("only a patched DLL is available")
    new, state = itemfix.patch(data)
    assert state == "patched" and len(new) == len(data)
    assert _changed_sites(data, new) == 4
    assert itemfix.patch(new) == (new, "already")
    if menuname.patch(new, "Deutsch (Lokingual)")[1] in ("patched", "renamed"):
        renamed = menuname.patch(new, "Deutsch (Lokingual)")[0]
        assert itemfix.patch(renamed) == (renamed, "already")


def test_third_crisis_real_dll():
    data = _real_dll("LOKINGUAL_THIRD_CRISIS", "Third Crisis_Data")
    assert itemfix.targets(data) == ["Item.ItemsToString"]
    if itemfix.patch(data)[1] == "already":
        pytest.skip("only a patched DLL is available")
    new, state = itemfix.patch(data)
    assert state == "patched" and len(new) == len(data)
    assert _changed_sites(data, new) == 1
    assert itemfix.patch(new) == (new, "already")


# ------------------------------------------------------------------ review regressions
def _fixed_setup(tmp_path, monkeypatch, *, entries=None, tail: bytes = SITE):
    monkeypatch.setattr(itemfix, "patch", _fake_itemfix)
    root, data_dir, dll = _fixed_game(tmp_path, entries=entries)
    dll.write_bytes(dll.read_bytes() + tail)
    _mock_isolate(monkeypatch)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods = {m.mod_id: m for m in p.list_mods(inst, {})}
    units = {mid: p.extract(inst, m) for mid, m in mods.items()}

    def build():
        return p.build(inst, units, mods, _memory_fixed(tmp_path, {}), "de", {}, "")
    return dll, build


def test_game_that_ships_the_item_fix_still_gets_a_backup(tmp_path, monkeypatch):
    """Item state "already" on a pristine DLL (e.g. the game fixed it itself) must not stop the backup."""
    dll, build = _fixed_setup(tmp_path, monkeypatch, tail=DONE)
    backup = dll.parent / HISTORY_FIX_BACKUP
    backup.write_bytes(b"stale backup of an older game version")
    original = dll.read_bytes()
    build()
    assert backup.read_bytes() == original

    monkeypatch.setattr(itemfix, "patch", _fake_itemfix)
    root, _langs = _game(tmp_path / "custom")
    cdll = root / "My Game_Data" / "Managed" / "Assembly-CSharp.dll"
    corig = cdll.read_bytes() + HISTORY_IL + DONE
    cdll.write_bytes(corig)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    p.build(inst, units, mods, _memory_custom(tmp_path, {}), "de", {}, "")
    assert (cdll.parent / HISTORY_FIX_BACKUP).read_bytes() == corig


def test_backup_written_by_the_item_fix_is_not_called_stale(tmp_path, monkeypatch):
    dll, build = _fixed_setup(tmp_path, monkeypatch, entries=["Something else"])
    backup = dll.parent / HISTORY_FIX_BACKUP
    backup.write_bytes(b"stale backup of an older game version")
    original = dll.read_bytes()
    res = build()                                  # the stale backup is replaced right away
    assert backup.read_bytes() == original
    assert not any("earlier build of the game" in w for w in res.warnings)
    assert any(f"copy {HISTORY_FIX_BACKUP} back over" in w for w in res.warnings)   # finding 7
    res2 = build()                                 # the backup is ours now
    assert backup.read_bytes() == original
    assert not any("earlier build of the game" in w for w in res2.warnings)
    assert any(f"copy {HISTORY_FIX_BACKUP} back over" in w for w in res2.warnings)  # nothing written now


def test_unreadable_dll_is_reported_as_such(tmp_path, monkeypatch):
    dll, build = _fixed_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(antoolkit, "_read_dll", lambda _p: None)
    res = build()
    assert antoolkit.DLL_UNREADABLE in res.warnings
    assert not any(antoolkit.ITEM_FIX_FAILED in w for w in res.warnings)


def test_stale_backup_is_still_reported_when_nothing_fits(tmp_path, monkeypatch):
    dll, build = _fixed_setup(tmp_path, monkeypatch, entries=["Something else"], tail=b"")
    backup = dll.parent / HISTORY_FIX_BACKUP
    backup.write_bytes(b"stale")
    res = build()
    assert any("earlier build of the game" in w for w in res.warnings)
    assert not any(f"copy {HISTORY_FIX_BACKUP} back over" in w for w in res.warnings)   # it is stale
    assert backup.read_bytes() == b"stale"


def _fail_on_dll(monkeypatch):
    real = antoolkit.atomic_write_bytes

    def write(path, data):
        if str(path).endswith("Assembly-CSharp.dll"):
            raise PermissionError("in use")
        real(path, data)
    monkeypatch.setattr(antoolkit, "atomic_write_bytes", write)


def test_locked_dll_with_only_the_item_fix_pending_blames_the_item_fix(tmp_path, monkeypatch):
    dll, build = _fixed_setup(tmp_path, monkeypatch, tail=DONE)
    build()                                        # menu renamed, item fix "already"
    dll.write_bytes(dll.read_bytes().replace(DONE, SITE))
    _fail_on_dll(monkeypatch)
    res = build()
    assert any(antoolkit.ITEM_FIX_FAILED in w for w in res.warnings)
    assert not any("could not be changed" in w for w in res.warnings)
    assert any("Language → 'Deutsch (Lokingual)'" in w for w in res.warnings)

    root, _langs = _game(tmp_path / "custom")
    cdll = root / "My Game_Data" / "Managed" / "Assembly-CSharp.dll"
    from lokingual.plugins.antoolkit import historyfix
    cdll.write_bytes(historyfix.patch(cdll.read_bytes() + HISTORY_IL)[0] + SITE)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    res = p.build(inst, units, mods, _memory_custom(tmp_path, {}), "de", {}, "")
    assert any(antoolkit.ITEM_FIX_FAILED in w for w in res.warnings)
    assert not any("dialogues that stop" in w for w in res.warnings)


def test_locked_dll_keeps_the_other_warnings(tmp_path, monkeypatch):
    dll, build = _fixed_setup(tmp_path, monkeypatch)
    from lokingual.plugins.antoolkit import barkfix
    monkeypatch.setattr(barkfix, "patch", lambda d: (d, "unknown"))
    _fail_on_dll(monkeypatch)
    res = build()
    assert any("could not be changed" in w for w in res.warnings)
    assert any(w.startswith("Speech bubbles (barks) stay English") for w in res.warnings)


def test_unreadable_dll_in_custom_mode(tmp_path, monkeypatch):
    root, _langs = _game(tmp_path / "custom")
    cdll = root / "My Game_Data" / "Managed" / "Assembly-CSharp.dll"
    cdll.write_bytes(cdll.read_bytes() + HISTORY_IL)
    p = ANToolkitPlugin()
    inst = p.probe(str(root))
    mods, units = _scan(p, inst)
    monkeypatch.setattr(antoolkit, "_read_dll", lambda _p: None)
    res = p.build(inst, units, mods, _memory_custom(tmp_path, {}), "de", {}, "")
    assert antoolkit.DLL_UNREADABLE in res.warnings
    assert not any(antoolkit.ITEM_FIX_FAILED in w for w in res.warnings)
