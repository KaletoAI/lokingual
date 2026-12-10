"""A fix for a bug in ANToolkit games that hangs dialogues while any translation is active.

``DialogueHistory`` adds every chosen answer to the dialogue history. With a translation active it
looks the answer up as ``choice.Owner.Parent.Guid``, but choices the game adds at runtime with
``DialogueLine.AddChoice`` (vendors, repairs, PlayMaker actions) have no ``Owner``: the NullReferenceException aborts the selection and
the dialogue no longer goes on. The game's own translations have the same bug.

The fix rewrites the IL of that one method in place, with the same size, so no metadata changes:

    before:  if (LanguageManager.RequiresTranslation) { t = GetChoiceTranslation(choice.Owner.Parent.Guid, …);
                                                          text = IsNullOrEmpty(t) ? text : t; }
    after:   if (LanguageManager.RequiresTranslation && choice.Owner != null) {
                 t = GetChoiceTranslation(choice.Owner.Parent.Guid, …); if (!IsNullOrEmpty(t)) text = t; }

The English game runs exactly the code it ran before. The tokens are read
from the original bytes, and the pattern must match exactly once, so another build of the game is
left alone.
"""
from __future__ import annotations

import re

_TOK = rb"(.{4})"
# IL from "call RequiresTranslation" up to the store into the text local (offsets 0x07..0x41).
_ORIGINAL = re.compile(
    rb"\x28" + _TOK + rb"\x2C\x34"                       # call get_RequiresTranslation; brfalse.s +0x34
    rb"\x03\x7B" + _TOK + rb"\x7B" + _TOK + rb"\x7B" + _TOK +   # ldarg.1 ldfld Owner ldfld Parent ldfld Guid
    rb"\x03\x7B\2\x7B" + _TOK +                          # ldarg.1 ldfld Owner ldfld LineID
    rb"\x03\x7B" + _TOK +                                # ldarg.1 ldfld ChoiceID
    rb"\x28" + _TOK + rb"\x0C"                           # call GetChoiceTranslation; stloc.2
    rb"\x08\x28" + _TOK + rb"\x2C\x03\x06\x2B\x01\x08\x0A",  # ldloc.2 call IsNullOrEmpty; ternary; stloc.0
    re.S)
_SIZE = 59


def _patched(req: bytes, owner: bytes, parent: bytes, guid: bytes, line_id: bytes, choice_id: bytes,
             gct: bytes, is_null: bytes) -> bytes:
    code = (b"\x28" + req + b"\x2C\x34"                    # 07 if (!RequiresTranslation) goto 42
            + b"\x03\x7B" + owner + b"\x25\x2C\x2A"        # 0e push choice.Owner; if null goto 41
            + b"\x25\x7B" + parent + b"\x7B" + guid + b"\x0C"  # 17 loc2 = Owner.Parent.Guid   [owner]
            + b"\x7B" + line_id + b"\x0B"                    # 23 loc1 = Owner.LineID          []
            + b"\x08\x07\x03\x7B" + choice_id                # 29 (loc2, loc1, choice.ChoiceID)
            + b"\x28" + gct                                   # 31 t = GetChoiceTranslation(…)  [t]
            + b"\x25\x28" + is_null + b"\x2D\x03"            # 36 if (IsNullOrEmpty(t)) goto 41
            + b"\x0A\x2B\x01"                              # 3e text = t; goto 42
            + b"\x26")                                       # 41 pop the owner or t
    assert len(code) == _SIZE
    return code


def _patched_pattern() -> re.Pattern:
    t = rb"(.{4})"
    return re.compile(
        rb"\x28" + t + rb"\x2C\x34\x03\x7B" + t + rb"\x25\x2C\x2A\x25\x7B" + t + rb"\x7B" + t
        + rb"\x0C\x7B" + t + rb"\x0B\x08\x07\x03\x7B" + t + rb"\x28" + t + rb"\x25\x28" + t
        + rb"\x2D\x03\x0A\x2B\x01\x26", re.S)


def patch(data: bytes) -> tuple[bytes, str]:
    """Returns (new bytes, state): state is "patched", "already" or "unknown" (bytes unchanged)."""
    if len(_patched_pattern().findall(data)) == 1:
        return data, "already"
    found = [m for m in _ORIGINAL.finditer(data)]
    if len(found) != 1:
        return data, "unknown"
    m = found[0]
    _req, owner, parent, guid, line_id, choice_id, gct, is_null = m.groups()
    # field tokens (0x04) and method tokens (0x06 MethodDef / 0x0A MemberRef), little-endian
    if not all(t[3] == 0x04 for t in (owner, parent, guid, line_id, choice_id)):
        return data, "unknown"
    if not all(t[3] in (0x06, 0x0A) for t in (_req, gct, is_null)):
        return data, "unknown"
    new = _patched(_req, owner, parent, guid, line_id, choice_id, gct, is_null)
    assert len(new) == _SIZE == m.end() - m.start()
    return data[:m.start()] + new + data[m.end():], "patched"
