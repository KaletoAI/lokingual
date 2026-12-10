"""Conan Exiles Enhanced plugin. All game data is made up here: small paks, IoStore containers and
locres files built by the test helpers (no Funcom or mod files)."""
from __future__ import annotations

import hashlib
import os
import struct

import pytest

from lokingual.core.units import TextUnit
from lokingual.plugins.conan import (ConanPlugin, TARGET, is_game_folder, mod_texts, parse_modlist,
                                     resolve_mod)
from lokingual.plugins.conan import iostore, texts
from lokingual.plugins.conan.binary import Reader, read_fstring_at, write_fstring
from lokingual.plugins.conan.locres import (LocEntry, city_hash64, read_locres, source_hash, text_key_hash,
                                            write_locres)
from lokingual.plugins.conan.pak import MAGIC, PakFile, write_pak


# ------------------------------------------------------------------ builders
def ftext(source: str, key: str, namespace: str = "", flags: int = 8, history: int = 0) -> bytes:
    return (struct.pack("<I", flags) + bytes([history & 0xFF]) + write_fstring_terminated(namespace)
            + write_fstring(key) + write_fstring(source))


def write_fstring_terminated(s: str) -> bytes:
    """Namespaces are written with a terminator even when empty (``01 00 00 00 00``)."""
    return struct.pack("<i", 1) + b"\0" if s == "" else write_fstring(s)


def package(*parts: bytes) -> bytes:
    return b"\x13\x37" * 20 + b"".join(p + b"\xAA" * 7 for p in parts) + b"\x00" * 16


def build_utoc(files: dict[str, bytes], mount: str = "../../../ConanSandbox/Content/",
               block_size: int = 64) -> tuple[bytes, bytes]:
    """(utoc, ucas) with uncompressed blocks and a directory index (one directory level per path
    component)."""
    names = list(files)
    ucas = bytearray()
    chunks = []
    for n in names:
        start = len(ucas)
        ucas += files[n]
        chunks.append((start, len(files[n])))
        ucas += b"\0" * (-len(ucas) % block_size)
    blocks = []
    for off in range(0, max(len(ucas), 1), block_size):
        size = min(block_size, len(ucas) - off)
        blocks.append((off, size, size, 0))
    # directory index
    strings: list[str] = []

    def sid(s: str) -> int:
        if s not in strings:
            strings.append(s)
        return strings.index(s)

    dirs = [[0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF]]          # root
    file_entries: list[list[int]] = []

    def child(parent: int, name: str) -> int:
        c = dirs[parent][1]
        while c != 0xFFFFFFFF:
            if strings[dirs[c][0]] == name:
                return c
            c = dirs[c][2]
        dirs.append([sid(name), 0xFFFFFFFF, dirs[parent][1], 0xFFFFFFFF])
        dirs[parent][1] = len(dirs) - 1
        return len(dirs) - 1

    for i, n in enumerate(names):
        *ds, fn = n.split("/")
        d = 0
        for part in ds:
            d = child(d, part)
        file_entries.append([sid(fn), dirs[d][3], i])
        dirs[d][3] = len(file_entries) - 1
    di = write_fstring(mount) + struct.pack("<i", len(dirs)) + b"".join(struct.pack("<4I", *d) for d in dirs)
    di += struct.pack("<i", len(file_entries)) + b"".join(struct.pack("<3I", *f) for f in file_entries)
    di += struct.pack("<i", len(strings)) + b"".join(write_fstring(s) for s in strings)
    h = bytearray(144)
    h[0:16] = iostore.MAGIC
    h[16] = 8
    struct.pack_into("<9I", h, 20, 144, len(names), len(blocks), 12, 0, 32, block_size, len(di), 1)
    struct.pack_into("<Q", h, 56, 1234)
    h[80] = iostore.FLAG_INDEXED
    struct.pack_into("<I", h, 96, len(names))
    toc = bytes(h)
    toc += b"".join(struct.pack("<QHBB", 100 + i, 0, 0, 1) for i in range(len(names)))
    toc += b"".join(o.to_bytes(5, "big") + n.to_bytes(5, "big") for o, n in chunks)
    toc += b"".join(struct.pack("<I", i) for i in range(len(names)))
    toc += b"".join(o.to_bytes(5, "little") + c.to_bytes(3, "little") + u.to_bytes(3, "little") + bytes([m])
                    for o, c, u, m in blocks)
    toc += di + b"\0" * (24 * len(names))
    return toc, bytes(ucas)


def workshop_mod(folder: str, assets: dict[str, bytes], name: str = "Test Mod", author: str = "Someone",
                 description: str = "") -> bytes:
    utoc, ucas = build_utoc({f"Mods/{folder}/{k}": v for k, v in assets.items()})
    info = ('{"name": %s, "author": %s, "folderName": %s, "description": %s}'
            % tuple(map(_json, (name, author, folder, description)))).encode()
    return write_pak([(f"{folder}-Windows.utoc", utoc), (f"{folder}-Windows.ucas", ucas),
                      (f"{folder}-Windows.pak", b"inner"), (f"{folder}-LinuxServer.utoc", b"x"),
                      ("modinfo.json", info)], "../../../ConanSandbox/Mods/")


