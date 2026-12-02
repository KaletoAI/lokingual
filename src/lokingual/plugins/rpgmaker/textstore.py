"""Parser and string unescaper for RPG Maker ``TextStore.js`` plugins."""
from __future__ import annotations

import re

_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_HEX2_RE = re.compile(r"[0-9A-Fa-f]{2}")
_HEX4_RE = re.compile(r"[0-9A-Fa-f]{4}")
_HEX_BRACE_RE = re.compile(r"[0-9A-Fa-f]{1,6}")
_IF_LANG0_RE = re.compile(r"ConfigManager\.language\s*===\s*0")

_SIMPLE_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "b": "\b",
    "f": "\f",
    "v": "\v",
}


def js_unescape(raw: str) -> str:
    """Unescape the body of a JavaScript string literal (without surrounding quotes)."""
    if "\\" not in raw:
        return raw
    out: list[str] = []
    n = len(raw)
    i = 0
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            out.append("\\")
            i += 1
            break
        nxt = raw[i + 1]
        # Line continuation: backslash + line terminator
        if nxt == "\r":
            i += 3 if (i + 2 < n and raw[i + 2] == "\n") else 2
            continue
        if nxt in ("\n", "\u2028", "\u2029"):
            i += 2
            continue
        if nxt in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[nxt])
            i += 2
            continue
        if nxt == "0" and (i + 2 >= n or not raw[i + 2].isdigit()):
            out.append("\x00")
            i += 2
            continue
        if nxt == "x" and i + 4 <= n and _HEX2_RE.fullmatch(raw[i + 2 : i + 4]):
            out.append(chr(int(raw[i + 2 : i + 4], 16)))
            i += 4
            continue
        if nxt == "u":
            if i + 3 < n and raw[i + 2] == "{":
                end = raw.find("}", i + 3)
                if end != -1 and _HEX_BRACE_RE.fullmatch(raw[i + 3 : end]):
                    cp = int(raw[i + 3 : end], 16)
                    if 0 <= cp <= 0x10FFFF:
                        out.append("\ufffd" if 0xD800 <= cp <= 0xDFFF else chr(cp))
                        i = end + 1
                        continue
            elif i + 6 <= n and _HEX4_RE.fullmatch(raw[i + 2 : i + 6]):
                hi = int(raw[i + 2 : i + 6], 16)
                if (
                    0xD800 <= hi <= 0xDBFF
                    and i + 12 <= n
                    and raw[i + 6 : i + 8] == "\\u"
                    and _HEX4_RE.fullmatch(raw[i + 8 : i + 12])
                ):
                    lo = int(raw[i + 8 : i + 12], 16)
                    if 0xDC00 <= lo <= 0xDFFF:
                        cp = 0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)
                        out.append(chr(cp))
                        i += 12
                        continue
                out.append("\ufffd" if 0xD800 <= hi <= 0xDFFF else chr(hi))
                i += 6
                continue
        out.append(nxt)
        i += 2
    return "".join(out)


def _skip_ws_and_comments(text: str, pos: int, end: int) -> int:
    while pos < end:
        ch = text[pos]
        if ch in " \t\r\n\u2028\u2029":
            pos += 1
            continue
        if ch == "/" and pos + 1 < end:
            nxt = text[pos + 1]
            if nxt == "/":
                nl = text.find("\n", pos + 2, end)
                pos = end if nl == -1 else nl + 1
                continue
            if nxt == "*":
                close = text.find("*/", pos + 2, end)
                pos = end if close == -1 else close + 2
                continue
        break
    return pos


def _scan_string_literal(text: str, pos: int, end: int) -> tuple[str, int] | None:
    """Scan a ``'…'`` or ``"…"`` literal starting at ``pos``. Returns ``(raw_inner, next_pos)``."""
    if pos >= end or text[pos] not in ("'", '"'):
        return None
    quote = text[pos]
    i = pos + 1
    while i < end:
        ch = text[i]
        if ch == "\\":
            if i + 1 < end and text[i + 1] == "\r" and i + 2 < end and text[i + 2] == "\n":
                i += 3
            else:
                i += 2
            continue
        if ch == quote:
            return text[pos + 1 : i], i + 1
        if ch in ("\n", "\r"):
            # Unescaped newline inside single/double-quoted JS string -> invalid literal
            return None
        i += 1
    return None


