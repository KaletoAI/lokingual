"""Placeholder handling: shorten before sending, restore afterwards, validate."""
from __future__ import annotations

import re
from collections import Counter

PLACEHOLDER = re.compile(r"\[[^\[\]\s]+\]|\{[^{}]+\}|\\n|</?(?:color(?:=[^>]*)?|b|i|size(?:=[^>]*)?)>")
_LONG_PREFIX = re.compile(r"\[([A-Z][A-Z0-9]{2,})_")
_SHORT_PREFIX = re.compile(r"\[([A-Z])_")
_CURLY_SHORT_PREFIX = re.compile(r"\{([A-Z])_")
_UNMASK_PREFIX = re.compile(r"([\[{])([A-Z])_")


class _InverseMap(dict):
    """Inverse prefix map remembering any ``{X_`` prefixes already present in the source."""
    curly: frozenset[str] = frozenset()


def mask(text: str) -> tuple[str, dict[str, str]]:
    """``[INITIATOR_nameDef]`` -> ``[A_nameDef]``. Returns masked text and inverse map."""
    mapping: dict[str, str] = {}

    def rep(m: re.Match) -> str:
        pre = m.group(1)
        if pre not in mapping and len(mapping) < 26:
            mapping[pre] = chr(ord("A") + len(mapping))
        return "[" + mapping.get(pre, pre) + "_"

    if _SHORT_PREFIX.search(text):          # text already uses one-letter prefixes – leave it alone
        return text, {}
    masked = _LONG_PREFIX.sub(rep, text)
    inv = _InverseMap({v: k for k, v in mapping.items()})
    curly = frozenset(_CURLY_SHORT_PREFIX.findall(text))
    if curly:
        inv.curly = curly
    return masked, inv


def unmask(text: str, inverse: dict[str, str], source: str = "") -> str:
    if not inverse:
        return text
    kept = getattr(inverse, "curly", frozenset())
    if source:
        kept = kept | frozenset(_CURLY_SHORT_PREFIX.findall(source))

    def rep(m: re.Match) -> str:
        br, ch = m.group(1), m.group(2)
        if br == "{" and ch in kept:
            return m.group(0)
        return br + inverse.get(ch, ch) + "_"

    return _UNMASK_PREFIX.sub(rep, text)


def placeholders(text: str) -> set[str]:
    # gender switches like {PAWN_gender ? er : sie} may be added by the translator
    return {p for p in PLACEHOLDER.findall(text) if "?" not in p}


# pronoun-like pawn symbols (RimWorld GrammarUtility); names/labels are deliberately not included
PRONOUN_SYMBOLS = frozenset({"pronoun", "subjective", "objective", "possessive", "possessivePronoun",
                             "objectivePronoun", "objectivePossessive", "reflexive", "possessiveHers",
                             "possessiveHis"})
NAME_SYMBOLS = frozenset({"nameDef", "nameShort", "nameFull", "nameShortPossessive", "nameDefPossessive",
                          "nameFullPossessive", "nameIndef", "label", "labelShort", "definite", "indefinite"})
_GENDER_SWITCH = re.compile(r"[{\[]([A-Z][A-Z0-9]*)_gender\s*\?")
_GENDER_SWITCH_TOKEN = re.compile(
    r"\{([A-Z][A-Z0-9]*)_gender\s*\?[^{}]*\}|\[([A-Z][A-Z0-9]*)_gender\s*\?[^\[\]]*\]"
    r"|[{\[]([A-Z][A-Z0-9]*)_gender\s*\?"
)
_PAWN_SYMBOL = re.compile(r"^([\[{])([A-Z][A-Z0-9]*)_(\w+)[\]}]$")
PLACEHOLDER_REASON_MAX = 5
# symbols RimWorld defines for every pawn (GrammarUtility.RulesForPawn / NamedArgument)
PAWN_SYMBOLS = frozenset("""
    nameFull nameFullDef nameShort nameShortDef nameDef nameIndef name label labelShort labelDef labelIndef
    definite indefinite pronoun possessive objective subjective reflexive objectivePossessive possessivePronoun
    objectivePronoun nameShortPossessive nameDefPossessive nameFullPossessive
    kind kindDef kindIndef kindPlural kindPluralDef kindPluralIndef kindBase kindBaseDef kindBaseIndef
    kindBasePlural kindBasePluralDef kindBasePluralIndef
    factionName factionPawnSingular factionPawnSingularDef factionPawnSingularIndef
    factionPawnsPlural factionPawnsPluralDef factionPawnsPluralIndef factionRoyalFavorLabel
    title titleDef titleIndef bestRoyalTitle bestRoyalTitleDef bestRoyalTitleIndef
    royalTitleInCurrentFaction royalTitleInCurrentFactionDef royalTitleInCurrentFactionIndef
    age chronologicalAge relationInfo humanlike gender
""".split())


