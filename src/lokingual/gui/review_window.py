"""Review and edit translations of a workspace (one row per unique source string)."""
from __future__ import annotations

import copy
import html
import re
from typing import Any

from PySide6.QtCore import (QAbstractTableModel, QEvent, QItemSelectionModel, QModelIndex, QObject,
                            QPersistentModelIndex, QSortFilterProxyModel, Qt, QTimer, Signal)
from PySide6.QtGui import QAction, QBrush, QHelpEvent, QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QFormLayout, QHBoxLayout, QHeaderView,
                               QFrame, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
                               QSplitter, QTableView, QToolTip, QVBoxLayout, QWidget)

from ..core.config import short_model
from ..core.masking import placeholders, placeholders_ok
from ..core.memory import DONE, LEGACY, REUSE, STATUSES
from ..core.units import text_hash
from ..core.workspace import Workspace, WorkspaceError
from .icons import icon
from .theme import set_role, status_colors
from .util import NO_MODEL, FitScrollBody, model_label
from .widgets import CompactEdit
from .workers import Job

COLUMNS = ("Status", "Source", "Translation", "Model", "Packages")
COL_STATUS, COL_SOURCE, COL_TRANSLATION, COL_MODEL, COL_PACKAGES = range(len(COLUMNS))
ALL = "All"
ATTENTION = "attention"                              # status filter: failed + refused (needs a decision)
ATTENTION_STATUSES = ("failed", "refused")
ALL_PACKAGES = "All packages"
ALL_MODELS = None                                  # model filter: any model
ROW_ROLE = Qt.ItemDataRole.UserRole + 1
RULE_REF = re.compile(r"\[([A-Za-z_][\w.]*)\]")      # [keyword] in grammar rule texts (as in core.units)
NOT_TRANSLATED = "not translated yet"
RULE_TIP_VALUES = 12                               # values shown per keyword in a tooltip
RULE_INFO_VALUES = 4                               # ... and in the info panel
SEARCH_DELAY_ROWS = 20000                          # from this many rows the search waits for a typing pause
SEARCH_DELAY_MS = 250
SUGGESTION_BUTTONS = {                             # suggestion_source -> (button text, what it is)
    "previous": ("Use previous translation", "The translation before it was replaced or reset"),
    "stale": ("Use stale suggestion", "The translation of the old source text (the source changed since)"),
    "last_output": ("Use last model output", "What the model returned in the last failed attempt "
                                             "(rejected by the checks – review it carefully)"),
    "similar": ("Use similar translation", "The translation of a very similar string (check the differences)"),
}


def _one_line(text: str) -> str:
    return text.replace("\r", "").replace("\n", " ⏎ ")


def row_model(r: dict) -> str:
    """Model of a row's translation; old entries without one ("" or "legacy") -> NO_MODEL."""
    m = r.get("model") or ""
    return NO_MODEL if m == LEGACY else m


SYNC_INDEX_MAX = 20_000       # build a reuse index for up to this many translated strings on the GUI thread (~0.4 s)


class ReviewModel(QAbstractTableModel):
    """Flat table over the dicts returned by ``Workspace.strings``. Cheap ``data()``
    plus a lowercase search cache keep it fast for tens of thousands of rows."""

    def __init__(self, rows: list[dict], parent=None):
        super().__init__(parent)
        self._rows: list[dict] = []
        self._haystack: list[str] | None = None
        self.set_rows(rows)

    # ---------------------------------------------------------------- data
    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self._rows = rows
        self._haystack = None
        self.endResetModel()

    @staticmethod
    def _hay(row: dict) -> str:
        return (row["source"] + "\n" + (row.get("translation") or "")).lower()

    def _ensure_haystack(self) -> list[str]:
        hay = self._haystack
        if hay is None:
            hay = [self._hay(r) for r in self._rows]
            self._haystack = hay
        return hay

    def row_dict(self, row: int) -> dict:
        return self._rows[row]

    def haystack(self, row: int) -> str:
        return self._ensure_haystack()[row]

    def update_row(self, row: int, **changes: Any) -> None:
        self._rows[row].update(changes)
        if self._haystack is not None:
            self._haystack[row] = self._hay(self._rows[row])
        self.dataChanged.emit(self.index(row, 0), self.index(row, len(COLUMNS) - 1))

    def packages(self) -> list[str]:
        return sorted({p for r in self._rows for p in r["packages"]})

    def models(self) -> dict[str, int]:
        """Model of the current translation -> number of translated/reviewed rows ("" = no model recorded)."""
        out: dict[str, int] = {}
        for r in self._rows:
            if r["status"] in DONE:
                key = row_model(r)
                out[key] = out.get(key, 0) + 1
        return out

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
        if role == Qt.ItemDataRole.ToolTipRole and c == COL_MODEL:
            return model_info(r) if r["status"] in DONE else f"No translation. Last attempt: {attempt_info(r)}"
        if role in (Qt.ItemDataRole.BackgroundRole, Qt.ItemDataRole.ForegroundRole) and c == COL_STATUS:
            bg, fg = status_colors(r["status"])
            return QBrush(bg if role == Qt.ItemDataRole.BackgroundRole else fg)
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
        if c == COL_MODEL:                      # the maker of the current translation only
            if r["status"] not in DONE:
                return ""
            return short_model(r.get("model", "")) + (" *" if r.get("backfilled") else "")
        return ", ".join(r["packages"])