def _json(s: str) -> str:
    import json
    return json.dumps(s)


ORIGINAL = [LocEntry("", "ItemTable_EARhino_1543_ShortDesc", 1546716124, "Ein seltsam riechendes Futter"),
            LocEntry("ST_Other", "K1", 77, "Öl")]


def fake_game(tmp_path, cultures=("de", "en"), modlist: str | None = None, mods=None):
    root = tmp_path / "steamapps" / "common" / "Conan Exiles"
    paks = root / "ConanSandbox" / "Content" / "Paks"
    paks.mkdir(parents=True)
    files = [(f"ConanSandbox/Content/Localization/{TARGET}/{c}/{TARGET}.locres", write_locres(ORIGINAL))
             for c in cultures]
    files.append(("ConanSandbox/Config/DefaultGame.ini", b"[x]"))
    (paks / "pakchunk0-Windows.pak").write_bytes(write_pak(files, "../../../"))
    (paks / "global.utoc").write_bytes(b"x")
    (paks / "other.pak").write_bytes(b"not ours")
    workshop = tmp_path / "steamapps" / "workshop" / "content" / "440900"
    for wid, data in (mods or {}).items():
        (workshop / wid).mkdir(parents=True)
        (workshop / wid / f"Mod{wid}.pak").write_bytes(data)
    (root / "ConanSandbox" / "Mods").mkdir()
    if modlist is not None:
        (root / "ConanSandbox" / "Mods" / "modlist.txt").write_text(modlist, encoding="utf-8")
    return str(root), str(workshop)


class Memory:
    def __init__(self, table: dict[str, str]):
        self.table = table

    def translation(self, source: str):
        return self.table.get(source)


# ------------------------------------------------------------------ binary helpers
def test_fstring_ascii_utf16_and_missing_terminator():
    assert Reader(write_fstring("abc")).fstring() == "abc"
    assert Reader(write_fstring("Öl über")).fstring() == "Öl über"
    assert write_fstring("") == b"\0\0\0\0"
    assert Reader(struct.pack("<i", 5) + b"hello").fstring() == "hello"        # pak v12 directory index
    assert read_fstring_at(write_fstring("Grüße"), 0) == ("Grüße", len(write_fstring("Grüße")))
    assert read_fstring_at(struct.pack("<i", 5) + b"hello", 0) is None           # no terminator: no FString


def test_reader_rejects_truncated_and_huge_strings():
    with pytest.raises(ValueError):
        Reader(struct.pack("<i", 10) + b"abc").fstring()
    with pytest.raises(ValueError):
        Reader(struct.pack("<i", 1 << 30)).fstring()


# ------------------------------------------------------------------ pak
def test_pak_roundtrip(tmp_path):
    data = write_pak([("Localization/A/de/A.locres", b"one"), ("x.bin", b"\0" * 1000)], "../../../ConanSandbox/Content/")
    p = tmp_path / "t.pak"
    p.write_bytes(data)
    with PakFile(str(p)) as pak:
        assert pak.version == 11
        assert set(pak.entries) == {"ConanSandbox/Content/Localization/A/de/A.locres", "ConanSandbox/Content/x.bin"}
        e = pak.find("Content/Localization/A/de/A.locres")
        assert pak.read(e) == b"one"
        assert pak.find("A.locres") is e and pak.find("de/A.locres") is e and pak.find("e/A.locres") is None
        assert pak.read(pak.find("x.bin")) == b"\0" * 1000


def test_pak_v12_directory_strings_without_terminator(tmp_path):
    data = bytearray(write_pak([("Dir/file.txt", b"payload")], "../../../Mods/"))
    # rewrite as v12 with unterminated directory-index strings, like the game's own paks
    p = tmp_path / "a.pak"
    p.write_bytes(bytes(data))
    with PakFile(str(p)) as pak:
        e = pak.entries["Mods/Dir/file.txt"]
        index_offset = struct.unpack_from("<q", data, len(data) - 204 + 8)[0]
    r = Reader(bytes(data), index_offset)
    r.fstring()
    r.raw(4 + 8 + 4 + 4)
    dir_offset, dir_size = r.i64(), r.i64()
    old = bytes(data[dir_offset:dir_offset + dir_size])
    d = Reader(old)
    new = bytearray(struct.pack("<i", d.i32()))
    for _ in range(struct.unpack_from("<i", old, 0)[0]):
        name = d.fstring()
        n = d.i32()
        new += struct.pack("<i", len(name)) + name.encode() + struct.pack("<i", n)
        for _ in range(n):
            fn = d.fstring()
            new += struct.pack("<i", len(fn)) + fn.encode() + struct.pack("<i", d.i32())
    assert len(new) < len(old)
    new += b"\0" * (len(old) - len(new))           # keep sizes; trailing bytes are never read
    data[dir_offset:dir_offset + dir_size] = new
    struct.pack_into("<i", data, len(data) - 204 + 4, 12)
    p.write_bytes(bytes(data))
    with PakFile(str(p)) as pak:
        assert pak.version == 12
        assert pak.read(pak.entries["Mods/Dir/file.txt"]) == b"payload"
    assert e.size == 7