def _pawn_symbol(placeholder: str) -> tuple[str, str, str] | None:
    """``[RECIPIENT_nameDef]`` -> ("[", "RECIPIENT", "nameDef"); None for anything else."""
    m = _PAWN_SYMBOL.match(placeholder)
    if not m or (m.group(1) == "[") != placeholder.endswith("]"):
        return None
    return m.group(1), m.group(2), m.group(3)


_BRACKET_GROUP = re.compile(r"\[[^\[\]]+\]")
_BRACKET_WORD = re.compile(r"\[[^\W\d_]+\]")


def _neutral_brackets(source: str, translation: str) -> tuple[str, str]:
    """For games whose ``[Word]`` is plain text ("Old Spear [Fire]"): both texts with these
    groups in round brackets, so the word may be translated. Groups with digits, "_" etc. stay
    protected, and nothing changes when the number of groups differs (one was lost or added)."""
    groups = _BRACKET_GROUP.findall(source)
    words = {g for g in groups if _BRACKET_WORD.fullmatch(g)}
    if not words or len(groups) != len(_BRACKET_GROUP.findall(translation)):
        return source, translation
    fixed = set(groups) - words

    def rep(m: re.Match) -> str:
        return m.group(0) if m.group(0) in fixed else f"({m.group(0)[1:-1]})"

    return _BRACKET_GROUP.sub(rep, source), _BRACKET_GROUP.sub(rep, translation)


def placeholders_ok(source: str, translation: str, plain_brackets: bool = False) -> bool:
    """Every placeholder of the source must be kept. Extra placeholders in the translation are
    only allowed when they are pawn symbols of a pawn that occurs in the source, written with the
    same brackets as that pawn there (``[..]`` in rule strings, ``{..}`` in keyed strings) and with
    a symbol RimWorld knows, e.g. source ``[RECIPIENT_nameDef]`` -> ``[RECIPIENT_pronoun]`` /
    ``[RECIPIENT_possessive]`` (German grammar often needs a pronoun where English has none).
    ``plain_brackets``: ``[Word]`` is ordinary text in this game (see :func:`_neutral_brackets`)."""
    if plain_brackets:
        source, translation = _neutral_brackets(source, translation)
    src, dst = placeholders(source), placeholders(translation)
    src_syms = [s for s in map(_pawn_symbol, src) if s]
    src_switches = [(m.group(0)[0], m.group(1)) for m in _GENDER_SWITCH.finditer(source)]
    src_sym_pawns = {s[1] for s in src_syms}
    src_pawns = src_sym_pawns | {p for _, p in src_switches}
    switched = {m.group(1) for m in _GENDER_SWITCH.finditer(translation)}
    if not switched <= src_pawns:
        return False                       # gender switch of a pawn the source does not mention
    dst_syms = [s for s in map(_pawn_symbol, dst) if s]
    only_switched = {p for _, p in src_switches} - src_sym_pawns
    if only_switched and not only_switched <= (switched | {s[1] for s in dst_syms}):
        return False                       # gender-switch-only source pawn dropped in translation
    missing = src - dst
    if missing:
        # German needs inflected pronouns ("ihre Brüste"), which RimWorld's uninflected
        # {X_possessive} cannot give: a gender switch {X_gender ? seine : ihre} of the same
        # pawn may replace that pawn's pronoun symbols – never its name symbols.
        # A pawn's name symbol may also be swapped for another name symbol of the same pawn
        # (the English source often misuses {X_nameShortPossessive} as a subject; German needs
        # "von {X_nameShort}"), and a pronoun for any other reference to the same pawn.
        names_of = {(b, pawn) for b, pawn, sym in dst_syms if sym in NAME_SYMBOLS}
        refs_of = {(b, pawn) for b, pawn, _ in dst_syms}
        for ph in missing:
            sym = _pawn_symbol(ph)
            if sym is None:
                return False
            key = (sym[0], sym[1])
            if sym[2] in NAME_SYMBOLS:
                if key not in names_of:
                    return False
            elif sym[2] in PRONOUN_SYMBOLS:
                if key not in refs_of and sym[1] not in switched:
                    return False
            else:
                return False
    pawns = {(p[0], p[1]) for p in src_syms} | set(src_switches)          # (bracket, pawn)
    used = {p[2] for p in src_syms}
    for extra in dst - src:
        sym = _pawn_symbol(extra)
        if sym is None or (sym[0], sym[1]) not in pawns:
            return False
        if sym[2] not in PAWN_SYMBOLS and sym[2] not in used:
            return False
    return True


