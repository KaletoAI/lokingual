"""Search & replace in translations (review window): plan the changes, check them, apply them.

Only finished translations (translated/reviewed) change; a change that would break the
placeholders of its source or leave the translation empty is skipped."""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Iterable

from .masking import placeholders_ok
from .memory import TranslationMemory

SKIP_PLACEHOLDERS = "placeholders would no longer match the source"
SKIP_EMPTY = "the translation would be empty"


@dataclass
class Change:
    source: str
    old: str
    new: str
    skip: str = ""                 # why the change is not applied ("" = applied)
    previous: dict | None = field(default=None, repr=False)   # the entry's "previous" before applying


def compile_pattern(find: str, *, regex: bool = False, case: bool = False, whole_word: bool = False) -> re.Pattern:
    """The search pattern; raises ValueError (with the regex error) for an invalid expression."""
    if not find:
        raise ValueError("nothing to search for")
    body = find if regex else re.escape(find)
    if whole_word:
        body = rf"(?<!\w)(?:{body})(?!\w)"
    try:
        return re.compile(body, 0 if case else re.IGNORECASE)
    except re.error as e:
        raise ValueError(f"invalid regular expression: {e}") from None


def replace_text(pattern: re.Pattern, text: str, replacement: str, regex: bool = False) -> str:
    """``text`` with every match replaced. With ``regex`` the replacement may use \\1 / \\g<name>;
    otherwise it is taken literally."""
    if regex:
        return pattern.sub(replacement, text)
    return pattern.sub(lambda _m: replacement, text)


def plan(rows: Iterable[tuple[str, str]], pattern: re.Pattern, replacement: str,
         regex: bool = False, plain_brackets: bool = False) -> list[Change]:
    """Changes for ``(source, translation)`` pairs whose translation matches ``pattern``
    (each source once). Raises ValueError for a bad group reference in a regex replacement."""
    out: list[Change] = []
    seen: set[str] = set()
    for source, dst in rows:
        if not dst or source in seen or not pattern.search(dst):
            continue
        seen.add(source)
        try:
            new = replace_text(pattern, dst, replacement, regex)
        except (re.error, IndexError) as e:
            raise ValueError(f"invalid replacement: {e}") from None
        if new == dst:
            continue
        skip = ""
        if not new.strip():
            skip = SKIP_EMPTY
        elif placeholders_ok(source, dst, plain_brackets) and not placeholders_ok(source, new, plain_brackets):
            skip = SKIP_PLACEHOLDERS
        out.append(Change(source, dst, new, skip))
    return out


def apply(memory: TranslationMemory, changes: Iterable[Change]) -> list[Change]:
    """Write the changes that are not skipped and whose translation is still the planned old text
    (status and model stay). Returns the applied changes; the caller saves the memory."""
    done: list[Change] = []
    for c in changes:
        if c.skip:
            continue
        e = memory.get(c.source)
        prev = copy.deepcopy(e.get("previous")) if e else None
        if memory.edit_dst(c.source, c.new, expected=c.old):
            c.previous = prev
            done.append(c)
    return done


def undo(memory: TranslationMemory, changes: Iterable[Change]) -> int:
    """Put back the old texts of applied ``changes`` where the translation is still the new text."""
    n = 0
    for c in changes:
        if memory.edit_dst(c.source, c.old, expected=c.new, previous=c.previous):
            n += 1
    return n