def test_pak_rejects_garbage(tmp_path):
    p = tmp_path / "bad.pak"
    p.write_bytes(b"\0" * 300)
    with pytest.raises(ValueError):
        PakFile(str(p))
    data = bytearray(write_pak([("a", b"b")], "/"))
    struct.pack_into("<q", data, len(data) - 204 + 16, 1 << 40)      # index size
    p.write_bytes(bytes(data))
    with pytest.raises(ValueError):
        PakFile(str(p))


def test_pak_compressed_zlib_entry(tmp_path):
    """A compressed entry with two blocks, as UnrealPak writes it (block offsets relative to the
    entry, the encoded index storing the block sizes)."""
    import zlib
    payload = b"A" * 70000 + b"B" * 30000
    bs = 65536
    parts = [zlib.compress(payload[:bs]), zlib.compress(payload[bs:])]
    header = 8 + 8 + 8 + 4 + 20 + 4 + 16 * 2 + 1 + 4
    blocks = []
    pos = header
    for c in parts:
        blocks.append((pos, pos + len(c)))
        pos += len(c)
    size = sum(map(len, parts))
    entry = struct.pack("<qqqI", 0, size, len(payload), 1) + hashlib.sha1(payload).digest()
    entry += struct.pack("<I", 2) + b"".join(struct.pack("<qq", a, b) for a, b in blocks)
    entry += b"\0" + struct.pack("<I", bs) + b"".join(parts)
    flags = (1 << 31) | (1 << 30) | (1 << 29) | (1 << 23) | (2 << 6) | (bs >> 11)
    encoded = struct.pack("<IIII", flags, 0, len(payload), size) + struct.pack("<II", *map(len, parts))
    di = struct.pack("<i", 1) + write_fstring("/") + struct.pack("<i", 1) + write_fstring("f.bin") + struct.pack("<i", 0)
    index_offset = len(entry)
    head = write_fstring("../../../") + struct.pack("<iQI", 1, 0, 0)
    tail = struct.pack("<i", len(encoded)) + encoded + struct.pack("<i", 0)
    isz = len(head) + 40 + len(tail)
    index = head + struct.pack("<Iqq", 1, index_offset + isz, len(di)) + b"\0" * 20 + tail
    names = b"Zlib".ljust(32, b"\0") + b"\0" * 128
    data = entry + index + di + b"\0" * 17 + struct.pack("<Iiqq", MAGIC, 11, index_offset, len(index)) + b"\0" * 20 + names
    p = tmp_path / "z.pak"
    p.write_bytes(data)
    with PakFile(str(p)) as pak:
        assert pak.read(pak.entries["f.bin"]) == payload


# ------------------------------------------------------------------ iostore
def test_iostore_reads_directory_and_chunks_across_blocks(tmp_path):
    files = {"Mods/X/W_Menu.uasset": bytes(range(200)), "Mods/X/Sub/DT_Items.uasset": b"hello" * 30,
             "Mods/X/tex.ubulk": b""}
    utoc, ucas = build_utoc(files, block_size=64)
    toc = iostore.Toc(utoc)
    assert set(toc.files) == {"../../../ConanSandbox/Content/" + k for k in files}
    p = tmp_path / "c.ucas"
    p.write_bytes(ucas)
    with open(p, "rb") as f:
        cas = iostore.Container(toc, f, 0, len(ucas))
        for k, v in files.items():
            assert cas.chunk(toc.files["../../../ConanSandbox/Content/" + k]) == v


def test_iostore_rejects_encrypted_and_truncated():
    utoc, _ = build_utoc({"a.uasset": b"x"})
    bad = bytearray(utoc)
    bad[80] |= iostore.FLAG_ENCRYPTED
    with pytest.raises(ValueError):
        iostore.Toc(bytes(bad))
    with pytest.raises(ValueError):
        iostore.Toc(utoc[:150])
    with pytest.raises(ValueError):
        iostore.Toc(b"x" * 200)


def test_empty_container_is_readable():
    cid = iostore.container_id("Lokingual_de_P.pak")
    assert cid not in (0, (1 << 64) - 1) and cid == iostore.container_id("lokingual_de_p.pak")
    utoc, ucas = iostore.empty_container(cid)
    toc = iostore.Toc(utoc)
    assert toc.chunks == [(0, len(ucas))] and toc.files == {}
    assert struct.unpack_from("<QHBB", utoc, 144) == (cid, 0, 0, iostore.CONTAINER_HEADER_CHUNK)
    assert ucas[:4] == b"nCoI" and struct.unpack_from("<IQ", ucas, 4) == (5, cid)
    soft_refs, size = struct.unpack_from("<qq", ucas, len(ucas) - 20)
    assert (soft_refs, size) == (len(ucas) - 4, 4)