def _ordered_placeholders(text: str) -> list[str]:
    return list(dict.fromkeys(p for p in PLACEHOLDER.findall(text) if "?" not in p))


def _switch_tokens_for(text: str, wanted_pawns: set[str]) -> list[str]:
    out: list[str] = []
    for m in _GENDER_SWITCH_TOKEN.finditer(text):
        pawn = m.group(1) or m.group(2) or m.group(3)
        tok = m.group(0)
        if pawn in wanted_pawns and tok not in out:
            out.append(tok)
    return out


# Some mods replace their {PAWN_x} tokens themselves with plain string replacement instead of
# RimWorld's grammar resolver: there a gender switch or a pawn symbol the mod does not know
# stays in the game as written.
LITERAL_SWITCH_REASON = "gender switch the game cannot resolve here"
LITERAL_UNKNOWN_REASON = "placeholder the game does not replace here"
LITERAL_REASONS = (LITERAL_SWITCH_REASON, LITERAL_UNKNOWN_REASON)
_LITERAL_TOKEN = re.compile(r"\{[A-Z][A-Z0-9]*_[A-Za-z]+\}")


def literal_tokens(data: bytes) -> set[str]:
    """``{PAWN_symbol}`` tokens written as string constants in a .NET assembly (UTF-16 user
    strings): a mod that has them replaces these tokens itself."""
    found: set[str] = set()
    for off in (0, 1):
        found |= set(_LITERAL_TOKEN.findall(data[off:].decode("utf-16-le", errors="ignore")))
    return found


def literal_spec(tokens: set[str], source: str) -> str | None:
    """For a ``source`` whose pawn tokens a mod replaces literally (``tokens``, see
    :func:`literal_tokens`): the extra tokens a translation may use (name and pronoun symbols of
    the same pawns that the mod knows, space separated, maybe ""). None when the source has no
    pawn token of a pawn the mod handles."""
    pawns = {s[1] for s in map(_pawn_symbol, placeholders(source)) if s and s[0] == "{"}
    known = {s[1] for s in map(_pawn_symbol, tokens) if s}
    if not pawns & known:
        return None
    allowed = sorted(t for t in tokens if (s := _pawn_symbol(t)) and s[1] in pawns
                     and s[2] in NAME_SYMBOLS | PRONOUN_SYMBOLS)
    return " ".join(allowed)


def has_gender_switch(text: str) -> bool:
    return bool(_GENDER_SWITCH.search(text))


