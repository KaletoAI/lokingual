"""Line breaks for translated RPG Maker messages, done by Lokingual itself.

A message plugin's ``<WordWrap>`` is not reliable: many plugins (e.g. the common helper that
calls ``SceneManager._scene._windowLayer.children[0].convertEscapeCharacters``) run the message
window's text conversion for their own arguments, and YEP_MessageCore then switches word wrap
off for the message that is being shown. So the deploy breaks the lines itself:

* the line width comes from the game's own messages (how long the original lines are), counted
  in visible characters (control codes take no room, an actor name its length, an icon 3,
  full-width characters 2);
* a translation whose lines all fit keeps its line breaks; otherwise the paragraph is re-flowed;
* a message with more lines than the window shows is split into several messages (RPG Maker
  would otherwise start a new page without waiting, and the first lines could not be read).
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from .codes import split_name_window

# \Letters, \Letters[...], \Letters<...> (YEP name box), \Letters[...]<...>, and the one-char codes
_ESC_RE = re.compile(r"\\(?:[A-Za-z]+(?:\[[^\]\r\n]*\])?(?:<[^<>\r\n]*>)?|[{}.|!<>^$\\])")
_CODE_NAME_RE = re.compile(r"\\([A-Za-z]+)(?:\[(\d+)\])?(<)?")
_COLOR_RE = re.compile(r"\\C\[(\d+)\]", re.IGNORECASE)
_PARAGRAPH_RE = re.compile(r"\n[ \t]*\n")

ICON_WIDTH = 3
NAME_WIDTH = 8              # \N[n] of an unknown actor, \P[n]
VALUE_WIDTH = 4             # \V[n]
DEFAULT_ROWS = 4
WIDTH_PERCENTILE = 0.98     # of the game's message line widths
MIN_LINES_FOR_WIDTH = 20    # fewer original lines: no reliable width, no wrapping


def _char_width(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _text_width(s: str) -> int:
    return sum(_char_width(ch) for ch in s)


def _code_width(code: str, names: dict[int, str] | None) -> int:
    if code == "\\\\":
        return 1
    m = _CODE_NAME_RE.match(code)
    if m is None or m.group(3):                  # one-char codes, name boxes \n<…>
        return 0
    letter, arg = m.group(1).upper(), m.group(2)
    if letter == "N" and arg is not None:
        name = (names or {}).get(int(arg))
        return _text_width(name) if name else NAME_WIDTH
    if letter == "P" and arg is not None:
        return NAME_WIDTH
    if letter == "V" and arg is not None:
        return VALUE_WIDTH
    if letter == "I" and arg is not None:
        return ICON_WIDTH
    if letter == "G" and arg is None:
        return 1
    return 0


def visible_width(raw: str, names: dict[int, str] | None = None) -> int:
    """Room a raw message line takes, in half-width characters."""
    width, pos = 0, 0
    for m in _ESC_RE.finditer(raw):
        width += _text_width(raw[pos:m.start()]) + _code_width(m.group(0), names)
        pos = m.end()
    return width + _text_width(raw[pos:])


def line_width(sources: Iterable[str], names: dict[int, str] | None = None) -> int | None:
    """The width to wrap at, from the lines of the game's original messages (None: too few)."""
    widths = sorted(visible_width(line.rstrip(), names) for text in sources if isinstance(text, str)
                    for line in text.replace("\r\n", "\n").split("\n") if line.strip())
    if len(widths) < MIN_LINES_FOR_WIDTH:
        return None
    return max(1, widths[min(len(widths) - 1, int(len(widths) * WIDTH_PERCENTILE))])


def _pieces(text: str) -> list[tuple[str, bool]]:
    """(piece, space before) – words, and single full-width characters (no spaces in CJK text)."""
    out: list[tuple[str, bool]] = []
    for word in text.split(" "):
        if not word:
            continue
        if not any(_char_width(ch) == 2 for ch in word):
            out.append((word, True))
            continue
        first, pending, pos = True, "", 0
        for m in list(_ESC_RE.finditer(word)) + [None]:
            end = m.start() if m else len(word)
            for ch in word[pos:end]:
                out.append((pending + ch, first))
                first, pending = False, ""
            if m:
                pending += m.group(0)
                pos = m.end()
        if pending:
            if out and not first:
                out[-1] = (out[-1][0] + pending, out[-1][1])
            else:
                out.append((pending, first))
    return out


def _reflow(text: str, width: int, names: dict[int, str] | None) -> list[str]:
    lines: list[str] = []
    line, used = "", 0
    for piece, space in _pieces(text):
        w = visible_width(piece, names)
        gap = 1 if (space and line) else 0
        if line and used + gap + w > width:
            lines.append(line)
            line, used = piece, w
        else:
            line += " " * gap + piece
            used += gap + w
    if line or not lines:
        lines.append(line)
    return lines


def wrap_lines(raw: str, width: int, names: dict[int, str] | None = None) -> list[str]:
    """Lines of a raw message that fit ``width``. Lines that already fit stay as they are; a
    paragraph with a too long line is re-flowed (blank lines between paragraphs stay)."""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if all(visible_width(ln, names) <= width for ln in lines):
        return lines
    out: list[str] = []
    for n, para in enumerate(_PARAGRAPH_RE.split(text)):
        if n:
            out.append("")
        plines = para.split("\n")
        if all(visible_width(ln, names) <= width for ln in plines):
            out.extend(plines)
        else:
            out.extend(_reflow(" ".join(ln.strip() for ln in plines if ln.strip()), width, names))
    return out


def pages(lines: list[str], rows: int) -> list[list[str]]:
    """``lines`` in messages of at most ``rows`` lines. A following message repeats the name box
    of the first and continues the text colour that was active at the split."""
    rows = max(1, rows)
    if len(lines) <= rows:
        return [lines]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    nw = split_name_window(lines[0]) if lines else None
    prefix = nw[0] if nw else ""
    out: list[list[str]] = []
    chunk: list[str] = []
    color = ""
    for ln in lines:
        if len(chunk) == rows:
            out.append(chunk)
            chunk = []
        if not chunk and out:
            if not ln.strip():
                continue                     # a new message does not start with an empty line
            ln = prefix + color + ln
        chunk.append(ln)
        for m in _COLOR_RE.finditer(ln):
            color = "" if m.group(1) == "0" else m.group(0)
    if chunk:
        out.append(chunk)
    return out
