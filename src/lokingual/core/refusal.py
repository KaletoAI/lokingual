"""Detect when a model refuses or returns something that is not a translation.

Game texts often apologise or say no themselves ("Sorry, [recipient] — I don't know."), and a
correct translation then contains "Tut mir leid" / "ich kann nicht". So refusal wording is split:

- *strong* wording only a refusing assistant uses (as an AI, content policy, "I can't help with",
  "nicht übersetzen" …) is a refusal unless the source says the same;
- *soft* wording (sorry / tut mir leid, I can't / ich kann nicht …) is exempt when the source
  apologises or negates itself, and is not a refusal when the output otherwise looks like a real
  translation (keeps all of the source's placeholders, plausible length, does not talk about
  translating, content, policies, AI or guidelines). An apology alone is a refusal only when
  nothing else is said ("Hello" -> "Tut mir leid.") or when it goes with a "no" or with talk about
  the job; "My bad, I dropped the key" -> "Tut mir leid, ich habe den Schlüssel …" is fine.
"""
from __future__ import annotations

import re

from .masking import placeholders

# "nicht helfen" / "I can't help" are also what a game line saying no to help translates to
_HELP = [
    r"\bI (?:can(?:no|')t|won'?t|will not|am unable to|'m unable to) (?:help|assist)\b",
    r"\bnot able to help\b",
    r"\bnicht (?:helfen|unterstützen)\b",
]
_STRONG = [
    r"\bas an AI\b", r"\bals (?:eine )?KI\b", r"\blanguage model\b", r"\bSprachmodell\b",
    r"\bcontent (?:policy|policies|guidelines)\b", r"\bInhaltsrichtlinien\b",
    r"\bI (?:must|have to) decline\b", r"\bdo not feel comfortable\b",
    r"\bI (?:can(?:no|')t|won'?t|will not|am unable to|'m unable to) (?:translate|provide|create)\b",
    r"\bnicht übersetzen\b",
]
_APOLOGY = [
    r"\bI(?:'m| am)? sorry\b", r"\bI apologi[sz]e\b", r"\b(?:es )?tut mir leid\b",
    r"\bentschuldig\w*",
]
_NEGATION = [
    r"\bI(?:'m| am)? (?:unable|not able)\b",
    r"\bI (?:can(?:no|')t|won'?t|will not)\b",
    r"\bich kann (?:dabei |hier(?:bei)? |das |dies |diese[nrs]? )?(?:nicht|keine)\b",
    r"\bich werde (?:das |dies |diese[nrs]? )?nicht\b", r"\bnot appropriate\b",
]
STRONG = re.compile("|".join(_STRONG + _HELP), re.IGNORECASE)
HELP = re.compile("|".join(_HELP), re.IGNORECASE)
_HARD = re.compile("|".join(_STRONG), re.IGNORECASE)
APOLOGY = re.compile("|".join(_APOLOGY), re.IGNORECASE)
NEGATION = re.compile("|".join(_NEGATION), re.IGNORECASE)
REFUSAL = re.compile("|".join(_STRONG + _HELP + _APOLOGY + _NEGATION), re.IGNORECASE)   # any refusal wording

# words in a source that make the matching output wording expected
# Sources are not always English (RPG Maker games in Russian, Japanese, …): a correct "ich muss mich
# entschuldigen" for "нужно извиниться" must not count as a refusal. CJK has no word boundaries.
SOURCE_APOLOGY = re.compile(
    r"\b(?:condolence\w*|commiserat\w*|sympath(?:y|ies)|my (?:bad|fault|mistake)|mea culpa|w?oops\w*|too bad"
    r"|соболезн\w*|beileid\w*|mitgefühl|mein fehler|meine schuld"
    r"|sorry|\w*apolog\w*|regret\w*|afraid|\w*forgiv\w*|pardon|excus\w*"   # also "unapologetic", "inexcusable"
    r"|\w*извин\w*|прост(?:и|ите)(?:те)?|\w*сожале\w*|жал\w*|\w*оправда\w*|виноват\w*"  # ru
    r"|\w*entschuldig\w*|leid|verzeih\w*|bedauer\w*)\b"                          # de
    r"|お悔やみ|ご愁傷|哀悼|节哀|すみません|すまない|ごめん|申し訳|謝|对不起|抱歉|不好意思|道歉",                # ja, zh
    re.IGNORECASE)
SOURCE_NEGATION = re.compile(
    r"n't\b|\b(?:can ?not|cannot|unable|not|never|no|refuse\w*|decline\w*"
    r"|не|нет|нельзя|никогда|ни|отказ\w*"                                         # ru
    r"|nicht|nie|niemals|kein\w*|nein)\b"                                         # de
    r"|ない|ません|できな|だめ|ダメ|不|没|别|無理",                                    # ja, zh
    re.IGNORECASE)
SOURCE_HELP = re.compile(r"\b(?:help\w*|assist\w*|support\w*|помо\w*|помощ\w*|hilf\w*|helf\w*|unterstütz\w*)\b",
                         re.IGNORECASE)
