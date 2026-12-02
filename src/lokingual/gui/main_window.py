"""Main window: game selection, package overview and entry point to all actions."""
from __future__ import annotations

import os
from typing import Any, Callable

from PySide6.QtCore import (QAbstractTableModel, QByteArray, QCoreApplication, QModelIndex, QPersistentModelIndex, QSettings,
                            QSortFilterProxyModel, Qt, Signal)
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence, QResizeEvent
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDockWidget, QHBoxLayout, QHeaderView,
                               QLabel, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
                               QSizePolicy, QStackedWidget, QTableView, QToolBar, QVBoxLayout, QWidget)

from ..core.config import Config
from ..core.workspace import LANG_NAMES, PackageStatus, Workspace, WorkspaceError
from ..plugins import load_plugins
from . import model_picker
from .util import OUTPUT_FACTOR, ElidedCombo, approx_cost, clean_price, estimate_cost, format_cost
from .workers import Job

SETTINGS_ORG = "Lokingual"
SETTINGS_APP = "Lokingual"
SORT_ROLE = Qt.ItemDataRole.UserRole
LOAD_GRACE_MS = 250          # wait this long for a background load before showing the "Loading" page

# Errors that reading the workspace files can raise besides WorkspaceError (UnicodeDecodeError is a ValueError,
# json errors too); shown in the error state instead of crashing.
READ_ERRORS = (WorkspaceError, OSError, ValueError, UnicodeDecodeError, KeyError, TypeError, AttributeError)


def qsettings() -> QSettings:
    """Persistent window state. Tests replace this function to stay isolated."""
    return QSettings(SETTINGS_ORG, SETTINGS_APP)


# ---------------------------------------------------------------------------- table model
class PackageModel(QAbstractTableModel):
    BASE_COLUMNS = ["Package", "To do", "Done", "Reviewed", "Refused", "Failed", "Stale", "~Tokens"]
    FIELDS = ["name", "todo", "done", "reviewed", "refused", "failed", "stale", "tokens"]

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._rows: list[PackageStatus] = []
        self._price: dict | None = None             # {"in", "out"} USD per 1M tokens

    def set_rows(self, rows: list[PackageStatus], price: dict | None) -> None:
        self.beginResetModel()
        self._rows, self._price = list(rows), price
        self.endResetModel()

    def row_status(self, row: int) -> PackageStatus:
        return self._rows[row]

    def rows(self) -> list[PackageStatus]:
        return list(self._rows)

    def columns(self) -> list[str]:
        return self.BASE_COLUMNS + (["~Cost"] if self._price is not None else [])

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.columns())

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.columns()[section]
        return None

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        value = self._value(self._rows[index.row()], index.column())
        if role == SORT_ROLE:
            return value
        if role == Qt.ItemDataRole.DisplayRole:
            return self._display(value, index.column())
        if role == Qt.ItemDataRole.TextAlignmentRole and index.column() > 0:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.ToolTipRole and index.column() == 0:
            st = self._rows[index.row()]
            return f"{st.mod_id} – {st.total} unique strings"
        return None

    def _value(self, st: PackageStatus, column: int) -> Any:
        if column < len(self.FIELDS):
            return getattr(st, self.FIELDS[column])
        return estimate_tokens_cost(st.tokens, self._price)

    def _display(self, value: Any, column: int) -> str:
        if column == 0:
            return str(value)
        if column >= len(self.FIELDS):
            return format_cost(value)
        return f"{value:,}"


def estimate_tokens_cost(input_tokens: int, price: dict | None) -> float | None:
    """Estimated USD cost of translating `input_tokens` (output ≈ input × OUTPUT_FACTOR)."""
    return estimate_cost(input_tokens, int(input_tokens * OUTPUT_FACTOR), price)


def load_status(ws: Workspace) -> tuple[str, Any]:
    """Read the package status of ``ws`` (may be slow: parses the scan). Safe to call in a worker thread.

    Returns ("rows", [PackageStatus]), ("empty", message or None) when there is no usable scan
    (none yet, from a different game folder, damaged), or ("error", message).
    """
    if not os.path.exists(ws.scan_path):
        return "empty", None
    try:
        return "rows", ws.status()
    except WorkspaceError as e:                  # different game folder / damaged scan: a new scan fixes it
        return "empty", str(e)
    except READ_ERRORS as e:
        return "error", f"Could not read the scan of {ws.plugin.name}:\n{e}"


