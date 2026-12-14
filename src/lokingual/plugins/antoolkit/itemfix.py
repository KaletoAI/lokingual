"""A fix for item names and descriptions that stay English while a translation is active.

Three methods of ANToolkit games read the raw fields ``Item.Name`` / ``Item.Description`` instead of
the properties ``TranslatedName`` / ``TranslatedDescription``:

    ANToolkit.UI.ItemPopup.Populate              (popup when an item is received: name + description)
    ANToolkit.UI.ItemPopupNotification.Populate  ("<name> obtained")
    Asuna.Items.Item.ItemsToString               (item lists put into dialogue variables)

The translation file has these texts, the game just never asks for them. The fix rewrites each
``ldfld string Item::Name`` (0x7B + field token, 5 bytes) into ``callvirt instance string
Item::get_TranslatedName()`` (0x6F + method token, 5 bytes), and Description likewise, so the
size and the metadata stay the same. In English the getters return ``Name`` / ``Description``
themselves, so an English game runs exactly as before. Tokens and method bodies are found
through the assembly's metadata tables; methods a game does not have (Third Crisis has no
ItemPopup) are skipped, and anything unexpected leaves the bytes alone.
"""
from __future__ import annotations

import struct

# (namespace, type, method, label, [(field, getter, expected count)])
TARGETS = (
    ("ANToolkit.UI", "ItemPopup", "Populate", "ItemPopup.Populate",
     (("Name", "get_TranslatedName", 1), ("Description", "get_TranslatedDescription", 1))),
    ("ANToolkit.UI", "ItemPopupNotification", "Populate", "ItemPopupNotification.Populate",
     (("Name", "get_TranslatedName", 1),)),
    ("Asuna.Items", "Item", "ItemsToString", "Item.ItemsToString",
     (("Name", "get_TranslatedName", 1),)),
)
ITEM_TYPE = ("Asuna.Items", "Item")

_LDFLD = 0x7B
_CALLVIRT = 0x6F


class _Bad(Exception):
    pass


def _u16(d: bytes, o: int) -> int:
    if o < 0 or o + 2 > len(d):
        raise _Bad
    return struct.unpack_from("<H", d, o)[0]


def _u32(d: bytes, o: int) -> int:
    if o < 0 or o + 4 > len(d):
        raise _Bad
    return struct.unpack_from("<I", d, o)[0]


