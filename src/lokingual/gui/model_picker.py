"""Searchable model combo box and loading the model list from a provider (off the GUI thread).

The drop-down and the search popup are as wide as the longest entry (up to the screen width, at
least the field width). Long model ids are elided in the middle; the price is shown right-aligned
in a second column, and hovering an entry shows a tooltip with the full id, prices and context.
"""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPersistentModelIndex, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QGuiApplication, QKeyEvent, QPainter, QPalette
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QCompleter, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QWidget)

from ..core import llm as _llm
from ..core.llm import ModelInfo
from .theme import current_tokens
from .util import short_price, usd_amount
from .workers import Job

LIST_TIMEOUT = 20                     # seconds for GET /models
_running: set[Job] = set()            # keeps fetch jobs alive until their thread ends (even if the dialog closes)
INFO_ROLE = Qt.ItemDataRole.UserRole + 1   # extra text shown after a model name (e.g. its price)
INFO_GAP = 24                         # pixels between the model name and the price column
POPUP_PADDING = 48                    # frame, margins and scroll bar of a popup list
SCREEN_MARGIN = 16


def entry_text(index: QModelIndex | QPersistentModelIndex) -> str:
    """What a model entry shows: its name, plus the INFO_ROLE text (price) if set."""
    name = index.data(Qt.ItemDataRole.DisplayRole) or ""
    info = index.data(INFO_ROLE)
    return f"{name}  —  {info}" if info else str(name)


def model_tooltip(info: ModelInfo) -> str:
    """Full id, prices and context of a model (tooltip of a picker entry)."""
    def usd(x: float | None) -> str:
        return "unknown" if x is None else f"${usd_amount(x)}"
    lines = [info.id,
             f"Input: {usd(info.input_per_m)} per 1M tokens",
             f"Output: {usd(info.output_per_m)} per 1M tokens",
             f"Context: {info.context_length:,} tokens" if info.context_length else "Context: unknown"]
    return "\n".join(lines)


def info_price(info: ModelInfo) -> dict | None:
    """{"in", "out"} (USD per 1M tokens) of a ModelInfo, or None unless both prices are known."""
    if info.input_per_m is None or info.output_per_m is None:
        return None
    return {"in": info.input_per_m, "out": info.output_per_m}


def info_label(info: ModelInfo) -> str:
    """Short price column text of a model: 'In $0.80 / Out $1.60' or 'price unknown'."""
    return short_price(info_price(info))


