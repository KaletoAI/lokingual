"""Shared reusable GUI widgets: WaitDialog, ElidedLabel, CompactEdit, EmptyState and BannerLabel."""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QCloseEvent, QIcon, QPainter, QResizeEvent
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .icons import icon
from .theme import SPACE_LG, SPACE_MD, SPACE_SM, SPACE_XS, set_role

__all__ = ["BannerLabel", "CompactEdit", "ElidedLabel", "EmptyState", "WaitDialog"]


class WaitDialog(QDialog):
    """Modal "please wait" dialog the user cannot close; used while a task finishes before quitting."""

    def __init__(self, text: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Please wait")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.CustomizeWindowHint | Qt.WindowType.WindowTitleHint)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._may_close = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE_LG, SPACE_MD, SPACE_LG, SPACE_MD)
        lay.setSpacing(SPACE_SM)
        label = QLabel(text)
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(label)
        bar = QProgressBar()
        bar.setRange(0, 0)
        lay.addWidget(bar)
        self.label = label

    def finish(self) -> None:
        self._may_close = True
        self.accept()

    def reject(self) -> None:                       # Escape
        if self._may_close:
            super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._may_close:
            event.accept()
        else:
            event.ignore()


class ElidedLabel(QLabel):
    """One line of segments; segments marked elidable (paths) are shortened in the middle to fit, the
    others stay whole. ``text()`` and the tooltip give the full text."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._segments: list[tuple[str, bool]] = []
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)

    def set_segments(self, segments: list[tuple[str, bool]], tooltip: str | None = None) -> None:
        self._segments = [(str(t), bool(e)) for t, e in segments]
        self.setToolTip(tooltip if tooltip is not None else self.text())
        self._relayout()

    def setText(self, text: str) -> None:       # noqa: N802 (Qt name)
        self.set_segments([(text, True)])

    def text(self) -> str:                         # noqa: D401 – the full, unelided text
        return "".join(t for t, _ in self._segments)

    def shown_text(self) -> str:
        """What is actually displayed (possibly elided)."""
        return super().text()

    def minimumSizeHint(self) -> QSize:            # noqa: N802 (Qt name)
        hint = super().minimumSizeHint()
        hint.setWidth(40)
        return hint

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._relayout()

    def _relayout(self) -> None:
        fm = self.fontMetrics()
        width = max(0, self.contentsRect().width() - SPACE_XS)
        full = self.text()
        if fm.horizontalAdvance(full) <= width:
            QLabel.setText(self, full)
            return
        fixed = sum(fm.horizontalAdvance(t) for t, e in self._segments if not e)
        elidable = [t for t, e in self._segments if e]
        total = sum(fm.horizontalAdvance(t) for t in elidable) or 1
        room = max(0, width - fixed)
        parts = []
        for t, e in self._segments:
            if e:
                share = int(room * fm.horizontalAdvance(t) / total)
                parts.append(fm.elidedText(t, Qt.TextElideMode.ElideMiddle, max(share, fm.horizontalAdvance("…"))))
            else:
                parts.append(t)
        text = "".join(parts)
        if fm.horizontalAdvance(text) > width:          # even the fixed parts do not fit: cut at the end
            text = fm.elidedText(text, Qt.TextElideMode.ElideRight, width)
        QLabel.setText(self, text)


class CompactEdit(QPlainTextEdit):
    """A text editor that asks for about ``lines`` lines (QPlainTextEdit's default hint is ~12 lines);
    it still grows with the available space."""

    def __init__(self, lines: int, parent: QWidget | None = None):
        super().__init__(parent)
        self._lines = lines

    def _height(self, lines: int) -> int:
        margins = self.contentsMargins().top() + self.contentsMargins().bottom()
        return self.fontMetrics().lineSpacing() * lines + 2 * int(self.document().documentMargin()) + margins

    def sizeHint(self) -> QSize:
        return QSize(super().sizeHint().width(), self._height(self._lines))

    def minimumSizeHint(self) -> QSize:
        return QSize(super().minimumSizeHint().width(), self._height(2))


class _IconDisplay(QWidget):
    """Fixed-size widget that paints a theme-aware QIcon on every repaint."""

    def __init__(self, qicon: QIcon, px: int, parent: QWidget | None = None):
        super().__init__(parent)
        self._icon = qicon
        self.setFixedSize(px, px)

    def paintEvent(self, _event) -> None:          # noqa: N802 (Qt name)
        if self._icon.isNull():
            return
        painter = QPainter(self)
        self._icon.paint(painter, self.rect())
        painter.end()


class EmptyState(QWidget):
    """Centered card with a 40 px muted icon, bold headline, muted hint and optional primary button."""

    ICON_SIZE = 40
    MAX_CARD_WIDTH = 480

    def __init__(
        self,
        icon_name: str = "empty",
        headline: str = "",
        hint: str = "",
        button_text: str | None = None,
        on_click: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._icon_name = icon_name
        card = QWidget(self)
        card.setMaximumWidth(self.MAX_CARD_WIDTH)
        card_lay = QVBoxLayout(card)
        card_lay.setContentsMargins(SPACE_LG, SPACE_LG, SPACE_LG, SPACE_LG)
        card_lay.setSpacing(SPACE_SM)

        self.icon_widget = _IconDisplay(icon(icon_name, "muted"), self.ICON_SIZE, card)
        icon_row = QHBoxLayout()
        icon_row.setContentsMargins(0, 0, 0, SPACE_XS)
        icon_row.addStretch(1)
        icon_row.addWidget(self.icon_widget)
        icon_row.addStretch(1)
        card_lay.addLayout(icon_row)

        self.headline_label = QLabel(card)
        self.headline_label.setTextFormat(Qt.TextFormat.PlainText)
        self.headline_label.setWordWrap(True)
        self.headline_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        font = self.headline_label.font()
        font.setBold(True)
        self.headline_label.setFont(font)
        card_lay.addWidget(self.headline_label)

        self.hint_label = QLabel(card)
        self.hint_label.setTextFormat(Qt.TextFormat.PlainText)
        self.hint_label.setWordWrap(True)
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_role(self.hint_label, "muted")
        card_lay.addWidget(self.hint_label)

        self._button: QPushButton | None = None
        if button_text:
            btn = QPushButton(button_text, card)
            set_role(btn, "primary")
            btn.setMinimumHeight(32)
            if on_click is not None:
                btn.clicked.connect(lambda _checked=False: on_click())
            btn_row = QHBoxLayout()
            btn_row.setContentsMargins(0, SPACE_XS, 0, 0)
            btn_row.addStretch(1)
            btn_row.addWidget(btn)
            btn_row.addStretch(1)
            card_lay.addLayout(btn_row)
            self._button = btn

        self.setProperty("button", self._button)
        self.set_text(headline, hint)

        h_row = QHBoxLayout()
        h_row.setContentsMargins(0, 0, 0, 0)
        h_row.addStretch(1)
        h_row.addWidget(card, 1)
        h_row.addStretch(1)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SPACE_LG, SPACE_LG, SPACE_LG, SPACE_LG)
        outer.addStretch(1)
        outer.addLayout(h_row)
        outer.addStretch(2)

    @property
    def button(self) -> QPushButton | None:
        return self._button

    def set_text(self, headline: str, hint: str = "") -> None:
        self.headline_label.setText(headline)
        self.headline_label.setVisible(bool(headline) or not bool(hint))
        self.hint_label.setText(hint)
        self.hint_label.setVisible(bool(hint))


class BannerLabel(QLabel):
    """Semantic banner QLabel ('banner-warning' / 'banner-error' / 'banner-success') with a leading SVG icon."""

    ICON_SIZE = 16

    def __init__(
        self,
        text: str = "",
        role: str = "banner-warning",
        icon_name: str | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(text, parent)
        sem = "error" if "error" in role else ("success" if "success" in role else "warning")
        self._icon = icon(icon_name or sem, sem)
        if not self._icon.isNull():
            self.setContentsMargins(self.ICON_SIZE + SPACE_SM, 0, 0, 0)
        set_role(self, role)

    def paintEvent(self, event) -> None:           # noqa: N802 (Qt name)
        super().paintEvent(event)
        if self._icon.isNull():
            return
        painter = QPainter(self)
        line_h = self.fontMetrics().height()
        top_pad = 6
        y = top_pad + max(0, (line_h - self.ICON_SIZE) // 2)
        if self.height() < 2 * top_pad + line_h + SPACE_XS:
            y = max(0, (self.height() - self.ICON_SIZE) // 2)
        self._icon.paint(painter, QRect(SPACE_SM, y, self.ICON_SIZE, self.ICON_SIZE))
        painter.end()
