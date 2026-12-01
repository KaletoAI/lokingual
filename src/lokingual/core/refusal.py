"""Detect when a model refuses or returns something that is not a translation."""
from __future__ import annotations

import re

_PATTERNS = [
    r"\bI(?:'m| am)? (?:sorry|unable|not able)\b",
    r"\bI (?:can(?:no|')t|won'?t|will not|must decline|do not feel comfortable)\b",
    r"\bas an AI\b", r"\bcontent (?:policy|guidelines)\b", r"\bnot (?:appropriate|able to help)\b",
    r"\bI can(?:no|')t (?:help|assist|translate|provide|create)\b",
    r"\b(?:es )?tut mir leid\b", r"\bich kann (?:dabei |hier(?:bei)? |das |diese[nrs]? )?(?:nicht|keine)\b",
    r"\bich werde (?:das |diese[nrs]? )?nicht\b", r"\bnicht (?:helfen|unterstützen|übersetzen)\b",
    r"\bInhaltsrichtlinien\b", r"\bals KI\b",
]
REFUSAL = re.compile("|".join(_PATTERNS), re.IGNORECASE)


def looks_like_refusal(text: str, source: str = "") -> bool:
    """True if ``text`` contains refusal wording that the source does not contain."""
    if not text:
        return False
    hit = REFUSAL.search(text)
    return bool(hit) and not REFUSAL.search(source or "")


def line_problem(source: str, translation: str) -> str | None:
    """Classify a single translated line. Returns None if it looks fine,
    otherwise ``"refused"`` or ``"failed"``."""
    t = translation.strip()
    if not t:
        return "failed"
    if looks_like_refusal(t, source):
        return "refused"
    # wildly different length usually means an explanation instead of a translation
    if len(source) >= 20 and not (0.25 <= len(t) / len(source) <= 4.0):
        return "failed"
    return None


def batch_refused(response: str, parsed_count: int, expected: int) -> bool:
    """True if the whole answer is a refusal (few or no usable lines + refusal wording)."""
    return parsed_count < max(1, expected // 4) and looks_like_refusal(response)
