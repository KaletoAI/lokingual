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

from .ilmeta import Assembly, Bad, method_code_range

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


_method_code_range = method_code_range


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
        asm = Assembly(d)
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
    except (Bad, struct.error, IndexError):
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
