"""Glossary editor: terms of this game and terms shared by all games (per target language)."""
from __future__ import annotations

import json
import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
                               QHeaderView, QLabel, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
                               QTabWidget, QVBoxLayout, QWidget)

from ..core import glossary as g
from .theme import set_role

COL_TERM, COL_TRANSLATION, COL_KEEP, COL_CASE, COL_GENDER, COL_NOTE = range(6)
HEADERS = ["Term (source)", "Translation", "Keep as is", "Match case", "Character", "Note for the model"]
GENDER_CHOICES = [("", "–"), ("m", "male"), ("f", "female"), ("n", "neutral")]


class TermTable(QTableWidget):
    """One glossary file as an editable table."""

    def __init__(self, terms: list[g.Term], parent: QWidget | None = None):
        super().__init__(0, len(HEADERS), parent)
        self.setHorizontalHeaderLabels(HEADERS)
        hdr = self.horizontalHeader()
        for c in (COL_TERM, COL_TRANSLATION, COL_NOTE):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Stretch)
        for c in (COL_KEEP, COL_CASE, COL_GENDER):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.horizontalHeaderItem(COL_KEEP).setToolTip("Names and terms the translation keeps unchanged")
        self.horizontalHeaderItem(COL_CASE).setToolTip("Only match the term with exactly this case")
        self.horizontalHeaderItem(COL_GENDER).setToolTip(
            "Gender of a character: the model uses it for pronouns and word forms")
        self.verticalHeader().setVisible(False)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSortingEnabled(False)
        for t in terms:
            self.add_term(t)

    def add_term(self, t: g.Term | None = None) -> int:
        t = t or g.Term("")
        row = self.rowCount()
        self.insertRow(row)
        self.setItem(row, COL_TERM, QTableWidgetItem(t.term))
        self.setItem(row, COL_TRANSLATION, QTableWidgetItem(t.translation))
        for col, val in ((COL_KEEP, t.keep), (COL_CASE, t.case)):
            item = QTableWidgetItem()
            item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            item.setCheckState(Qt.CheckState.Checked if val else Qt.CheckState.Unchecked)
            self.setItem(row, col, item)
        combo = QComboBox(self)
        for key, label in GENDER_CHOICES:
            combo.addItem(label, key)
        combo.setCurrentIndex(max(0, combo.findData(t.gender)))
        self.setCellWidget(row, COL_GENDER, combo)
        note = QTableWidgetItem(t.note)
        note.setData(Qt.ItemDataRole.UserRole, t.speaker)
        self.setItem(row, COL_NOTE, note)
        return row

    def terms(self) -> list[g.Term]:
        out = []
        for r in range(self.rowCount()):
            def text(c: int) -> str:
                it = self.item(r, c)
                return it.text().strip() if it is not None else ""

            def checked(c: int) -> bool:
                it = self.item(r, c)
                return it is not None and it.checkState() == Qt.CheckState.Checked
            term = text(COL_TERM)
            if not term:
                continue
            combo = self.cellWidget(r, COL_GENDER)
            note_item = self.item(r, COL_NOTE)
            t = g.Term.from_dict({"term": term, "translation": text(COL_TRANSLATION), "keep": checked(COL_KEEP),
                                  "case": checked(COL_CASE), "note": text(COL_NOTE),
                                  "gender": combo.currentData() if combo is not None else "",
                                  "speaker": bool(note_item.data(Qt.ItemDataRole.UserRole)) if note_item else False})
            if t:
                out.append(t)
        return out

    def find_term(self, term: str) -> int:
        key = term.casefold()
        for r in range(self.rowCount()):
            it = self.item(r, COL_TERM)
            if it is not None and it.text().strip().casefold() == key:
                return r
        return -1


def duplicates(terms: list[g.Term]) -> list[str]:
    seen, dup = set(), []
    for t in terms:
        if t.key in seen and t.term not in dup:
            dup.append(t.term)
        seen.add(t.key)
    return dup


