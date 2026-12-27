"""Control-code encoding and decoding for RPG Maker MV/MZ texts.

RPG Maker control codes (``\\C[2]``, ``\\.``, ``\\^``, ``\\{``, ``\\n<Name>``, …) are
converted into ``{…}`` placeholders so Lokingual's translator and placeholder
validator preserve them intact, with ``decode(encode(s)) == s`` for every string.
"""
from __future__ import annotations

import re

from ...core.units import is_translatable as _core_is_translatable

_ENCODE_RE = re.compile(
    r"\\([A-Za-z]+(?:\[[^\[\]{}\r\n]*\])?)"   # \Letters or \Letters[...]
    r"|\\([.|!><^$\\])"                       # \. \| \! \> \< \^ \$ \\
    r"|\\([{}])"                              # \{ \}
    r"|([{}])"                                # literal { }
)

_CODE_TOKEN_RE = re.compile(r"[A-Za-z]+(?:\[[^\[\]{}\r\n]*\])?")
_SINGLE_ESCAPES = frozenset(".|!><^$\\")
_SPECIAL_DECODE = {
    "+": r"\{",
    "-": r"\}",
    "(": "{",
    ")": "}",
}
_DECODE_RE = re.compile(r"\{([^{}]+)\}")
# Script code some games keep in text fields (e.g. an actor profile evaluated by a plugin):
# references to engine globals, or a whole text that is a single function call whose callee
# or arguments look like JavaScript rather than parenthesised game text like "Potion(Large)".
_ENGINE_GLOBAL_RE = re.compile(r"\$(?:game|data)[A-Z]\w*")
_CALL_HEAD_RE = re.compile(r"^\s*([A-Za-z_$][\w$.]*)\(")
_CALL_TAIL_RE = re.compile(r"\)\s*;?\s*$")
_PLAIN_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$|^0[xX][0-9A-Fa-f]+$")
_DOT_IDENT_RE = re.compile(r"\.[A-Za-z_$]\w*")


def _encode_match(m: re.Match[str]) -> str:
    if m.group(1) is not None:
        return "{" + m.group(1) + "}"
    if m.group(2) is not None:
        return "{" + m.group(2) + "}"
    if m.group(3) is not None:
        return "{+}" if m.group(3) == "{" else "{-}"
    return "{(}" if m.group(4) == "{" else "{)}"


def encode(text: str) -> str:
    """Encode RPG Maker control codes and literal braces into ``{…}`` tokens."""
    if not text:
        return text
    return _ENCODE_RE.sub(_encode_match, text)


def _is_valid_token(tok: str) -> bool:
    return tok in _SPECIAL_DECODE or tok in _SINGLE_ESCAPES or _CODE_TOKEN_RE.fullmatch(tok) is not None


def _decode_match(m: re.Match[str]) -> str:
    tok = m.group(1)
    if tok in _SPECIAL_DECODE:
        return _SPECIAL_DECODE[tok]
    if tok in _SINGLE_ESCAPES or _CODE_TOKEN_RE.fullmatch(tok) is not None:
        return "\\" + tok
    return m.group(0)


def decode(text: str) -> str:
    """Inverse of :func:`encode` (only touches valid ``{…}`` tokens without inner braces)."""
    if not text or "{" not in text:
        return text
    return _DECODE_RE.sub(_decode_match, text)


# Conditions inside a choice text (MPP_ChoiceEX): "Greet herif(s[12]&&!s[13])" hides, "en(…)"
# disables the choice. The game evaluates them, so a translated "wenn(…)" would break the choice.
_CONDITION_RE = re.compile(r"\s*(?:if|en)(\((?:[^()]|\([^()]*\))*\))")
_CONDITION_VAR_RE = re.compile(r"(?<!\w)[sv]\s*\[")
_TRANSLATED_IF = r"(?:\s*,)?\s*\b(?:wenn|falls|if|en|si|se|als|om|jeśli|если|eğer)\s*"


def split_conditions(text: str) -> tuple[str, str]:
    """``(text without its choice conditions, the conditions as written)``. The plugin removes them
    wherever they stand, so they can be appended to the translation."""
    found: list[str] = []

    def rep(m: re.Match[str]) -> str:
        if _CONDITION_VAR_RE.search(m.group(1)) is None:
            return m.group(0)
        found.append(m.group(0))
        return ""

    return _CONDITION_RE.sub(rep, text), "".join(found)


def strip_translated_conditions(text: str, conditions: str) -> str | None:
    """``text`` (a translation made with the conditions in it) without them, also when their "if"
    was translated; None when they cannot be found."""
    for m in _CONDITION_RE.finditer(conditions):
        new, n = re.subn(r"\s*" + re.escape(m.group(0).strip()), "", text, count=1)
        if not n:
            new, n = re.subn(_TRANSLATED_IF + re.escape(m.group(1)), "", text, count=1)
        if not n:
            return None
        text = new
    return text


