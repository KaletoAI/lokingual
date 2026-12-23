"""Small helpers shared by GUI modules (costs are USD; prices are USD per 1 million tokens)."""
from __future__ import annotations

import math
import sqlite3

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLayout,
    QSizePolicy,
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
    QWidget,
)

SAVE_ERRORS = (OSError, ValueError, sqlite3.Error)       # what saving the translation memory can raise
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

    def __init__(self, parent: QWidget | None = None, *, max_width: int | None = None,
                 hint_width: int | None = None):
        super().__init__(parent)
        self._max_width = max_width
        self._hint_width = hint_width or max_width     # asked for at first; a stretch factor gives more
        if max_width is not None:
            self.setMaximumWidth(max_width)
            model = self.model()
            for sig in (model.rowsInserted, model.rowsRemoved, model.modelReset, model.dataChanged):
                sig.connect(self._on_items_changed)

    def _on_items_changed(self, *_args) -> None:
        self.updateGeometry()

    def sizeHint(self) -> QSize:                         # noqa: N802 (Qt name)
        hint = super().sizeHint()
        if self._max_width is None:
            return hint
        min_h = self.minimumSizeHint()
        fm = self.fontMetrics()
        widest = max((fm.horizontalAdvance(self.itemText(i)) for i in range(self.count())), default=0)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        opt.rect = QRect(0, 0, 200, max(1, hint.height()))
        field = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox, opt, QStyle.SubControl.SC_ComboBoxEditField, self
        )
        chrome = max(28, 200 - field.width())
        wanted = min(self._hint_width, max(min_h.width(), widest + chrome + 6))
        return QSize(wanted, hint.height())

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


def available_screen_geometry(widget: QWidget) -> QRect | None:
    """Available geometry of ``widget``'s screen (or primary screen), or None if unavailable."""
    screen = widget.screen() or QGuiApplication.primaryScreen()
    if screen is None:
        return None
    avail = screen.availableGeometry()
    return avail if avail.isValid() and avail.width() > 0 and avail.height() > 0 else None


def _invalidate_layouts(lay: QLayout | None) -> None:
    if lay is None:
        return
    lay.invalidate()
    for i in range(lay.count()):
        item = lay.itemAt(i)
        if item is None:
            continue
        sub = item.layout()
        if sub is not None:
            _invalidate_layouts(sub)
        else:
            w = item.widget()
            if w is not None and w.layout() is not None:
                _invalidate_layouts(w.layout())


_SHRINK_POLICIES = (
    QSizePolicy.Policy.Maximum,
    QSizePolicy.Policy.Preferred,
    QSizePolicy.Policy.Expanding,
    QSizePolicy.Policy.Ignored,
)


def _widget_v_bounds(w: QWidget) -> tuple[int, int]:
    max_h = w.maximumHeight()
    min_bound = w.minimumHeight()
    pref = min(max_h, max(min_bound, w.sizeHint().height()))
    if w.sizePolicy().verticalPolicy() in _SHRINK_POLICIES:
        min_h = min(max_h, max(min_bound, w.minimumSizeHint().height()))
    else:
        min_h = pref
    return pref, min(pref, min_h)


def _item_vertical_slack(item, root: QWidget) -> int:
    w = item.widget()
    if w is not None:
        if not w.isVisibleTo(root) or w.hasHeightForWidth():
            return 0
        if w.layout() is not None:
            return _layout_vertical_slack(w.layout(), root)
        pref, min_h = _widget_v_bounds(w)
        return max(0, pref - min_h)
    sub = item.layout()
    return _layout_vertical_slack(sub, root) if sub is not None else 0


def _layout_vertical_slack(lay: QLayout | None, root: QWidget) -> int:
    if lay is None:
        return 0
    if isinstance(lay, QFormLayout):
        slack = 0
        for r in range(lay.rowCount()):
            span = lay.itemAt(r, QFormLayout.ItemRole.SpanningRole)
            if span is not None:
                slack += _item_vertical_slack(span, root)
                continue
            field = lay.itemAt(r, QFormLayout.ItemRole.FieldRole)
            if field is None:
                continue
            fw = field.widget()
            if fw is not None:
                if not fw.isVisibleTo(root) or fw.hasHeightForWidth():
                    continue
                if fw.layout() is not None:
                    slack += _layout_vertical_slack(fw.layout(), root)
                    continue
                f_pref, f_min = _widget_v_bounds(fw)
                lbl = lay.itemAt(r, QFormLayout.ItemRole.LabelRole)
                lw = lbl.widget() if lbl is not None else None
                l_h = lw.sizeHint().height() if (lw is not None and lw.isVisibleTo(root)) else 0
                slack += max(0, max(l_h, f_pref) - max(l_h, f_min))
            elif field.layout() is not None:
                slack += _layout_vertical_slack(field.layout(), root)
        return slack
    if isinstance(lay, QHBoxLayout):
        prefs: list[int] = []
        mins: list[int] = []
        for i in range(lay.count()):
            item = lay.itemAt(i)
            if item is None:
                continue
            w = item.widget()
            if w is not None:
                if not w.isVisibleTo(root):
                    continue
                if w.hasHeightForWidth() or w.layout() is not None:
                    return 0
                pref, min_h = _widget_v_bounds(w)
                prefs.append(pref)
                mins.append(min_h)
            elif item.layout() is not None:
                return 0
        return max(0, max(prefs) - max(mins)) if prefs else 0
    slack = 0
    for i in range(lay.count()):
        item = lay.itemAt(i)
        if item is not None:
            slack += _item_vertical_slack(item, root)
    return slack


class FitScrollBody(QWidget):
    """Body widget of a resizable QScrollArea. The area asks ``heightForWidth`` – the PREFERRED
    height of every child (an editor's 5 lines, a log's 190 px) – and shows a scrollbar whenever
    that exceeds the viewport. This returns the height the body really needs at that width
    (wrapped labels included), so the scrollbar only appears when the content does not fit and
    stretchable children shrink first."""

    def preferred_height(self, width: int) -> int:
        """Height at ``width`` with every child at its preferred height (e.g. CompactEdit line count)."""
        if not self.isVisible():
            _invalidate_layouts(self.layout())
        h = super().heightForWidth(width)
        return h if h >= 0 else self.sizeHint().height()

    def heightForWidth(self, width: int) -> int:          # noqa: N802 (Qt name)
        if getattr(self, "_in_hfw", False):
            return super().heightForWidth(width)
        self._in_hfw = True
        try:
            preferred = super().heightForWidth(width)
            if preferred < 0:
                return preferred
            slack = _layout_vertical_slack(self.layout(), self)
            return max(self.minimumSizeHint().height(), preferred - slack)
        finally:
            self._in_hfw = False
