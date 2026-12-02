"""Character counting and maximum translation length calculation."""
from __future__ import annotations

from typing import Iterable

Tier = tuple[int | None, int, int]
DEFAULT_TIERS: tuple[Tier, ...] = ((20, 30, 3), (None, 40, 3))
UP_TO_MIN, UP_TO_MAX = 1, 100_000
PERCENT_MIN, PERCENT_MAX = 0, 500
MIN_EXTRA_MIN, MIN_EXTRA_MAX = 0, 1000


def _clean_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None


def clean_tiers(raw: object) -> tuple[Tier, ...]:
    """Normalise ``raw`` (list of config dicts or 3-tuples) into sorted ``(up_to, percent, min_extra)``
    tiers ending in one open tier ``(None, percent, min_extra)``. Empty/invalid -> ``DEFAULT_TIERS``."""
    if isinstance(raw, (str, bytes, dict)) or not isinstance(raw, Iterable):
        return DEFAULT_TIERS
    parsed: list[Tier] = []
    for item in raw:
        if isinstance(item, dict):
            if "percent" not in item:
                continue
            raw_up = item.get("up_to")
            raw_pct = item.get("percent")
            raw_min = item.get("min_extra", 0)
        elif isinstance(item, (tuple, list)) and len(item) == 3:
            raw_up, raw_pct, raw_min = item
        else:
            continue
        if raw_up is None:
            up_to: int | None = None
        else:
            u = _clean_int(raw_up)
            if u is None:
                continue
            up_to = max(UP_TO_MIN, min(UP_TO_MAX, u))
        p = _clean_int(raw_pct)
        m = _clean_int(raw_min)
        if p is None or m is None:
            continue
        pct = max(PERCENT_MIN, min(PERCENT_MAX, p))
        min_extra = max(MIN_EXTRA_MIN, min(MIN_EXTRA_MAX, m))
        parsed.append((up_to, pct, min_extra))
    if not parsed:
        return DEFAULT_TIERS
    seen_up: dict[int, Tier] = {}
    open_tier: Tier | None = None
    for tier in parsed:
        u = tier[0]
        if u is None:
            if open_tier is None:
                open_tier = tier
        elif u not in seen_up:
            seen_up[u] = tier
    bounded = [seen_up[u] for u in sorted(seen_up)]
    if open_tier is None:
        _, last_pct, last_min = bounded[-1]
        open_tier = (None, last_pct, last_min)
    return (*bounded, open_tier)


def tiers_to_config(tiers: object) -> list[dict[str, int | None]]:
    """Serialise ``tiers`` (via ``clean_tiers``) as config JSON dicts."""
    return [{"up_to": u, "percent": p, "min_extra": m} for u, p, m in clean_tiers(tiers)]


def count_chars(text: str | None) -> int:
    """Character count of ``text`` with CRLF normalised to LF (None -> 0)."""
    if text is None:
        return 0
    return len(text) - text.count("\r\n")


def tier_for(n_chars: int, tiers: object = DEFAULT_TIERS) -> Tier:
    """First tier matching ``n_chars`` (``up_to is None`` or ``n_chars <= up_to``)."""
    if isinstance(tiers, int) and not isinstance(tiers, bool):
        return (None, max(PERCENT_MIN, min(PERCENT_MAX, tiers)), 0)
    if isinstance(tiers, tuple) and tiers and isinstance(tiers[0], tuple):
        for tier in tiers:
            u = tier[0]
            if u is None or n_chars <= u:
                return tier
    seq = clean_tiers(tiers)
    for tier in seq:
        u = tier[0]
        if u is None or n_chars <= u:
            return tier
    return seq[-1]


def limit_from_count(n_chars: int, tiers: object = DEFAULT_TIERS) -> int:
    """Maximum characters allowed for a source of ``n_chars`` characters under ``tiers``."""
    n = max(0, n_chars)
    _, pct, min_extra = tier_for(n, tiers)
    extra = (n * pct + 99) // 100
    if min_extra > extra:
        extra = min_extra
    res = n + extra
    return res if res >= 1 else 1


def limit_for(source: str, tiers: object = DEFAULT_TIERS) -> int:
    """Maximum characters allowed for a translation of ``source`` under ``tiers``."""
    return limit_from_count(count_chars(source), tiers)


def describe_tier(tier: Tier) -> str:
    """Human-readable allowance of ``tier``, e.g. ``'+30 % (min +3)'`` or ``'+30 %'``."""
    _, pct, min_extra = tier
    if min_extra > 0:
        return f"+{pct} % (min +{min_extra})"
    return f"+{pct} %"


def describe_tiers(tiers: object = DEFAULT_TIERS) -> str:
    """Human-readable summary of ``tiers``, e.g. ``'≤ 20 chars: +30 % (min +3); longer: +40 % (min +3)'``."""
    if isinstance(tiers, int) and not isinstance(tiers, bool):
        seq: tuple[Tier, ...] = ((None, max(PERCENT_MIN, min(PERCENT_MAX, tiers)), 0),)
    else:
        seq = clean_tiers(tiers)
    if len(seq) == 1 and seq[0][0] is None:
        return describe_tier(seq[0])
    parts = []
    for u, p, m in seq:
        head = f"≤ {u} chars" if u is not None else "longer"
        parts.append(f"{head}: {describe_tier((u, p, m))}")
    return "; ".join(parts)


def is_too_long(translation: str | None, limit: int | None) -> bool:
    """True only when ``limit`` is a positive int and ``translation`` exceeds it."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return False
    return count_chars(translation) > limit