class GlossaryDialog(QDialog):
    """Edit both glossary files of a workspace. ``new_term`` adds (or selects) that term in the
    game's table, e.g. from the review window."""

    def __init__(self, workspace, parent: QWidget | None = None, new_term: str = ""):
        super().__init__(parent)
        self.ws = workspace
        self.setWindowTitle(f"Glossary – {workspace.name} ({workspace.lang})")
        self.resize(900, 560)
        self.game_path, self.shared_path = workspace.glossary_paths()
        self.tables: dict[str, TermTable] = {}
        self.errors: dict[str, str] = {}
        self.tabs = QTabWidget(self)
        for key, title, path in (("game", "This game", self.game_path), ("shared", "All games", self.shared_path)):
            try:
                terms = g.load_terms(path)
            except ValueError as e:
                terms, self.errors[key] = [], str(e)
            table = TermTable(terms, self)
            self.tables[key] = table
            page = QWidget(self)
            lay = QVBoxLayout(page)
            if key in self.errors:
                warn = QLabel(f"This glossary file could not be read and is not changed: {self.errors[key]}", page)
                warn.setWordWrap(True)
                set_role(warn, "error")
                lay.addWidget(warn)
                table.setEnabled(False)
            lay.addWidget(table)
            self.tabs.addTab(page, title)
        intro = QLabel(
            "Terms found in a text are sent with it to the model. \"Keep as is\" keeps names unchanged; "
            "\"Character\" tells the model a person's gender. Terms of this game take precedence over "
            "terms for all games. Changes apply to the next translation run; the review can show "
            "translations that do not follow the glossary (filter \"Glossary\").", self)
        intro.setWordWrap(True)
        add_btn = QPushButton("Add term", self)
        add_btn.clicked.connect(lambda: self._add_and_edit())
        del_btn = QPushButton("Remove selected", self)
        del_btn.clicked.connect(self.remove_selected)
        imp_btn = QPushButton("Import…", self)
        imp_btn.setToolTip("Add the terms of a glossary file (e.g. one shared by another player)")
        imp_btn.clicked.connect(self.import_file)
        exp_btn = QPushButton("Export…", self)
        exp_btn.setToolTip("Save the terms of this tab as a file to share")
        exp_btn.clicked.connect(self.export_file)
        self.extra_buttons = QHBoxLayout()
        for b in (add_btn, del_btn, imp_btn, exp_btn):
            self.extra_buttons.addWidget(b)
        self.extra_buttons.addStretch(1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
                                        self)
        self.buttons.accepted.connect(self.save)
        self.buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addWidget(self.tabs, 1)
        layout.addLayout(self.extra_buttons)
        layout.addWidget(self.buttons)
        if new_term.strip():
            self.add_or_select(new_term.strip())

    def current_table(self) -> TermTable:
        return self.tables["game" if self.tabs.currentIndex() == 0 else "shared"]

    def _add_and_edit(self, term: str = "") -> None:
        table = self.current_table()
        if not table.isEnabled():
            return
        row = table.add_term(g.Term(term))
        table.setCurrentCell(row, COL_TRANSLATION if term else COL_TERM)
        table.editItem(table.item(row, COL_TRANSLATION if term else COL_TERM))

    def add_or_select(self, term: str) -> None:
        self.tabs.setCurrentIndex(0)
        table = self.tables["game"]
        row = table.find_term(term)
        if row < 0:
            self._add_and_edit(term)
        else:
            table.setCurrentCell(row, COL_TRANSLATION)

    def remove_selected(self) -> None:
        table = self.current_table()
        for r in sorted({i.row() for i in table.selectedIndexes()}, reverse=True):
            table.removeRow(r)

    def import_file(self) -> None:
        table = self.current_table()
        if not table.isEnabled():
            return
        path, _ = QFileDialog.getOpenFileName(self, "Import glossary", "", "Glossary (*.json);;All files (*)")
        if not path:
            return
        try:
            terms = g.load_terms(path)
        except ValueError as e:
            QMessageBox.warning(self, "Import glossary", str(e))
            return
        added = 0
        for t in terms:
            if table.find_term(t.term) < 0:
                table.add_term(t)
                added += 1
        QMessageBox.information(self, "Import glossary",
                                f"{added} term(s) added, {len(terms) - added} already present (kept unchanged).")

    def export_file(self) -> None:
        terms = self.current_table().terms()
        path, _ = QFileDialog.getSaveFileName(self, "Export glossary", f"glossary-{self.ws.lang}.json",
                                              "Glossary (*.json)")
        if not path:
            return
        try:
            g.save_terms(path, terms)
        except OSError as e:
            QMessageBox.warning(self, "Export glossary", str(e))

    def save(self) -> None:
        plans = []
        for key, path in (("game", self.game_path), ("shared", self.shared_path)):
            if key in self.errors:
                continue
            terms = self.tables[key].terms()
            dup = duplicates(terms)
            if dup:
                self.tabs.setCurrentIndex(0 if key == "game" else 1)
                QMessageBox.warning(self, "Glossary", "These terms appear more than once: " + ", ".join(dup))
                return
            plans.append((path, terms))
        try:
            for path, terms in plans:
                if terms or os.path.exists(path):
                    g.save_terms(path, terms)
        except (OSError, TypeError, json.JSONDecodeError) as e:
            QMessageBox.critical(self, "Glossary", f"The glossary could not be saved: {e}")
            return
        self.accept()