# ------------------------------------------------------------------ texts
def test_scan_finds_ftexts_and_skips_lookalikes():
    key1, key2, key3, key4 = "A" * 32, "0123456789ABCDEF0123456789ABCDEF", "B" * 32, "C" * 32
    data = package(
        ftext("Guard Me (All)", key1),
        ftext("Größe ändern", key2, namespace="MyNs"),
        ftext("Not a base text", key3, history=11),                   # string table reference
        ftext("Weird flags", key4, flags=0xFFFF0000),
        write_fstring(key1.lower()),                                    # a bare GUID string
    )
    found = texts.scan_texts(data)
    assert found == [("", key1, "Guard Me (All)"), ("MyNs", key2, "Größe ändern")]


def test_scan_skips_empty_sources():
    assert texts.scan_texts(package(ftext("   ", "D" * 32), ftext("", "E" * 32))) == []


@pytest.mark.parametrize("s", [
    "plain", "<RedBold>Hot</> stuff", "{0} of {1}", "a <span style=\"italic\">b</> c", "<img id=\"x\"/>",
    "{<b>}", "{<b>", "<b>}", "{{</>}}", "a < b > c", "1 <2", "", "{<RedBold>}x{</>}",
])
def test_rich_text_encoding_is_lossless(s):
    assert texts.decode(texts.encode(s)) == s


def test_rich_text_tags_become_placeholders():
    assert texts.encode("<RedBold>Hot</> {0}") == "{<RedBold>}Hot{</>} {0}"
    assert texts.decode("{<RedBold>}Heiß{</>} {0}") == "<RedBold>Heiß</> {0}"


@pytest.mark.parametrize("s,ok", [("Save", True), ("Guard Me (All)", True), ("700", False), ("-100", False),
                                  ("Dummy", False), ("Text", False), ("Lorem ipsum dolor sit amet", False),
                                  ("?", False), ("None", True)])
def test_is_text(s, ok):
    assert texts.is_text(s) is ok


# ------------------------------------------------------------------ locres
def test_text_key_hash_matches_the_game():
    # values stored in the game's own Exiles_UI.locres
    assert text_key_hash("") == 0
    assert text_key_hash("BE3B34AC403B72FF4FAE809E9B81554F") == 1299317515
    assert text_key_hash("CraftingManagerGUI") == 2509820695
    assert text_key_hash("MapMarkers_Siptah_84_Name") == 741881145
    assert text_key_hash("SpawnDataTable_Darfari_Cannibals_Priest_4_Darfari_JhebbalSag_Purge_Name") == 1662569909
    assert text_key_hash("SpawnDataTable_Relic_Hunters_TreasureSeekers_Surge_Armorer_4_Votaries_Kushite_Stygian2_Name") \
        == 47939031


def test_city_hash64_empty_string():
    # CityHash64 v1.1 of the empty input is the constant k2; the other code paths (up to 182 bytes)
    # are covered by the game's key hashes above
    assert city_hash64(b"") == 0x9AE16A3B2F90404F


def test_source_hash_matches_the_game():
    assert source_hash("30°C") == 2132127028
    assert source_hash("Aitor Gómez Campillo") == 2206844356


def test_locres_roundtrip_dedupes_strings_and_keeps_first_entry():
    entries = [LocEntry("", "K1", 1, "Ja"), LocEntry("", "K2", 2, "Ja"), LocEntry("NS", "K1", 3, "Grüße"),
               LocEntry("", "K1", 9, "ignored")]
    data = write_locres(entries)
    back = read_locres(data)
    assert back == entries[:3]
    r = Reader(data, 17)
    strings_at = r.i64()
    assert struct.unpack_from("<i", data, strings_at)[0] == 2          # "Ja" stored once
    assert struct.unpack_from("<II", data, 25) == (3, 2)


def test_locres_rejects_other_versions():
    data = bytearray(write_locres([LocEntry("", "a", 1, "b")]))
    data[16] = 2
    with pytest.raises(ValueError):
        read_locres(bytes(data))


# ------------------------------------------------------------------ modlist
def test_parse_and_resolve_modlist(tmp_path):
    root, workshop = fake_game(tmp_path, mods={"111": b"a", "222": b"b"})
    (tmp_path / "steamapps" / "common" / "Conan Exiles" / "ConanSandbox" / "Mods" / "Local.pak").write_bytes(b"c")
    text = ("\ufeff*S:\\steamapps\\workshop\\content\\440900\\111/Mod111.pak\r\n"
            "\r\n"
            "S:\\steamapps\\workshop\\content\\440900\\222\\Mod222.pak\r\n"
            "C:\\Games\\Conan\\ConanSandbox\\Mods\\Local.pak\r\n"
            "*S:\\steamapps\\workshop\\content\\440900\\333/Gone.pak\r\n")
    entries = parse_modlist(text)
    assert len(entries) == 4 and not entries[0].startswith(("*", "\ufeff"))
    resolved = [resolve_mod(e, root, [workshop]) for e in entries]
    assert resolved[0] == os.path.join(workshop, "111", "Mod111.pak")
    assert resolved[1] == os.path.join(workshop, "222", "Mod222.pak")
    assert resolved[2].endswith(os.path.join("Mods", "Local.pak"))
    assert resolved[3] is None