def literal_problem(source: str, translation: str, allowed: str) -> str:
    """Reason why ``translation`` will not work in a mod that replaces tokens literally, or "":
    no gender switches; pawn tokens only those of the source or in ``allowed``."""
    for m in _GENDER_SWITCH_TOKEN.finditer(translation):
        if m.group(0) not in source:                   # a switch the source has itself is the mod's own
            return f"{LITERAL_SWITCH_REASON}: {m.group(0)[:40]}"
    ok = placeholders(source) | set(allowed.split())
    # judged: tokens of the pawns the mod handles (those in ``allowed``) – others are not its business
    pawns = {s[1] for s in map(_pawn_symbol, allowed.split()) if s}
    extra = [p for p in _ordered_placeholders(translation)
             if p not in ok and (s := _pawn_symbol(p)) and (s[1] in pawns or not pawns)]
    if extra:
        return f"{LITERAL_UNKNOWN_REASON}: " + ", ".join(extra[:PLACEHOLDER_REASON_MAX])
    return ""


def placeholder_problem(source: str, translation: str, plain_brackets: bool = False) -> str:
    """Short user-facing reason when placeholders in ``translation`` do not match ``source``,
    or ``""`` when acceptable (same rules as :func:`placeholders_ok`)."""
    if plain_brackets:
        source, translation = _neutral_brackets(source, translation)
    src_list = _ordered_placeholders(source)
    dst_list = _ordered_placeholders(translation)
    src, dst = set(src_list), set(dst_list)
    src_syms = [s for s in map(_pawn_symbol, src) if s]
    src_switches = [(m.group(0)[0], m.group(1)) for m in _GENDER_SWITCH.finditer(source)]
    src_sym_pawns = {s[1] for s in src_syms}
    src_pawns = src_sym_pawns | {p for _, p in src_switches}
    switched = {m.group(1) for m in _GENDER_SWITCH.finditer(translation)}
    dst_syms = [s for s in map(_pawn_symbol, dst) if s]

    bad_missing: list[str] = []
    if src - dst:
        names_of = {(b, pawn) for b, pawn, sym in dst_syms if sym in NAME_SYMBOLS}
        refs_of = {(b, pawn) for b, pawn, _ in dst_syms}
        for ph in src_list:
            if ph in dst:
                continue
            sym = _pawn_symbol(ph)
            if sym is None:
                bad_missing.append(ph)
            elif sym[2] in NAME_SYMBOLS:
                if (sym[0], sym[1]) not in names_of:
                    bad_missing.append(ph)
            elif sym[2] in PRONOUN_SYMBOLS:
                if (sym[0], sym[1]) not in refs_of and sym[1] not in switched:
                    bad_missing.append(ph)
            else:
                bad_missing.append(ph)
    only_switched = {p for _, p in src_switches} - src_sym_pawns
    dropped_switches = only_switched - (switched | {s[1] for s in dst_syms})
    if dropped_switches:
        for tok in _switch_tokens_for(source, dropped_switches):
            if tok not in bad_missing:
                bad_missing.append(tok)
    if bad_missing:
        return "placeholder missing: " + ", ".join(bad_missing[:PLACEHOLDER_REASON_MAX])

    pawns = {(p[0], p[1]) for p in src_syms} | set(src_switches)
    used = {p[2] for p in src_syms}
    bad_extra: list[str] = []
    for extra in dst_list:
        if extra in src:
            continue
        sym = _pawn_symbol(extra)
        if sym is None or (sym[0], sym[1]) not in pawns or (sym[2] not in PAWN_SYMBOLS and sym[2] not in used):
            bad_extra.append(extra)
    extra_switches = switched - src_pawns
    if extra_switches:
        for tok in _switch_tokens_for(translation, extra_switches):
            if tok not in bad_extra:
                bad_extra.append(tok)
    if bad_extra:
        return "unexpected placeholder: " + ", ".join(bad_extra[:PLACEHOLDER_REASON_MAX])
    return ""


_VALUE_PLACEHOLDER = re.compile(r"^\{\d+\}$|^\{[NnVvPp]\[\d+\]\}$|^\{n[crl]?\}$", re.IGNORECASE)


