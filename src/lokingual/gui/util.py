"""Small helpers shared by GUI modules (costs are USD; prices are USD per 1 million tokens)."""
from __future__ import annotations

import math

OUTPUT_FACTOR = 1.3          # expected output tokens per input token (translations are a bit longer)


def format_cost(usd: float | None) -> str:
    """One currency format everywhere: '$0.42', '<$0.01' for tiny amounts, '' if unknown."""
    if usd is None:
        return ""
    if 0 < usd < 0.01:
        return "<$0.01"
    return f"${usd:,.2f}"


def _price(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) and x >= 0 else None


def clean_price(price) -> dict | None:
    """A stored price entry {"in": float, "out": float} (USD per 1M tokens), or None if unusable."""
    if not isinstance(price, dict):
        return None
    p_in, p_out = _price(price.get("in")), _price(price.get("out"))
    if p_in is None or p_out is None:
        return None
    return {"in": p_in, "out": p_out}


def model_price(provider: dict | None, model: str | None) -> dict | None:
    """Price of `model` from a provider's settings (providers[name]["prices"][model]), or None."""
    if not isinstance(provider, dict) or not model:
        return None
    prices = provider.get("prices")
    return clean_price(prices.get(model)) if isinstance(prices, dict) else None


def estimate_cost(input_tokens: int, output_tokens: int, price: dict | None) -> float | None:
    """Cost in USD for the given token counts; `price` = {"in": .., "out": ..} per 1M tokens (None = unknown)."""
    price = clean_price(price)
    if price is None:
        return None
    return (input_tokens * price["in"] + output_tokens * price["out"]) / 1_000_000


def format_price(price: dict | None) -> str:
    """'In $0.80 / Out $1.60 per 1M' or 'price unknown'."""
    price = clean_price(price)
    if price is None:
        return "price unknown"
    return f"In ${_num(price['in'])} / Out ${_num(price['out'])} per 1M"


def _num(x: float) -> str:
    """At least two decimals, up to four (no float noise): 0.8 -> '0.80', 0.075 -> '0.075'."""
    text = f"{x:.4f}".rstrip("0")
    whole, _, frac = text.partition(".")
    return f"{whole}.{frac.ljust(2, '0')}"
