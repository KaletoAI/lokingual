"""Characters of a game: speaker names found by the plugins and, on request, their gender as
suggested by a model from lines they say and lines that mention them."""
from __future__ import annotations

import re
from collections import Counter
from typing import Callable, Iterable

from . import masking
from .units import TextUnit

# RPG Maker escape codes in a name (colour, icon, actor name reference …)
_CODES = re.compile(r"\\[A-Za-z]+\[[^\]]*\]|\\[A-Za-z{}!.|^<>$]")
_GENDER_WORDS = {"m": "m", "male": "m", "f": "f", "female": "f", "n": "n", "neutral": "n"}
SUGGEST_PER_REQUEST = 12        # characters per request
EVIDENCE_LINES = 6              # lines per character (said by them / mentioning them)
EVIDENCE_LINE_MAX = 160
GENDER_SYSTEM = (
    "You determine the gender of characters of a game from its texts, for a translator who needs "
    "the right pronouns and word forms. For every character answer one line: "
    "NAME<TAB>m|f|n|?<TAB>evidence (max 12 words). m = male, f = female, n = not a single person "
    "(group, animal, object, narrator), ? = the texts do not tell. Use only the given texts; never "
    "guess from the name alone. Reply only with these lines."
)


def speaker_of(u: TextUnit) -> str:
    extra = u.extra if isinstance(u.extra, dict) else {}
    name = extra.get("speaker")
    if not isinstance(name, str):
        nw = extra.get("name_window")
        name = nw.get("name") if isinstance(nw, dict) else None
    if not isinstance(name, str):
        return ""
    name = " ".join(_CODES.sub("", name).split())     # \C[2]Mia\C[0] -> Mia
    return name if any(ch.isalpha() for ch in name) else ""


def speaker_counts(units: Iterable[TextUnit]) -> list[tuple[str, int]]:
    """(speaker name, lines said) of all units, most lines first."""
    c = Counter(n for n in (speaker_of(u) for u in units) if n and any(ch.isalpha() for ch in n))
    return sorted(c.items(), key=lambda kv: (-kv[1], kv[0].casefold()))


def evidence(names: list[str], units: list[TextUnit]) -> dict[str, list[str]]:
    """name -> up to EVIDENCE_LINES lines: half said by the character, half mentioning it."""
    if not names:
        return {}
    said: dict[str, list[str]] = {n: [] for n in names}
    about: dict[str, list[str]] = {n: [] for n in names}
    unique_names = list(dict.fromkeys(names))
    pats = {n: re.compile(r"(?<!\w)" + re.escape(n) + r"(?!\w)", re.IGNORECASE) for n in unique_names}
    ordered = sorted(unique_names, key=len, reverse=True)
    combined = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in ordered) + r")(?!\w)", re.IGNORECASE)
    hits_cache: dict[str, list[str]] = {}
    need_about = len(unique_names)
    half = EVIDENCE_LINES // 2
    for u in units:
        text = masking.to_line(" ".join((u.source or "").split()))[:EVIDENCE_LINE_MAX]
        if not text:
            continue
        sp = speaker_of(u)
        if sp in said and len(said[sp]) < half and text not in said[sp]:
            said[sp].append(text)
        if need_about == 0:
            continue
        m = combined.search(text)
        while m is not None:
            hit = m.group(0)
            matched = hits_cache.get(hit)
            if matched is None:
                matched = hits_cache[hit] = [n for n, pat in pats.items() if pat.search(hit)]
            for n in matched:
                if len(about[n]) < EVIDENCE_LINES and n != sp and text not in about[n]:
                    about[n].append(text)
                    if len(about[n]) == EVIDENCE_LINES:
                        need_about -= 1
            m = combined.search(text, m.start() + 1)
    out = {}
    for n in names:
        lines = [f"says: {t}" for t in said[n]]
        lines += [f"about: {t}" for t in about[n][:EVIDENCE_LINES - len(lines)]]
        out[n] = lines
    return out


def request_text(names: list[str], ev: dict[str, list[str]]) -> str:
    parts = []
    for n in names:
        parts.append(f"## {masking.to_line(n)}")
        parts += ev.get(n) or ["(no texts)"]
    return "\n".join(parts)


def parse_answer(answer: str, names: list[str]) -> dict[str, tuple[str, str]]:
    """name -> (gender "m"/"f"/"n", evidence); unclear answers are left out."""
    by_key = {n.casefold(): n for n in names}
    out: dict[str, tuple[str, str]] = {}
    for line in answer.splitlines():
        parts = [p.strip() for p in line.strip().strip("`").split("\t")]
        if len(parts) < 2:
            parts = [p.strip() for p in re.split(r"\s*\|\s*", line.strip())]
        if len(parts) < 2:
            continue
        name = by_key.get(parts[0].lstrip("#").strip().casefold())
        g = _GENDER_WORDS.get(parts[1].lower().strip(" .*"))
        if name and g and name not in out:
            out[name] = (g, parts[2] if len(parts) > 2 else "")
    return out


def suggest(chat: Callable[[str, str], str], names: list[str], units: list[TextUnit],
            log: Callable[[str], None] = lambda _: None,
            should_stop: Callable[[], bool] = lambda: False) -> dict[str, tuple[str, str]]:
    """Ask the model (``chat(system, user) -> answer``) for the gender of ``names``."""
    ev = evidence(names, units)
    out: dict[str, tuple[str, str]] = {}
    for start in range(0, len(names), SUGGEST_PER_REQUEST):
        if should_stop():
            break
        chunk = names[start:start + SUGGEST_PER_REQUEST]
        answer = chat(GENDER_SYSTEM, request_text(chunk, ev))
        got = parse_answer(answer, chunk)
        out.update(got)
        log(f"characters {start + 1}–{start + len(chunk)}: {len(got)} with a clear gender")
    return out