def _is_control_code(placeholder: str) -> bool:
    """True for formatting/timing/control codes that are never lexical text (excludes ``[...]``
    rule/pawn tags, ``{0}`` format arguments, RimWorld pawn symbols/switches and RPG Maker
    ``{N[n]}``/``{V[n]}``/``{P[n]}`` value substitutions)."""
    if placeholder.startswith("[") or "?" in placeholder:
        return False
    return _VALUE_PLACEHOLDER.match(placeholder) is None and _pawn_symbol(placeholder) is None


def _edge_runs(source: str) -> tuple[str, list[str], str, list[str]]:
    matches = list(PLACEHOLDER.finditer(source))
    start_codes: list[str] = []
    start_end = 0
    for m in matches:
        tok = m.group(0)
        if not _is_control_code(tok):
            break
        if source[start_end:m.start()].strip():
            break
        start_codes.append(tok)
        start_end = m.end()
    end_codes: list[str] = []
    end_start = len(source)
    for m in reversed(matches):
        if m.start() < start_end:
            break
        tok = m.group(0)
        if not _is_control_code(tok):
            break
        if source[m.end():end_start].strip():
            break
        end_codes.append(tok)
        end_start = m.start()
    end_codes.reverse()
    return source[:start_end], start_codes, source[end_start:], end_codes


_QUOTES = (("«", "»"), ("„", "“"), ("“", "”"), ('"', '"'))


def _restore_quotes(source_text: str, translation: str) -> str:
    """The model dropped a leading code together with the quotes around the line ("{fi}«…»" ->
    "…"): put back the source's opening/closing quote marks when the translation has none."""
    src, out = source_text.strip(), translation.strip()
    lead = translation[:len(translation) - len(translation.lstrip())]
    trail = translation[len(translation.rstrip()):]
    for op, cl in _QUOTES:
        if src.startswith(op) and src.endswith(cl) and len(src) > 1:
            if not out.startswith(op) and not out.startswith(tuple(q for pair in _QUOTES for q in pair)):
                out = op + out
            if not out.endswith(cl) and not out.endswith(tuple(q for pair in _QUOTES for q in pair)):
                out = out + cl
            return lead + out + trail
    return translation


def _dropped(codes: list[str], source: str, translation: str) -> bool:
    """True when ``translation`` lacks the ``codes`` of an edge run: each of them occurs at most as
    often as in the source minus its uses in the run (``{>}`` may still start a later line)."""
    src = Counter(PLACEHOLDER.findall(source))
    dst = Counter(PLACEHOLDER.findall(translation))
    return all(dst[c] <= src[c] - n for c, n in Counter(codes).items())


def restore_edge_codes(source: str, translation: str) -> str:
    """Put back leading/trailing control-code runs dropped from ``translation``: the whole run, or
    the rest of it when the translation kept its first (leading) or last (trailing) codes. A run
    counts as dropped when the translation has fewer of its codes than the source."""
    if not source or not translation or not translation.strip():
        return translation
    if translation.count("{") != translation.count("}"):
        return translation
    start_run, start_codes, end_run, end_codes = _edge_runs(source)
    if not start_run and not end_run:
        return translation
    src_codes = set(PLACEHOLDER.findall(source))
    out = translation
    if start_run and not out.startswith(start_run):
        dst_run, dst_codes, _, _ = _edge_runs(out)
        kept = len(dst_codes) if dst_codes == start_codes[:len(dst_codes)] else 0
        rest = start_codes[kept:]
        body = out[len(dst_run):] if kept else (out.lstrip() if start_run[0].isspace() else out)
        lead = PLACEHOLDER.match(body if kept else body.lstrip())
        if rest and _dropped(rest, source, translation) and (
                lead is None or lead.group(0) in src_codes or "?" in lead.group(0)
                or _pawn_symbol(lead.group(0))):
            inner_src = source[len(start_run):len(source) - len(end_run)]
            # the source's trailing codes stand behind its closing quote: keep them there
            _, _, tail_run, tail_codes = _edge_runs(body)
            if not tail_codes or tail_codes != end_codes[-len(tail_codes):]:
                tail_run = ""
            core = body[:len(body) - len(tail_run)]
            out = start_run + _restore_quotes(inner_src, core) + tail_run
    if end_run and not out.endswith(end_run):
        _, _, dst_run, dst_codes = _edge_runs(out)
        kept = len(dst_codes) if dst_codes and dst_codes == end_codes[len(end_codes) - len(dst_codes):] else 0
        rest = end_codes[:len(end_codes) - kept]
        body = out[:len(out) - len(dst_run)] if kept else (out.rstrip() if end_run[-1].isspace() else out)
        check_body = body if kept else body.rstrip()
        tail = None
        for m in PLACEHOLDER.finditer(check_body):
            tail = m if m.end() == len(check_body) else None
        if rest and _dropped(rest, source, translation) and (
                tail is None or tail.group(0) in src_codes or "?" in tail.group(0)
                or _pawn_symbol(tail.group(0))):
            out = body + end_run
    return out