def model_info(r: dict) -> str:
    """Maker of the current translation: 'x · provider: y (assigned afterwards)'; '–' without one."""
    model = r.get("model") or ""
    if r.get("status") not in DONE or not model:
        return "–"
    text = model_label(row_model(r))
    if r.get("provider"):
        text += f" · provider: {r['provider']}"
    if r.get("backfilled"):
        text += " (assigned afterwards – the real model is unknown)"
    if r.get("revalidated"):
        text += " (accepted later: the output passes the current checks)"
    if model == REUSE and r.get("reused_from"):
        text += f" · reused from: {r['reused_from']}"
    return text


def context_text(r: dict) -> str:
    """The "Context:" value; grammar rule lines and list items are explained (the raw values are
    just "rule" / "list")."""
    ctx = r.get("context") or ""
    if ctx == "rule":
        kw, where = r.get("rule_keyword") or "", r.get("def") or ""
        text = "grammar rule line"
        if kw:
            text += f" – defines [{kw}]"
        return text + (f" ({where})" if where else "")
    if ctx == "list":
        where = r.get("def") or ""
        return "list item – one text of a list (e.g. opinions, tips)" + (f" ({where})" if where else "")
    return ctx or "–"


def attempt_info(r: dict) -> str:
    """The last model that tried a string without a usable result: 'x · provider: y (refused)'; '–' if none."""
    model = r.get("attempt_model") or ""
    if r.get("status") in DONE or not model:
        return "–"
    text = model
    if r.get("attempt_provider"):
        text += f" · provider: {r['attempt_provider']}"
    return f"{text} ({r.get('status')})"


def row_fields(e: dict | None, source: str = "", row: dict | None = None) -> dict:
    """Row values (as in Workspace.strings) of a memory entry for ``source``. ``row``: the current
    row, whose similar-string suggestion (computed by the workspace) is kept."""
    return Workspace.entry_fields(source, e, row)


def rule_lines(values: list[tuple[str, str | None]], limit: int) -> list[str]:
    """'english → translation' (or 'not translated yet') per value, at most ``limit`` (+ '… N more')."""
    out = [f"{en} → {tr if tr else NOT_TRANSLATED}" for en, tr in values[:limit]]
    if len(values) > limit:
        out.append(f"… {len(values) - limit} more")
    return out


def keyword_at(text: str, column: int) -> str | None:
    """The [keyword] at ``column`` of a line (the cursor may sit on either side of a character)."""
    for m in RULE_REF.finditer(text):
        if m.start() <= column <= m.end():
            return m.group(1)
    return None


