"""Lets the game translate barks: the speech bubbles characters show outside of dialogues.

``Asuna.Dialogues.Bark.Populate`` writes ``data.Text`` into the bubble as it is; the game has no
translation for barks at all. The fix rewrites the first 56 bytes of that method (the text part)
in place, with the same size:

    before:  if ((bool)Text) { string text = data.Text; if (UseQuotes) text = data.Text ?? "";
                               Text.text = text; }
    after:   if (Text != null) { string t = data.Text;
                 if (t != null && LanguageManager.LocalizedStrings.TryGetValue(data.Text, out var s))
                     t = s.text;
                 Text.text = t; }

The build adds every bark text to ``LocalizedStrings`` with the English text as its identifier, so
the lookup finds it. ``UseQuotes`` only replaced null by "" (TextMeshPro shows both the same).
The ``(bool)`` check becomes a plain null check: the bubble was instantiated from its prefab just
before, so its text component is never a destroyed object. The local variable becomes a
``LocalizedString``: the method borrows the local signature of ``Translation.Get``, which has two
of them, and uses the variable nowhere else. In English the dictionary is empty, so the game shows
the English text as before. Tokens come from the original bytes; anything unexpected leaves the
bytes alone.
"""
from __future__ import annotations

import re
import struct

from .ilmeta import Assembly, Bad, MethodBody, branch_targets, instructions, u16, uses_local

BARK = ("Asuna.Dialogues", "Bark")
TRANSLATION = ("ANToolkit.Localization", "Translation")
LANGUAGE_MANAGER = ("ANToolkit.Localization", "LanguageManager")
SIZE = 0x38

_T = rb"(.{4})"
# Bark.Populate, IL_0000..IL_0037
_ORIGINAL = re.compile(
    rb"\x02\x7B" + _T + rb"\x28" + _T + rb"\x2C\x2B"           # if (!(bool)this.Text) goto 0x38
    rb"\x03\x7B" + _T + rb"\x0A"                              # text = data.Text
    rb"\x02\x7B" + _T + rb"\x2C\x10"                          # if (UseQuotes)
    rb"\x03\x7B\3\x25\x2D\x06\x26\x72" + _T + rb"\x0A"       #   text = data.Text ?? ""
    rb"\x02\x7B\1\x06\x6F" + _T + rb"\Z",                     # this.Text.text = text
    re.S)
# Translation.Get: LanguageManager.LocalizedStrings.TryGetValue(identifier, out v1) ... v1.text
_GET = re.compile(rb"\x7E" + _T + rb"\x02\x12\x01\x6F" + _T + rb"\x2C.\x07\x7B" + _T, re.S)


def _patched(tmp: bytes, text: bytes, strings: bytes, try_get: bytes, s_text: bytes, set_text: bytes) -> bytes:
    code = (b"\x02\x7B" + tmp                     # 00 push this.Text
            + b"\x25\x2C\x2B"                     # 06 if null goto 34 (pop, end)          [tmp]
            + b"\x03\x7B" + text                  # 09 push data.Text                       [tmp t]
            + b"\x25\x2C\x1B"                     # 0f if null goto 2d (set it as it is)
            + b"\x7E" + strings                   # 12 LanguageManager.LocalizedStrings
            + b"\x03\x7B" + text                  # 17 data.Text
            + b"\x12\x00"                         # 1d out local 0
            + b"\x6F" + try_get                   # 1f TryGetValue                          [tmp t ok]
            + b"\x2C\x07"                         # 24 if not found goto 2d
            + b"\x26\x06\x7B" + s_text            # 26 replace t by local0.text            [tmp s]
            + b"\x6F" + set_text                  # 2d this.Text.text = …                    []
            + b"\x2B\x04"                         # 32 goto 38
            + b"\x26"                             # 34 pop this.Text
            + b"\x00\x00\x00")                    # 35 nop
    assert len(code) == SIZE
    return code


def _rest_fits(data: bytes, populate: MethodBody) -> bool:
    """Whether the new code may replace the first SIZE bytes: enough stack (maxstack >= 5), no
    exception clauses, the rest of the method neither jumps into the replaced part nor uses local 0
    (which becomes a LocalizedString)."""
    flags = u16(data, populate.header)
    if u16(data, populate.header + 2) < 5 or flags & 0x08:      # MoreSects: exception clauses
        return False
    ins = instructions(data[populate.start:populate.end])
    if not any(off == SIZE for off, _op, _arg in ins):
        return False
    rest = [i for i in ins if i[0] >= SIZE]
    return all(t >= SIZE for t in branch_targets(rest)) and not uses_local(rest, 0)


def _two_same_class_locals(sig: bytes) -> bool:
    """LOCAL_SIG with exactly two locals of one class type: 07 02 12 <t> 12 <t>."""
    if len(sig) < 4 or sig[:3] != b"\x07\x02\x12":
        return False
    rest = sig[3:]
    n = 1 if rest[0] & 0x80 == 0 else 2 if rest[0] & 0xC0 == 0x80 else 4
    t = rest[:n]
    return len(rest) == 2 * n + 1 and rest[n] == 0x12 and rest[n + 1:] == t


def patch(data: bytes) -> tuple[bytes, str]:
    """Returns (new bytes, state): "patched", "already", "absent" (no Bark class) or "unknown".
    Only "patched" changes the bytes."""
    try:
        asm = Assembly(data)
        populate = asm.method(BARK, "Populate")
        if populate is None:
            return data, "absent"
        get = asm.method(TRANSLATION, "Get")
        if get is None or not populate.fat or not get.fat or populate.end - populate.start < SIZE:
            return data, "unknown"
        strings_tok = asm.field_token(LANGUAGE_MANAGER, "LocalizedStrings")
        found = list(_GET.finditer(data, get.start, get.end))
        if strings_tok is None or len(found) != 1:
            return data, "unknown"
        strings, try_get, s_text = found[0].groups()
        s_text_tok = struct.unpack("<I", s_text)[0]
        if (struct.unpack("<I", strings)[0] != strings_tok or try_get[3] not in (0x0A, 0x06)
                or s_text_tok >> 24 != 0x04 or not 0 < (s_text_tok & 0xFFFFFF) <= len(asm.fields)
                or asm.fields[(s_text_tok & 0xFFFFFF) - 1] != "text"):
            return data, "unknown"
        if not _two_same_class_locals(asm.local_sig(get.locals_token)):
            return data, "unknown"                 # (LocalizedString, LocalizedString)
        code = data[populate.start:populate.start + SIZE]
        m = _ORIGINAL.match(code)
        if m is None:
            tmp, text = code[2:6], code[11:15]
            set_text = code[0x2E:0x32]
            if (code == _patched(tmp, text, strings, try_get, s_text, set_text)
                    and populate.locals_token == get.locals_token):
                return data, "already"
            return data, "unknown"
        tmp, _op_implicit, text, _use_quotes, _empty, set_text = m.groups()
        if asm.local_sig(populate.locals_token) != b"\x07\x01\x0E":   # exactly one local: string
            return data, "unknown"
        if not _rest_fits(data, populate):
            return data, "unknown"
        new = _patched(tmp, text, strings, try_get, s_text, set_text)
        out = bytearray(data)
        out[populate.start:populate.start + SIZE] = new
        out[populate.locals_at:populate.locals_at + 4] = struct.pack("<I", get.locals_token)
        assert len(out) == len(data)
        return bytes(out), "patched"
    except (Bad, struct.error, IndexError):
        return data, "unknown"