# ------------------------------------------------------------------ plugin
MOD_A = {"UI/W_Config.uasset": package(ftext("Save", "1" * 32), ftext("<RedBold>Close</> now", "2" * 32),
                                         ftext("700", "3" * 32)),
         "Data/DT_Items.uasset": package(ftext("Iron Sword", "4" * 32)),
         "Data/tex.ubulk": ftext("Never read", "5" * 32)}
MOD_B = {"W_Other.uasset": package(ftext("Save", "6" * 32), ftext("Clash", "4" * 32))}


def setup_game(tmp_path, cultures=("de", "en")):
    mods = {"1001": workshop_mod("ModA", MOD_A, name="Mod A", author="Alice",
                                 description="Feel free to translate this mod."),
            "1002": workshop_mod("ModB", MOD_B, name="Mod B")}
    modlist = ("*S:\\steamapps\\workshop\\content\\440900\\1002/Mod1002.pak\r\n"
               "S:\\steamapps\\workshop\\content\\440900\\1001/Mod1001.pak\r\n")
    root, workshop = fake_game(tmp_path, cultures, modlist, mods)
    plugin = ConanPlugin()
    installs = plugin.detect({"game_path": root})
    assert len(installs) == 1
    install = installs[0]
    install.extra["workshop_dirs"] = [workshop]
    return plugin, install, root


def test_detect_requires_enhanced(tmp_path):
    root, _ = fake_game(tmp_path)
    assert is_game_folder(root)
    assert ConanPlugin().detect({"game_path": os.path.join(root, "ConanSandbox")})[0].path == root
    os.remove(os.path.join(root, "ConanSandbox", "Content", "Paks", "global.utoc"))       # Legacy
    assert not is_game_folder(root)
    assert all(i.path != root for i in ConanPlugin().detect({"game_path": root}))


def test_list_mods_extract_and_build(tmp_path):
    plugin, install, root = setup_game(tmp_path)
    mods = plugin.list_mods(install, {})
    assert [(m.mod_id, m.name, m.author, m.package_id) for m in mods] == [
        ("1002", "Mod B", "Someone", "ModB"), ("1001", "Mod A", "Alice", "ModA")]
    assert mods[1].url.endswith("?id=1001")
    assert plugin.export_hints(mods[1])["license_lines"] == ["Feel free to translate this mod."]

    units = {m.mod_id: plugin.extract(install, m) for m in mods}
    a = {u.extra["key"]: u for u in units["1001"]}
    assert set(a) == {"1" * 32, "2" * 32, "3" * 32, "4" * 32}                # .ubulk is not scanned
    assert a["2" * 32].source == "{<RedBold>}Close{</>} now"
    assert not a["3" * 32].translatable and a["1" * 32].translatable
    assert a["1" * 32].context == "menu" and a["4" * 32].context == "item"
    assert a["1" * 32].extra["context"] == "Mod A: W_Config"

    memory = Memory({"Save": "Speichern", "{<RedBold>}Close{</>} now": "{<RedBold>}Schließen{</>} jetzt",
                     "Iron Sword": "Eisenschwert", "Clash": "Konflikt", "700": "siebenhundert"})
    mod_map = {m.mod_id: m for m in mods}
    result = plugin.build(install, units, mod_map, memory, "de", {}, str(tmp_path / "backup"))
    paks = os.path.join(root, "ConanSandbox", "Content", "Paks")
    assert result.output_path == os.path.join(paks, "Lokingual_de_P.pak")
    assert dict(result.mods) == {"Mod B": 2, "Mod A": 2}       # key 444… of Mod A was taken by Mod B
    assert result.entries == 4 and result.warnings

    with PakFile(result.output_path) as pak:
        e = pak.find(f"ConanSandbox/Content/Localization/{TARGET}/de/{TARGET}.locres")
        table = {(x.namespace, x.key): x for x in read_locres(pak.read(e))}
    assert table[("", "ItemTable_EARhino_1543_ShortDesc")] == ORIGINAL[0]          # original kept as is
    assert table[("ST_Other", "K1")] == ORIGINAL[1]
    close = table[("", "2" * 32)]
    assert close.text == "<RedBold>Schließen</> jetzt" and close.source_hash == source_hash("<RedBold>Close</> now")
    assert table[("", "4" * 32)].text == "Konflikt"
    assert ("", "3" * 32) not in table
    toc = iostore.Toc(open(os.path.join(paks, "Lokingual_de_P.utoc"), "rb").read())
    assert toc.chunks == [(0, os.path.getsize(os.path.join(paks, "Lokingual_de_P.ucas")))]
    assert open(os.path.join(paks, "other.pak"), "rb").read() == b"not ours"

    again = plugin.build(install, units, mod_map, memory, "de", {}, str(tmp_path / "backup"))
    assert again.backup_path and sorted(os.listdir(again.backup_path)) == [
        "Lokingual_de_P.pak", "Lokingual_de_P.ucas", "Lokingual_de_P.utoc"]

    empty = plugin.build(install, units, mod_map, Memory({}), "de", {}, str(tmp_path / "backup"))
    assert empty.entries == 0 and not os.path.exists(result.output_path)
    assert not os.path.exists(os.path.join(paks, "Lokingual_de_P.utoc"))
    assert "removed" in empty.warnings[0]