class ReviewFilter(QSortFilterProxyModel):
    """Status / text / package / model filter on a ReviewModel."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status, self._text, self._package = ALL, "", ""
        self._model: str | None = ALL_MODELS
        self.setDynamicSortFilter(True)

    def set_model(self, model: str | None) -> None:
        """Only rows whose current translation was made by `model` (None = any; "" = no model recorded)."""
        self.beginFilterChange()
        self._model = model
        self.endFilterChange()

    def set_status(self, status: str) -> None:
        self.beginFilterChange()
        self._status = status
        self.endFilterChange()

    def set_text(self, text: str) -> None:
        needle = text.strip().lower()
        if needle:
            model = self.sourceModel()
            if isinstance(model, ReviewModel):
                model._ensure_haystack()
        self.beginFilterChange()
        self._text = needle
        self.endFilterChange()

    def set_package(self, package: str, *, literal: bool = False) -> None:
        self.beginFilterChange()
        self._package = package if literal else ("" if package == ALL_PACKAGES else package)
        self.endFilterChange()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex | QPersistentModelIndex) -> bool:
        model: ReviewModel = self.sourceModel()  # type: ignore[assignment]
        if self._status == ALL and not self._package and self._model is None:     # search only (fast path)
            if not self._text:
                return True
            hay = model._haystack
            return self._text in (hay[source_row] if hay is not None else model.haystack(source_row))
        r = model.row_dict(source_row)
        if self._status == ATTENTION:
            if r["status"] not in ATTENTION_STATUSES:
                return False
        elif self._status != ALL and r["status"] != self._status:
            return False
        if self._package and self._package not in r["packages"]:
            return False
        if self._model is not None and (r["status"] not in DONE or row_model(r) != self._model):
            return False
        return not self._text or self._text in model.haystack(source_row)


class ReviewWindow(QWidget):
    """Top-level window to review, edit, approve or reset translations."""

    changed = Signal()
    retranslate_requested = Signal(list)           # source texts to re-translate (opens the Translate dialog)

    def __init__(
        self,
        workspace: Workspace,
        packages: list[str] | None,
        parent: QWidget | None = None,
        embedded: bool = False,
    ):
        super().__init__(parent, Qt.WindowType.Widget if embedded else Qt.WindowType.Window)
        self.embedded = embedded
        self.ws, self.packages = workspace, packages
        self.setWindowTitle(f"Review translations – {workspace.plugin.name}")
        if not embedded:
            self.resize(1100, 750)
        # similar translated strings are looked up per shown row (all 100k at once take long)
        rows = workspace.strings(packages, similar=False)
        self.model = ReviewModel(rows, self)
        self._similar_lookup = None                # Workspace.similar_snapshot, made on first use
        self._similar_job: Job | None = None       # builds a large reuse index off the GUI thread
        self._similar_checked: set[int] = set()    # source rows looked up already
        # source rows built without memory entry (as no entry); _sync_rows_from_memory skips them
        # while they still have none
        entries = workspace.memory.entries
        self._no_entry = {
            i for i, r in enumerate(rows)
            if not entries.get(r.get("hash") or text_hash(r["source"]))
        }
        self._last_row_change: tuple[str, str, str, list[str]] | None = None
        self.proxy = ReviewFilter(self)
        self.proxy.setSourceModel(self.model)
        self._current: int | None = None          # source row shown in the editor
        self._baseline = ""                         # editor text right after loading the row
        self._next_target: int | None = None       # source row "Next" goes to when nothing is selected
        self._next_hint = 0                        # fallback proxy row for "Next" when nothing is selected
        self._syncing = False                      # True while the window moves the selection itself
        self._closing = False
        self._rule_cache: dict[str, dict] = {}     # source -> Workspace.rule_values (for the shown row)
        self._build_ui()
        self._fill_packages()
        self._fill_models()
        self._update_count()
        self._show_row(None)
        if self.attention_count():                 # open on what needs a decision first
            self.status_combo.setCurrentIndex(self.status_combo.findData(ATTENTION))
        if self.proxy.rowCount():
            self.select_proxy_row(0)

    def attention_count(self) -> int:
        """Rows that are failed or refused."""
        return sum(1 for i in range(self.model.rowCount())
                   if self.model.row_dict(i)["status"] in ATTENTION_STATUSES)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.addLayout(self._build_filters())
        splitter = QSplitter(Qt.Orientation.Vertical, self)
        splitter.addWidget(self._build_table())
        # the editor scrolls when the window is small, so the table keeps a usable number of rows
        editor_scroll = QScrollArea(self)
        editor_scroll.setWidgetResizable(True)
        editor_scroll.setFrameShape(QFrame.Shape.NoFrame)
        editor_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        editor_scroll.setWidget(self._build_editor())      # sized by need, not by the editors' preferred size
        editor_scroll.setMinimumHeight(120)
        self.editor_scroll = editor_scroll
        splitter.addWidget(editor_scroll)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([500, 500])               # table : editor = 1 : 1 at any window size
        self.splitter = splitter
        layout.addWidget(splitter, 1)
        layout.addLayout(self._build_buttons(self))     # outside the scrolling editor: always visible
        self._build_shortcuts()

    def _build_shortcuts(self) -> None:
        for seq in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(QKeySequence(seq), self, self._save_and_next_if_enabled)
        self.focus_search_action = self._shortcut_action("Focus search", "Ctrl+F", self.focus_search)
        self.save_action = self._shortcut_action("Save as reviewed", "Ctrl+S", self._save_if_enabled)
        self.next_action = self._shortcut_action("Next row", "Alt+Down", self._next_if_enabled)
        self.prev_action = self._shortcut_action("Previous row", "Alt+Up", self._prev_if_enabled)
        self.use_suggestion_action = self._shortcut_action(
            "Use suggestion", "Ctrl+U", self._use_suggestion_if_enabled
        )

    def _shortcut_action(self, text: str, shortcut: str, slot) -> QAction:
        action = QAction(text, self)
        action.setShortcut(QKeySequence(shortcut))
        action.triggered.connect(lambda _checked=False: slot())
        self.addAction(action)
        return action

    def focus_search(self) -> None:
        if self.search_edit.isEnabled():
            self.search_edit.setFocus()
            self.search_edit.selectAll()

    def _save_if_enabled(self) -> None:
        if self.save_btn.isEnabled():
            self.save_current()

    def _save_and_next_if_enabled(self) -> None:
        if self.save_btn.isEnabled():
            self.save_and_next()

    def _use_suggestion_if_enabled(self) -> None:
        if self.use_suggestion_btn.isEnabled():
            self.use_suggestion()

    def _next_if_enabled(self) -> None:
        if self.next_btn.isEnabled():
            self.next_row()

    def _prev_if_enabled(self) -> None:
        if self.next_btn.isEnabled():
            self.prev_row()

    def _build_filters(self) -> QVBoxLayout:
        """Search (+ count) on top, the Status/Model/Package filters below – fits narrow windows."""
        row = QHBoxLayout()
        self.status_combo = QComboBox(self)
        self.status_combo.addItem(ALL, ALL)
        self.status_combo.addItem("Failed + refused", ATTENTION)
        self.status_combo.setItemData(1, "Strings the model could not translate or refused – "
                                         "fix them by hand or re-translate them", Qt.ItemDataRole.ToolTipRole)
        for status in STATUSES:
            self.status_combo.addItem(status.capitalize(), status)
        self.status_combo.currentIndexChanged.connect(
            lambda _i: self._on_filter_status(self.status_combo.currentData() or ALL))
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search source and translation…")
        self.search_edit.setToolTip("Search source and translation (Ctrl+F)")
        self.search_edit.addAction(icon("search", "muted"), QLineEdit.ActionPosition.LeadingPosition)
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(160)
        self.search_edit.textChanged.connect(self._on_filter_text)
        self._search_timer = QTimer(self, singleShot=True, interval=SEARCH_DELAY_MS, timeout=self._apply_search)
        self.package_combo = QComboBox(self)
        self.package_combo.currentIndexChanged.connect(
            lambda _i: self._on_filter_package(self.package_combo.currentData()))
        self.model_combo = QComboBox(self)
        self.model_combo.setToolTip("Only translations made by this model")
        # long model ids must not push the search field away: the popup still shows them in full
        self.model_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.model_combo.setMinimumContentsLength(14)
        self.model_combo.currentIndexChanged.connect(self._on_filter_model)
        self.count_label = QLabel(self)
        self.count_label.setTextFormat(Qt.TextFormat.PlainText)
        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Search:", self))
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.count_label)
        for label, w in (("Status:", self.status_combo), ("Model:", self.model_combo),
                         ("Package:", self.package_combo)):
            row.addWidget(QLabel(label, self))
            row.addWidget(w, 1 if w is self.model_combo else 0)
        row.addStretch(1)
        box = QVBoxLayout()
        box.addLayout(search_row)
        box.addLayout(row)
        return box

    def _build_table(self) -> QTableView:
        self.table = QTableView(self)
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        # no sort column before sorting is enabled: enabling would sort all rows by column 0 first
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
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
        box = FitScrollBody(self)
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        self.source_edit = CompactEdit(4, box)
        self.source_edit.setReadOnly(True)
        self.translation_edit = CompactEdit(5, box)
        self.translation_edit.setPlaceholderText("Translation")
        self.translation_edit.installEventFilter(self)
        for edit in (self.source_edit, self.translation_edit):
            edit.viewport().installEventFilter(self)       # tooltips with the values of [keywords]
        self.context_label = self._info_label(box)
        self.refused_label = self._info_label(box)
        self.model_info_label = self._info_label(box)
        self.attempt_label = self._info_label(box)
        self.previous_label = self._info_label(box)
        self.suggestion_label = self._info_label(box)
        self.last_output_label = self._info_label(box)
        self.rule_words_label = self._info_label(box)
        self.rule_words_label.setToolTip("Values of the [keywords] the source uses (grammar rules) and their "
                                         "translations – hover a [keyword] in the text for all of them")
        form = QFormLayout()
        form.addRow("Source:", self.source_edit)
        form.addRow("Translation:", self.translation_edit)
        form.addRow("Context:", self.context_label)
        form.addRow("Rule words:", self.rule_words_label)
        self._editor_form = form
        form.addRow("Translated by:", self.model_info_label)
        form.addRow("Last attempt:", self.attempt_label)
        form.addRow("Previous:", self.previous_label)
        form.addRow("Refused by:", self.refused_label)
        form.addRow("Suggestion:", self.suggestion_label)
        form.addRow("Last output:", self.last_output_label)
        layout.addLayout(form)
        return box

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """Ctrl+Enter inside the editor = save as reviewed and next (also works without an active window);
        hovering a [keyword] in the source or translation shows its rule values."""
        if event.type() == QEvent.Type.ToolTip and isinstance(event, QHelpEvent):
            for edit in (self.source_edit, self.translation_edit):
                if obj is edit.viewport():
                    tip = self.rule_tooltip_at(edit, event.pos())
                    if tip:
                        QToolTip.showText(event.globalPos(), tip, obj)
                    else:
                        QToolTip.hideText()
                    return True
        if (obj is self.translation_edit and event.type() == QEvent.Type.KeyPress
                and isinstance(event, QKeyEvent) and self._handle_key_shortcut(event)):
            return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:         # noqa: N802 (Qt name)
        if self._handle_key_shortcut(event):
            event.accept()
            return
        super().keyPressEvent(event)

    def _handle_key_shortcut(self, event: QKeyEvent) -> bool:
        """Fallback for window shortcuts when the window is not active (e.g. headless tests)."""
        mods = event.modifiers() & (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.ShiftModifier
            | Qt.KeyboardModifier.MetaModifier
        )
        key = event.key()
        if mods == Qt.KeyboardModifier.ControlModifier:
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._save_and_next_if_enabled()
                return True
            if key == Qt.Key.Key_S:
                self._save_if_enabled()
                return True
            if key == Qt.Key.Key_F:
                self.focus_search()
                return True
            if key == Qt.Key.Key_U:
                self._use_suggestion_if_enabled()
                return True
        elif mods == Qt.KeyboardModifier.AltModifier:
            if key == Qt.Key.Key_Down:
                self._next_if_enabled()
                return True
            if key == Qt.Key.Key_Up:
                self._prev_if_enabled()
                return True
        return False

    # ---------------------------------------------------------- rule words
    def rule_values(self, source: str | None = None) -> dict[str, list[tuple[str, str | None]]]:
        """Workspace.rule_values of ``source`` (default: the shown row), cached per source."""
        if source is None:
            r = self.current_row()
            if r is None:
                return {}
            source = r["source"]
        if source not in self._rule_cache:
            try:
                self._rule_cache[source] = self.ws.rule_values(source) or {}
            except Exception:                      # never let a tooltip break the window
                self._rule_cache[source] = {}
        return self._rule_cache[source]

    def rule_tooltip(self, keyword: str) -> str:
        """Rich-text tooltip for [keyword] of the shown row ('' if it is no rule keyword of the source)."""
        values = self.rule_values().get(keyword)
        if not values:
            return ""
        lines = [html.escape(line).replace(html.escape(NOT_TRANSLATED), f"<i>{NOT_TRANSLATED}</i>")
                 for line in rule_lines(values, RULE_TIP_VALUES)]
        return f"<b>[{html.escape(keyword)}]</b><br>" + "<br>".join(lines)

    def rule_tooltip_at(self, edit: QPlainTextEdit, pos) -> str:
        cursor = edit.cursorForPosition(pos)
        rect = edit.cursorRect(cursor)
        if abs(rect.center().y() - pos.y()) > rect.height():      # below the last line
            return ""
        keyword = keyword_at(cursor.block().text(), cursor.positionInBlock())
        return self.rule_tooltip(keyword) if keyword else ""

    def _show_rule_words(self, r: dict) -> None:
        values = self.rule_values(r["source"]) if r else {}
        lines = [f"[{kw}]: " + "; ".join(rule_lines(vals, RULE_INFO_VALUES))
                 for kw, vals in values.items() if vals]
        self.rule_words_label.setText("\n".join(lines))
        self._editor_form.setRowVisible(self.rule_words_label, bool(lines))

    @staticmethod
    def _info_label(parent: QWidget) -> QLabel:
        label = QLabel(parent)
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _build_buttons(self, parent: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        self.use_suggestion_btn = QPushButton("Use suggestion", parent)
        self.use_suggestion_btn.clicked.connect(self.use_suggestion)
        self.reset_btn = QPushButton("Reset to open", parent)
        self.reset_btn.clicked.connect(self.reset_current)
        self.save_btn = QPushButton(icon("success", "primary"), "Save as reviewed", parent)
        set_role(self.save_btn, "primary")
        self.save_btn.setToolTip("Save as reviewed (Ctrl+S) · Ctrl+Enter: save as reviewed and go to the next row")
        self.save_btn.clicked.connect(self.save_current)
        self.next_btn = QPushButton("Next", parent)
        self.next_btn.setToolTip("Next row (Alt+Down; previous row: Alt+Up)")
        self.next_btn.clicked.connect(self.next_row)
        self.retranslate_btn = QPushButton("Re-translate selected…", parent)
        self.retranslate_btn.setToolTip("Open the Translate dialog for the selected rows (choose a provider there)")
        self.retranslate_btn.clicked.connect(self.retranslate_selected)
        row.addWidget(self.use_suggestion_btn)
        row.addWidget(self.retranslate_btn)
        row.addStretch(1)
        for b in (self.reset_btn, self.save_btn, self.next_btn):
            row.addWidget(b)
        return row

    def _fill_models(self) -> None:
        """Model filter entries: "All models" + each model of a translation, with counts."""
        current = self.model_combo.currentData() if self.model_combo.count() else ALL_MODELS
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItem("All models", ALL_MODELS)
        for model, n in sorted(self.model.models().items(), key=lambda kv: (-kv[1], kv[0])):
            label = f"reused translations ({n:,})" if model == REUSE else model_label(model, n)
            self.model_combo.addItem(label, model)
        index = self.model_combo.findData(current) if current is not None else 0
        self.model_combo.setCurrentIndex(max(index, 0))
        self.model_combo.blockSignals(False)
        if index < 0 and current is not None:      # the model has no translations any more
            self._on_filter_model(0)

    def set_model_filter(self, model: str | None) -> bool:
        index = self.model_combo.findData(model) if model is not None else 0
        if index >= 0:
            self.model_combo.setCurrentIndex(index)
        return index >= 0

    def _fill_packages(self) -> None:
        self.package_combo.blockSignals(True)
        self.package_combo.clear()
        self.package_combo.addItem(ALL_PACKAGES, "")
        for pkg in self.model.packages():
            self.package_combo.addItem(pkg, pkg)
        self.package_combo.blockSignals(False)

    # -------------------------------------------------------------- filters
    def _on_filter_status(self, status: str) -> None:
        self._apply_filter(self.proxy.set_status, status)

    def _on_filter_text(self, text: str) -> None:
        if text.strip() and self.model.rowCount() >= SEARCH_DELAY_ROWS:      # filtering 100k rows per keystroke: wait for a pause
            self._search_timer.start()
            return
        self._search_timer.stop()
        self._apply_filter(self.proxy.set_text, text)

    def _flush_search(self) -> None:
        if self._search_timer.isActive():
            self._search_timer.stop()
            self._apply_search()

    def _apply_search(self) -> None:
        self._apply_filter(self.proxy.set_text, self.search_edit.text())

    def _on_filter_package(self, package: str | None = None) -> None:
        if package is None:
            package = self.package_combo.currentData() or ""
        self._apply_filter(lambda p: self.proxy.set_package(p, literal=True), package)

    def _on_filter_model(self, _index: int) -> None:
        self._apply_filter(self.proxy.set_model, self.model_combo.currentData())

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

    def active_jobs(self) -> list[Job]:
        return [self._similar_job] if self._similar_job is not None and self._similar_job.is_running() else []

    def stop_jobs(self) -> None:
        if self._similar_job is not None and not self._similar_job.wait(100):
            self._closing = True
            try:
                self._similar_job.cancel()
                while not self._similar_job.wait(50):  # a running QThread must not be destroyed (~1-2 s)
                    QApplication.processEvents()
            finally:
                self._closing = False

    def closeEvent(self, event) -> None:
        if self._closing:
            event.ignore()
            return
        if not self._resolve_unsaved():
            event.ignore()
            return
        self.stop_jobs()
        super().closeEvent(event)

    def _show_row(self, source_row: int | None) -> None:
        if source_row is not None and source_row == self._current and self.current_row() is not None:
            return
        self._current = source_row
        self._fill_similar(source_row)
        r = self.current_row()
        self.source_edit.setPlainText(r["source"] if r else "")
        self.translation_edit.setPlainText((r.get("translation") or "") if r else "")
        self._baseline = self.translation_edit.toPlainText()
        self._show_info(r)
        for b in (self.save_btn, self.reset_btn, self.next_btn, self.translation_edit, self.retranslate_btn,
                  self.save_action, self.next_action, self.prev_action):
            b.setEnabled(r is not None)

    def _fill_similar(self, source_row: int | None) -> None:
        """Look up a very similar translated string for a row without translation or better
        suggestion (as Workspace.strings does with similar=True), once per row."""
        if source_row is None or source_row in self._similar_checked:
            return
        r = self.model.row_dict(source_row)
        if r["status"] in DONE or r.get("suggestion_source"):
            self._similar_checked.add(source_row)
            return
        if self._similar_lookup is None:
            if self._similar_job is not None:
                return                             # the index is being built: filled in when ready
            try:
                if self.ws.reuse_index_pending() > SYNC_INDEX_MAX:
                    self._start_similar_job()
                    return
                self._similar_lookup = self.ws.similar_snapshot()
            except WorkspaceError:
                self._similar_lookup = lambda _source: None
        self._similar_checked.add(source_row)
        m = self._similar_lookup(r["source"])
        if m is not None:                          # not shown in the table: no dataChanged needed
            r["similar"], r["similar_source"] = m.translation, m.source
            r["suggestion_source"], r["suggestion_text"] = Workspace.suggestion_for(r)

    def _start_similar_job(self) -> None:
        """Build the reuse index (seconds for 100k translated strings) in a worker."""
        ws = self.ws
        job = Job(lambda log, should_stop: ws.similar_snapshot())
        job.done.connect(self._on_similar_ready)
        job.failed.connect(self._on_similar_failed)
        self._similar_job = job
        job.start()

    def _on_similar_failed(self, _message: str) -> None:
        self._on_similar_ready(lambda _source: None)

    def _on_similar_ready(self, lookup) -> None:
        self._similar_lookup = lookup
        cur = self._current
        if cur is not None and cur not in self._similar_checked:
            self._fill_similar(cur)
            self._show_info(self.current_row())

    def _show_info(self, r: dict | None) -> None:
        r = r or {}
        self.context_label.setText(context_text(r))
        self.refused_label.setText(", ".join(r.get("refused_by") or []) or "–")
        self.model_info_label.setText(model_info(r) if r else "–")
        self.attempt_label.setText(attempt_info(r) if r else "–")
        self._editor_form.setRowVisible(self.attempt_label, self.attempt_label.text() != "–")
        prev = r.get("previous") or {}
        if prev.get("dst"):
            self.previous_label.setText(f"{prev['dst']}  ({model_label(prev.get('model') or '')}, "
                                        f"{prev.get('status', '')})")
        else:
            self.previous_label.setText("–")
        self._editor_form.setRowVisible(self.previous_label, self.previous_label.text() != "–")
        if r.get("suggestion"):
            self.suggestion_label.setText(r["suggestion"])
        elif r.get("similar") and r.get("status") not in DONE:
            self.suggestion_label.setText(f"{r['similar']}  (translation of the similar string: "
                                          f"{r.get('similar_source', '')})")
        else:
            self.suggestion_label.setText("–")
        self.last_output_label.setText(r.get("last_output") or "–")
        for label in (self.refused_label, self.suggestion_label, self.last_output_label):
            self._editor_form.setRowVisible(label, label.text() != "–")      # empty rows take no room
        self._show_rule_words(r)
        self._update_suggestion_button(r)

    def suggestion(self, r: dict | None = None) -> tuple[str, str]:
        """(suggestion_source, text) the "Use …" button offers for a row ("", "" = none)."""
        r = self.current_row() if r is None else r
        if not r:
            return "", ""
        if "suggestion_source" not in r:                    # rows built elsewhere: compute like the workspace
            return Workspace.suggestion_for(r)
        return r.get("suggestion_source") or "", r.get("suggestion_text") or ""

    def _update_suggestion_button(self, r: dict) -> None:
        kind, text = self.suggestion(r) if r else ("", "")
        label, what = SUGGESTION_BUTTONS.get(kind, ("Use suggestion", ""))
        self.use_suggestion_btn.setText(label)
        enabled = bool(text)
        self.use_suggestion_btn.setEnabled(enabled)
        if hasattr(self, "use_suggestion_action"):
            self.use_suggestion_action.setEnabled(enabled)
        self.use_suggestion_btn.setToolTip(
            f"{what} (Ctrl+U):\n{text}" if text else "No suggestion for this string (Ctrl+U)"
        )

    def _next_source(self) -> int | None:
        """Source row "Next" goes to, determined before any action that may re-sort or filter."""
        idx = self.table.currentIndex()
        if idx.isValid():
            return self._source_of(idx.row() + 1)
        if self._next_target is not None and self._proxy_of(self._next_target) >= 0:
            return self._next_target
        return self._source_of(self._next_hint)

    def _prev_source(self) -> int | None:
        """Source row "Previous" goes to."""
        idx = self.table.currentIndex()
        if idx.isValid():
            return self._source_of(idx.row() - 1) if idx.row() > 0 else None
        if self._next_hint > 0 and self.proxy.rowCount() > 0:
            return self._source_of(min(self._next_hint - 1, self.proxy.rowCount() - 1))
        return None

    def next_row(self) -> None:
        nxt = self._next_source()
        if nxt is not None:
            self.select_source_row(nxt)

    def prev_row(self) -> None:
        prv = self._prev_source()
        if prv is not None:
            self.select_source_row(prv)

    # --------------------------------------------------------------- actions
    def use_suggestion(self) -> None:
        """Put the offered suggestion (previous translation, stale suggestion or last output) into the editor."""
        _kind, text = self.suggestion()
        if text:
            self.translation_edit.setPlainText(text)

    def _snapshot_entry(self, source: str, row_hash: str = "") -> tuple[str, dict | None, bool, float | None]:
        h = row_hash or text_hash(source)
        entry = self.ws.memory.entries.get(h)
        overwrote = getattr(self.ws.memory, "_overwrote", {})
        return h, copy.deepcopy(entry) if entry is not None else None, h in overwrote, overwrote.get(h)

    def _restore_entry(self, snap: tuple[str, dict | None, bool, float | None]) -> None:
        h, entry, had_overwrote, old_overwrote = snap
        if entry is None:
            self.ws.memory.entries.pop(h, None)
        else:
            self.ws.memory.entries[h] = entry
        overwrote = getattr(self.ws.memory, "_overwrote", None)
        if isinstance(overwrote, dict):
            if had_overwrote:
                overwrote[h] = old_overwrote  # type: ignore[assignment]
            else:
                overwrote.pop(h, None)

    def save_current(self) -> bool:
        """Save the editor text as human-reviewed. Returns True if saved."""
        r = self.current_row()
        if r is None:
            return False
        text = self.translation_edit.toPlainText()
        if not text.strip():
            QMessageBox.warning(self, "Empty translation", "The translation is empty – nothing saved.")
            return False
        source = r["source"]
        if not placeholders_ok(source, text) and not self._confirm_placeholders(source, text):
            return False
        nxt = self._next_source()
        old_status = self.ws.memory.status(source)
        packages = list(r.get("packages") or ())
        snap = self._snapshot_entry(source, r.get("hash") or "")
        self.ws.memory.review(source, text)
        try:
            merged = bool(self.ws.memory.save())   # merges changes other processes saved meanwhile
        except (OSError, ValueError) as e:
            self._restore_entry(snap)
            QMessageBox.critical(
                self, "Could not save",
                f"The translation memory could not be saved: {e}\n\nYour change is kept in this window; try again.")
            return False
        new_status = self.ws.memory.status(source)
        self._last_row_change = None if merged else (source, old_status, new_status, packages)
        try:
            self._refresh_current(nxt)
        finally:
            self._last_row_change = None
        if merged:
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

    def reset_current(self) -> bool:
        r = self.current_row()
        if r is None:
            return False
        source = r["source"]
        # live status: a save may have merged another process's review into memory
        old_status = self.ws.memory.status(source)
        if old_status == "reviewed" and not self._confirm_reset():
            return False
        nxt = self._next_source()
        packages = list(r.get("packages") or ())
        snap = self._snapshot_entry(source, r.get("hash") or "")
        self.ws.memory.reset(source)
        try:
            merged = bool(self.ws.memory.save())
        except (OSError, ValueError) as e:
            self._restore_entry(snap)
            QMessageBox.critical(
                self, "Could not save",
                f"The translation memory could not be saved: {e}\n\nYour change is kept in this window; try again.")
            return False
        new_status = self.ws.memory.status(source)
        self._last_row_change = None if merged else (source, old_status, new_status, packages)
        try:
            self._refresh_current(nxt)
        finally:
            self._last_row_change = None
        if merged:
            self._sync_rows_from_memory()
        return True

    def _sync_rows_from_memory(self) -> None:
        """After a save merged entries from another process, show them in the other rows too."""
        current = self._current
        entries = self.ws.memory.entries
        no_entry = self._no_entry
        self._syncing = True
        try:
            for i in range(self.model.rowCount()):
                if i == current:
                    continue
                row = self.model.row_dict(i)
                h = row.get("hash") or text_hash(row["source"])
                e = entries.get(h)
                if not e:
                    if i in no_entry:              # no entry then and now: nothing can have changed
                        continue
                    no_entry.add(i)
                    e = {}
                else:
                    no_entry.discard(i)
                status, dst = e.get("status", "open"), e.get("dst", "")
                fields = row_fields(e, row["source"], row)
                if any(row.get(k) != v for k, v in fields.items()):
                    self.model.update_row(i, **fields)
        finally:
            self._syncing = False
        self._update_count()

    def reload_from_memory(self) -> None:
        """After a translation run: show the new memory state in all rows (unsaved edits stay)."""
        self._rule_cache.clear()                   # translations of rule words may have changed
        if self._similar_job is None or not self._similar_job.is_running():
            self._similar_lookup = None
            self._similar_checked.clear()
        self._sync_rows_from_memory()
        if self._current is not None and not self.is_dirty():
            cur = self.model.row_dict(self._current)
            h = cur.get("hash") or text_hash(cur["source"])
            entry = self.ws.memory.entries.get(h)
            if entry:
                self._no_entry.discard(self._current)
            else:
                self._no_entry.add(self._current)
            e = entry or {}
            self._syncing = True
            try:
                self.model.update_row(self._current, **row_fields(e, cur["source"], cur))
            finally:
                self._syncing = False
            row, self._current = self._current, None
            self._show_row(row)
        self._fill_models()
        self._update_count()

    # ------------------------------------------------------------ re-translate
    def selected_sources(self) -> list[str]:
        """Source texts of the selected rows (the current row if nothing else is selected)."""
        sel = self.table.selectionModel()
        rows = sorted({self.proxy.mapToSource(i).row() for i in sel.selectedRows()})
        if not rows and self._current is not None:
            rows = [self._current]
        return [self.model.row_dict(r)["source"] for r in rows]

    def shown_sources(self) -> list[str]:
        """Source texts of all rows the filters show."""
        self._flush_search()
        return [self.model.row_dict(self._source_of(i))["source"] for i in range(self.proxy.rowCount())]

    def retranslate_selected(self) -> None:
        self._request_retranslate(self.selected_sources())

    def retranslate_shown(self) -> None:
        self._flush_search()
        self._request_retranslate(self.shown_sources())

    def _request_retranslate(self, texts: list[str]) -> None:
        if not texts or not self._resolve_unsaved():
            return
        self.retranslate_requested.emit(texts)

    def _context_menu(self, pos) -> None:
        self._flush_search()
        menu = QMenu(self)
        n_sel, n_shown = len(self.selected_sources()), self.proxy.rowCount()
        a_sel = menu.addAction(f"Re-translate selected ({n_sel:,})…", self.retranslate_selected)
        a_sel.setEnabled(n_sel > 0)
        a_shown = menu.addAction(f"Re-translate all shown ({n_shown:,})…", self.retranslate_shown)
        a_shown.setEnabled(n_shown > 0)
        menu.exec(self.table.viewport().mapToGlobal(pos))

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
        cur_row = self.model.row_dict(row)
        source = cur_row["source"]
        h = cur_row.get("hash") or text_hash(source)
        self._rule_cache.clear()                   # the saved text may be a value of a rule word
        entry = self.ws.memory.entries.get(h)
        if entry:
            self._no_entry.discard(row)
        else:
            self._no_entry.add(row)
        e = entry or {}
        self._syncing = True                       # the row may leave the filter; keep the editor on it
        try:
            self.model.update_row(row, **row_fields(e, source, cur_row))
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