def _find_matching_brace(text: str, open_pos: int, end: int) -> int | None:
    """Given ``text[open_pos] == '{'``, return the index of its matching ``'}'``."""
    depth = 1
    i = open_pos + 1
    while i < end:
        i = _skip_ws_and_comments(text, i, end)
        if i >= end:
            return None
        ch = text[i]
        if ch in ("'", '"'):
            lit = _scan_string_literal(text, i, end)
            if lit is None:
                return None
            i = lit[1]
            continue
        if ch == "`":
            # Skip template literal if present
            i += 1
            while i < end:
                if text[i] == "\\":
                    i += 2
                elif text[i] == "`":
                    i += 1
                    break
                else:
                    i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _parse_object_entries(text: str, open_pos: int, close_pos: int) -> dict[str, str]:
    entries: dict[str, str] = {}
    i = open_pos + 1
    while i < close_pos:
        i = _skip_ws_and_comments(text, i, close_pos)
        if i >= close_pos:
            break
        if text[i] in (",", ";"):
            i += 1
            continue
        # Property key: identifier or string literal
        if text[i] in ("'", '"'):
            key_lit = _scan_string_literal(text, i, close_pos)
            if key_lit is None:
                break
            key = js_unescape(key_lit[0])
            i = key_lit[1]
        else:
            m = _IDENT_RE.match(text, i, close_pos)
            if not m:
                i += 1
                continue
            key = m.group(0)
            i = m.end()

        i = _skip_ws_and_comments(text, i, close_pos)
        if i >= close_pos or text[i] != ":":
            continue
        i = _skip_ws_and_comments(text, i + 1, close_pos)
        if i >= close_pos:
            break

        val_lit = _scan_string_literal(text, i, close_pos)
        if val_lit is not None:
            val = js_unescape(val_lit[0]).replace("\x1b", "\\")
            entries[key] = val
            i = val_lit[1]
        else:
            # Skip non-string expression until next comma at object top level
            while i < close_pos and text[i] != ",":
                if text[i] == "{":
                    sub_end = _find_matching_brace(text, i, close_pos)
                    i = close_pos if sub_end is None else sub_end + 1
                elif text[i] in ("'", '"'):
                    sub_lit = _scan_string_literal(text, i, close_pos)
                    i = close_pos if sub_lit is None else sub_lit[1]
                else:
                    i += 1
    return entries


def _parse_branch_objects(branch: str) -> dict[str, dict[str, str]]:
    objects: dict[str, dict[str, str]] = {}
    end = len(branch)
    i = 0
    while i < end:
        i = _skip_ws_and_comments(branch, i, end)
        if i >= end:
            break
        if branch[i] in (";", ","):
            i += 1
            continue
        m = _IDENT_RE.match(branch, i, end)
        if not m:
            if branch[i] == "{":
                sub_end = _find_matching_brace(branch, i, end)
                i = end if sub_end is None else sub_end + 1
            elif branch[i] in ("'", '"'):
                lit = _scan_string_literal(branch, i, end)
                i = end if lit is None else lit[1]
            else:
                i += 1
            continue

        ident = m.group(0)
        i = m.end()
        if ident in ("var", "let", "const"):
            i = _skip_ws_and_comments(branch, i, end)
            m2 = _IDENT_RE.match(branch, i, end)
            if not m2:
                continue
            ident = m2.group(0)
            i = m2.end()
        elif ident == "window":
            i = _skip_ws_and_comments(branch, i, end)
            if i < end and branch[i] == ".":
                i = _skip_ws_and_comments(branch, i + 1, end)
                m2 = _IDENT_RE.match(branch, i, end)
                if not m2:
                    continue
                ident = m2.group(0)
                i = m2.end()

        i = _skip_ws_and_comments(branch, i, end)
        if i >= end or branch[i] != "=" or (i + 1 < end and branch[i + 1] == "="):
            continue
        i = _skip_ws_and_comments(branch, i + 1, end)
        if i >= end or branch[i] != "{":
            continue
        close_pos = _find_matching_brace(branch, i, end)
        if close_pos is None:
            break
        parsed = _parse_object_entries(branch, i, close_pos)
        if parsed:
            objects.setdefault(ident, {}).update(parsed)
        i = close_pos + 1
    return objects


def parse_textstore(raw: bytes | str | None) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]] | None:
    """Parse ``TextStore.js`` into ``(orig_objects, en_objects)``, or ``None`` if unrecognised.

    Each returned dict maps ``object_name -> {entry_key: unescaped_value_with_backslash_codes}``.
    """
    if not raw:
        return None
    text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, bytes) else raw
    m_if = _IF_LANG0_RE.search(text)
    if m_if is None:
        return None

    end = len(text)
    # Locate the opening '{' of the if (ConfigManager.language === 0 ...) block
    open_if = text.find("{", m_if.end())
    if open_if == -1:
        return None
    close_if = _find_matching_brace(text, open_if, end)
    if close_if is None:
        return None

    # Expect '}else{' (allowing optional whitespace/comments around 'else')
    pos = _skip_ws_and_comments(text, close_if + 1, end)
    m_else = _IDENT_RE.match(text, pos, end)
    if not m_else or m_else.group(0) != "else":
        return None
    pos = _skip_ws_and_comments(text, m_else.end(), end)
    if pos >= end or text[pos] != "{":
        return None
    open_else = pos
    close_else = _find_matching_brace(text, open_else, end)
    if close_else is None:
        return None

    orig_objects = _parse_branch_objects(text[open_if + 1 : close_if])
    if not orig_objects:
        return None
    en_objects = _parse_branch_objects(text[open_else + 1 : close_else])
    return orig_objects, en_objects