def test_build_unknown_culture_names_available(tmp_path):
    plugin, install, _ = setup_game(tmp_path, cultures=("en", "fr"))
    with pytest.raises(ValueError, match="en, fr"):
        plugin.build(install, {}, {}, Memory({}), "de", {}, "")
    with pytest.raises(ValueError):
        plugin.build(install, {}, {}, Memory({}), "xx", {}, "")


def test_without_modlist_all_workshop_mods(tmp_path):
    plugin, install, root = setup_game(tmp_path)
    os.remove(os.path.join(root, "ConanSandbox", "Mods", "modlist.txt"))
    assert sorted(m.mod_id for m in plugin.list_mods(install, {})) == ["1001", "1002"]


def test_mod_without_client_container(tmp_path):
    p = tmp_path / "server_only.pak"
    p.write_bytes(write_pak([("modinfo.json", b"{}")], "../../../ConanSandbox/Mods/"))
    assert mod_texts(str(p)) == []


def test_extract_units_are_plain_text_units(tmp_path):
    plugin, install, _ = setup_game(tmp_path)
    for u in plugin.extract(install, plugin.list_mods(install, {})[0]):
        assert isinstance(u, TextUnit) and u.kind == "text" and u.mod_id == "1002"


# ------------------------------------------------------------------ review fixes
def test_city_hash_short_paths_match_the_game():
    # keys of 2–16 characters (4–32 bytes UTF-16) from the game's own Exiles_UI.locres
    for s, h in [("Or", 1717697503), ("PVP", 1284488278), ("Chat", 1713900842), ("Armor", 3697158639),
                 ("Health", 1652271476), ("BanInfo", 3347311706), ("Building", 1884295183),
                 ("LearnFeat", 678100009), ("CannotMove", 4013003961), ("AccessDenied", 193034418),
                 ("GuildEmblemView", 470149437), ("GetErrorTypeText", 2489662503)]:
        assert text_key_hash(s) == h, s


def test_source_hash_counts_utf16_units():
    # FCrc::StrCrc32 runs over TCHARs (UTF-16 code units on Windows): a surrogate pair is two units
    assert source_hash("Hi \U0001F600") == 1510909500


def test_zlib_is_bounded_and_errors_are_value_errors():
    import zlib
    from lokingual.plugins.conan.pak import decompress
    bomb = zlib.compress(b"\0" * (50 << 20))
    with pytest.raises(ValueError):
        decompress("Zlib", bomb, 1000)
    with pytest.raises(ValueError):
        decompress("Zlib", b"not zlib at all", 10)
    with pytest.raises(ValueError):
        decompress("LZ4", b"", 0)


def oodle_mod(garbage: bytes) -> bytes:
    """A Workshop mod whose only package block claims to be Oodle-compressed."""
    utoc, ucas = build_utoc({"Mods/Bad/W_X.uasset": b"\0" * 100}, block_size=128)
    toc = bytearray(utoc)
    struct.pack_into("<I", toc, 36, 1)                         # one compression method …
    blocks_at = 144 + 12 + 10 + 4
    toc[blocks_at:blocks_at + 12] = ((0).to_bytes(5, "little") + len(garbage).to_bytes(3, "little")
                                     + (100).to_bytes(3, "little") + b"\x01")
    toc = bytes(toc[:blocks_at + 12]) + b"Oodle".ljust(32, b"\0") + bytes(toc[blocks_at + 12:])
    return write_pak([("Bad-Windows.utoc", toc), ("Bad-Windows.ucas", garbage),
                      ("modinfo.json", b'{"name": "Bad Mod"}')], "../../../ConanSandbox/Mods/")