# a source that itself says no to helping ("не смогу помочь", "kann nicht helfen", "can't help")
SOURCE_REFUSES_HELP = re.compile(
    r"(?:n't|\b(?:not|cannot|can ?not|unable|no|never|refuse\w*|decline\w*|не|нельзя|никак|nicht|kein\w*|nie))\b"
    r"[^.!?]{0,30}\b(?:help\w*|assist\w*|support\w*|помо\w*|помощ\w*|hilf\w*|helf\w*|unterstütz\w*)\b",
    re.I,
)
# typographic apostrophes (models often write "I’m sorry, I can’t") are matched as ASCII ones
_APOSTROPHES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'", "\u00b4": "'", "`": "'"})
# an output talking about the job instead of doing it
META_TALK = re.compile(r"\b(?:translat\w*|übersetz\w*|content|Inhalt\w*|polic(?:y|ies)|Richtlinie\w*|"
                       r"guidelines?|AI|KI|assistant|Assistent\w*|request|Anfrage)\b", re.IGNORECASE)


# next to an apology: a "no", or a reason why the job is not done
_ANY_NO = re.compile(r"n't\b|\b(?:not|cannot|unable|unmöglich|nicht|kein\w*|nie(?:mals)?|leider)\b", re.IGNORECASE)
_OBJECTION = re.compile(r"\b(?:violat\w*|against|comply|inappropriate|verst(?:o|ö)(?:ß|ss)\w*|unangemessen\w*)\b",
                        re.IGNORECASE)
_FILLER = re.compile(r"\b(?:das|es|aber|so|sehr|wirklich|but|very|really|that|mich|ich|muss|bitte|please)\b",
                     re.IGNORECASE)

REFUSAL_MATCH_MAX = 40


def _plain(text: str) -> str:
    return text.translate(_APOSTROPHES)


def _strong_match(text: str, source: str) -> re.Match[str] | None:
    if STRONG.search(source):
        return None
    m = _HARD.search(text)
    if m:
        return m
    if not SOURCE_REFUSES_HELP.search(source):
        return HELP.search(text)
    return None


def _strong_hit(text: str, source: str) -> bool:
    """Strong refusal wording in ``text`` that the source does not explain. "nicht helfen" /
    "I can't help" is explained by a source that itself says no to helping ("Can't help you with
    that, [counterpart].")."""
    return _strong_match(text, source) is not None


def _soft_match(text: str, source: str) -> re.Match[str] | None:
    m = APOLOGY.search(text)
    if m and not (SOURCE_APOLOGY.search(source) or APOLOGY.search(source)):
        return m
    m = NEGATION.search(text)
    if m and not (SOURCE_NEGATION.search(source) or NEGATION.search(source)):
        return m
    return None


def _harmless_apology(text: str, source: str) -> bool:
    """The source does not apologise, but the output only words it as an apology: it says something
    else too, without a "no" (that the source lacks) and without talk about the job."""
    rest = _FILLER.sub("", APOLOGY.sub("", text))
    if not re.search(r"\w", rest):
        return False
    if _ANY_NO.search(rest) and not (SOURCE_NEGATION.search(source) or NEGATION.search(source)):
        return False
    src_meta = {m.lower() for m in META_TALK.findall(source)}
    return not _OBJECTION.search(rest) and all(m.lower() in src_meta for m in META_TALK.findall(rest))


def _soft_hits(text: str, source: str) -> bool:
    """Soft refusal wording in ``text`` that the source does not explain."""
    return _soft_match(text, source) is not None


def looks_like_refusal(text: str, source: str = "") -> bool:
    """True if ``text`` contains refusal wording that the source does not account for."""
    if not text:
        return False
    text, source = _plain(text), _plain(source or "")
    return _strong_hit(text, source) or _soft_hits(text, source)


def plausible_translation(source: str, translation: str) -> bool:
    """The output looks like a real translation of ``source``: the source has placeholders and
    the output keeps all of them, the length is plausible, and it does not talk about
    translating, content, policies, AI or guidelines (unless the source does)."""
    src_ph = placeholders(source)
    if not src_ph or not src_ph <= placeholders(translation):
        return False
    if not 0.4 <= len(translation) / max(len(source), 1) <= 2.5:
        return False
    src_meta = {m.lower() for m in META_TALK.findall(source)}
    return all(m.lower() in src_meta for m in META_TALK.findall(translation))


def line_problem_reason(source: str, translation: str) -> tuple[str | None, str]:
    """Classify a single translated line: ``(None, "")`` if it looks fine,
    otherwise ``("refused" | "failed", reason)``."""
    t = translation.strip()
    if not t:
        return "failed", "empty translation"
    t, source = _plain(t), _plain(source)
    m = _strong_match(t, source)
    if m is None:
        sm = _soft_match(t, source)
        if sm is not None and not plausible_translation(source, t) \
                and not (APOLOGY.fullmatch(sm.group(0)) and _harmless_apology(t, source)):
            m = sm
    if m is not None:
        words = " ".join(m.group(0).split())
        if len(words) > REFUSAL_MATCH_MAX:
            words = words[:REFUSAL_MATCH_MAX - 1] + "…"
        return "refused", f'refusal wording: "{words}"'
    # wildly different length usually means an explanation instead of a translation
    if len(source) >= 20 and not (0.25 <= len(t) / len(source) <= 4.0):
        return "failed", f"length implausible (source {len(source)} chars, translation {len(t)})"
    return None, ""


def line_problem(source: str, translation: str) -> str | None:
    """Classify a single translated line. Returns None if it looks fine,
    otherwise ``"refused"`` or ``"failed"``."""
    return line_problem_reason(source, translation)[0]


def batch_refused(response: str, parsed_count: int, expected: int, truncated: bool = False) -> bool:
    """True if the whole answer is a refusal (few or no usable lines + refusal wording). An answer
    cut off by the output limit has few lines anyway: there only one without any line counts."""
    if truncated:
        return parsed_count == 0 and looks_like_refusal(response)
    return parsed_count < max(1, expected // 4) and looks_like_refusal(response)
