"""Dialogic 2 timelines (``.dtl``) and characters (``.dch``): the translation keys of their events,
with speaker and order for context. Keys look like ``Text/12db/text`` or ``Character/1706/name``."""
from __future__ import annotations

import re
from dataclasses import dataclass

_ID = re.compile(r"\s#id:([0-9a-fA-F]+)\s*$")
_SPEAKER = re.compile(r"^([^\s:\[\]#\"]+)(?:\s*\([^)]*\))?:\s")
_CHAR_ID = re.compile(r'&?"_translation_id"\s*:\s*"([^"]*)"')
_CHAR_NAME = re.compile(r'&?"display_name"\s*:\s*"((?:[^"\\]|\\.)*)"')


@dataclass(frozen=True)
class DialogicLine:
    timeline: str
    line: int              # 1-based line number in the timeline
    id: str
    event: str             # "Text" | "Choice"
    speaker: str
    keys: tuple[str, ...]


def parse_timeline(name: str, text: str) -> list[DialogicLine]:
    out: list[DialogicLine] = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _ID.search(" " + line)
        if not m:
            continue
        tid = m.group(1)
        if line.startswith("- ") or line == "-":
            out.append(DialogicLine(name, n, tid, "Choice", "",
                                    (f"Choice/{tid}/text", f"Choice/{tid}/disabled_text")))
            continue
        sm = _SPEAKER.match(line)
        out.append(DialogicLine(name, n, tid, "Text", sm.group(1) if sm else "", (f"Text/{tid}/text",)))
    return out


def character_keys(text: str) -> tuple[str, str] | None:
    """(translation id, display name) of a ``.dch`` character file, None without a translation id."""
    m = _CHAR_ID.search(text or "")
    if not m or not m.group(1):
        return None
    nm = _CHAR_NAME.search(text)
    name = nm.group(1).replace('\\"', '"') if nm else ""
    return m.group(1), name
