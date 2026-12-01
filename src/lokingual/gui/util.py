"""Small helpers shared by GUI modules."""
from __future__ import annotations


def format_cost(eur: float | None) -> str:
    """One currency format everywhere: '0.07 €'. Empty string if unknown."""
    return "" if eur is None else f"{eur:.2f} €"


def estimate_cost(input_tokens: int, price_per_1k: float | None) -> float | None:
    """Price is per 1k INPUT tokens with output included (see provider settings)."""
    return None if price_per_1k is None else input_tokens / 1000 * price_per_1k
