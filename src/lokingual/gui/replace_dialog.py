"""Search & replace in translations: options, live preview of the changes, then apply."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QRadioButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from ..core import replace
from .theme import current_tokens, set_role

PREVIEW_ROWS = 300                     # changes listed in the preview (all are applied)
PREVIEW_DELAY_MS = 250


def _one_line(text: str) -> str:
    return text.replace("\r\n", "⏎").replace("\n", "⏎")


class ReplaceDialog(QDialog):
    """``shown`` / ``everything``: ``(source, translation)`` pairs of finished translations in the
    rows the filters show / in all rows. After ``exec()`` == Accepted, ``changes()`` holds what to
    apply (skipped changes included, with their reason)."""

    def __init__(self, shown: list[tuple[str, str]], everything: list[tuple[str, str]],
                 find: str = "", parent: QWidget | None = None, *, plain_brackets: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Replace in translations")
        self.resize(820, 560)
        self._shown, self._all = shown, everything
        self._plain_brackets = plain_brackets
        self._changes: list[replace.Change] = []
        self.find_edit = QLineEdit(find, self)
        self.find_edit.setPlaceholderText("Text to find in the translations")
        self.replace_edit = QLineEdit(self)
        self.replace_edit.setPlaceholderText("Replace with (empty = delete)")
        self.regex_cb = QCheckBox("Regular expression", self)
        self.regex_cb.setToolTip("Python regular expression; the replacement may use \\1 or \\g<name>")
        self.case_cb = QCheckBox("Match case", self)
        self.word_cb = QCheckBox("Whole words", self)
        self.shown_rb = QRadioButton(f"Rows shown by the filters ({len(shown):,})", self)
        self.all_rb = QRadioButton(f"All rows ({len(everything):,})", self)
        self.shown_rb.setChecked(True)
        form = QFormLayout()
        form.addRow("Find:", self.find_edit)
        form.addRow("Replace with:", self.replace_edit)
        opts = QHBoxLayout()
        for w in (self.regex_cb, self.case_cb, self.word_cb):
            opts.addWidget(w)
        opts.addStretch(1)
        form.addRow("", opts)
        scope = QHBoxLayout()
        scope.addWidget(self.shown_rb)
        scope.addWidget(self.all_rb)
        scope.addStretch(1)
        form.addRow("In:", scope)
        self.summary = QLabel(self)
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.preview = QTableWidget(0, 2, self)
        self.preview.setHorizontalHeaderLabels(["Before", "After"])
        self.preview.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.preview.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.preview.verticalHeader().setVisible(False)
        self.preview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preview.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.preview.setWordWrap(False)
        self.buttons = QDialogButtonBox(self)
        self.apply_btn = self.buttons.addButton("Replace", QDialogButtonBox.ButtonRole.AcceptRole)
        set_role(self.apply_btn, "primary")
        self.buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.summary)
        layout.addWidget(self.preview, 1)
        layout.addWidget(QLabel("Status and model of the translations stay; a backup of the translation "
                                "memory is made first.", self))
        layout.addWidget(self.buttons)
        self._timer = QTimer(self, singleShot=True, interval=PREVIEW_DELAY_MS, timeout=self.update_preview)
        for w in (self.find_edit, self.replace_edit):
            w.textChanged.connect(lambda _t: self._timer.start())
        for w in (self.regex_cb, self.case_cb, self.word_cb, self.shown_rb):
            w.toggled.connect(lambda _c: self._timer.start())
        self.update_preview()

    def options(self) -> dict:
        return {"regex": self.regex_cb.isChecked(), "case": self.case_cb.isChecked(),
                "whole_word": self.word_cb.isChecked()}

    def changes(self) -> list[replace.Change]:
        return list(self._changes)

    def update_preview(self) -> None:
        self._timer.stop()
        self._changes = []
        self.preview.setRowCount(0)
        find = self.find_edit.text()
        if not find:
            self.summary.setText("Enter the text to find.")
            self.apply_btn.setEnabled(False)
            return
        opts = self.options()
        try:
            pattern = replace.compile_pattern(find, **opts)
            rows = self._shown if self.shown_rb.isChecked() else self._all
            self._changes = replace.plan(rows, pattern, self.replace_edit.text(), opts["regex"],
                                         self._plain_brackets)
        except ValueError as e:
            self.summary.setText(str(e).capitalize())
            set_role(self.summary, "error")
            self.apply_btn.setEnabled(False)
            return
        set_role(self.summary, None)
        ok = [c for c in self._changes if not c.skip]
        skipped = len(self._changes) - len(ok)
        text = f"{len(ok):,} translation{'s' if len(ok) != 1 else ''} will change."
        if skipped:
            text += (f" {skipped:,} skipped (marked red): the change would break placeholders "
                     f"or empty the translation.")
        if len(self._changes) > PREVIEW_ROWS:
            text += f" The list shows the first {PREVIEW_ROWS:,}."
        self.summary.setText(text)
        self.apply_btn.setEnabled(bool(ok))
        shown = self._changes[:PREVIEW_ROWS]
        self.preview.setRowCount(len(shown))
        for n, c in enumerate(shown):
            for col, val in enumerate((c.old, c.new)):
                item = QTableWidgetItem(_one_line(val))
                item.setToolTip(f"Source: {c.source}" + (f"\n\nSkipped: {c.skip}" if c.skip else ""))
                if c.skip:
                    item.setForeground(QColor(current_tokens().error))
                self.preview.setItem(n, col, item)
