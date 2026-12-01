"""Review and edit translations of a workspace (one row per unique source string)."""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import (QAbstractTableModel, QEvent, QItemSelectionModel, QModelIndex, QObject,
                            QPersistentModelIndex, QSortFilterProxyModel, Qt, Signal)
from PySide6.QtGui import QBrush, QColor, QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QTableView,
                               QVBoxLayout, QWidget)

from ..core.masking import placeholders, placeholders_ok
from ..core.memory import STATUSES
from ..core.workspace import Workspace

COLUMNS = ("Status", "Source", "Translation", "Model", "Packages")
COL_STATUS, COL_SOURCE, COL_TRANSLATION, COL_MODEL, COL_PACKAGES = range(len(COLUMNS))
ALL = "All"
ALL_PACKAGES = "All packages"
STATUS_COLORS = {"open": "#9e9e9e", "translated": "#4caf50", "reviewed": "#2196f3", "refused": "#ff9800",
                 "failed": "#f44336", "stale": "#9c27b0"}
ROW_ROLE = Qt.ItemDataRole.UserRole + 1


def _one_line(text: str) -> str:
    return text.replace("\r", "").replace("\n", " ⏎ ")


class ReviewModel(QAbstractTableModel):
    """Flat table over the dicts returned by ``Workspace.strings``. Cheap ``data()``
    plus a lowercase search cache keep it fast for tens of thousands of rows."""

    def __init__(self, rows: list[dict], parent=None):
        super().__init__(parent)
        self._rows: list[dict] = []
        self._haystack: list[str] = []
        self.set_rows(rows)

    # ---------------------------------------------------------------- data
    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self._rows = rows
        self._haystack = [self._hay(r) for r in rows]
        self.endResetModel()

    @staticmethod
    def _hay(row: dict) -> str:
        return (row["source"] + "\n" + (row.get("translation") or "")).lower()

    def row_dict(self, row: int) -> dict:
        return self._rows[row]

    def haystack(self, row: int) -> str:
        return self._haystack[row]

    def update_row(self, row: int, **changes: Any) -> None:
        self._rows[row].update(changes)
        self._haystack[row] = self._hay(self._rows[row])
        self.dataChanged.emit(self.index(row, 0), self.index(row, len(COLUMNS) - 1))

    def packages(self) -> list[str]:
        return sorted({p for r in self._rows for p in r["packages"]})

    # ------------------------------------------------------- Qt interface
    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return COLUMNS[section]
        return None

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        r, c = self._rows[index.row()], index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            return self._display(r, c)
        if role == Qt.ItemDataRole.ToolTipRole and c in (COL_SOURCE, COL_TRANSLATION):
            return r["source"] if c == COL_SOURCE else r.get("translation", "")
        if role == Qt.ItemDataRole.BackgroundRole and c == COL_STATUS:
            return QBrush(QColor(STATUS_COLORS.get(r["status"], "#9e9e9e")))
        if role == Qt.ItemDataRole.ForegroundRole and c == COL_STATUS:
            return QBrush(QColor("white"))
        if role == ROW_ROLE:
            return r
        return None

    @staticmethod
    def _display(r: dict, c: int) -> str:
        if c == COL_STATUS:
            return r["status"]
        if c == COL_SOURCE:
            return _one_line(r["source"])
        if c == COL_TRANSLATION:
            return _one_line(r.get("translation") or "")
        if c == COL_MODEL:
            return r.get("model", "")
        return ", ".join(r["packages"])


