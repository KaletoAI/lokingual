"""Character counting and maximum translation length calculation."""
from __future__ import annotations

import math

DEFAULT_PERCENT = 30


def count_chars(text: str | None) -> int:
    """Character count of ``text`` with CRLF normalised to LF (None -> 0)."""
    if text is None:
        return 0
    return len(text) - text.count("\r\n")


def limit_for(source: str, percent: int) -> int:
    """Maximum characters allowed for a translation of ``source`` at ``source + percent %``."""
    return max(1, math.ceil(count_chars(source) * (100 + percent) / 100))


def is_too_long(translation: str | None, limit: int | None) -> bool:
    """True only when ``limit`` is a positive int and ``translation`` exceeds it."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return False
    return count_chars(translation) > limit
