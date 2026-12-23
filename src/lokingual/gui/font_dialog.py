"""Tools › Check fonts…: can the game's fonts show the translation? Optionally pick a
replacement font (Ren'Py: deploy switches the translation to it)."""
from __future__ import annotations

import os
import unicodedata

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QFileDialog, QGroupBox, QHBoxLayout,
                               QHeaderView, QLabel, QListWidget, QMessageBox, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ..core import fonts
from .theme import current_tokens, set_role
from .workers import Job, detach


def suggestion_chars(needed) -> set[str]:
    """Characters a replacement font must have: letters, digits and punctuation of the
    translations (symbols such as ♥ often come from the game's own font tricks)."""
    return {ch for ch in needed if ch.isalnum() or unicodedata.category(ch)[0] == "P"}


class FontDialog(QDialog):
    def __init__(self, workspace, parent: QWidget | None = None):
        super().__init__(parent)
        self.ws = workspace
        self.setWindowTitle(f"Fonts – {workspace.name}")
        self.resize(820, 520)
        self._job: Job | None = None
        self._needed = None
        self.replaceable = bool(getattr(workspace.plugin, "font_replacement", False))
        self.status = QLabel("Checking the fonts…", self)
        self.status.setWordWrap(True)
        self.table = QTableWidget(0, 2, self)
        self.table.setHorizontalHeaderLabels(["Font", "Result"])
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        layout = QVBoxLayout(self)
        layout.addWidget(self.status)
        layout.addWidget(self.table, 1)
        if self.replaceable:
            box = QGroupBox("Replacement font", self)
            bl = QVBoxLayout(box)
            self.font_label = QLabel(box)
            self.font_label.setWordWrap(True)
            self.font_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row = QHBoxLayout()
            self.choose_btn = QPushButton("Choose font file…", box)
            self.choose_btn.clicked.connect(self.choose_file)
            self.find_btn = QPushButton("Find installed fonts", box)
            self.find_btn.setToolTip("List the installed fonts that have every letter of the translation")
            self.find_btn.clicked.connect(self.find_installed)
            self.remove_btn = QPushButton("Use the game's fonts", box)
            self.remove_btn.clicked.connect(lambda: self.set_font(""))
            for b in (self.choose_btn, self.find_btn, self.remove_btn):
                row.addWidget(b)
            row.addStretch(1)
            self.suggestions = QListWidget(box)
            self.suggestions.setVisible(False)
            self.suggestions.itemDoubleClicked.connect(lambda item: self.set_font(item.text()))
            self.use_btn = QPushButton("Use selected font", box)
            self.use_btn.setVisible(False)
            self.use_btn.clicked.connect(self._use_selected)
            bl.addWidget(QLabel("Deploy shows the translation in this font (the game's files stay unchanged; "
                                "the font is copied next to the translation). Deploy again after a change.", box))
            bl.addWidget(self.font_label)
            bl.addLayout(row)
            bl.addWidget(self.suggestions)
            bl.addWidget(self.use_btn)
            layout.addWidget(box)
            self._show_font()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh()

    # ------------------------------------------------------------ check
    def _start(self, fn, on_done) -> None:
        if self._job is not None:
            return
        job = Job(fn, self)
        self._job = job
        job.done.connect(on_done)
        job.failed.connect(lambda msg: self.status.setText(msg))
        job.finished.connect(lambda: setattr(self, "_job", None))
        job.finished.connect(lambda: self._busy(False))
        self._busy(True)
        job.start()

    def _busy(self, busy: bool) -> None:
        if self.replaceable:
            for b in (self.choose_btn, self.find_btn, self.remove_btn, self.use_btn, self.suggestions):
                b.setEnabled(not busy)
            if not busy:
                self.remove_btn.setEnabled(bool(self.ws.replacement_font()))

    def refresh(self) -> None:
        self.status.setText("Checking the fonts…")
        set_role(self.status, None)

        def work(log, should_stop):
            needed = self.ws.translated_chars()
            return needed, self.ws.font_report(needed)
        self._start(work, self._show_report)

    def _show_report(self, result) -> None:
        needed, reports = result
        self._needed = needed
        self.table.setRowCount(len(reports))
        bad = 0
        for n, r in enumerate(reports):
            self.table.setItem(n, 0, QTableWidgetItem(r.label))
            item = QTableWidgetItem(r.summary())
            if r.missing:
                item.setForeground(current_tokens_color("error"))
                bad += 1
            item.setToolTip(r.summary(limit=200))
            self.table.setItem(n, 1, item)
        if not needed:
            text = "No translations yet – nothing to check."
        elif not reports:
            text = "No font files found in the game (it may use fonts of the system)."
        elif bad and getattr(self.ws.plugin, "font_fallback", False):
            text = (f"{bad} font(s) lack characters of the translation ({len(needed):,} different characters "
                    f"are used). This engine shows such characters in a font of the player's system: "
                    f"they appear, but may look different from the rest of the text.")
        elif bad:
            text = (f"{bad} font(s) lack characters of the translation ({len(needed):,} different characters "
                    f"are used). Missing characters usually show as boxes or not at all.")
        else:
            text = f"All fonts have the {len(needed):,} different characters of the translation."
        self.status.setText(text)
        set_role(self.status, "warning" if bad else None)

    # ------------------------------------------------------------ replacement
    def _show_font(self) -> None:
        path = self.ws.replacement_font()
        if path and not os.path.isfile(path):
            self.font_label.setText(f"{path} – file not found")
        else:
            self.font_label.setText(path or "None – the game's own fonts are used.")
        self.remove_btn.setEnabled(bool(path))

    def set_font(self, path: str) -> None:
        if path:
            try:
                fonts.cmap_of_file(path)
            except fonts.FontError as e:
                QMessageBox.warning(self, "Replacement font", f"This font cannot be used: {e}")
                return
        self.ws.set_replacement_font(path or None)
        self._show_font()
        self.refresh()

    def choose_file(self) -> None:
        start = (fonts.system_font_dirs() or [""])[0]
        path, _ = QFileDialog.getOpenFileName(self, "Choose a font", start, "Fonts (*.ttf *.otf *.ttc)")
        if path:
            self.set_font(path)

    def find_installed(self) -> None:
        want = suggestion_chars(self._needed or {})
        if not want:
            QMessageBox.information(self, "Replacement font", "No translations yet – nothing to match.")
            return
        self.status.setText("Looking through the installed fonts…")
        self._start(lambda log, should_stop: fonts.suggest_fonts(want, should_stop=should_stop),
                    self._show_suggestions)

    def _show_suggestions(self, paths) -> None:
        self.suggestions.clear()
        self.suggestions.addItems(list(paths or []))
        self.suggestions.setVisible(True)
        self.use_btn.setVisible(True)
        if paths:
            self.suggestions.setCurrentRow(0)
            self.status.setText(f"{len(paths)} installed font(s) have every letter of the translation – "
                                "the most common ones first.")
        else:
            self.status.setText("No installed font has every letter of the translation. "
                                "Install one (e.g. Noto Sans) or choose a file.")

    def _use_selected(self) -> None:
        item = self.suggestions.currentItem()
        if item is not None:
            self.set_font(item.text())

    def reject(self) -> None:
        if self._job is not None:
            detach(self._job)
            self._job = None
        super().reject()


def current_tokens_color(name: str):
    from PySide6.QtGui import QColor
    return QColor(getattr(current_tokens(), name))