class ReviewFilter(QSortFilterProxyModel):
    """Status / text / package filter on a ReviewModel."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status, self._text, self._package = ALL, "", ""
        self.setDynamicSortFilter(True)

    def set_status(self, status: str) -> None:
        self.beginFilterChange()
        self._status = status
        self.endFilterChange()

    def set_text(self, text: str) -> None:
        self.beginFilterChange()
        self._text = text.strip().lower()
        self.endFilterChange()

    def set_package(self, package: str) -> None:
        self.beginFilterChange()
        self._package = "" if package == ALL_PACKAGES else package
        self.endFilterChange()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex | QPersistentModelIndex) -> bool:
        model: ReviewModel = self.sourceModel()  # type: ignore[assignment]
        r = model.row_dict(source_row)
        if self._status != ALL and r["status"] != self._status:
            return False
        if self._package and self._package not in r["packages"]:
            return False
        return not self._text or self._text in model.haystack(source_row)


class ReviewWindow(QWidget):
    """Top-level window to review, edit, approve or reset translations."""

    changed = Signal()

    def __init__(self, workspace: Workspace, packages: list[str] | None, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.ws, self.packages = workspace, packages
        self.setWindowTitle(f"Review translations – {workspace.plugin.name}")
        self.resize(1100, 750)
        self.model = ReviewModel(workspace.strings(packages), self)
        self.proxy = ReviewFilter(self)
        self.proxy.setSourceModel(self.model)
        self._current: int | None = None          # source row shown in the editor
        self._baseline = ""                         # editor text right after loading the row
        self._next_target: int | None = None       # source row "Next" goes to when nothing is selected
        self._next_hint = 0                        # fallback proxy row for "Next" when nothing is selected
        self._syncing = False                      # True while the window moves the selection itself
        self._build_ui()
        self._fill_packages()
        self._update_count()
        self._show_row(None)
        if self.proxy.rowCount():
            self.select_proxy_row(0)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.addLayout(self._build_filters())
        splitter = QSplitter(Qt.Orientation.Vertical, self)
        splitter.addWidget(self._build_table())
        splitter.addWidget(self._build_editor())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter)
        for seq in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(QKeySequence(seq), self, self.save_and_next)

    def _build_filters(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.status_combo = QComboBox(self)
        self.status_combo.addItems([ALL, *STATUSES])
        self.status_combo.currentTextChanged.connect(self._on_filter_status)
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search source and translation…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_filter_text)
        self.package_combo = QComboBox(self)
        self.package_combo.currentTextChanged.connect(self._on_filter_package)
        self.count_label = QLabel(self)
        for label, w in (("Status:", self.status_combo), ("Search:", self.search_edit),
                         ("Package:", self.package_combo)):
            row.addWidget(QLabel(label, self))
            row.addWidget(w, 2 if w is self.search_edit else 0)
        row.addWidget(self.count_label)
        return row

    def _build_table(self) -> QTableView:
        self.table = QTableView(self)
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(22)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for col, width in ((COL_STATUS, 90), (COL_SOURCE, 380), (COL_TRANSLATION, 380), (COL_MODEL, 120)):
            self.table.setColumnWidth(col, width)
        header.setStretchLastSection(True)
        self.table.selectionModel().currentRowChanged.connect(self._on_current_changed)
        return self.table

    def _build_editor(self) -> QWidget:
        box = QWidget(self)
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        self.source_edit = QPlainTextEdit(box)
        self.source_edit.setReadOnly(True)
        self.translation_edit = QPlainTextEdit(box)
        self.translation_edit.setPlaceholderText("Translation")
        self.translation_edit.installEventFilter(self)
        self.context_label = self._info_label(box)
        self.refused_label = self._info_label(box)
        self.suggestion_label = self._info_label(box)
        self.last_output_label = self._info_label(box)
        form = QFormLayout()
        form.addRow("Source:", self.source_edit)
        form.addRow("Translation:", self.translation_edit)
        form.addRow("Context:", self.context_label)
        form.addRow("Refused by:", self.refused_label)
        form.addRow("Suggestion:", self.suggestion_label)
        form.addRow("Last output:", self.last_output_label)
        layout.addLayout(form)
        layout.addLayout(self._build_buttons(box))
        return box

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """Ctrl+Enter inside the editor = save as reviewed and next (also works without an active window)."""
        if (obj is self.translation_edit and event.type() == QEvent.Type.KeyPress
                and isinstance(event, QKeyEvent) and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            self.save_and_next()
            return True
        return super().eventFilter(obj, event)

    @staticmethod
    def _info_label(parent: QWidget) -> QLabel:
        label = QLabel(parent)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _build_buttons(self, parent: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        self.use_suggestion_btn = QPushButton("Use suggestion", parent)
        self.use_suggestion_btn.clicked.connect(self.use_suggestion)
        self.reset_btn = QPushButton("Reset to open", parent)
        self.reset_btn.clicked.connect(self.reset_current)
        self.save_btn = QPushButton("Save as reviewed", parent)
        self.save_btn.setToolTip("Ctrl+Enter: save as reviewed and go to the next row")
        self.save_btn.clicked.connect(self.save_current)
        self.next_btn = QPushButton("Next", parent)
        self.next_btn.clicked.connect(self.next_row)
        row.addWidget(self.use_suggestion_btn)
        row.addStretch(1)
        for b in (self.reset_btn, self.save_btn, self.next_btn):
            row.addWidget(b)
        return row

    def _fill_packages(self) -> None:
        self.package_combo.blockSignals(True)
        self.package_combo.clear()
        self.package_combo.addItems([ALL_PACKAGES, *self.model.packages()])
        self.package_combo.blockSignals(False)

    # -------------------------------------------------------------- filters
    def _on_filter_status(self, status: str) -> None:
        self._apply_filter(self.proxy.set_status, status)

    def _on_filter_text(self, text: str) -> None:
        self._apply_filter(self.proxy.set_text, text)

    def _on_filter_package(self, package: str) -> None:
        self._apply_filter(self.proxy.set_package, package)

    def _apply_filter(self, setter, value: str) -> None:
        """Change a filter without losing the editor's row: it stays selected while visible;
        a row with unsaved edits stays in the editor even if it leaves the filter."""
        self._syncing = True                       # Qt may move the current index while filtering
        try:
            setter(value)
        finally:
            self._syncing = False
        self._update_count()
        proxy_row = self._proxy_of(self._current)
        if proxy_row >= 0:
            self._set_current_index(proxy_row)
        elif self.is_dirty():
            self._set_current_index(-1)            # keep unsaved edits of a row that left the filter
            self._next_target, self._next_hint = None, 0
        elif self.proxy.rowCount():
            idx = self.table.currentIndex()
            self.select_proxy_row(idx.row() if idx.isValid() else 0)
        else:
            self._set_current_index(-1)
            self._show_row(None)

    def _update_count(self) -> None:
        self.count_label.setText(f"{self.proxy.rowCount()} / {self.model.rowCount()} strings")

    # ------------------------------------------------------------ selection
    def _source_of(self, proxy_row: int) -> int | None:
        idx = self.proxy.index(proxy_row, 0)
        return self.proxy.mapToSource(idx).row() if idx.isValid() else None

    def _proxy_of(self, source_row: int | None) -> int:
        if source_row is None:
            return -1
        idx = self.proxy.mapFromSource(self.model.index(source_row, 0))
        return idx.row() if idx.isValid() else -1

    def _set_current_index(self, proxy_row: int) -> None:
        """Move the table's current row without triggering row-change handling."""
        sel = self.table.selectionModel()
        self._syncing = True
        try:
            idx = self.proxy.index(proxy_row, 0)
            if idx.isValid():
                flags = QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows
                sel.setCurrentIndex(idx, flags)
                self.table.scrollTo(idx)
            else:
                sel.clearSelection()
                sel.setCurrentIndex(QModelIndex(), QItemSelectionModel.SelectionFlag.NoUpdate)
        finally:
            self._syncing = False

    def select_proxy_row(self, row: int) -> None:
        src = self._source_of(row)
        if src is not None:
            self.select_source_row(src)

    def select_source_row(self, source_row: int) -> bool:
        """Show ``source_row`` (asks about unsaved edits first). Returns False if cancelled."""
        if source_row != self._current and not self._resolve_unsaved():
            return False
        proxy_row = self._proxy_of(source_row)
        if proxy_row >= 0:
            self._set_current_index(proxy_row)
            self._next_target, self._next_hint = None, 0
        self._show_row(source_row)
        return True

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if self._syncing:
            return
        if not current.isValid():                  # e.g. the current row left the filter
            self._next_target, self._next_hint = None, 0
            if not self.is_dirty():
                self._show_row(None)
            return
        target = self.proxy.mapToSource(current).row()   # identity, before a save may re-sort
        if target == self._current:
            return
        if not self._resolve_unsaved():
            self._set_current_index(self._proxy_of(self._current))   # stay on the edited row
            return
        self._set_current_index(self._proxy_of(target))
        self._next_target, self._next_hint = None, 0
        self._show_row(target)

    def current_row(self) -> dict | None:
        return None if self._current is None else self.model.row_dict(self._current)

    def is_dirty(self) -> bool:
        """True if the editor holds text that differs from the stored translation."""
        # compare with the editor's own text right after loading: QPlainTextEdit normalises
        # \r\n, \r and non-breaking spaces, so the raw stored string is not a usable baseline
        return self.current_row() is not None and self.translation_edit.toPlainText() != self._baseline

    def _ask_unsaved(self) -> str:
        """Ask what to do with unsaved edits: "save", "discard" or "cancel" (tests patch this)."""
        b = QMessageBox.StandardButton
        answer = QMessageBox.question(
            self, "Unsaved changes", "The translation has unsaved changes. Save it as reviewed?",
            b.Save | b.Discard | b.Cancel, b.Cancel)
        return {b.Save: "save", b.Discard: "discard"}.get(answer, "cancel")

    def _resolve_unsaved(self) -> bool:
        """Handle unsaved edits before leaving the current row. False = stay (cancelled or not saved)."""
        if not self.is_dirty():
            return True
        answer = self._ask_unsaved()
        if answer == "save":
            return self.save_current()
        if answer == "discard":
            r = self.current_row()
            self.translation_edit.setPlainText((r.get("translation") or "") if r else "")
            self._baseline = self.translation_edit.toPlainText()
            return True
        return False

    def closeEvent(self, event) -> None:
        if not self._resolve_unsaved():
            event.ignore()
            return
        super().closeEvent(event)

    def _show_row(self, source_row: int | None) -> None:
        if source_row is not None and source_row == self._current and self.current_row() is not None:
            return
        self._current = source_row
        r = self.current_row()
        self.source_edit.setPlainText(r["source"] if r else "")
        self.translation_edit.setPlainText((r.get("translation") or "") if r else "")
        self._baseline = self.translation_edit.toPlainText()
        self._show_info(r)
        for b in (self.save_btn, self.reset_btn, self.next_btn, self.translation_edit):
            b.setEnabled(r is not None)

    def _show_info(self, r: dict | None) -> None:
        r = r or {}
        self.context_label.setText(r.get("context") or "–")
        self.refused_label.setText(", ".join(r.get("refused_by") or []) or "–")
        self.suggestion_label.setText(r.get("suggestion") or "–")
        self.last_output_label.setText(r.get("last_output") or "–")
        self.use_suggestion_btn.setEnabled(bool(r.get("suggestion")))

    def _next_source(self) -> int | None:
        """Source row "Next" goes to, determined before any action that may re-sort or filter."""
        idx = self.table.currentIndex()
        if idx.isValid():
            return self._source_of(idx.row() + 1)
        if self._next_target is not None and self._proxy_of(self._next_target) >= 0:
            return self._next_target
        return self._source_of(self._next_hint)

    def next_row(self) -> None:
        nxt = self._next_source()
        if nxt is not None:
            self.select_source_row(nxt)

    # --------------------------------------------------------------- actions
    def use_suggestion(self) -> None:
        r = self.current_row()
        if r and r.get("suggestion"):
            self.translation_edit.setPlainText(r["suggestion"])

    def save_current(self) -> bool:
        """Save the editor text as human-reviewed. Returns True if saved."""
        r = self.current_row()
        if r is None:
            return False
        text = self.translation_edit.toPlainText()
        if not text.strip():
            QMessageBox.warning(self, "Empty translation", "The translation is empty – nothing saved.")
            return False
        if not placeholders_ok(r["source"], text) and not self._confirm_placeholders(r["source"], text):
            return False
        nxt = self._next_source()
        self.ws.memory.review(r["source"], text)
        self.ws.memory.save()                      # merges changes other processes saved meanwhile
        self._refresh_current(nxt)
        self._sync_rows_from_memory()
        return True

    def _confirm_placeholders(self, source: str, text: str) -> bool:
        missing = sorted(placeholders(source) - placeholders(text))
        extra = sorted(placeholders(text) - placeholders(source))
        details = []
        if missing:
            details.append("Missing: " + ", ".join(missing))
        if extra:
            details.append("Unexpected: " + ", ".join(extra))
        answer = QMessageBox.question(
            self, "Placeholders differ",
            "The placeholders in the translation differ from the source.\n\n" + "\n".join(details)
            + "\n\nSave anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_reset(self) -> bool:
        """Ask before demoting a human-reviewed translation (tests patch this)."""
        answer = QMessageBox.question(
            self, "Reset reviewed translation",
            "This translation was reviewed by a human. Reset it to open?\n"
            "The current text is kept as suggestion.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def reset_current(self) -> None:
        r = self.current_row()
        if r is None:
            return
        # live status: a save may have merged another process's review into memory
        if self.ws.memory.status(r["source"]) == "reviewed" and not self._confirm_reset():
            return
        nxt = self._next_source()
        self.ws.memory.reset(r["source"])
        self.ws.memory.save()
        self._refresh_current(nxt)
        self._sync_rows_from_memory()

    def _sync_rows_from_memory(self) -> None:
        """After a save merged entries from another process, show them in the other rows too."""
        current = self._current
        self._syncing = True
        try:
            for i in range(self.model.rowCount()):
                if i == current:
                    continue
                row = self.model.row_dict(i)
                e = self.ws.memory.get(row["source"]) or {}
                status, dst = e.get("status", "open"), e.get("dst", "")
                if status != row.get("status") or dst != (row.get("translation") or ""):
                    self.model.update_row(i, translation=dst, status=status, model=e.get("model", ""),
                                          suggestion=e.get("suggestion", ""), last_output=e.get("last_output", ""),
                                          refused_by=list(e.get("refused_by", [])))
        finally:
            self._syncing = False
        self._update_count()

    def save_and_next(self) -> None:
        nxt = self._next_source()                  # before saving: a sorted table re-sorts the saved row
        if self.save_current() and nxt is not None:
            self.select_source_row(nxt)

    def _refresh_current(self, next_source: int | None) -> None:
        """Reload the current row from memory, update it in place and notify listeners.
        ``next_source`` is the row "Next" should go to if the current row leaves the filter."""
        row = self._current
        if row is None:
            return
        old_proxy_row = self._proxy_of(row)
        source = self.model.row_dict(row)["source"]
        e = self.ws.memory.get(source) or {}
        self._syncing = True                       # the row may leave the filter; keep the editor on it
        try:
            self.model.update_row(row, translation=e.get("dst", ""), status=e.get("status", "open"),
                                  model=e.get("model", ""), suggestion=e.get("suggestion", ""),
                                  last_output=e.get("last_output", ""),
                                  refused_by=list(e.get("refused_by", [])))
        finally:
            self._syncing = False
        proxy_row = self._proxy_of(row)
        self._set_current_index(proxy_row)
        if proxy_row < 0:
            self._next_target = next_source
            if old_proxy_row >= 0:
                self._next_hint = old_proxy_row
        self._current = None                       # force the editor to reload
        self._show_row(row)
        self._update_count()
        self.changed.emit()
