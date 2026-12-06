"""Line breaks for translated RPG Maker messages, done by Lokingual itself.

A message plugin's ``<WordWrap>`` is not reliable: many plugins (e.g. the common helper that
calls ``SceneManager._scene._windowLayer.children[0].convertEscapeCharacters``) run the message
window's text conversion for their own arguments, and YEP_MessageCore then switches word wrap
off for the message that is being shown. So the deploy breaks the lines itself:

* the line width comes from the game's own messages (how long the original lines are), counted
  in visible characters (control codes take no room, an actor name its length, an icon 3,
  full-width characters 2); messages with a face have their own, smaller width;
* a translation whose lines all fit keeps its line breaks; a prose paragraph with a too long
  line is re-flowed, a structured one (list, speaker line, "Label:") only has its too long lines
  broken;
* a message with more lines than the window shows is split into several messages (RPG Maker
  would otherwise start a new page without waiting, and the first lines could not be read).
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from .codes import split_name_window

# YEP name box \n<…> \nc<…> \nr<…> \nl<…>, \Letters, \Letters[...], and the one-char codes
_ESC_RE = re.compile(r"\\(?:[Nn][CcRrLl]?<[^<>\r\n]*>|[A-Za-z]+(?:\[[^\]\r\n]*\])?|[{}.|!<>^$\\])")
_CODE_NAME_RE = re.compile(r"\\([A-Za-z]+)(?:\[(\d+)\])?(<)?")
_COLOR_RE = re.compile(r"(?<!\\)\\C\[(\d+)\]", re.IGNORECASE)
_PARAGRAPH_RE = re.compile(r"\n[ \t]*\n")
_WORDWRAP_RE = re.compile(r"<WordWrap>", re.IGNORECASE)
# a paragraph with such lines keeps its breaks: list items, a speaker line, "Label:" lines
_STRUCTURE_START_RE = re.compile(r"^\s*(?:[-–•*・●○■□◆◇★☆♪>]|\d+[.)]|[(（\[［「『【])")
_SPEAKER_LINE_RE = re.compile(r"^\s*[\[［【「『(（].{0,30}[\]］】」』)）]\s*$")
_LABEL_END_RE = re.compile(r"[:：]\s*$")
# characters a line must not start with (CJK line breaking rules, simplified)
_NO_LINE_START = set("。、，．,.!?！？」』）)〉》】］}ー…‥・：；:;々ゝゞァィゥェォッャュョヮヵヶぁぃぅぇぉっゃゅょゎ")

ICON_WIDTH = 3
NAME_WIDTH = 8              # \N[n] of an unknown actor, \P[n], YEP item/skill/class names
VALUE_WIDTH = 4             # \V[n]
DEFAULT_ROWS = 4
WIDTH_PERCENTILE = 0.98     # of the game's message line widths
MIN_LINES_FOR_WIDTH = 20    # fewer original lines: no reliable width, no wrapping
MIN_WIDTH = 16              # narrower: the measure is not plausible (game of short lines), no wrapping
FACE_PIXELS = 168           # RPG Maker's text indent next to a face (Window_Message.newLineX)
WINDOW_PADDING = 18
# YEP_MessageCore text codes: names (\ni[n] item, \nw weapon, \na armor, \ns skill, \nt state,
# \ne enemy, \nc class, \ac actor class, \an actor nickname, \pc / \pn party member class / nickname)
# and icon + name (\ii[n] \iw[n] \ia[n] \is[n] \it[n])
_NAME_CODES = frozenset({"NI", "NW", "NA", "NS", "NT", "NE", "NC", "AC", "AN", "PC", "PN"})
_ICON_NAME_CODES = frozenset({"II", "IW", "IA", "IS", "IT"})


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
    if arg is None:
        return 1 if letter == "G" else 0
    if letter == "N":
        name = (names or {}).get(int(arg))
        return _text_width(name) if name else NAME_WIDTH
    if letter == "P" or letter in _NAME_CODES:
        return NAME_WIDTH
    if letter in _ICON_NAME_CODES:
        return ICON_WIDTH + NAME_WIDTH
    if letter == "V":
        return VALUE_WIDTH
    if letter == "I":
        return ICON_WIDTH
    return 0


def visible_width(raw: str, names: dict[int, str] | None = None) -> int:
    """Room a raw message line takes, in half-width characters."""
    width, pos = 0, 0
    for m in _ESC_RE.finditer(raw):
        width += _text_width(raw[pos:m.start()]) + _code_width(m.group(0), names)
        pos = m.end()
    return width + _text_width(raw[pos:])


def line_width(sources: Iterable[str], names: dict[int, str] | None = None) -> int | None:
    """The width to wrap at, from the lines of the game's original messages (None: too few lines
    or an implausibly small width). Messages that wrap themselves (``<WordWrap>``) do not count."""
    widths = sorted(visible_width(line.rstrip(), names) for text in sources
                    if isinstance(text, str) and not _WORDWRAP_RE.search(text)
                    for line in text.replace("\r\n", "\n").split("\n") if line.strip())
    if len(widths) < MIN_LINES_FOR_WIDTH:
        return None
    width = widths[min(len(widths) - 1, int(len(widths) * WIDTH_PERCENTILE))]
    return width if width >= MIN_WIDTH else None


def face_width(width: int, screen_width: int) -> int:
    """``width`` (no face) minus the room the face takes on a ``screen_width`` pixel screen."""
    inner = max(FACE_PIXELS + 1, screen_width - 2 * WINDOW_PADDING)
    return max(1, int(width * (inner - FACE_PIXELS) / inner))


def _pieces(text: str) -> list[tuple[str, bool]]:
    """(piece, space before): words; in full-width text single characters (Latin runs stay
    whole, closing punctuation sticks to the character before it)."""
    out: list[tuple[str, bool]] = []
    for word in text.split(" "):
        if not word:
            continue
        if not any(_char_width(ch) == 2 for ch in word):
            out.append((word, True))
            continue
        first, start = True, len(out)
        pos, pending = 0, ""
        for m in list(_ESC_RE.finditer(word)) + [None]:
            end = m.start() if m else len(word)
            for ch in word[pos:end]:
                prev_latin = len(out) > start and _char_width(ch) == 1 and _char_width(out[-1][0][-1]) == 1 \
                    and not pending
                if len(out) > start and (ch in _NO_LINE_START or prev_latin):
                    out[-1] = (out[-1][0] + pending + ch, out[-1][1])
                else:
                    out.append((pending + ch, first))
                first, pending = False, ""
            if m:
                pending += m.group(0)
                pos = m.end()
        if pending:
            if len(out) > start:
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
        if line and w > 0 and used + gap + w > width:
            lines.append(line)
            line, used = piece, w
        else:                                    # codes without width (\| \^ \!) never break a line
            line += " " * gap + piece
            used += gap + w
    if line or not lines:
        lines.append(line)
    return lines


def _structured(lines: list[str]) -> bool:
    return (any(_STRUCTURE_START_RE.match(ln) for ln in lines[1:])
            or bool(lines and _SPEAKER_LINE_RE.match(lines[0]))
            or any(_LABEL_END_RE.search(ln) for ln in lines[:-1]))


def wrap_lines(raw: str, width: int, names: dict[int, str] | None = None) -> list[str]:
    """Lines of a raw message that fit ``width``. Lines that already fit stay as they are; a prose
    paragraph with a too long line is re-flowed, in a structured paragraph only the too long
    lines are broken. A leading YEP name box stays whole on the first line; a message with its
    own ``<WordWrap>`` is left to the game."""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    if _WORDWRAP_RE.search(text):
        return text.split("\n")
    nw = split_name_window(text)
    prefix, text = (nw[0], nw[2]) if nw else ("", text)
    lines = text.split("\n")
    if not all(visible_width(ln, names) <= width for ln in lines):
        lines = []
        for n, para in enumerate(_PARAGRAPH_RE.split(text)):
            if n:
                lines.append("")
            plines = para.split("\n")
            if all(visible_width(ln, names) <= width for ln in plines):
                lines.extend(plines)
            elif _structured(plines):
                for ln in plines:
                    if visible_width(ln, names) <= width:
                        lines.append(ln)
                    else:
                        indent = ln[:len(ln) - len(ln.lstrip(" "))]
                        broken = _reflow(ln.strip(), max(1, width - visible_width(indent)), names)
                        lines.extend([indent + broken[0]] + broken[1:])
            else:
                lines.extend(_reflow(" ".join(ln.strip() for ln in plines if ln.strip()), width, names))
    if prefix:
        lines[0] = prefix + lines[0]
    return lines


def _active_color(line: str, color: str) -> str:
    nw = split_name_window(line)
    body = nw[2] if nw else line                 # a colour inside the name box is the box's own
    for m in _COLOR_RE.finditer(body):
        color = "" if m.group(1) == "0" else m.group(0)
    return color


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
            chunk.append(prefix + color + ln)
        else:
            chunk.append(ln)
        color = _active_color(ln, color)
    if chunk:
        out.append(chunk)
    return out
