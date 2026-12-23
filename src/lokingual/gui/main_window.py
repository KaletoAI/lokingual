"""Main window: game selection, package overview and entry point to all actions."""
from __future__ import annotations

import os
from typing import Any, Callable

import shiboken6
from PySide6.QtCore import (QAbstractTableModel, QByteArray, QCoreApplication, QEvent, QItemSelection,
                            QItemSelectionModel, QModelIndex, QPersistentModelIndex, QSettings, QSignalBlocker,
                            QSize, QSortFilterProxyModel, Qt, Signal)
from PySide6.QtGui import QAction, QBrush, QCloseEvent, QColor, QIcon, QKeyEvent, QKeySequence, QResizeEvent
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDockWidget, QFrame,
                               QHBoxLayout, QHeaderView, QLabel, QMainWindow, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QSizePolicy, QStackedWidget, QTableView, QToolBar,
                               QToolButton, QVBoxLayout, QWidget)

from ..core.config import Config, game_display_name, game_ids, game_plugin_id, is_instance_id, is_multi_instance
from ..core.memory import DONE, TODO
from ..core.translator import estimate_tokens
from ..core.workspace import LANG_NAMES, PackageStatus, Workspace, WorkspaceError
from ..plugins import load_plugins
from . import model_picker
from .icons import icon
from .theme import SPACE_LG, SPACE_SM, SPACE_XS, current_tokens, set_role, status_colors
from .util import (
    OUTPUT_FACTOR,
    ElidedCombo,
    approx_cost,
    available_screen_geometry,
    clean_price,
    estimate_cost,
    format_cost,
)
from .widgets import ElidedLabel, EmptyState, WaitDialog
from .workers import Job, running_jobs

SETTINGS_ORG = "Lokingual"
SETTINGS_APP = "Lokingual"
SORT_ROLE = Qt.ItemDataRole.UserRole
LOAD_GRACE_MS = 250          # wait this long for a background load before showing the "Loading" page
NEW_GAME = "\x00new-game"    # data of the "New …" entry of the game combo (never a game id)
WELCOME_TITLE = "Welcome to Lokingual"
WELCOME_STEPS = (
    "1. Add a game: Game → New … (installed games such as RimWorld are found automatically; "
    "for engines such as RPG Maker, Ren'Py, Unity or Godot choose the game folder).\n\n"
    "2. Add an LLM provider: Settings → Providers → New – e.g. Claude, OpenAI, OpenRouter "
    "or a local server (Ollama, LM Studio) – and enter its API key.\n\n"
    "3. Scan the game, then Translate, Review and Deploy."
)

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

    def update_row_status(self, row: int, status: PackageStatus) -> None:
        self._rows[row] = status
        if self.columnCount() > 0:
            self.dataChanged.emit(self.index(row, 0), self.index(row, self.columnCount() - 1))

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
        if orientation == Qt.Orientation.Horizontal:
            if role == Qt.ItemDataRole.DisplayRole:
                return self.columns()[section]
            if role == Qt.ItemDataRole.TextAlignmentRole:
                align = Qt.AlignmentFlag.AlignLeft if section == 0 else Qt.AlignmentFlag.AlignRight
                return int(align | Qt.AlignmentFlag.AlignVCenter)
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
        if role == Qt.ItemDataRole.ForegroundRole and index.column() > 0:
            if value == 0:
                return QBrush(QColor(current_tokens().muted))
            field = self.FIELDS[index.column()] if index.column() < len(self.FIELDS) else ""
            if field in ("refused", "failed", "stale") and isinstance(value, (int, float)) and value > 0:
                return QBrush(status_colors(field)[1])
            return None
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
        return "error", f"Could not read the scan of {getattr(ws, 'name', '') or ws.plugin.name}:\n{e}"


def _preferences_shortcut() -> QKeySequence:
    std = getattr(QKeySequence.StandardKey, "Preferences", None)
    seq = QKeySequence(std) if std is not None else QKeySequence()
    return seq if not seq.isEmpty() else QKeySequence("Ctrl+,")


