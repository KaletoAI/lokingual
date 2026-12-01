"""Small helpers shared by GUI modules (costs are USD; prices are USD per 1 million tokens)."""
from __future__ import annotations

import math

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QStyle, QStyleOptionComboBox, QStylePainter, QWidget

OUTPUT_FACTOR = 1.3          # expected output tokens per input token (translations are a bit longer)


def format_cost(usd: float | None) -> str:
    """One currency format everywhere: '$0.42', '<$0.01' for tiny amounts, '' if unknown."""
    if usd is None:
        return ""
    if 0 < usd < 0.01:
        return "<$0.01"
    return f"${usd:,.2f}"


def approx_cost(usd: float | None) -> str:
    """An estimated amount: '~$0.42', 'under $0.01' for tiny amounts, '$0.00' for nothing, '' if unknown."""
    text = format_cost(usd)
    if not text or text == "$0.00":
        return text
    return "under $0.01" if text == "<$0.01" else "~" + text


def plural(n: int, word: str, words: str | None = None) -> str:
    """'1 string', '2 strings' (with thousands separators)."""
    return f"{n:,} {word if n == 1 else (words or word + 's')}"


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
    """Price of `model` from an old multi-model provider entry (providers[name]["prices"][model]), or None.
    Current providers have one model and a single "price" (see Config.provider)."""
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


def short_price(price: dict | None) -> str:
    """'In $0.80 / Out $1.60' (USD per 1M tokens) or 'price unknown' – for compact lists."""
    price = clean_price(price)
    if price is None:
        return "price unknown"
    return f"In ${_num(price['in'])} / Out ${_num(price['out'])}"


def usd_amount(x: float) -> str:
    """A price per 1M tokens without float noise: 0.8 -> '0.80', 0.075 -> '0.075'."""
    return _num(x)


def _num(x: float) -> str:
    """At least two decimals, up to four (no float noise): 0.8 -> '0.80', 0.075 -> '0.075'."""
    text = f"{x:.4f}".rstrip("0")
    whole, _, frac = text.partition(".")
    return f"{whole}.{frac.ljust(2, '0')}"


NO_MODEL = ""                 # model key of old entries without a recorded model


def model_label(model: str, count: int | None = None) -> str:
    """'gpt-4o (12)', '(no model recorded) (3)', 'reviewed by hand (2)'."""
    text = {NO_MODEL: "(no model recorded)", "legacy": "(no model recorded)", "human": "reviewed by hand"}.get(model, model)
    return f"{text} ({count:,})" if count is not None else text


def provider_label(info) -> str:
    """'name — model — In $x / Out $y' for provider combos."""
    price = {"in": info.price_in, "out": info.price_out} if info.price_in is not None \
        and info.price_out is not None else None
    return f"{info.name} — {info.model or '(no model)'} — {short_price(price)}"



class ElidedCombo(QComboBox):
    """Non-editable combo whose shown text is shortened in the middle when it does not fit
    (e.g. "fake — trustedrouter/ab…-flash — In $0.50 / Out $1.50": the price at the end stays)."""

    def paintEvent(self, _event) -> None:                # noqa: N802 (Qt name)
        p = QStylePainter(self)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        p.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, opt)
        field = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, opt,
                                            QStyle.SubControl.SC_ComboBoxEditField, self)
        opt.currentText = self.fontMetrics().elidedText(opt.currentText, Qt.TextElideMode.ElideMiddle,
                                                        max(0, field.width() - 4))
        p.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, opt)


class FitScrollBody(QWidget):
    """Body widget of a resizable QScrollArea. The area asks ``heightForWidth`` – the PREFERRED
    height of every child (an editor's 5 lines, a log's 190 px) – and shows a scrollbar whenever
    that exceeds the viewport. This returns the height the body really needs at that width
    (wrapped labels included), so the scrollbar only appears when the content does not fit and
    stretchable children shrink first."""

    def heightForWidth(self, width: int) -> int:          # noqa: N802 (Qt name)
        preferred = super().heightForWidth(width)
        if preferred < 0:
            return preferred
        slack = max(0, self.sizeHint().height() - self.minimumSizeHint().height())
        return max(self.minimumSizeHint().height(), preferred - slack)