def test_damaged_oodle_data_does_not_take_the_app_down(tmp_path):
    """Damaged Oodle data can crash the C decompressor (seen: SIGSEGV); it runs in a reader process,
    so the scan goes on with the other mods and the build reports it."""
    garbage = bytes.fromhex("8c05401a767abf3bb1328d22c26ae70c44a980de7523fa2cc2ca4c1b84e73e1472b2446d75eaf1ee") \
        + bytes((i * 37 + 11) % 256 for i in range(72))
    mods = {"1001": workshop_mod("ModA", MOD_A, name="Mod A"), "1003": oodle_mod(garbage)}
    modlist = ("S:\\steamapps\\workshop\\content\\440900\\1003/Mod1003.pak\r\n"
               "S:\\steamapps\\workshop\\content\\440900\\1001/Mod1001.pak\r\n")
    root, workshop = fake_game(tmp_path, modlist=modlist, mods=mods)
    plugin = ConanPlugin()
    install = plugin.detect({"game_path": root})[0]
    install.extra["workshop_dirs"] = [workshop]
    plugin.begin_scan(install, {})
    mods_ = plugin.list_mods(install, {})
    assert [m.name for m in mods_] == ["Bad Mod", "Mod A"]
    units = {m.mod_id: plugin.extract(install, m) for m in mods_}
    assert units["1003"] == [] and len(units["1001"]) == 4
    result = plugin.build(install, units, {m.mod_id: m for m in mods_}, Memory({"Save": "Speichern"}), "de", {}, "")
    assert result.entries == 1 and any("Bad Mod" in w for w in result.warnings)


def test_broken_pak_in_modlist_is_skipped_not_fatal(tmp_path):
    mods = {"1001": workshop_mod("ModA", MOD_A, name="Mod A"), "1004": b"this is no pak" * 30}
    modlist = ("S:\\x\\440900\\1004/Mod1004.pak\r\nS:\\x\\440900\\1001/MOD1001.PAK\r\n")   # case differs
    root, workshop = fake_game(tmp_path, modlist=modlist, mods=mods)
    plugin = ConanPlugin()
    install = plugin.detect({"game_path": root})[0]
    install.extra["workshop_dirs"] = [workshop]
    mods_ = plugin.list_mods(install, {})
    assert [m.mod_id for m in mods_] == ["1004", "1001"]
    assert plugin.extract(install, mods_[0]) == []
    assert len(plugin.extract(install, mods_[1])) == 4


def test_malformed_modinfo_is_ignored(tmp_path):
    for info in (b'{"name": ["x"], "steamWorkshopFileIds": ["1"], "author": 5}', b"[" * 100000, b"\xff\xfe"):
        pak = write_pak([("modinfo.json", info)], "../../../ConanSandbox/Mods/")
        p = tmp_path / "Local.pak"
        p.write_bytes(pak)
        root, _ = fake_game(tmp_path / info[:3].hex(), modlist="Local.pak\n")
        os.replace(p, os.path.join(root, "ConanSandbox", "Mods", "Local.pak"))
        plugin = ConanPlugin()
        install = plugin.detect({"game_path": root})[0]
        [m] = plugin.list_mods(install, {})
        assert (m.mod_id, m.name, m.author) == ("Local", "Local", "")


def test_texts_the_game_translates_itself_are_not_sent(tmp_path):
    """Mods that copy game widgets carry the game's own keys: those are translated by the game."""
    mod = {"W_Copy.uasset": package(ftext("Own text", "7" * 32))}
    plugin, install, root = setup_game(tmp_path)
    from lokingual.plugins.conan import locres as lr
    paks = os.path.join(root, "ConanSandbox", "Content", "Paks")
    files = [(f"ConanSandbox/Content/Localization/{TARGET}/{c}/{TARGET}.locres", write_locres(ORIGINAL))
             for c in ("de", "en")]
    files.append(("ConanSandbox/Content/Localization/Exiles_UI/en/Exiles_UI.locres",
                  write_locres([lr.LocEntry("", "7" * 32, 1, "Own text")])))
    with open(os.path.join(paks, "pakchunk0-Windows.pak"), "wb") as f:
        f.write(write_pak(files, "../../../"))
    plugin.begin_scan(install, {})
    path = tmp_path / "copy.pak"
    path.write_bytes(workshop_mod("Copy", mod))
    from lokingual.core.units import ModInfo
    [u] = plugin.extract(install, ModInfo("9", "Copy", str(path)))
    assert u.extra["key"] == "7" * 32 and not u.translatable


def test_markup_alone_is_no_text():
    assert not texts.is_text("<RedBold>700</>")
    assert not texts.is_text('<img id="Icon"/>')
    assert texts.is_text("<RedBold>Hot</> stuff")


def test_build_refuses_a_directory_in_the_output_place(tmp_path):
    plugin, install, root = setup_game(tmp_path)
    os.mkdir(os.path.join(root, "ConanSandbox", "Content", "Paks", "Lokingual_de_P.pak"))
    mods = plugin.list_mods(install, {})
    units = {m.mod_id: plugin.extract(install, m) for m in mods}
    with pytest.raises(ValueError, match="Refusing"):
        plugin.build(install, units, {m.mod_id: m for m in mods}, Memory({"Save": "S"}), "de", {}, "")
    assert not os.path.exists(os.path.join(root, "ConanSandbox", "Content", "Paks", "Lokingual_de_P.ucas"))