# ------------------------------------------------------------------ PE / metadata
class _Assembly:
    """Just enough of ECMA-335 to name types, fields and methods and find method bodies."""

    def __init__(self, d: bytes) -> None:
        self.d = d
        pe = _u32(d, 0x3C)
        if d[pe:pe + 4] != b"PE\0\0":
            raise _Bad
        coff = pe + 4
        n_sections = _u16(d, coff + 2)
        opt_size = _u16(d, coff + 16)
        opt = coff + 20
        magic = _u16(d, opt)
        if magic not in (0x10B, 0x20B):
            raise _Bad
        dirs = opt + (96 if magic == 0x10B else 112)
        cli_rva = _u32(d, dirs + 14 * 8)
        self.sections = []
        sec = opt + opt_size
        for i in range(n_sections):
            s = sec + 40 * i
            self.sections.append((_u32(d, s + 12), max(_u32(d, s + 8), _u32(d, s + 16)), _u32(d, s + 20)))
        cli = self.offset(cli_rva)
        root = self.offset(_u32(d, cli + 8))
        if _u32(d, root) != 0x424A5342:
            raise _Bad
        vlen = _u32(d, root + 12)
        p = root + 16 + vlen
        n_streams = _u16(d, p + 2)
        p += 4
        streams = {}
        for _ in range(n_streams):
            off, size = _u32(d, p), _u32(d, p + 4)
            end = d.find(b"\0", p + 8, p + 8 + 32)
            if end < 0:
                raise _Bad
            name = d[p + 8:end].decode("ascii", "replace")
            streams[name] = (root + off, size)
            p = p + 8 + ((end - (p + 8)) // 4 + 1) * 4
        if "#~" not in streams or "#Strings" not in streams:
            raise _Bad                             # "#-" (uncompressed tables) is not supported
        self.strings_at = streams["#Strings"][0]
        self._tables(streams["#~"][0])

    def offset(self, rva: int) -> int:
        for va, size, raw in self.sections:
            if va <= rva < va + size:
                off = raw + rva - va
                if off >= len(self.d):
                    raise _Bad
                return off
        raise _Bad

    def string(self, index: int) -> str:
        start = self.strings_at + index
        end = self.d.find(b"\0", start)
        if index < 0 or end < 0:
            raise _Bad
        return self.d[start:end].decode("utf-8", "replace")

    def _tables(self, t: int) -> None:
        d = self.d
        heaps = d[t + 6] if t + 6 < len(d) else 0
        valid = struct.unpack_from("<Q", d, t + 8)[0] if t + 16 <= len(d) else 0
        rows = [0] * 64
        p = t + 24
        for i in range(64):
            if valid >> i & 1:
                rows[i] = _u32(d, p)
                p += 4
        if heaps & 0x40:
            p += 4                                 # extra data after the row counts
        if rows[0x03] or rows[0x05]:
            raise _Bad                             # FieldPtr / MethodPtr: not supported
        s = 4 if heaps & 1 else 2
        g = 4 if heaps & 2 else 2
        b = 4 if heaps & 4 else 2

        def idx(*tables: int, tag_bits: int = 0) -> int:
            return 2 if max(rows[x] for x in tables) < (1 << (16 - tag_bits)) else 4

        type_def_or_ref = idx(0x02, 0x01, 0x1B, tag_bits=2)
        resolution_scope = idx(0x00, 0x1A, 0x23, 0x01, tag_bits=2)
        field_i, method_i, param_i = idx(0x04), idx(0x06), idx(0x08)
        sizes = {0x00: 2 + s + 3 * g, 0x01: resolution_scope + 2 * s,
                 0x02: 4 + 2 * s + type_def_or_ref + field_i + method_i,
                 0x04: 2 + s + b, 0x06: 8 + s + b + param_i}
        start = {}
        for i in (0x00, 0x01, 0x02, 0x04, 0x06):   # 0x03 and 0x05 are empty (checked above)
            start[i] = p
            p += rows[i] * sizes[i]
        if p > len(d):
            raise _Bad

        def read(o: int, n: int) -> int:
            return _u16(d, o) if n == 2 else _u32(d, o)

        self.fields = []                           # 1-based row -> name
        for r in range(rows[0x04]):
            self.fields.append(self.string(read(start[0x04] + r * sizes[0x04] + 2, s)))
        self.methods = []                          # (name, rva)
        for r in range(rows[0x06]):
            o = start[0x06] + r * sizes[0x06]
            self.methods.append((self.string(read(o + 8, s)), _u32(d, o)))
        self.types = {}                            # (namespace, name) -> (field rows, method rows)
        raw = []
        for r in range(rows[0x02]):
            o = start[0x02] + r * sizes[0x02] + 4
            name = self.string(read(o, s))
            ns = self.string(read(o + s, s))
            o += 2 * s + type_def_or_ref
            raw.append((ns, name, read(o, field_i), read(o + field_i, method_i)))
        self.duplicates = set()
        for i, (ns, name, f, m) in enumerate(raw):
            f_end = raw[i + 1][2] if i + 1 < len(raw) else rows[0x04] + 1
            m_end = raw[i + 1][3] if i + 1 < len(raw) else rows[0x06] + 1
            if (ns, name) in self.types:
                self.duplicates.add((ns, name))
            self.types[(ns, name)] = (range(f, f_end), range(m, m_end))

    def field_token(self, type_key: tuple[str, str], name: str) -> int | None:
        hits = [r for r in self.types.get(type_key, (range(0), range(0)))[0]
                if 0 < r <= len(self.fields) and self.fields[r - 1] == name]
        return 0x04000000 | hits[0] if len(hits) == 1 else None

    def method_rows(self, type_key: tuple[str, str], name: str) -> list[int]:
        return [r for r in self.types.get(type_key, (range(0), range(0)))[1]
                if 0 < r <= len(self.methods) and self.methods[r - 1][0] == name]


def _method_code_range(d: bytes, off: int) -> tuple[int, int] | None:
    """(start, end) of the IL code of the method body at file offset ``off`` (tiny or fat header)."""
    if not 0 <= off < len(d):
        return None
    first = d[off]
    if first & 3 == 2:                             # tiny
        start, size = off + 1, first >> 2
    elif first & 3 == 3 and off + 8 <= len(d):     # fat
        start, size = off + (d[off + 1] >> 4) * 4, _u32(d, off + 4)
    else:
        return None
    if start <= off or start + size > len(d):
        return None
    return start, start + size


# ------------------------------------------------------------------ patching
def _replace(d: bytes, sites: list[tuple[int, int, list[tuple[bytes, bytes, int]]]]) -> tuple[bytes, str]:
    """``sites``: (code start, code end, [(old 5 bytes, new 5 bytes, expected count)]).
    Pure byte logic without PE parsing. Each method is handled on its own, so a method added to
    TARGETS later still gets patched in a DLL an older version fixed. Returns (bytes, state):
    "patched" (every method was original), "updated" (some were done already, the rest patched
    now), "already", "absent" (no sites) or "unknown" (a method looks like neither: no change)."""
    if not sites:
        return d, "absent"
    todo = []
    for start, end, pairs in sites:
        code = d[start:end]
        if all(code.count(old) == n and code.count(new) == 0 for old, new, n in pairs):
            todo.append((start, end, pairs))
        elif not all(code.count(old) == 0 and code.count(new) == n for old, new, n in pairs):
            return d, "unknown"
    if not todo:
        return d, "already"
    out = bytearray(d)
    for start, end, pairs in todo:
        code = bytes(out[start:end])
        for old, new, _n in pairs:
            code = code.replace(old, new)
        assert len(code) == end - start
        out[start:end] = code
    assert len(out) == len(d)
    return bytes(out), "patched" if len(todo) == len(sites) else "updated"


def _sites(d: bytes) -> list[tuple[str, int, int, list[tuple[bytes, bytes, int]]]] | None:
    """The target methods this assembly has, or None when it cannot be read."""
    try:
        asm = _Assembly(d)
        if asm.duplicates & ({(t[0], t[1]) for t in TARGETS} | {ITEM_TYPE}):
            return None                            # two types of one name: do not guess
        out = []
        for ns, type_name, method, label, pairs in TARGETS:
            rows = asm.method_rows((ns, type_name), method)
            if not rows:
                continue
            if len(rows) != 1:
                return None
            rva = asm.methods[rows[0] - 1][1]
            rng = _method_code_range(d, asm.offset(rva)) if rva else None
            if rng is None:
                return None
            reps = []
            for field, getter, n in pairs:
                f_tok = asm.field_token(ITEM_TYPE, field)
                g_rows = asm.method_rows(ITEM_TYPE, getter)
                if f_tok is None or len(g_rows) != 1:
                    return None
                g_tok = 0x06000000 | g_rows[0]
                reps.append((bytes([_LDFLD]) + struct.pack("<I", f_tok),
                             bytes([_CALLVIRT]) + struct.pack("<I", g_tok), n))
            out.append((label, rng[0], rng[1], reps))
        return out
    except (_Bad, struct.error, IndexError):
        return None


def targets(data: bytes) -> list[str] | None:
    """Labels of the target methods found in the assembly (None: unreadable)."""
    sites = _sites(data)
    return None if sites is None else [s[0] for s in sites]


def patch(data: bytes) -> tuple[bytes, str]:
    """Returns (new bytes, state): "patched" (from the original), "updated" (completed a DLL an
    earlier version patched), "already", "absent" (no target method) or "unknown". Only
    "patched" and "updated" change the bytes."""
    sites = _sites(data)
    if sites is None:
        return data, "unknown"
    return _replace(data, [(s, e, p) for _l, s, e, p in sites])