class _NavButton(QToolButton):
    """Navigation rail button whose shortcut survives ``setText`` and fires synchronously."""

    def setText(self, text: str) -> None:                   # noqa: N802 (Qt name)
        seq = self.shortcut()
        super().setText(text)
        if not seq.isEmpty():
            self.setShortcut(seq)

    def event(self, e: QEvent) -> bool:
        if e.type() == QEvent.Type.Shortcut:
            if self.isEnabled():
                self.click()
            e.accept()
            return True
        return super().event(e)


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
        self._status_dirty = False          # recount ws.status() when returning to Packages
        self._totals_dirty = False          # recompute footer totals when returning to Packages
        self._build_mem_state: Any = None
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
        notes = list(getattr(self.cfg, "game_notes", None) or [])     # game instance migration (app.main)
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
        self.welcome_page = self._build_welcome_page()
        self.error_page = EmptyState("error", button_text="Open Settings…", on_click=self.open_settings)
        self.error_label = self.error_page.headline_label
        self.empty_page = EmptyState("empty", button_text="Scan now", on_click=self.start_scan)
        self.empty_label = self.empty_page.headline_label
        self.table_page = self._build_table_page()
        self.loading_page = EmptyState("scan", headline="Reading the scan…")
        for page in (self.welcome_page, self.error_page, self.empty_page, self.table_page, self.loading_page):
            self.stack.addWidget(page)
        self.review_page = QWidget()
        self._review_page_layout = QVBoxLayout(self.review_page)
        self._review_page_layout.setContentsMargins(0, 0, 0, 0)
        self.central_stack = QStackedWidget()
        self.central_stack.addWidget(self.stack)
        self.central_stack.addWidget(self.review_page)
        central = QWidget(self)
        central_lay = QHBoxLayout(central)
        central_lay.setContentsMargins(0, 0, 0, 0)
        central_lay.setSpacing(0)
        central_lay.addWidget(self._build_nav_rail())
        central_lay.addWidget(self.central_stack, 1)
        self.setCentralWidget(central)
        self._build_log_dock()
        self._build_menu()
        # paths are elided in the middle; "Target: …" is a permanent widget at the right and never overlapped
        self.status_label = ElidedLabel()
        self.status_label.setContentsMargins(6, 0, 0, 0)         # not glued to the window edge
        self.statusBar().addWidget(self.status_label, 1)
        self._apply_default_geometry()

    def _build_nav_rail(self) -> QFrame:
        rail = QFrame(self)
        rail.setObjectName("nav_rail")
        rail.setFixedWidth(150)
        lay = QVBoxLayout(rail)
        lay.setContentsMargins(SPACE_SM, SPACE_SM, SPACE_SM, SPACE_SM)
        lay.setSpacing(SPACE_XS)
        self.packages_nav_btn = self._nav_button(
            rail, "Packages", "package", "Alt+1", "Show packages (Alt+1)", self.show_packages
        )
        self.review_nav_btn = self._nav_button(
            rail, "Review", "review", "Alt+2", "Review translations (Alt+2)", self.open_review
        )
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_group.addButton(self.packages_nav_btn)
        self.nav_group.addButton(self.review_nav_btn)
        self.packages_nav_btn.setChecked(True)
        lay.addWidget(self.packages_nav_btn)
        lay.addWidget(self.review_nav_btn)
        lay.addStretch(1)
        self.settings_nav_btn = QToolButton(rail)
        self.settings_nav_btn.setObjectName("nav_settings_btn")
        self.settings_nav_btn.setDefaultAction(self.settings_action)
        self.settings_nav_btn.setIconSize(QSize(16, 16))
        self.settings_nav_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.settings_nav_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        lay.addWidget(self.settings_nav_btn)
        self.nav_rail = rail
        return rail

    def _nav_button(
        self,
        parent: QWidget,
        text: str,
        icon_name: str,
        shortcut: str,
        tip: str,
        slot: Callable[[], Any],
    ) -> QToolButton:
        btn = _NavButton(parent)
        btn.setObjectName(f"nav_{icon_name}_btn")
        btn.setText(text)
        btn.setIcon(icon(icon_name, "nav"))
        btn.setIconSize(QSize(16, 16))
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        btn.setCheckable(True)
        btn.setShortcut(QKeySequence(shortcut))
        btn.setToolTip(tip)
        btn.clicked.connect(lambda _checked=False: slot())
        return btn

    def _build_toolbar(self) -> None:
        bar = QToolBar("Main")
        bar.setObjectName("main_toolbar")
        bar.setMovable(False)
        bar.setIconSize(QSize(16, 16))
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        bar.installEventFilter(self)
        self.addToolBar(bar)
        bar.addWidget(QLabel(" Game: "))
        # "RimWorld (1.6.4871 rev600)" is shortened in the middle when the window is narrow, so the
        # actions (Settings… last) stay in the toolbar instead of moving into the "»" overflow
        self.game_combo = ElidedCombo()
        self.game_combo.setIconSize(QSize(0, 0))
        self.game_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.game_combo.setMinimumContentsLength(2)
        self.toolbar = bar
        self.game_combo.currentTextChanged.connect(self.game_combo.setToolTip)
        self._game_combo_action = bar.addWidget(self.game_combo)
        self._fill_games()
        self.game_combo.currentIndexChanged.connect(self._on_game_changed)
        bar.addSeparator()
        self.scan_action = self._action(
            bar, "Scan", self.start_scan, "Read all texts from the game and its mods",
            icon_name="scan", shortcut="F5",
        )
        self.only_active = QCheckBox("Active mods only")
        bar.addWidget(self.only_active)
        self.translate_action = self._action(
            bar, "Translate…", self.open_translate,
            "Translate or re-translate with an LLM – choose what by status and by model",
            icon_name="translate", shortcut="Ctrl+T",
        )
        self.review_action = self._action(
            bar, "Review…", self.open_review, "Check and edit translations",
            icon_name="review", shortcut="Ctrl+R",
        )
        self.build_action = self._action(
            bar, "Deploy", self.start_build, "Deploy: write the translation mod into the game",
            icon_name="deploy", shortcut="Ctrl+D",
        )
        self.deploy_action = self.build_action
        self.export_action = self._action(
            bar, "Export…", self.open_export,
            "Export translations of the selected packages to share them "
            "(folder for the mod author, standalone mod or Lokingual file)",
            icon_name="export", shortcut="Ctrl+E",
        )
        bar.addSeparator()
        self.settings_action = self._action(
            bar, "Settings…", self.open_settings, "Paths, language, providers",
            icon_name="settings", shortcut=_preferences_shortcut(),
        )
        # the target language lives in the status bar, so a narrow window never hides it in the toolbar overflow
        self.language_label = QLabel()
        self.language_label.setTextFormat(Qt.TextFormat.PlainText)
        self.language_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.statusBar().addPermanentWidget(self.language_label)

    def _build_menu(self) -> None:
        """Menus reuse the toolbar actions (same names, same enabled state)."""
        file_menu = self.menuBar().addMenu("&File")
        file_menu.setToolTipsVisible(True)
        self.file_menu = file_menu
        file_menu.addAction(self.settings_action)
        file_menu.addSeparator()
        self.quit_action = file_menu.addAction("Quit")
        self.quit_action.setShortcut(QKeySequence(QKeySequence.StandardKey.Quit))
        self.quit_action.triggered.connect(lambda _checked=False: self.close())
        view_menu = self.menuBar().addMenu("&View")
        view_menu.setToolTipsVisible(True)
        view_menu.addAction(self.log_action)
        self.view_menu = view_menu
        menu = self.menuBar().addMenu("&Translation")
        menu.addAction(self.scan_action)
        menu.addAction(self.translate_action)
        menu.addAction(self.review_action)
        menu.addAction(self.build_action)
        menu.addAction(self.export_action)
        menu.addSeparator()
        self.glossary_action = menu.addAction("Glossary…")
        self.glossary_action.setShortcut(QKeySequence("Ctrl+G"))
        self.glossary_action.setToolTip("Required translations, names to keep and characters of this game")
        self.glossary_action.triggered.connect(lambda _checked=False: self.open_glossary())
        menu.setToolTipsVisible(True)
        self.translation_menu = menu
        tools = self.menuBar().addMenu("&Tools")
        self.tools_menu = tools
        self.backfill_action = tools.addAction("Assign model to translations without model…")
        self.backfill_action.setToolTip("Record a provider's model on old translations that have none")
        self.backfill_action.triggered.connect(lambda _checked=False: self.open_backfill())
        self.fonts_action = tools.addAction("Check fonts…")
        self.fonts_action.setToolTip("Can the game's fonts show the translation? Set a replacement font")
        self.fonts_action.triggered.connect(lambda _checked=False: self.open_fonts())
        tools.setToolTipsVisible(True)
        # old names: "Re-translate…" is the Translate dialog ("What to translate" chooses by status/model)
        self.retranslate_action = self.translate_action
        self.deploy_menu_action = self.build_action
        help_menu = self.menuBar().addMenu("&Help")
        self.about_action = help_menu.addAction("About Lokingual")
        self.about_action.triggered.connect(lambda _checked=False: self.show_about())

    def eventFilter(self, obj, event) -> bool:                # noqa: N802 (Qt name)
        if obj is getattr(self, "toolbar", None) and event.type() == QEvent.Type.Resize:
            self._fit_game_combo()
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:        # noqa: N802 (Qt name)
        mods = event.modifiers() & (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.ShiftModifier
            | Qt.KeyboardModifier.MetaModifier
        )
        if mods == Qt.KeyboardModifier.AltModifier:
            if event.key() == Qt.Key.Key_1 and self.packages_nav_btn.isEnabled():
                self.packages_nav_btn.click()
                event.accept()
                return
            if event.key() == Qt.Key.Key_2 and self.review_nav_btn.isEnabled():
                self.review_nav_btn.click()
                event.accept()
                return
        super().keyPressEvent(event)

    def resizeEvent(self, event: QResizeEvent) -> None:      # noqa: N802 (Qt name)
        super().resizeEvent(event)
        self._fit_game_combo()

    def _fit_game_combo(self) -> None:
        """The game combo takes what the toolbar has left (its full text if possible, else it is
        elided), so the actions never move into the "»" overflow menu."""
        combo = getattr(self, "game_combo", None)
        bar = getattr(self, "toolbar", None)
        if combo is None or bar is None:
            return
        texts = [combo.itemText(i) for i in range(combo.count())] or [""]
        raw_min_w = combo.minimumSizeHint().width()
        full = raw_min_w + max(combo.fontMetrics().horizontalAdvance(t) for t in texts) \
            - combo.fontMetrics().horizontalAdvance("x" * combo.minimumContentsLength())
        min_w = min(raw_min_w, 44)
        combo_action = getattr(self, "_game_combo_action", None)
        lay = bar.layout()
        spacing = max(0, lay.spacing()) if lay is not None and lay.spacing() >= 0 else 4
        bm = bar.contentsMargins()
        lm = lay.contentsMargins() if lay is not None else bm
        margins = bm.left() + bm.right() + (lm.left() + lm.right() if lay is not None else 0)
        other_widths: list[int] = []
        for a in bar.actions():
            if not a.isVisible() or a is combo_action:
                continue
            w = bar.widgetForAction(a)
            if w is combo or (w is not None and w.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Expanding):
                continue
            geo_w = bar.actionGeometry(a).width()
            if geo_w <= 0:
                geo_w = w.sizeHint().width() if w is not None else 6
            other_widths.append(geo_w)
        others = sum(other_widths) + spacing * len(other_widths)
        room = bar.width() - others - margins
        combo.setFixedWidth(max(min_w, min(full, room)))

    def show_about(self) -> None:
        QMessageBox.about(self, "About Lokingual",
                          "Lokingual translates games and game mods with LLMs.\n\n"
                          "Scan → Translate… → Review… → Deploy writes the translation mod into the game. "
                          "Translate… also re-translates: choose what by status and by model.")

    def _action(
        self,
        bar: QToolBar,
        text: str,
        slot: Callable[[], None],
        tip: str,
        *,
        icon_name: str | None = None,
        shortcut: QKeySequence | str | None = None,
    ) -> QAction:
        action = QAction(icon(icon_name) if icon_name else QIcon(), text, self)
        if shortcut is not None:
            seq = shortcut if isinstance(shortcut, QKeySequence) else QKeySequence(shortcut)
            action.setShortcut(seq)
            label = seq.toString(QKeySequence.SequenceFormat.NativeText) or seq.toString()
            if label:
                tip = f"{tip} ({label})"
        action.setToolTip(tip)
        action.triggered.connect(lambda _checked=False: slot())
        bar.addAction(action)
        return action

    def _build_welcome_page(self) -> QWidget:
        page = QWidget(self)
        card = QWidget(page)
        card.setMaximumWidth(560)
        card_lay = QVBoxLayout(card)
        card_lay.setContentsMargins(SPACE_LG, SPACE_LG, SPACE_LG, SPACE_LG)
        card_lay.setSpacing(SPACE_SM)
        self.welcome_title = QLabel(WELCOME_TITLE, card)
        self.welcome_title.setTextFormat(Qt.TextFormat.PlainText)
        self.welcome_title.setWordWrap(True)
        self.welcome_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        font = self.welcome_title.font()
        font.setBold(True)
        font.setPointSize(max(font.pointSize() + 2, 12))
        self.welcome_title.setFont(font)
        card_lay.addWidget(self.welcome_title)
        self.welcome_label = QLabel(WELCOME_STEPS, card)
        self.welcome_label.setTextFormat(Qt.TextFormat.PlainText)
        self.welcome_label.setWordWrap(True)
        card_lay.addWidget(self.welcome_label)
        self.welcome_add_game_btn = QPushButton("Add game…", card)
        set_role(self.welcome_add_game_btn, "primary")
        self.welcome_add_game_btn.setMinimumHeight(32)
        self.welcome_add_game_btn.clicked.connect(lambda _checked=False: self.new_game())
        self.welcome_settings_btn = QPushButton("Open Settings…", card)
        self.welcome_settings_btn.setMinimumHeight(32)
        self.welcome_settings_btn.clicked.connect(lambda _checked=False: self.open_settings())
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, SPACE_XS, 0, 0)
        btn_row.setSpacing(SPACE_SM)
        btn_row.addStretch(1)
        btn_row.addWidget(self.welcome_add_game_btn)
        btn_row.addWidget(self.welcome_settings_btn)
        btn_row.addStretch(1)
        card_lay.addLayout(btn_row)
        h_row = QHBoxLayout()
        h_row.setContentsMargins(0, 0, 0, 0)
        h_row.addStretch(1)
        h_row.addWidget(card, 1)
        h_row.addStretch(1)
        outer = QVBoxLayout(page)
        outer.setContentsMargins(SPACE_LG, SPACE_LG, SPACE_LG, SPACE_LG)
        outer.addStretch(1)
        outer.addLayout(h_row)
        outer.addStretch(2)
        return page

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
        self.cancel_button = QPushButton(icon("cancel"), "Cancel")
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
        self.log_action = self.log_dock.toggleViewAction()
        self.log_action.setText("Show log")
        self.log_action.setShortcut(QKeySequence("Ctrl+L"))
        log_seq = self.log_action.shortcut().toString(QKeySequence.SequenceFormat.NativeText) or "Ctrl+L"
        self.log_action.setToolTip(f"Show or hide the log panel ({log_seq})")
        self.show_log_action = self.log_action

    # ------------------------------------------------------------------ games
    def _fill_games(self) -> None:
        current = self.game_combo.currentData()
        if current == NEW_GAME:
            current = getattr(self, "_workspace_game", None)
        self.game_combo.blockSignals(True)
        self.game_combo.clear()
        ids = game_ids(self.cfg, self.plugins)
        self.game_combo.setPlaceholderText("New …" if not ids else "")
        for gid in ids:
            self.game_combo.addItem(f"{game_display_name(self.cfg, self.plugins, gid)} "
                                    f"({self._detected_version(gid)})", gid)
        self.game_combo.addItem("New …", NEW_GAME)
        self.game_combo.setItemData(self.game_combo.count() - 1,
                                    "Add a game (RimWorld, RPG Maker, …)",
                                    Qt.ItemDataRole.ToolTipRole)
        if not ids:
            self.game_combo.setCurrentIndex(-1)
        elif current is not None:
            self._select_game(current)
        self.game_combo.blockSignals(False)
        self.game_combo.setToolTip(self.game_combo.currentText() or "Add a game (Game → New …)")
        if hasattr(self, "toolbar"):
            self._fit_game_combo()

    def _detected_version(self, game_id: str) -> str:
        try:
            installs = self.plugins[game_plugin_id(game_id)].detect(dict(self.cfg.game(game_id)))
        except Exception:
            installs = []
        return (installs[0].version or "found") if installs else "not found"

    def _select_game(self, pid: str) -> None:
        index = self.game_combo.findData(pid)
        if index >= 0:
            self.game_combo.setCurrentIndex(index)

    def current_game(self) -> str:
        data = self.game_combo.currentData()
        return "" if data == NEW_GAME else (data or "")

    def _on_game_changed(self, _index: int) -> None:
        if self.game_combo.currentData() == NEW_GAME:
            self.new_game()
            return
        if self._open_workspace(self.current_game()):
            qsettings().setValue("last_game", self.current_game())

    def _restore_game_selection(self) -> None:
        """Select the game of the open workspace again (without reopening it)."""
        self.game_combo.blockSignals(True)
        old = getattr(self, "_workspace_game", "")
        if old and self.game_combo.findData(old) >= 0:
            self._select_game(old)
        elif self.game_combo.count() > 1:
            self.game_combo.setCurrentIndex(0)
        else:
            self.game_combo.setCurrentIndex(-1)
        self.game_combo.blockSignals(False)
        self.game_combo.setToolTip(self.game_combo.currentText() or "Add a game (Game → New …)")

    def new_game(self) -> list[str]:
        """"New …": add a game (NewGameDialog). The new games are saved and the first one is
        opened; on cancel the previous game stays selected. Returns the new ids."""
        self._restore_game_selection()
        from .new_game_dialog import NewGameDialog
        dialog = NewGameDialog(self.cfg, self.plugins, self)
        try:
            accepted = dialog.exec() == NewGameDialog.DialogCode.Accepted
            added = list(dialog.added) if accepted else []
        finally:
            dialog.deleteLater()
        if not added:
            return []
        try:
            self.cfg.save()
        except (OSError, ValueError) as e:
            for gid in added:
                self.cfg.remove_game(gid)
            self._show_message(QMessageBox.Icon.Critical, "Could not save",
                               f"The new game could not be saved: {e}")
            return []
        for gid in added:
            path = self.cfg.game(gid).get("game_path", "")
            if not path and gid in self.plugins:
                try:
                    found = self.plugins[gid].detect(dict(self.cfg.game(gid)))
                except Exception:
                    found = []
                path = found[0].path if found else ""
            suffix = f" ({path})" if path else ""
            self.log_view.appendPlainText(f"Game added: {game_display_name(self.cfg, self.plugins, gid)}{suffix}")
        self._fill_games()
        self.game_combo.blockSignals(True)
        self._select_game(added[0])
        self.game_combo.blockSignals(False)
        self.game_combo.setToolTip(self.game_combo.currentText())
        if self._open_workspace(self.current_game()):
            qsettings().setValue("last_game", self.current_game())
        return added

    # ------------------------------------------------------------------ workspace
    def _open_workspace(self, game: str) -> bool:
        if not self._close_review():                 # user kept unsaved review edits: stay on the old game
            old = getattr(self, "_workspace_game", "")
            if old and old != game:
                self.game_combo.blockSignals(True)
                self._select_game(old)
                self.game_combo.blockSignals(False)
                self.game_combo.setToolTip(self.game_combo.currentText())
            return False
        self.workspace = None
        self._scanned = False
        self._status_dirty = False
        self._totals_dirty = False
        self._workspace_game = game
        self.model.set_rows([], None)
        self.central_stack.setCurrentWidget(self.stack)
        self._sync_nav_buttons()
        if game:
            try:
                self.workspace = Workspace(self.cfg, game)
            except WorkspaceError as e:
                self.error_label.setText(str(e))
            except READ_ERRORS as e:                 # unreadable/damaged files: show, don't crash
                self.error_label.setText(f"Could not open the workspace for '{game}':\n{e}")
        if self.workspace is not None and self.workspace.memory_note:
            self.log_view.appendPlainText(self.workspace.memory_note)
        self.workspace_changed.emit()
        self.refresh()
        return True

    def refresh(self) -> None:
        """Re-read status from the workspace and update all views.

        Reading an uncached scan is slow, so that runs in a background Job ("Loading") with a busy
        indicator; once the scan is cached, the status is recomputed directly.
        """
        self._status_dirty = False
        self._totals_dirty = False
        self._refresh_chrome()
        ws = self.workspace
        if not self._workspace_game and not game_ids(self.cfg, self.plugins):
            self.stack.setCurrentWidget(self.welcome_page)
        elif ws is None:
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
            self.model.set_rows([], None)
            name = (getattr(ws, "name", "") or ws.plugin.name) if ws is not None else "this game"
            if payload is None:
                self.empty_label.setText(f"No scan yet for {name}.\n"
                                         "Scan the game to find all translatable texts.")
            else:
                self.empty_label.setText(f"{payload}\n\nThe existing scan of {name} cannot be used – "
                                         "scan the current installation to continue.")
            self.stack.setCurrentWidget(self.empty_page)
        else:
            self.model.set_rows([], None)
            self.error_label.setText(payload)
            self.stack.setCurrentWidget(self.error_page)
        self._update_actions()

    def _show_rows(self, rows: list[PackageStatus]) -> None:
        selected = set(self.selected_packages() or [])
        with QSignalBlocker(self.table.selectionModel()):
            self.model.set_rows(rows, self.default_price())
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._restore_selection(selected)
        self.stack.setCurrentWidget(self.table_page)

    def _restore_selection(self, names: set[str]) -> None:
        sel = self.table.selectionModel()
        selection = QItemSelection()
        if names:
            for row in range(self.proxy.rowCount()):
                index = self.proxy.index(row, 0)
                if index.data() in names:
                    selection.select(index, index)
        with QSignalBlocker(sel):
            sel.select(
                selection,
                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
            )
        self._selection_changed()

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
            no_games = not self._workspace_game and not game_ids(self.cfg, self.plugins)
            self.status_label.setText("No game added yet" if no_games else "Game not found")
            return
        mem = ws.memory
        version = f" ({ws.install.version})" if ws.install.version else ""
        count = f"{len(mem.entries):,} strings in memory"
        self.status_label.set_segments(
            [(ws.install.path, True), (f"{version}  ·  Memory: ", False), (mem.path, True), (f"  ·  {count}", False)],
            tooltip=f"Game: {ws.install.path}{version}\nMemory file: {mem.path}\n{count}")

    def _update_review_badge(self) -> None:
        if not hasattr(self, "review_nav_btn"):
            return
        n = sum(r.failed + r.refused for r in self.model.rows()) if (self.workspace is not None and self._scanned) else 0
        self.review_nav_btn.setText(f"Review ({n})" if n > 0 else "Review")

    def _update_actions(self) -> None:
        busy = self.is_busy()
        has_ws = self.workspace is not None
        scanned = has_ws and self._scanned
        self.scan_action.setEnabled(has_ws and not busy)
        self.only_active.setEnabled(has_ws and not busy)
        self.translate_action.setEnabled(scanned and not busy)
        self.review_action.setEnabled(scanned and not busy)
        self.build_action.setEnabled(scanned and not busy)
        self.export_action.setEnabled(scanned and not busy)
        self.backfill_action.setEnabled(has_ws and not busy)
        self.glossary_action.setEnabled(has_ws)
        self.fonts_action.setEnabled(scanned and not busy
                                     and bool(getattr(self.workspace.plugin, "font_check", False)))
        self.settings_action.setEnabled(not busy)
        self.game_combo.setEnabled(not busy)
        if hasattr(self, "packages_nav_btn"):
            self.packages_nav_btn.setEnabled(not busy)
            self.review_nav_btn.setEnabled(scanned and not busy)
        if self._review is not None and shiboken6.isValid(self._review):
            self._review.setEnabled(not busy)
        for page in (self.error_page, self.empty_page):
            page.property("button").setEnabled(not busy)
        self.welcome_add_game_btn.setEnabled(not busy)
        self.welcome_settings_btn.setEnabled(not busy)
        self.cancel_button.setEnabled(busy and self._job_cancellable)
        self._update_review_badge()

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
        self.progress.setValue(0)                   # idle: an empty bar (a full one looked like a hung task)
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
        if ws is None or self.is_busy():
            return
        if not self._resolve_review_unsaved():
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
        self._refresh_review_after_workspace_change()

    def start_build(self) -> None:
        ws = self.workspace
        if ws is None or self.is_busy():
            return
        if not self._resolve_review_unsaved():
            return
        self._build_mem_state = ws.memory.state()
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
        ws = self.workspace
        before = self._build_mem_state
        self._build_mem_state = None
        if ws is not None and before is not None and ws.memory.state() != before:
            self._refresh_review_after_workspace_change()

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

    def _exec(self, dialog: Any) -> int:
        """Run a modal dialog and delete it afterwards."""
        self._keep(dialog)
        try:
            return dialog.exec()
        finally:
            self._forget(dialog)
            dialog.deleteLater()

    def open_translate(
        self,
        texts: list[str] | None = None,
        packages: list[str] | None = None,
        max_chars: dict[str, int] | None = None,
    ) -> QWidget | None:
        """Translate dialog for the selected packages; `texts` limits it to these strings (review window)."""
        if self.workspace is None or self.is_busy():
            return None
        if not self._resolve_review_unsaved():
            return None
        from .translate_dialog import TranslateDialog
        packages = self.selected_packages() if packages is None else packages
        kwargs: dict[str, Any] = {}
        if texts is not None:
            kwargs["texts"] = texts
        if max_chars is not None:
            kwargs["max_chars"] = max_chars
        dialog = TranslateDialog(self.workspace, packages, self, **kwargs)
        dialog.translated.connect(lambda: self.refresh())
        dialog.translated.connect(self._sync_review)
        dialog.finished.connect(lambda _result: (self._forget(dialog), dialog.deleteLater()))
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

    def _retranslate_limited_from_review(self, source: str, limit: int) -> None:
        review = self._review
        packages = getattr(review, "packages", None)
        self.open_translate(texts=[source], packages=packages or None, max_chars={source: int(limit)})

    def _sync_review(self) -> None:
        review = self._review
        if review is not None and shiboken6.isValid(review) and hasattr(review, "reload_from_memory"):
            review.reload_from_memory()

    def open_export(self) -> QWidget | None:
        """Translation > Export…: the selected packages are preselected in the export dialog."""
        if self.workspace is None or self.is_busy() or not self._scanned:
            return None
        if not self._resolve_review_unsaved():
            return None
        from .export_dialog import ExportDialog
        dialog = ExportDialog(self.workspace, self.selected_packages(), self)
        dialog.finished.connect(lambda _result: (self._forget(dialog), dialog.deleteLater()))
        self._keep(dialog)
        dialog.open()
        return dialog

    def open_glossary(self) -> None:
        """Translation > Glossary…: edit the glossary of the current game (modal)."""
        ws = self.workspace
        if ws is None:
            return
        from .glossary_dialog import GlossaryDialog
        if self._exec(GlossaryDialog(ws, self)) and self._review is not None and shiboken6.isValid(self._review):
            self._review.glossary_changed()

    def open_fonts(self) -> None:
        """Tools > Check fonts…: font coverage of the translation, replacement font (modal)."""
        ws = self.workspace
        if ws is None or self.is_busy():
            return
        from .font_dialog import FontDialog
        self._exec(FontDialog(ws, self))

    def open_backfill(self) -> None:
        """Tools > Assign model to translations without model…: count first, then the user confirms."""
        ws = self.workspace
        if ws is None or self.is_busy():
            return
        if not self._resolve_review_unsaved():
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
        self._sync_review()

    def _sync_nav_buttons(self) -> None:
        if not hasattr(self, "nav_group"):
            return
        on_review = self.central_stack.currentWidget() is self.review_page
        self.nav_group.setExclusive(False)
        with QSignalBlocker(self.packages_nav_btn), QSignalBlocker(self.review_nav_btn):
            self.packages_nav_btn.setChecked(not on_review)
            self.review_nav_btn.setChecked(on_review)
        self.nav_group.setExclusive(True)

    def _show_review_page(self) -> None:
        self.central_stack.setCurrentWidget(self.review_page)
        self._sync_nav_buttons()
        review = self._review
        if review is not None and shiboken6.isValid(review) and hasattr(review, "fit_editor_pane"):
            review.fit_editor_pane()

    def show_packages(self) -> bool:
        """Switch to the Packages page (asks about unsaved review edits first)."""
        if self.central_stack.currentWidget() is self.review_page:
            if not self._resolve_review_unsaved():
                return False
        self.central_stack.setCurrentWidget(self.stack)
        self._sync_nav_buttons()
        if self._status_dirty:
            self._status_dirty = False
            self._totals_dirty = False
            self.refresh()
        elif self._totals_dirty:
            self._totals_dirty = False
            self._update_totals()
        return True

    def _create_review(self, packages: list[str] | None) -> QWidget:
        from .review_window import ReviewWindow
        try:
            window = ReviewWindow(self.workspace, packages, self.review_page, embedded=True)  # type: ignore[arg-type]
        except TypeError:
            window = ReviewWindow(self.workspace, packages, self.review_page)  # type: ignore[arg-type]
        window.changed.connect(self._on_review_changed)
        if hasattr(window, "retranslate_requested"):
            window.retranslate_requested.connect(self._retranslate_from_review)
        if hasattr(window, "retranslate_limited"):
            window.retranslate_limited.connect(self._retranslate_limited_from_review)
        window.destroyed.connect(self._review_closed)
        self._review_page_layout.addWidget(window)
        self._review = window
        return window

    def open_review(self) -> None:
        if self.workspace is None or self.is_busy() or not self._scanned:
            self._sync_nav_buttons()
            return
        wanted = self.selected_packages()
        if self._review is not None and shiboken6.isValid(self._review):
            if getattr(self._review, "packages", None) != wanted:
                if not self._resolve_review_unsaved():
                    return
                self._drop_review()
                self._create_review(wanted)
        else:
            self._create_review(wanted)
        self._show_review_page()
        self._update_actions()

    def _on_review_changed(self) -> None:
        self._update_status_bar()
        review = self._review
        change = getattr(review, "_last_row_change", None) if review is not None else None
        if change is not None and getattr(review, "packages", None) and self.workspace is not None:
            # a review of some packages does not know the others that have the same string
            change = (*change[:3], self.workspace.packages_of(change[0]))
        if change is not None and self._scanned and self._apply_single_row_change(*change):
            return
        if self.central_stack.currentWidget() is self.stack:
            self.refresh()
        else:
            self._status_dirty = True

    def _apply_single_row_change(
        self, source: str, old_status: str, new_status: str, packages: list[str]
    ) -> bool:
        rows = self.model.rows()
        if not rows:
            return False
        by_name = {r.name: i for i, r in enumerate(rows)}
        if len(by_name) != len(rows) or not set(packages).issubset(by_name):
            return False
        if old_status != new_status:
            d_todo = int(new_status in TODO) - int(old_status in TODO)
            d_done = int(new_status in DONE) - int(old_status in DONE)
            d_reviewed = int(new_status == "reviewed") - int(old_status == "reviewed")
            d_refused = int(new_status == "refused") - int(old_status == "refused")
            d_failed = int(new_status == "failed") - int(old_status == "failed")
            d_stale = int(new_status == "stale") - int(old_status == "stale")
            d_tokens = d_todo * estimate_tokens(source) if d_todo else 0
            for pkg in packages:
                idx = by_name[pkg]
                st = rows[idx]
                updated = PackageStatus(
                    mod_id=st.mod_id,
                    name=st.name,
                    total=st.total,
                    todo=st.todo + d_todo,
                    done=st.done + d_done,
                    reviewed=st.reviewed + d_reviewed,
                    refused=st.refused + d_refused,
                    failed=st.failed + d_failed,
                    stale=st.stale + d_stale,
                    tokens=max(0, st.tokens + d_tokens),
                )
                self.model.update_row_status(idx, updated)
            self._update_review_badge()
            if self.central_stack.currentWidget() is self.stack:
                self._update_totals()
            else:
                self._totals_dirty = True
        return True

    def _resolve_review_unsaved(self) -> bool:
        review = self._review
        if review is None or not shiboken6.isValid(review):
            return True
        resolve = getattr(review, "_resolve_unsaved", None)
        if callable(resolve) and not resolve():
            self._show_review_page()
            return False
        return True

    def _drop_review(self) -> None:
        review = self._review
        self._review = None
        if review is None or not shiboken6.isValid(review):
            return
        for sig_name, slot in (
            ("changed", self._on_review_changed),
            ("retranslate_requested", self._retranslate_from_review),
            ("retranslate_limited", self._retranslate_limited_from_review),
            ("destroyed", self._review_closed),
        ):
            sig = getattr(review, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        if hasattr(review, "stop_jobs"):
            review.stop_jobs()
        review.hide()
        self._review_page_layout.removeWidget(review)
        review.deleteLater()

    def _refresh_review_after_workspace_change(self) -> None:
        if self._review is None:
            return
        on_review = self.central_stack.currentWidget() is self.review_page
        self._drop_review()
        if on_review and self._scanned and self.workspace is not None:
            self._create_review(self.selected_packages())
            self._show_review_page()
        else:
            self.central_stack.setCurrentWidget(self.stack)
            self._sync_nav_buttons()
        self._update_actions()

    def _review_closed(self, *_args: Any) -> None:
        self._review = None
        if not shiboken6.isValid(self) or not shiboken6.isValid(self.central_stack):
            return
        if self.central_stack.currentWidget() is self.review_page:
            self.central_stack.setCurrentWidget(self.stack)
        if shiboken6.isValid(self.packages_nav_btn):
            self._sync_nav_buttons()
        if shiboken6.isValid(self.scan_action):
            self._update_actions()
        if self._status_dirty:
            self._status_dirty = False
            self._totals_dirty = False
            self.refresh()
        elif self._totals_dirty:
            self._totals_dirty = False
            self._update_totals()

    def _close_review(self) -> bool:
        """Resolve unsaved review edits and drop the review widget. Returns False if cancelled."""
        if not self._resolve_review_unsaved():
            return False
        self._drop_review()
        return True

    def open_settings(self) -> None:
        if self.is_busy():
            return
        if not self._resolve_review_unsaved():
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
    def _apply_default_geometry(self) -> None:
        avail = available_screen_geometry(self)
        if avail is None:
            self.resize(1100, 760)
            return
        w = max(1100, min(1600, round(avail.width() * 0.8)))
        h = max(760, min(1000, round(avail.height() * 0.8)))
        x = max(avail.left(), avail.left() + (avail.width() - w) // 2)
        y = max(avail.top(), avail.top() + (avail.height() - h) // 2)
        self.setGeometry(x, y, w, h)

    def _clamp_restored_geometry(self) -> None:
        if (
            bool(self.windowState() & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen))
            or self.isMaximized()
            or self.isFullScreen()
        ):
            return
        avail = available_screen_geometry(self)
        if avail is None:
            return
        geo = self.geometry()
        too_wide = geo.width() > avail.width()
        too_tall = geo.height() > avail.height()
        w = min(geo.width(), avail.width())
        h = min(geo.height(), avail.height())
        off_screen = not avail.intersects(geo)
        out_of_bounds = (
            geo.left() < avail.left()
            or geo.top() < avail.top()
            or geo.left() + w > avail.left() + avail.width()
            or geo.top() + h > avail.top() + avail.height()
        )
        if not (too_wide or too_tall or off_screen or out_of_bounds):
            return
        if off_screen:
            x = avail.left() + (avail.width() - w) // 2
            y = avail.top() + (avail.height() - h) // 2
        else:
            x = (
                avail.left() + (avail.width() - w) // 2
                if too_wide
                else max(avail.left(), min(geo.x(), avail.left() + avail.width() - w))
            )
            y = (
                avail.top() + (avail.height() - h) // 2
                if too_tall
                else max(avail.top(), min(geo.y(), avail.top() + avail.height() - h))
            )
        self.setGeometry(x, y, w, h)

    def _restore_state(self) -> None:
        s = qsettings()
        geometry = s.value("geometry")
        if isinstance(geometry, QByteArray) and not geometry.isEmpty():
            if self.restoreGeometry(geometry):
                self._clamp_restored_geometry()
            else:
                self._apply_default_geometry()
        else:
            self._apply_default_geometry()
        state = s.value("window_state")
        if isinstance(state, QByteArray) and not state.isEmpty():
            self.restoreState(state)
        last = s.value("last_game")
        self.game_combo.blockSignals(True)
        ids = game_ids(self.cfg, self.plugins)
        if isinstance(last, str) and last not in ids and last in self.plugins \
                and is_multi_instance(self.plugins[last]):
            # saved before games had instances: the first game of that plugin
            last = next((g for g in ids if is_instance_id(g) and game_plugin_id(g) == last), None)
        if isinstance(last, str) and last in ids:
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
        if not self._resolve_review_unsaved():
            event.ignore()
            return
        job = self._job
        translating = self._running_dialog_jobs()
        # background checks (reuse) are stopped without asking, but must be waited for too
        if job is not None or self._running_dialog_jobs(checks=True) or running_jobs():
            confirm = bool(translating) or (self._job_cancellable and self._job_confirm)
            if confirm and not self._confirm_cancel():
                event.ignore()
                return
            self._closing = True
            try:
                self.shutdown()
            finally:
                self._closing = False
        self._drop_review()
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
        for left in running_jobs():                  # detached by windows that are closed already
            if left is not self._job:
                left.cancel()
                self._wait_for(left, "Waiting for background task to finish…")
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