# "\\n" typed as a line break inside a text ("Hello.\\nFarmers\\nsay …"): the engine reads
# "\\nFarmers" as one unknown code and swallows the word. A capital after the "n" gives it away; a
# lower-case word ("\\nsay") could be a plugin's code and only counts next to such a one.
_TYPED_BREAK_RE = re.compile(r"(?<!\\)\\n(?=[A-Z][A-Za-z]*(?![A-Za-z\[<]))")
_TYPED_BREAK_ANY_RE = re.compile(r"(?<!\\)\\n(?=[A-Za-z]+(?![A-Za-z\[<]))")


def fix_typed_breaks(text: str, sep: str = "\n") -> str:
    """Replace line breaks typed as ``\\n`` directly before a word with ``sep``."""
    return _TYPED_BREAK_ANY_RE.sub(lambda _m: sep, text) if _TYPED_BREAK_RE.search(text) else text


def is_translatable(source: str) -> bool:
    """Check whether an ``encode()``d RPG Maker string contains translatable natural language.

    Tokens like ``{C[2]}`` contain ``[2]`` inside ``{…}``, which ``core.units.is_translatable``
    would split via ``_TAG`` before ``_PLACEHOLDER``. Normalising encoded tokens to ``{0}``
    lets ``core.units.is_translatable`` evaluate the surrounding text accurately.
    """
    if not source:
        return False
    normalised = _DECODE_RE.sub(lambda m: "{0}" if _is_valid_token(m.group(1)) else m.group(0), source)
    return _core_is_translatable(normalised)


# Name-window codes (YEP_MessageCore): \n<Name>, \nc<Name>, \nr<Name>, \nl<Name>;
# optional \X[n] color/control codes may surround the tag, and the name itself may contain codes.
_BOX_CODE_PAT = r"\\(?![NnVvPpIi]\[)[A-Za-z]+\[\d+\]"
_NAMEBOX_INNER_PAT = rf"\\n[crl]?(?:{_BOX_CODE_PAT})*<([^<>\r\n]*)>"
_NAMEBOX_RE = re.compile(_NAMEBOX_INNER_PAT, re.IGNORECASE)
_SPLIT_NAMEBOX_RE = re.compile(
    rf"^(?:{_BOX_CODE_PAT})*{_NAMEBOX_INNER_PAT}(?:{_BOX_CODE_PAT})*",
    re.IGNORECASE,
)
_STRIP_CODE_RE = re.compile(
    r"\\[A-Za-z]+(?:\[[^\[\]\r\n]*\])?"     # \Letters or \Letters[...]
    r"|\\[.|!><^${}\\]"                     # \. \| \! \> \< \^ \$ \{ \} \\
)
_WS_RE = re.compile(r"\s+")


def _strip_codes(text: str) -> str:
    return _WS_RE.sub(" ", _STRIP_CODE_RE.sub("", text)).strip()


# Inside a name: a code written with an escaped backslash (``\\c[30]``, the game shows it literally)
# counts as one code, so it does not leave ``c[30]`` behind in the plain name.
_NAME_CODE_RE = re.compile(r"\\\\[A-Za-z]+\[\d+\]|" + _STRIP_CODE_RE.pattern)


def _plain_name(content: str) -> str:
    return _NAME_CODE_RE.sub("", content).strip()


def split_name_window(raw: str) -> tuple[str, str, str] | None:
    """Split a leading YEP name-window prefix into ``(prefix_raw, name_plain, rest_raw)``, or ``None``."""
    if not isinstance(raw, str) or not raw:
        return None
    m = _SPLIT_NAMEBOX_RE.match(raw)
    if m is None:
        return None
    return m.group(0), _plain_name(m.group(1)), raw[m.end() :]


def find_name_window_speaker(raw: str) -> str | None:
    """Return ``name_plain`` of the first name-window code in ``raw``, or ``None`` if none exists."""
    if not isinstance(raw, str) or not raw:
        return None
    m = _NAMEBOX_RE.search(raw)
    if m is None:
        return None
    return _plain_name(m.group(1))


def render_name_window(prefix_raw: str, name_plain: str, new_name: str) -> str:
    """Replace ``name_plain`` with ``new_name`` inside ``<…>`` of ``prefix_raw``, keeping codes intact.

    Returns ``prefix_raw`` unchanged when ``name_plain`` is empty or split across multiple segments by codes.
    """
    if not isinstance(prefix_raw, str) or not prefix_raw or not name_plain or new_name == name_plain:
        return prefix_raw
    m = _SPLIT_NAMEBOX_RE.fullmatch(prefix_raw) or _NAMEBOX_RE.search(prefix_raw)
    if m is None:
        return prefix_raw
    inner = m.group(1)
    parts: list[tuple[bool, str]] = []
    pos = 0
    for cm in _NAME_CODE_RE.finditer(inner):
        if cm.start() > pos:
            parts.append((False, inner[pos : cm.start()]))
        parts.append((True, cm.group(0)))
        pos = cm.end()
    if pos < len(inner):
        parts.append((False, inner[pos:]))

    text_indices = [idx for idx, (is_code, seg) in enumerate(parts) if not is_code and seg.strip()]
    if len(text_indices) != 1:
        return prefix_raw
    target_idx = text_indices[0]
    seg = parts[target_idx][1]
    if seg.strip() != name_plain:
        return prefix_raw
    sub_pos = seg.find(name_plain)
    if sub_pos < 0:
        return prefix_raw
    parts[target_idx] = (False, seg[:sub_pos] + new_name + seg[sub_pos + len(name_plain) :])
    new_inner = "".join(piece for _, piece in parts)
    return prefix_raw[: m.start(1)] + new_inner + prefix_raw[m.end(1) :]