class InfoDelegate(QStyledItemDelegate):
    """Draws the model name (elided in the middle when too long) and, right-aligned, the INFO_ROLE text.

    The item text itself stays the plain model name, so matching and ``currentText`` are unaffected.
    ``fit_view``: never ask for more width than the view's viewport (lists that must not scroll
    sideways, e.g. the provider list – the name is elided instead)."""

    def __init__(self, parent=None, fit_view: bool = False):
        super().__init__(parent)
        self.fit_view = fit_view

    def paint(self, painter: QPainter, option: QStyleOptionViewItem,
              index: QModelIndex | QPersistentModelIndex) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        name, info = opt.text, str(index.data(INFO_ROLE) or "")
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)
        rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, widget).adjusted(4, 0, -4, 0)
        fm = QFontMetrics(opt.font)
        info_w = fm.horizontalAdvance(info) if info else 0
        name_full = fm.horizontalAdvance(name)
        if info and name_full + INFO_GAP + info_w > rect.width():
            # too narrow for both: the info gets at most half, the name keeps the rest (both elided)
            info_w = min(info_w, max(rect.width() - INFO_GAP - name_full, rect.width() // 2 - INFO_GAP))
            info = fm.elidedText(info, Qt.TextElideMode.ElideRight, info_w)
        name_w = max(0, rect.width() - (info_w + INFO_GAP if info else 0))
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        role = QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text
        painter.save()
        painter.setFont(opt.font)
        painter.setPen(opt.palette.color(role))
        align = Qt.AlignmentFlag.AlignVCenter
        painter.drawText(QRect(rect.left(), rect.top(), name_w, rect.height()), align | Qt.AlignmentFlag.AlignLeft,
                         fm.elidedText(name, Qt.TextElideMode.ElideMiddle, name_w))
        if info:
            if not selected:
                painter.setPen(QColor(current_tokens().muted))
            painter.drawText(rect, align | Qt.AlignmentFlag.AlignRight, info)
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex):
        size = super().sizeHint(option, index)
        info = index.data(INFO_ROLE)
        if info:
            size.setWidth(size.width() + QFontMetrics(option.font).horizontalAdvance(str(info)) + INFO_GAP)
        view = option.widget
        if self.fit_view and isinstance(view, QAbstractItemView):
            size.setWidth(min(size.width(), max(view.viewport().width(), 1)))
        return size


def _available_width(widget: QWidget) -> int:
    screen = widget.screen() or QGuiApplication.primaryScreen()
    return screen.availableGeometry().width() - 2 * SCREEN_MARGIN if screen is not None else 1600


class SearchableCombo(QComboBox):
    """Editable combo box whose typed text filters the models (substring, case-insensitive).

    Free text is allowed. Enter is handled here (``entered`` is emitted with the current text) so it never
    triggers the dialog's default button; picking a model from the completer popup or the drop-down list
    emits ``picked``.
    """
    entered = Signal(str)
    picked = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setMaxVisibleItems(20)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(20)
        completer = QCompleter(self.model(), self)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        completer.setMaxVisibleItems(15)
        self.setCompleter(completer)
        self._picked: str | None = None
        self._content_width = 0                   # widest entry (name + price column), pixels
        completer.activated[str].connect(self._on_pick)
        self.textActivated.connect(self._on_pick)
        for view in (self.view(), completer.popup()):
            view.setItemDelegate(InfoDelegate(view))
            view.setMouseTracking(True)           # hover highlight + tooltips
            view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
            view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        completer.popup().installEventFilter(self)

    # --------------------------------------------------------------- picking
    def _on_pick(self, text: str) -> None:
        """A mouse pick fires both the completer and the combo; emit ``picked`` once, after Qt set the text."""
        if self._picked is None:
            QTimer.singleShot(0, self._emit_picked)
        self._picked = text

    def _emit_picked(self) -> None:
        text, self._picked = self._picked, None
        if text and text.strip():
            self.picked.emit(text.strip())

    # ---------------------------------------------------------------- display
    def setCurrentText(self, text: str) -> None:            # noqa: N802 (Qt name)
        """Long model ids ("provider/org/model") show their start, not their end, when not edited."""
        super().setCurrentText(text)
        self.show_start()

    def show_start(self) -> None:
        if not self.lineEdit().hasFocus():
            self.lineEdit().setCursorPosition(0)

    def focusOutEvent(self, event) -> None:                  # noqa: N802
        super().focusOutEvent(event)
        self.lineEdit().setCursorPosition(0)

    # ---------------------------------------------------------------- models
    def set_models(self, models: list[str], text: str | None = None, info: dict[str, str] | None = None,
                   tips: dict[str, str] | None = None) -> None:
        """Replace the offered models; keeps the typed text unless `text` is given.

        `info`: optional extra text per model (e.g. its price), shown right-aligned next to the name.
        `tips`: optional tooltip per model (default: the full model id)."""
        keep = self.currentText() if text is None else text
        self.blockSignals(True)
        self.clear()
        self.addItems(models)
        for i, name in enumerate(models):
            if info and name in info:
                self.setItemData(i, info[name], INFO_ROLE)
            self.setItemData(i, (tips or {}).get(name) or name, Qt.ItemDataRole.ToolTipRole)
        self.blockSignals(False)
        self.setCurrentText(keep)
        self._update_popup_width()

    def set_model_infos(self, infos: list[ModelInfo], text: str | None = None) -> None:
        """Offer `infos` with their price column and tooltip (full id, prices, context)."""
        self.set_models([i.id for i in infos], text, {i.id: info_label(i) for i in infos},
                        {i.id: model_tooltip(i) for i in infos})

    def entries(self) -> list[str]:
        """The texts the drop-down shows (model name + price info)."""
        return [entry_text(self.model().index(i, 0)) for i in range(self.count())]

    def items(self) -> list[str]:
        return [self.itemText(i) for i in range(self.count())]

    # ----------------------------------------------------------- popup width
    def content_width(self) -> int:
        """Width the widest entry needs (name + price column + popup frame)."""
        return self._content_width

    def popup_width(self) -> int:
        """Width of the drop-down / search popup: widest entry, capped by the screen, at least the field."""
        return max(self.width(), min(self._content_width, _available_width(self)))

    def _update_popup_width(self) -> None:
        fm = QFontMetrics(self.view().font())
        widest = 0
        for i in range(self.count()):
            w = fm.horizontalAdvance(self.itemText(i))
            info = self.itemData(i, INFO_ROLE)
            if info:
                w += fm.horizontalAdvance(str(info)) + INFO_GAP
            widest = max(widest, w)
        self._content_width = widest + POPUP_PADDING if widest else 0
        self.view().setMinimumWidth(min(self._content_width, _available_width(self)))
        self.completer().popup().setMinimumWidth(min(self._content_width, _available_width(self)))

    def showPopup(self) -> None:
        self.view().setMinimumWidth(min(self._content_width, _available_width(self)))
        super().showPopup()
        self._fit_on_screen(self.view().window())

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self.completer().popup() and event.type() == QEvent.Type.Show:
            self._fit_on_screen(obj)                # type: ignore[arg-type]
        return super().eventFilter(obj, event)

    def _fit_on_screen(self, popup: QWidget) -> None:
        """Widen the popup to popup_width() and keep it inside the screen."""
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        geo = popup.geometry()
        width = max(geo.width(), self.popup_width())
        x = geo.x()
        if x + width > area.right() - SCREEN_MARGIN:
            x = max(area.left() + SCREEN_MARGIN, area.right() - SCREEN_MARGIN - width)
        if (x, width) != (geo.x(), geo.width()):
            popup.setGeometry(x, geo.y(), width, geo.height())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            popup = self.completer().popup()
            if popup.isVisible():
                idx = popup.currentIndex()
                popup.hide()
                if idx.isValid():
                    self.setCurrentText(str(idx.data()))
            self.entered.emit(self.currentText().strip())
            return
        super().keyPressEvent(event)


def fetch_models(url: str, key: str, on_done: Callable[[list], None], on_failed: Callable[[str], None],
                 on_finished: Callable[[], None] | None = None,
                 on_resolved: Callable[[str, str], None] | None = None,
                 api: str = "openai") -> Job:
    """Load the model list (list[ModelInfo], with prices if known) of a provider server in a
    background Job. For OpenAI-compatible servers, resolves a bare URL to ``<url>/v1`` when needed;
    for ``api='anthropic'``, skips ``/v1`` resolution and lists models via ``AnthropicMessages``.

    The Job has no parent and stays referenced until its thread ends, so closing the dialog that started it
    is safe. Callbacks run on the GUI thread."""
    def run(log, should_stop):
        if api == "anthropic":
            resolved_url, note = url, None
            pcfg = {"url": resolved_url, "api": "anthropic"}
        else:
            resolved_url, note = _llm.resolve_api_url(url, key)
            pcfg = {"url": resolved_url}
        infos = _llm.make_client(pcfg, key).list_model_infos(timeout=LIST_TIMEOUT)
        return infos, resolved_url, note

    def handle_done(payload) -> None:
        infos, resolved_url, note = payload
        if note and on_resolved is not None:
            on_resolved(resolved_url, note)
        on_done(infos)

    job = Job(run)
    job.done.connect(handle_done)
    job.failed.connect(on_failed)
    if on_finished is not None:
        job.finished.connect(on_finished)

    def cleanup() -> None:
        job.wait(1000)
        _running.discard(job)
        job.deleteLater()
    job.finished.connect(cleanup)
    _running.add(job)
    job.start()
    return job


def active_jobs() -> list[Job]:
    """Running model-list fetch jobs."""
    return [job for job in list(_running) if job.is_running()]


def chat_models(infos: object) -> list[ModelInfo]:
    """The chat models of a fetch result (tolerates plain model names)."""
    if not isinstance(infos, list):
        return []
    out = []
    for i in infos:
        if isinstance(i, str) and i.strip():
            out.append(ModelInfo(i.strip()))
        elif isinstance(i, ModelInfo) and i.chat:
            out.append(i)
    return out