def restore_edge_whitespace(source: str, translation: str) -> str:
    """Give ``translation`` exactly the leading and trailing whitespace runs of ``source``
    (only if both have non-whitespace content)."""
    if not source.strip() or not translation.strip():
        return translation
    lead = source[:len(source) - len(source.lstrip())]
    trail = source[len(source.rstrip()):]
    return lead + translation.strip() + trail


_LEAD = re.compile(r"(?:\{[^{}]*\}|\s)*")
_TRAIL = re.compile(r"(?:\{[^{}]*\}|\s)*$")
_QUOTE_MARKS = "„“”«»\"「」『』"


def align_quotes(source: str, translation: str) -> str:
    """Japanese games open a line with a lone "「" and never close it; models turn that into their
    own quotes and close them ("「Hi." -> "„Hallo.“"). Gives the translation the source's opening
    mark and drops the added closing one. Any other use of quotes is left alone."""
    body = source[_LEAD.match(source).end():]
    if body[:1] not in ("「", "『") or any(q in body[1:] for q in _QUOTE_MARKS):
        return translation
    start = _LEAD.match(translation).end()
    end = _TRAIL.search(translation, start).start()
    text = translation[start:end]
    if text[:1] and text[0] in _QUOTE_MARKS:
        text = text[1:]
    marks = sum(text.count(q) for q in _QUOTE_MARKS)
    if marks == 1 and text[-1] in _QUOTE_MARKS:
        text = text[:-1]
    elif marks:
        return translation
    return translation[:start] + body[0] + text + translation[end:] if text.strip() else translation


# A real line break is sent as <br> – NOT as \n, because RimWorld texts also contain a literal
# backslash-n (an escaped line break) that must come back unchanged.
LINE_BREAK = "<br>"
ALT_LINE_BREAK = "{br}"
_LINE_SEPS = ("\n", "\u2028", "\u2029", "\x85")
_BR = re.compile(r"<br\s*/?>", re.IGNORECASE)


def _line_break_token(text: str) -> str:
    if not _BR.search(text):
        return LINE_BREAK
    tok = ALT_LINE_BREAK
    low = text.lower()
    n = 2
    while tok.lower() in low:
        tok = f"{{br{n}}}"
        n += 1
    return tok


def _newline_of(original: str) -> str:
    if "\r\n" in original:
        rest = original.replace("\r\n", "")
        if not any(c in rest for c in ("\n", "\r", "\u2028", "\u2029", "\x85")):
            return "\r\n"
    return "\n"


def to_line(text: str) -> str:
    tok = _line_break_token(text)
    return (text.replace("\r\n", "\n")
            .replace("\r", "")
            .replace("\n", tok)
            .replace("\u2028", tok)
            .replace("\u2029", tok)
            .replace("\x85", tok)
            .replace("\t", " "))


def from_line(line: str, original: str) -> str:
    """Undo to_line: line-break token back to real line breaks (only if the original had any)."""
    if not any(c in original for c in _LINE_SEPS):
        return line
    sep = _newline_of(original)
    tok = _line_break_token(original)
    if tok == LINE_BREAK:
        return _BR.sub(lambda _: sep, line)
    return re.sub(re.escape(tok), lambda _: sep, line, flags=re.IGNORECASE)