def plain_text(raw: str, limit: int = 160, *, speaker: str = "") -> tuple[str, str]:
    """Return ``(speaker, text)`` of a raw RPG Maker text without control codes.

    The speaker comes from the first name-window code (``\\n<…>``, ``\\nc<…>``, ``\\nr<…>``);
    if there is none, the optional ``speaker`` fallback (e.g. MZ's speaker name) is used.
    ``text`` is shortened with ``…`` so that ``speaker + ": " + text`` (or ``text`` alone)
    has at most ``limit`` characters.
    """
    if not isinstance(raw, str):
        raw = ""
    m = _NAMEBOX_RE.search(raw)
    spk = _strip_codes(m.group(1)) if m else ""
    if not spk and not m:
        spk = _strip_codes(speaker or "")
    text = _strip_codes(_NAMEBOX_RE.sub(" ", raw))
    if not text:
        return spk, ""
    limit = max(1, int(limit))
    prefix = f"{spk}: " if spk else ""
    if len(prefix) + 1 >= limit:
        spk, prefix = "", ""
    avail = limit - len(prefix)
    if len(text) > avail:
        text = text[: max(0, avail - 1)].rstrip() + "…"
    return spk, text


def context_line(raw: str, limit: int = 160, *, speaker: str = "") -> str:
    """``"Speaker: text"`` (or just ``text``) as plain text, at most ``limit`` characters;
    empty when no text remains after removing control codes."""
    spk, text = plain_text(raw, limit, speaker=speaker)
    if not text:
        return ""
    return f"{spk}: {text}" if spk else text


def _split_whole_call(text: str) -> tuple[str, str] | None:
    mh = _CALL_HEAD_RE.match(text)
    mt = _CALL_TAIL_RE.search(text)
    if mh is None or mt is None:
        return None
    open_idx = mh.end() - 1
    close_idx = mt.start()
    if close_idx <= open_idx:
        return None
    depth = 0
    i = open_idx
    quote = ""
    while i <= close_idx:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"', "`"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and i < close_idx:
                return None
            if depth < 0:
                return None
        i += 1
    if quote or depth != 0:
        return None
    return mh.group(1), text[open_idx + 1 : close_idx]


def _callee_looks_like_code(callee: str) -> bool:
    if any(ch in callee for ch in (".", "$", "_")):
        return True
    return callee[0].islower() and any(ch.isupper() for ch in callee[1:])


def _args_look_like_code(args: str) -> bool:
    a = args.strip()
    if not a:
        return True
    if any(ch in a for ch in ('"', "'", "`", "$", "=", "[")):
        return True
    if _DOT_IDENT_RE.search(a) or _PLAIN_NUM_RE.fullmatch(a):
        return True
    if "," in a:
        parts = [p.strip() for p in a.split(",")]
        if any(_PLAIN_NUM_RE.fullmatch(p) for p in parts):
            return True
    return False


def looks_like_script(text: str) -> bool:
    """True for JavaScript the game evaluates rather than shows (``$gameSwitches.value(3)``,
    ``hide_choice(3, "...")``); translating it would break the game."""
    if not text:
        return False
    if _ENGINE_GLOBAL_RE.search(text) is not None:
        return True
    call = _split_whole_call(text)
    if call is None:
        return False
    callee, args = call
    return _callee_looks_like_code(callee) or _args_look_like_code(args)


_WORDWRAP_TAG_RE = re.compile(r"<WordWrap>", re.IGNORECASE)
_LEADING_NL_RE = re.compile(r"^(?:[ \t]*\n)+[ \t]*")
_TRAILING_NL_RE = re.compile(r"[ \t]*(?:\n[ \t]*)+$")
_BLANK_LINES_RE = re.compile(r"[ \t]*\n(?:[ \t]*\n)+[ \t]*")
_SINGLE_NL_RE = re.compile(r"[ \t]*\n[ \t]*")


def wrap_message(text: str) -> str:
    """Prepare a decoded RPG Maker message for ``<WordWrap>`` (YEP / VisuMZ MessageCore)."""
    if not text or _WORDWRAP_TAG_RE.search(text):
        return text
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    s = _LEADING_NL_RE.sub("", s)
    s = _TRAILING_NL_RE.sub("", s)
    if not s:
        return ""
    s = _BLANK_LINES_RE.sub("<br><br>", s)
    s = _SINGLE_NL_RE.sub(" ", s)
    return f"{s}<WordWrap>"