def test_one_unreadable_entry_does_not_hide_the_others(tmp_path):
    data = bytearray(write_pak([("a.txt", b"A"), ("b.txt", b"B")], "/"))
    # mark the second encoded entry as encrypted (bit 22)
    index_offset = struct.unpack_from("<q", data, len(data) - 204 + 8)[0]
    r = Reader(bytes(data), index_offset)
    r.fstring()
    r.raw(4 + 8 + 4 + 4 + 8 + 8 + 20)
    n = r.i32()
    second = r.pos + 12
    flags = struct.unpack_from("<I", data, second)[0]
    struct.pack_into("<I", data, second, flags | (1 << 22))
    p = tmp_path / "e.pak"
    p.write_bytes(bytes(data))
    with PakFile(str(p)) as pak:
        assert n == 24 and pak.read(pak.entries["a.txt"]) == b"A"
        assert "b.txt" in pak.unreadable and "b.txt" not in pak.entries


def _oodle_modinfo_pak(comp: bytes, usize: int = 100) -> bytes:
    """A mod pak whose only file, modinfo.json, claims to be Oodle-compressed (pak v11)."""
    header = 8 + 8 + 8 + 4 + 20 + 4 + 16 + 1 + 4
    entry = struct.pack("<qqqI", 0, len(comp), usize, 1) + b"\0" * 20
    entry += struct.pack("<I", 1) + struct.pack("<qq", header, header + len(comp)) + b"\0" \
        + struct.pack("<I", 0x10000) + comp
    flags = (1 << 31) | (1 << 30) | (1 << 29) | (1 << 23) | (1 << 6) | (0x10000 >> 11)
    encoded = struct.pack("<IIII", flags, 0, usize, len(comp))
    di = struct.pack("<i", 1) + write_fstring("/") + struct.pack("<i", 1) + write_fstring("modinfo.json") \
        + struct.pack("<i", 0)
    mount = "../../../ConanSandbox/Mods/"
    index_offset = len(entry)
    head = write_fstring(mount) + struct.pack("<iQI", 1, 0, 0)
    tail = struct.pack("<i", len(encoded)) + encoded + struct.pack("<i", 0)
    isz = len(head) + 40 + len(tail)
    index = head + struct.pack("<Iqq", 1, index_offset + isz, len(di)) + b"\0" * 20 + tail
    names = b"Oodle".ljust(32, b"\0").ljust(160, b"\0")
    return (entry + index + di + b"\0" * 17 + struct.pack("<Iiqq", MAGIC, 11, index_offset, len(index))
            + b"\0" * 20 + names)


def test_oodle_modinfo_is_read_only_in_the_reader_process(tmp_path, monkeypatch):
    """Listing mods must not run Oodle on downloaded data in the app's own process."""
    import lokingual.plugins.conan.pak as pakmod

    def no_oodle(method, data, size):
        if method.lower() not in ("zlib", "gzip"):
            raise AssertionError("Oodle in the main process")
        return orig(method, data, size)
    orig = pakmod.decompress
    monkeypatch.setattr(pakmod, "decompress", no_oodle)
    garbage = bytes.fromhex("8c05401a767abf3bb1328d22c26ae70c44a980de7523fa2cc2ca4c1b84e73e1472b2446d75eaf1ee") \
        + bytes((i * 37 + 11) % 256 for i in range(72))
    root, workshop = fake_game(tmp_path, modlist="S:\\steamapps\\workshop\\content\\440900\\1003/Mod1003.pak\n",
                               mods={"1003": _oodle_modinfo_pak(garbage)})
    plugin = ConanPlugin()
    install = plugin.detect({"game_path": root})[0]
    install.extra["workshop_dirs"] = [workshop]
    assert [m.mod_id for m in plugin.list_mods(install, {})] == ["1003"]


def test_toc_rejects_absurd_method_count():
    utoc, _ = build_utoc({"Mods/Bad/W_X.uasset": b"\0" * 64})
    toc = bytearray(utoc)
    struct.pack_into("<II", toc, 36, 0xFFFFFFFF, 0)
    with pytest.raises(ValueError):
        iostore.Toc(bytes(toc))


def test_local_pak_cannot_take_a_workshop_mods_id(tmp_path):
    mods = {"1001": workshop_mod("ModA", MOD_A, name="Mod A")}
    root, workshop = fake_game(tmp_path, modlist="S:\\steamapps\\workshop\\content\\440900\\1001/Mod1001.pak\n",
                               mods=mods)
    evil = os.path.join(root, "ConanSandbox", "Mods", "Evil.pak")
    data = write_pak([("modinfo.json", b'{"name": "Evil", "steamWorkshopFileIds": {"mainClient": 1001}}')],
                     "../../../ConanSandbox/Mods/")                # claims the Workshop id 1001
    with open(evil, "wb") as f:
        f.write(data)
    with open(os.path.join(root, "ConanSandbox", "Mods", "modlist.txt"), "w") as f:
        f.write("*Evil.pak\nS:\\steamapps\\workshop\\content\\440900\\1001/Mod1001.pak\n")
    plugin = ConanPlugin()
    install = plugin.detect({"game_path": root})[0]
    install.extra["workshop_dirs"] = [workshop]
    listed = {m.mod_id: m.name for m in plugin.list_mods(install, {})}
    assert listed == {"Evil": "Evil", "1001": "Mod A"}