class WaitDialog(QDialog):
    """Modal "please wait" dialog the user cannot close; used while a task finishes before quitting."""

    def __init__(self, text: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Please wait")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.CustomizeWindowHint | Qt.WindowType.WindowTitleHint)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._may_close = False
        lay = QVBoxLayout(self)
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


# ---------------------------------------------------------------------------- status bar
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

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        hint.setWidth(40)
        return hint

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._relayout()

    def _relayout(self) -> None:
        fm = self.fontMetrics()
        width = max(0, self.contentsRect().width() - 4)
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


# ---------------------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    workspace_changed = Signal()

    def __init__(self, cfg: Config):
        super().__init__()
        self.cfg = cfg
        self.plugins = load_plugins()
        self.workspace: Workspace | None = None
        self._job: Job | None = None
        self._job_title = ""
        self._job_cancellable = False       # False: the task ignores cancel (Deploy) – closing waits for it
        self._job_confirm = False           # ask before cancelling it on close
        self._job_handled = False           # the job's handler already updated the views
        self._cancel_requested = False
        self._closing = False
        self._wait_dialog: WaitDialog | None = None
        self._scanned = False               # a usable scan is loaded (rows shown)
        self._dialogs: list[QWidget] = []          # keep open dialogs alive
        self._review: QWidget | None = None
        self._message_box: QMessageBox | None = None
        self.setWindowTitle("Lokingual")
        self._build_ui()
        self._restore_state()
        self._open_workspace(self.current_game())
        self._startup_notes()

    def _startup_notes(self) -> None:
        """Tell about providers created by the config migration and keys that must be entered again."""
        notes = []
        migrated = list(getattr(self.cfg, "migrated", []) or [])
        if migrated:
            notes.append("Providers now have exactly one model each; created from your old settings: "
                         + ", ".join(migrated) + ".")
        from ..core import secrets
        missing = []
        for name in self.cfg.get("keys_to_reenter") or []:
            try:
                has_key = bool(secrets.get_key(name))
            except Exception:
                has_key = False
            if not has_key:
                missing.append(name)
        if missing:
            notes.append("API key missing for: " + ", ".join(missing) + " – enter it in Settings > Providers.")
        for note in notes:
            self.log_view.appendPlainText(note)
        if notes:
            self.statusBar().showMessage(" ".join(notes), 30000)

    # ------------------------------------------------------------------ UI construction
    def _build_ui(self) -> None:
        self._build_toolbar()
        self.stack = QStackedWidget()
        self.error_page, self.error_label = self._message_page("Open Settings…", self.open_settings)
        self.empty_page, self.empty_label = self._message_page("Scan now", self.start_scan)
        self.table_page = self._build_table_page()
        self.loading_page = QLabel("Reading the scan…")
        self.loading_page.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for page in (self.error_page, self.empty_page, self.table_page, self.loading_page):
            self.stack.addWidget(page)
        self.setCentralWidget(self.stack)
        self._build_log_dock()
        # paths are elided in the middle; "Target: …" is a permanent widget at the right and never overlapped
        self.status_label = ElidedLabel()
        self.status_label.setContentsMargins(6, 0, 0, 0)         # not glued to the window edge
        self.statusBar().addWidget(self.status_label, 1)
        self.resize(1000, 650)

    def _build_toolbar(self) -> None:
        bar = QToolBar("Main")
        bar.setObjectName("main_toolbar")
        bar.setMovable(False)
        self.addToolBar(bar)
        bar.addWidget(QLabel(" Game: "))
        # "RimWorld (1.6.4871 rev600)" is shortened in the middle when the window is narrow, so the
        # actions (Settings… last) stay in the toolbar instead of moving into the "»" overflow
        self.game_combo = ElidedCombo()
        self.game_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.game_combo.setMinimumContentsLength(11)
        self.toolbar = bar
        self.game_combo.currentTextChanged.connect(self.game_combo.setToolTip)
        self._fill_games()
        self.game_combo.currentIndexChanged.connect(self._on_game_changed)
        bar.addWidget(self.game_combo)
        bar.addSeparator()
        self.scan_action = self._action(bar, "Scan", self.start_scan, "Read all texts from the game and its mods")
        self.only_active = QCheckBox("Active mods only")
        bar.addWidget(self.only_active)
        self.translate_action = self._action(bar, "Translate…", self.open_translate,
                                             "Translate or re-translate with an LLM – choose what by status "
                                             "and by model")
        self.review_action = self._action(bar, "Review…", self.open_review, "Check and edit translations")
        self.build_action = self._action(bar, "Deploy", self.start_build,
                                         "Deploy: write the translation mod into the game")
        self.deploy_action = self.build_action
        self.export_action = self._action(bar, "Export…", self.open_export,
                                          "Export translations of the selected packages to share them "
                                          "(folder for the mod author, standalone mod or Lokingual file)")
        bar.addSeparator()
        self.settings_action = self._action(bar, "Settings…", self.open_settings, "Paths, language, providers")
        spacer = QWidget()
        spacer.setSizePolicy(spacer.sizePolicy().Policy.Expanding, spacer.sizePolicy().Policy.Preferred)
        bar.addWidget(spacer)
        # the target language lives in the status bar, so a narrow window never hides it in the toolbar overflow
        self.language_label = QLabel()
        self.language_label.setTextFormat(Qt.TextFormat.PlainText)
        self.language_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.statusBar().addPermanentWidget(self.language_label)
        self._build_menu()

    def _build_menu(self) -> None:
        """Menus reuse the toolbar actions (same names, same enabled state)."""
        file_menu = self.menuBar().addMenu("&File")
        self.file_menu = file_menu
        file_menu.addAction(self.settings_action)
        file_menu.addSeparator()
        self.quit_action = file_menu.addAction("Quit")
        self.quit_action.setShortcut(QKeySequence(QKeySequence.StandardKey.Quit))
        self.quit_action.triggered.connect(lambda _checked=False: self.close())
        menu = self.menuBar().addMenu("&Translation")
        menu.addAction(self.scan_action)
        menu.addAction(self.translate_action)
        menu.addAction(self.review_action)
        menu.addAction(self.build_action)
        menu.addAction(self.export_action)
        menu.setToolTipsVisible(True)
        self.translation_menu = menu
        tools = self.menuBar().addMenu("&Tools")
        self.tools_menu = tools
        self.backfill_action = tools.addAction("Assign model to translations without model…")
        self.backfill_action.setToolTip("Record a provider's model on old translations that have none")
        self.backfill_action.triggered.connect(lambda _checked=False: self.open_backfill())
        tools.setToolTipsVisible(True)
        # old names: "Re-translate…" is the Translate dialog ("What to translate" chooses by status/model)
        self.retranslate_action = self.translate_action
        self.deploy_menu_action = self.build_action
        help_menu = self.menuBar().addMenu("&Help")
        self.about_action = help_menu.addAction("About Lokingual")
        self.about_action.triggered.connect(lambda _checked=False: self.show_about())

    def resizeEvent(self, event: QResizeEvent) -> None:      # noqa: N802 (Qt name)
        super().resizeEvent(event)
        self._fit_game_combo()

    def _fit_game_combo(self) -> None:
        """The game combo takes what the toolbar has left (its full text if possible, else it is
        elided), so the actions never move into the "»" overflow menu."""
        combo = getattr(self, "game_combo", None)
        if combo is None:
            return
        texts = [combo.itemText(i) for i in range(combo.count())] or [""]
        full = combo.minimumSizeHint().width() + max(combo.fontMetrics().horizontalAdvance(t) for t in texts) \
            - combo.fontMetrics().horizontalAdvance("x" * combo.minimumContentsLength())
        bar = self.toolbar
        items = [bar.widgetForAction(a) for a in bar.actions() if a.isVisible()]     # hidden in "»" too
        items = [w for w in items if w is not None and w is not combo
                 and w.sizePolicy().horizontalPolicy() != QSizePolicy.Policy.Expanding]
        spacing = bar.layout().spacing() if bar.layout() else 4
        others = sum(w.sizeHint().width() + spacing for w in items)
        room = bar.width() - others - 2 * bar.contentsMargins().left() - 24
        combo.setFixedWidth(max(combo.minimumSizeHint().width(), min(full, room)))

    def show_about(self) -> None:
        QMessageBox.about(self, "About Lokingual",
                          "Lokingual translates games and game mods with LLMs.\n\n"
                          "Scan → Translate… → Review… → Deploy writes the translation mod into the game. "
                          "Translate… also re-translates: choose what by status and by model.")

    def _action(self, bar: QToolBar, text: str, slot: Callable[[], None], tip: str) -> QAction:
        action = QAction(text, self)
        action.setToolTip(tip)
        action.triggered.connect(lambda _checked=False: slot())
        bar.addAction(action)
        return action

    def _message_page(self, button_text: str, slot: Callable[[], None]) -> tuple[QWidget, QLabel]:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.addStretch(1)
        label = QLabel()
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(label)
        button = QPushButton(button_text)
        button.setMinimumHeight(40)
        button.clicked.connect(lambda _checked=False: slot())
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(button)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addStretch(2)
        page.setProperty("button", button)
        return page, label

    def _build_table_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        self.model = PackageModel(self)
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setSortRole(SORT_ROLE)
        self.proxy.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.doubleClicked.connect(lambda _index: self.open_review())
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._selection_changed())
        lay.addWidget(self.table)
        row = QHBoxLayout()
        self.selection_label = QLabel("All packages")
        self.selection_label.setTextFormat(Qt.TextFormat.PlainText)
        self.totals_label = QLabel()
        self.totals_label.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(self.selection_label)
        row.addStretch(1)
        row.addWidget(self.totals_label)
        lay.addLayout(row)
        return page

    def _build_log_dock(self) -> None:
        self.log_dock = QDockWidget("Log", self)
        self.log_dock.setObjectName("log_dock")
        self.log_dock.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetClosable
                                  | QDockWidget.DockWidgetFeature.DockWidgetMovable)
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(4, 4, 4, 4)
        row = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel_job)
        row.addWidget(self.progress, 1)
        row.addWidget(self.cancel_button)
        lay.addLayout(row)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        lay.addWidget(self.log_view)
        self.log_dock.setWidget(box)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.log_dock)
        self.log_dock.hide()

    # ------------------------------------------------------------------ games
    def _fill_games(self) -> None:
        current = self.game_combo.currentData()
        self.game_combo.blockSignals(True)
        self.game_combo.clear()
        for pid, plugin in self.plugins.items():
            self.game_combo.addItem(f"{plugin.name} ({self._detected_version(pid)})", pid)
        if current is not None:
            self._select_game(current)
        self.game_combo.blockSignals(False)
        self.game_combo.setToolTip(self.game_combo.currentText())
        if hasattr(self, "toolbar"):
            self._fit_game_combo()

    def _detected_version(self, pid: str) -> str:
        try:
            installs = self.plugins[pid].detect(dict(self.cfg.game(pid)))
        except Exception:
            installs = []
        return (installs[0].version or "found") if installs else "not found"

    def _select_game(self, pid: str) -> None:
        index = self.game_combo.findData(pid)
        if index >= 0:
            self.game_combo.setCurrentIndex(index)

    def current_game(self) -> str:
        return self.game_combo.currentData() or ""

    def _on_game_changed(self, _index: int) -> None:
        qsettings().setValue("last_game", self.current_game())
        self._open_workspace(self.current_game())

    # ------------------------------------------------------------------ workspace
    def _open_workspace(self, game: str) -> None:
        if not self._close_review():                 # user kept unsaved review edits: stay on the old game
            old = getattr(self, "_workspace_game", "")
            if old and old != game:
                self.game_combo.blockSignals(True)
                self._select_game(old)
                self.game_combo.blockSignals(False)
            return
        self.workspace = None
        self._scanned = False
        self._workspace_game = game
        try:
            self.workspace = Workspace(self.cfg, game)
        except WorkspaceError as e:
            self.error_label.setText(str(e))
        except READ_ERRORS as e:                     # unreadable/damaged files: show, don't crash
            self.error_label.setText(f"Could not open the workspace for '{game}':\n{e}")
        self.workspace_changed.emit()
        self.refresh()

    def refresh(self) -> None:
        """Re-read status from the workspace and update all views.

        Reading an uncached scan is slow, so that runs in a background Job ("Loading") with a busy
        indicator; once the scan is cached, the status is recomputed directly.
        """
        self._refresh_chrome()
        ws = self.workspace
        if ws is None:
            self.stack.setCurrentWidget(self.error_page)
        elif getattr(ws, "_scan", None) is not None:          # scan already parsed: cheap
            self._apply_status(load_status(ws))
        elif not self.is_busy():                               # else: the running job refreshes when done
            self._load_in_background(ws)

    def _refresh_chrome(self) -> None:
        self._update_language_label()
        self._update_status_bar()
        self._update_actions()

    def _load_in_background(self, ws: Workspace) -> None:
        job = self._run("Loading", lambda log, should_stop: load_status(ws), self._loaded,
                        quiet=True, confirm_close=False, on_failed=self._load_failed)
        if job is None:
            return
        self.stack.setCurrentWidget(self.loading_page)
        if job.wait(LOAD_GRACE_MS):                  # fast load: deliver the queued results now (no flicker)
            QCoreApplication.sendPostedEvents()

    def _loaded(self, result: tuple[str, Any]) -> None:
        self._job_handled = True
        self._apply_status(result)

    def _load_failed(self, message: str) -> None:
        self._job_handled = True                     # do not refresh again (would retry forever)
        self._scanned = False
        self.error_label.setText(message)
        self.stack.setCurrentWidget(self.error_page)

    def _apply_status(self, result: tuple[str, Any]) -> None:
        kind, payload = result
        ws = self.workspace
        self._scanned = kind == "rows"
        if kind == "rows":
            self._show_rows(payload)
        elif kind == "empty":
            name = ws.plugin.name if ws is not None else "this game"
            if payload is None:
                self.empty_label.setText(f"No scan yet for {name}.\n"
                                         "Scan the game to find all translatable texts.")
            else:
                self.empty_label.setText(f"{payload}\n\nThe existing scan of {name} cannot be used – "
                                         "scan the current installation to continue.")
            self.stack.setCurrentWidget(self.empty_page)
        else:
            self.error_label.setText(payload)
            self.stack.setCurrentWidget(self.error_page)
        self._update_actions()

    def _show_rows(self, rows: list[PackageStatus]) -> None:
        selected = set(self.selected_packages() or [])
        self.model.set_rows(rows, self.default_price())
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._restore_selection(selected)
        self._selection_changed()
        self.stack.setCurrentWidget(self.table_page)

    def _restore_selection(self, names: set[str]) -> None:
        sel = self.table.selectionModel()
        sel.clearSelection()
        for row in range(self.proxy.rowCount()):
            index = self.proxy.index(row, 0)
            if index.data() in names:
                sel.select(index, sel.SelectionFlag.Select | sel.SelectionFlag.Rows)

    def default_price(self) -> dict | None:
        """Price of the default provider (= its model), USD per 1M tokens; None if unknown."""
        try:
            provider = self.cfg.provider(self.cfg.get("default_provider") or "")
        except (KeyError, AttributeError, TypeError):
            return None
        return clean_price(provider.get("price"))

    # ------------------------------------------------------------------ labels
    def selected_packages(self) -> list[str] | None:
        """Display names of the selected packages, or None for all packages."""
        if not hasattr(self, "table") or self.table.selectionModel() is None:
            return None
        rows = self.table.selectionModel().selectedRows()
        names = sorted({self.model.row_status(self.proxy.mapToSource(i).row()).name for i in rows})
        return names or None

    def _selection_changed(self) -> None:
        self._update_selection_label()
        self._update_totals()

    def _update_selection_label(self) -> None:
        selected = self.selected_packages()
        self.selection_label.setText(f"{len(selected)} selected" if selected else "All packages")

    def _update_totals(self) -> None:
        """Footer for the selection (or all packages). Strings shared by several packages count once."""
        ws, selected = self.workspace, self.selected_packages()
        if ws is None or not self._scanned:
            self.totals_label.setText("")
            return
        if getattr(ws, "_scan", None) is None:
            return                                   # scan not cached (a worker is (re)reading it): never parse here
        try:
            todo, tokens = ws.total_todo(selected)
        except READ_ERRORS as e:
            self.totals_label.setText(f"Totals unavailable: {e}")
            return
        count = len(selected) if selected else self.model.rowCount()
        scope = "Selection" if selected else "Total"
        text = f"{scope}: {count} packages · {todo:,} unique strings to do · ~{tokens:,} tokens"
        price = approx_cost(estimate_tokens_cost(tokens, self.default_price()))
        if price:
            text += f" · {price}"
        self.totals_label.setText(text)

    def _update_language_label(self) -> None:
        lang = self.cfg.get("target_language", "")
        self.language_label.setText(f"Target: {LANG_NAMES.get(lang, lang)} ({lang}) ")
        self.language_label.setToolTip("Target language (change it in Settings > General)")

    def _update_status_bar(self) -> None:
        ws = self.workspace
        if ws is None:
            self.status_label.setText("Game not found")
            return
        mem = ws.memory
        version = f" ({ws.install.version})" if ws.install.version else ""
        count = f"{len(mem.entries):,} strings in memory"
        self.status_label.set_segments(
            [(ws.install.path, True), (f"{version}  ·  Memory: ", False), (mem.path, True), (f"  ·  {count}", False)],
            tooltip=f"Game: {ws.install.path}{version}\nMemory file: {mem.path}\n{count}")

    def _update_actions(self) -> None:
        busy = self.is_busy()
        has_ws = self.workspace is not None
        scanned = has_ws and self._scanned
        reviewing = self._review is not None and self._review.isVisible()
        self.scan_action.setEnabled(has_ws and not busy and not reviewing)
        self.only_active.setEnabled(has_ws and not busy)
        self.translate_action.setEnabled(scanned and not busy and not reviewing)
        self.review_action.setEnabled(scanned and not busy)
        self.build_action.setEnabled(scanned and not busy and not reviewing)
        self.export_action.setEnabled(scanned and not busy)
        self.backfill_action.setEnabled(has_ws and not busy and not reviewing)
        self.settings_action.setEnabled(not busy and not reviewing)
        self.game_combo.setEnabled(not busy and not reviewing)
        for page in (self.error_page, self.empty_page):
            page.property("button").setEnabled(not busy)
        self.cancel_button.setEnabled(busy and self._job_cancellable)
        tip = "Close the review window first." if reviewing else ""
        for action in (self.scan_action, self.translate_action, self.build_action, self.deploy_menu_action,
                       self.retranslate_action, self.backfill_action):
            action.setStatusTip(tip)

    # ------------------------------------------------------------------ jobs
    def is_busy(self) -> bool:
        return self._job is not None

    def _run(self, title: str, fn: Callable[..., Any], on_done: Callable[[Any], None], *,
             cancellable: bool = True, confirm_close: bool = True, quiet: bool = False,
             on_failed: Callable[[str], None] | None = None) -> Job | None:
        if self.is_busy() or self.workspace is None:
            return None
        job = Job(fn, self)
        job.log.connect(self.log_view.appendPlainText)
        job.done.connect(on_done)
        job.failed.connect(on_failed or (lambda msg: self._job_failed(title, msg)))
        job.finished.connect(self._job_finished)
        self._job, self._job_title = job, title
        self._job_cancellable, self._job_confirm = cancellable, confirm_close
        self._job_handled = self._cancel_requested = False
        if not quiet:
            self.log_view.appendPlainText(f"--- {title} ---")
            self.log_dock.show()
        self.progress.setRange(0, 0)                # busy indicator
        self._update_actions()
        job.start()
        return job

    def _job_failed(self, title: str, message: str) -> None:
        if self._cancel_requested:                  # the user asked for it: not an error
            text = f"{title} cancelled."
            self.log_view.appendPlainText(text)
            self.statusBar().showMessage(text, 10000)
            return
        details = getattr(self._job, "details", "")
        box = self._show_message(QMessageBox.Icon.Warning, f"{title} failed", message)
        if details:
            box.setDetailedText(details)

    def _job_finished(self) -> None:
        job, self._job = self._job, None
        if job is not None:
            job.deleteLater()
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        self._job_cancellable = False
        if self._job_handled:                       # views already updated from the job result
            self._refresh_chrome()
        else:
            self.refresh()

    def cancel_job(self) -> None:
        if self._job is not None and self._job_cancellable:
            self.log_view.appendPlainText("Cancelling…")
            self._cancel_requested = True
            self._job.cancel()

    def start_scan(self) -> None:
        ws, only_active = self.workspace, self.only_active.isChecked()
        if ws is None:
            return

        def scan(log: Callable[[str], None], should_stop: Callable[[], bool]) -> tuple[int, tuple[str, Any]]:
            changed = ws.scan(only_active=only_active, log=log, should_stop=should_stop)
            return changed, load_status(ws)          # status rows computed off the GUI thread too
        self._run("Scan", scan, self._scan_done)

    def _scan_done(self, result: tuple[int, tuple[str, Any]]) -> None:
        changed, status = result
        self._job_handled = True
        self.log_view.appendPlainText(f"Scan finished. {changed} changed string(s) since the last scan.")
        self._apply_status(status)

    def start_build(self) -> None:
        ws = self.workspace
        if ws is None:
            return
        # Deploy cannot be interrupted (it swaps the output in atomically at the end): no Cancel, close waits.
        self._run("Deploy", lambda log, should_stop: ws.build(), self._build_done, cancellable=False)

    def _build_done(self, result: Any) -> None:
        lines = [f"{result.entries:,} entries written for {len(result.mods)} package(s).",
                 "", f"Output: {result.output_path}"]
        if result.backup_path:
            lines.append(f"Backup of the previous version: {result.backup_path}")
        if result.errors:
            lines += ["", f"{len(result.errors)} XML error(s):"] + [f"• {e}" for e in result.errors[:20]]
            if len(result.errors) > 20:
                lines.append(f"… and {len(result.errors) - 20} more (see log)")
            for e in result.errors:
                self.log_view.appendPlainText(f"XML error: {e}")
        warnings = list(getattr(result, "warnings", []) or [])
        if warnings:
            lines += [""] + [f"⚠ {w}" for w in warnings]
            for w in warnings:
                self.log_view.appendPlainText(f"Warning: {w}")
        self.log_view.appendPlainText(f"Deploy finished: {result.entries} entries → {result.output_path}")
        icon = QMessageBox.Icon.Warning if result.errors or warnings else QMessageBox.Icon.Information
        box = self._show_message(icon, "Deploy finished", "\n".join(lines))
        if result.mods:
            box.setDetailedText("\n".join(f"{name}: {n}" for name, n in result.mods))

    def _show_message(self, icon: QMessageBox.Icon, title: str, text: str) -> QMessageBox:
        """Non-blocking message box (kept as attribute so tests can inspect it)."""
        box = QMessageBox(icon, title, text, QMessageBox.StandardButton.Ok, self)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._message_box = box
        box.open()
        return box

    # ------------------------------------------------------------------ dialogs
    def _keep(self, dialog: QWidget) -> None:
        self._dialogs.append(dialog)
        dialog.destroyed.connect(lambda *_: self._dialogs.remove(dialog) if dialog in self._dialogs else None)

    def _forget(self, dialog: QWidget) -> None:
        if dialog in self._dialogs:
            self._dialogs.remove(dialog)

    def open_translate(self, texts: list[str] | None = None, packages: list[str] | None = None) -> QWidget | None:
        """Translate dialog for the selected packages; `texts` limits it to these strings (review window)."""
        if self.workspace is None or self.is_busy():
            return None
        from .translate_dialog import TranslateDialog
        packages = self.selected_packages() if packages is None else packages
        if texts is None:
            dialog = TranslateDialog(self.workspace, packages, self)
        else:
            dialog = TranslateDialog(self.workspace, packages, self, texts=texts)
        dialog.translated.connect(self.refresh)
        dialog.translated.connect(self._sync_review)
        dialog.finished.connect(lambda _result: (self._forget(dialog), dialog.deleteLater(), self.refresh()))
        self._keep(dialog)
        if texts is None:
            dialog.open()
        else:                                       # from the review window: block its edits meanwhile
            dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
            dialog.show()
        return dialog

    def _retranslate_from_review(self, texts: list) -> None:
        review = self._review
        packages = getattr(review, "packages", None)
        self.open_translate(texts=list(texts), packages=packages or None)

    def _sync_review(self) -> None:
        review = self._review
        if review is not None and hasattr(review, "reload_from_memory"):
            review.reload_from_memory()

    def open_export(self) -> QWidget | None:
        """Translation > Export…: the selected packages are preselected in the export dialog."""
        if self.workspace is None or self.is_busy() or not self._scanned:
            return None
        from .export_dialog import ExportDialog
        dialog = ExportDialog(self.workspace, self.selected_packages(), self)
        dialog.finished.connect(lambda _result: (self._forget(dialog), dialog.deleteLater()))
        self._keep(dialog)
        dialog.open()
        return dialog

    def open_backfill(self) -> None:
        """Tools > Assign model to translations without model…: count first, then the user confirms."""
        ws = self.workspace
        if ws is None or self.is_busy():
            return
        try:
            count = ws.backfill_count()
        except READ_ERRORS as e:
            self._show_message(QMessageBox.Icon.Warning, "Assign model", str(e))
            return
        if count == 0:
            self._show_message(QMessageBox.Icon.Information, "Assign model",
                               "All machine translations already have a recorded model.")
            return
        from .backfill_dialog import BackfillDialog
        dialog = BackfillDialog(ws, count, self)
        dialog.accepted.connect(lambda: self._backfill_done(dialog))
        dialog.finished.connect(lambda _result: (self._forget(dialog), dialog.deleteLater()))
        self._keep(dialog)
        dialog.open()

    def _backfill_done(self, dialog: QWidget) -> None:
        n = getattr(dialog, "assigned", 0)
        text = f"Model recorded on {n:,} translation(s)."
        self.log_view.appendPlainText(text)
        self.statusBar().showMessage(text, 10000)
        self.refresh()

    def open_review(self) -> None:
        if self.workspace is None or self.is_busy() or not self._scanned:
            return
        if self._review is not None and self._review.isVisible():
            self._review.raise_()
            self._review.activateWindow()
            return
        from .review_window import ReviewWindow
        window = ReviewWindow(self.workspace, self.selected_packages(), self)
        window.setWindowFlag(Qt.WindowType.Window, True)
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        window.changed.connect(self.refresh)
        if hasattr(window, "retranslate_requested"):
            window.retranslate_requested.connect(self._retranslate_from_review)
        window.destroyed.connect(self._review_closed)
        self._review = window
        window.show()
        self._update_actions()

    def _review_closed(self, *_args: Any) -> None:
        self._review = None
        self.refresh()

    def _close_review(self) -> bool:
        """Close the review window. Returns False if the user refused (unsaved edits → Cancel)."""
        review = self._review
        if review is None:
            return True
        try:
            review.destroyed.disconnect(self._review_closed)
        except (RuntimeError, TypeError):
            pass
        if not review.close():
            review.destroyed.connect(self._review_closed)
            review.raise_()
            review.activateWindow()
            return False
        self._review = None
        return True

    def open_settings(self) -> None:
        if self.is_busy():
            return
        from .settings_dialog import SettingsDialog
        dialog = SettingsDialog(self.cfg, self)
        dialog.accepted.connect(self._settings_accepted)
        dialog.finished.connect(lambda _result: (self._forget(dialog), dialog.deleteLater()))
        self._keep(dialog)
        dialog.open()

    def _settings_accepted(self) -> None:
        self.plugins = load_plugins()
        self._fill_games()
        self._open_workspace(self.current_game())

    # ------------------------------------------------------------------ state
    def _restore_state(self) -> None:
        s = qsettings()
        geometry = s.value("geometry")
        if isinstance(geometry, QByteArray) and not geometry.isEmpty():
            self.restoreGeometry(geometry)
        state = s.value("window_state")
        if isinstance(state, QByteArray) and not state.isEmpty():
            self.restoreState(state)
        last = s.value("last_game")
        self.game_combo.blockSignals(True)
        if isinstance(last, str) and last in self.plugins:
            self._select_game(last)
        self.game_combo.blockSignals(False)

    def _save_state(self) -> None:
        s = qsettings()
        s.setValue("geometry", self.saveGeometry())
        s.setValue("window_state", self.saveState())
        s.setValue("last_game", self.current_game())
        s.sync()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closing:                            # already waiting for a task to finish
            event.ignore()
            return
        job = self._job
        translating = self._running_dialog_jobs()
        # background checks (reuse) are stopped without asking, but must be waited for too
        if job is not None or self._running_dialog_jobs(checks=True):
            confirm = bool(translating) or (self._job_cancellable and self._job_confirm)
            if confirm and not self._confirm_cancel():
                event.ignore()
                return
            self._closing = True
            try:
                self.shutdown()
            finally:
                self._closing = False
        if not self._close_review():
            event.ignore()
            return
        self._save_state()
        event.accept()

    def _confirm_cancel(self) -> bool:
        answer = QMessageBox.question(self, "Task running",
                                      "A task is still running. Cancel it and quit?",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def shutdown(self) -> None:
        """Stop the running task (if any) and wait – without a time limit – until its thread has ended.

        Destroying a running QThread aborts the process, so this never gives up. Tasks that cannot be
        cancelled (Deploy) are allowed to finish; a modal, non-closable dialog explains the wait.
        """
        foreground = set(self._running_dialog_jobs())
        reuse_jobs = {j for d in getattr(self, "_dialogs", []) for j in getattr(d, "_reuse_jobs", [])}
        for d in list(getattr(self, "_dialogs", [])):
            if hasattr(d, "_closed"):
                d._closed = True
            tab = getattr(d, "providers_tab", None)
            if tab is not None and hasattr(tab, "_closed"):
                tab._closed = True
        for dialog_job in self._running_dialog_jobs(checks=True):
            dialog_job.cancel()
            if dialog_job in foreground:
                msg = "Stopping the translation after the current batch…"
            elif dialog_job in reuse_jobs:
                msg = "Stopping the reuse check…"
            else:
                msg = "Waiting for background task to finish…"
            self._wait_for(dialog_job, msg)
        job = self._job
        if job is None:
            return
        for signal in (job.done, job.failed, job.finished, job.log):
            try:
                signal.disconnect()
            except (RuntimeError, TypeError):
                pass
        if self._job_cancellable:
            job.cancel()
            text = f"Cancelling: {self._job_title}…"
        else:
            text = (f"{self._job_title} is still running and cannot be interrupted safely.\n"
                    "Lokingual will close as soon as it has finished.")
        self._wait_for(job, text)
        self._job = None
        self._job_cancellable = False
        job.deleteLater()

    def _running_dialog_jobs(self, checks: bool = False) -> list[Job]:
        """Jobs owned by child windows/dialogs; with ``checks`` also background jobs
        (reuse checks, review similarity index, ``/models`` fetches – cancelled at once without asking)."""
        jobs: list[Job] = []
        seen: set[Job] = set()
        if not checks:
            for d in list(getattr(self, "_dialogs", [])):
                probe = getattr(getattr(d, "providers_tab", None), "_probe_job", None)
                for job in (getattr(d, "job", None), probe):
                    if job is not None and job.is_running() and job not in seen:
                        seen.add(job)
                        jobs.append(job)
            return jobs
        for w in [*list(getattr(self, "_dialogs", [])), getattr(self, "_review", None)]:
            if w is None:
                continue
            cand = w.active_jobs() if hasattr(w, "active_jobs") else \
                [getattr(w, "job", None), *getattr(w, "_reuse_jobs", [])]
            for job in cand:
                if job is not None and job.is_running() and job not in seen:
                    seen.add(job)
                    jobs.append(job)
        for job in model_picker.active_jobs():
            if job.is_running() and job not in seen:
                seen.add(job)
                jobs.append(job)
        return jobs

    def _wait_for(self, job: Job, text: str) -> None:
        """Wait without a time limit; destroying a running QThread would abort the process."""
        if job.wait(200):
            return
        dialog = WaitDialog(text, self)
        self._wait_dialog = dialog
        dialog.show()
        while not job.wait(50):
            QCoreApplication.processEvents()         # keep the wait dialog painted
        dialog.finish()
