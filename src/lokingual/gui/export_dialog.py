"""Export translations per package for sharing (author folder, standalone mod, Lokingual file).

Nothing is published or sent: files are only written into the folder the user chooses. The
permission note per package is informational and stored in the game settings
(``cfg.game(plugin)["permissions"][mod_id] = {"status", "note"}``); it never blocks an export.
A heuristic warns (without blocking) about sexual content involving animals.
"""
from __future__ import annotations

import html
import os

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QPalette
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout,
                               QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPlainTextEdit,
                               QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSplitter, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ..core.exchange import animal_sex_hits, done_entries
from ..core.workspace import LANG_NAMES, Workspace, WorkspaceError
from ..plugins.base import AUTHOR_FOLDER, LOKINGUAL_FILE, STANDALONE_MOD, dest_problem
from .icons import icon
from .theme import current_tokens, set_role
from .widgets import BannerLabel
from .workers import Job

FORMAT_LABELS = {
    AUTHOR_FOLDER: "Folder for the mod author (Languages/… to drop into the original mod)",
    STANDALONE_MOD: "Standalone translation mod (About.xml + Languages)",
    LOKINGUAL_FILE: "Lokingual translation file (.lokingual.json, importable)",
}
PERMISSIONS = (("unknown", "Unknown"), ("asked", "Asked"), ("allowed", "Allowed"), ("denied", "Denied"))
COL_NAME, COL_DONE, COL_AUTHOR, COL_PERMISSION = range(4)


class _MutedItem(QTableWidgetItem):
    def data(self, role: int = Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.ForegroundRole:
            return QBrush(QColor(current_tokens().muted))
        return super().data(role)


class ExportDialog(QDialog):
    exported = Signal(list)                     # written paths after a successful export

    def __init__(self, workspace: Workspace, packages: list[str] | None = None, parent: QWidget | None = None):
        super().__init__(parent)
        self.ws = workspace
        self.job: Job | None = None
        self.paths: list[str] = []
        self._hints: dict[str, dict] = {}
        self._hits: dict[str, list[str]] = {}
        self._loading = False
        self._cancelling = False
        self._close_after_finish = False
        self.setWindowTitle("Export translations")
        self.setMinimumSize(640, 560)
        self.resize(900, 700)
        try:
            self.mods, self.units = workspace.load_scan()
        except WorkspaceError as e:
            self.mods, self.units, load_error = {}, {}, str(e)
        else:
            load_error = ""
        lay = QVBoxLayout(self)
        intro = QLabel("Export the translations of the checked packages. Files are only written into the "
                       "folder you choose – nothing is uploaded or sent. Please ask the mod author before "
                       "publishing a translation of their work.")
        intro.setWordWrap(True)
        lay.addWidget(intro)

        # ---------------------------------------------------------- packages
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Package", "Translated", "Author", "Permission"])
        for c in range(4):
            align = Qt.AlignmentFlag.AlignRight if c == COL_DONE else Qt.AlignmentFlag.AlignLeft
            self.table.horizontalHeaderItem(c).setTextAlignment(align | Qt.AlignmentFlag.AlignVCenter)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        for c in (COL_DONE, COL_AUTHOR, COL_PERMISSION):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        rh = self.table.verticalHeader().defaultSectionSize()
        self.table.setMinimumHeight(self.table.horizontalHeader().sizeHint().height() + 4 * rh + 6)
        top = QWidget()
        top_lay = QVBoxLayout(top)
        top_lay.setContentsMargins(0, 0, 0, 0)
        top_lay.addWidget(self.table, 1)
        sel_row = QHBoxLayout()
        self.all_btn = QPushButton("Select all")
        self.none_btn = QPushButton("Select none")
        for b in (self.all_btn, self.none_btn):
            b.setAutoDefault(False)
            sel_row.addWidget(b)
        sel_row.addStretch(1)
        top_lay.addLayout(sel_row)

        # ----------------------------------------------------------- details
        details = QGroupBox("Package details")
        details.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        form = QGridLayout(details)
        form.setColumnStretch(1, 1)
        top_left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        self.author_label = QLabel()
        self.author_label.setTextFormat(Qt.TextFormat.PlainText)
        self.author_label.setAlignment(top_left)
        self.link_label = QLabel()
        self.link_label.setTextFormat(Qt.TextFormat.RichText)
        self.link_label.setAlignment(top_left)
        self.link_label.setOpenExternalLinks(True)
        self.link_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.license_label = QLabel()
        self.license_label.setTextFormat(Qt.TextFormat.PlainText)
        self.license_label.setWordWrap(True)
        self.license_label.setAlignment(top_left)
        self.license_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.license_scroll = QScrollArea()             # long licence texts scroll instead of pushing rows
        self.license_scroll.setWidget(self.license_label)
        self.license_scroll.setWidgetResizable(True)
        self.license_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.license_scroll.setBackgroundRole(QPalette.ColorRole.Window)
        self.license_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        line_h = self.fontMetrics().lineSpacing()
        self.license_scroll.setMinimumHeight(line_h + 4)
        self.license_scroll.setMaximumHeight(3 * line_h + 6)
        self.permission_combo = QComboBox()
        for key, label in PERMISSIONS:
            self.permission_combo.addItem(label, key)
        self.permission_note = QLineEdit()
        self.permission_note.setPlaceholderText("e.g. asked on Steam on 2026-12-01, answer: …")
        perm_row = QHBoxLayout()
        perm_row.addWidget(self.permission_combo)
        perm_row.addWidget(self.permission_note, 1)
        for row, (text, w) in enumerate((("Author:", self.author_label), ("Link:", self.link_label),
                                         ("Licence hints:", self.license_scroll))):
            lbl = QLabel(text)
            lbl.setAlignment(top_left)
            form.addWidget(lbl, row, 0, top_left)
            form.addWidget(w, row, 1, Qt.AlignmentFlag.AlignTop)
        form.addWidget(QLabel("Permission:"), 3, 0)
        form.addLayout(perm_row, 3, 1)
        hint = QLabel("The permission note is for your own records only; it never blocks an export.")
        hint.setWordWrap(True)
        set_role(hint, "muted")
        form.addWidget(hint, 4, 1)
        self.split = QSplitter(Qt.Orientation.Vertical)
        self.split.setChildrenCollapsible(False)
        self.split.addWidget(top)
        self.split.addWidget(details)
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 0)
        lay.addWidget(self.split, 1)

        # ------------------------------------------------------------ options
        opts = QFormLayout()
        self.format_combo = QComboBox()
        for fmt in self.ws.plugin.export_formats:
            self.format_combo.addItem(FORMAT_LABELS.get(fmt, fmt), fmt)
        opts.addRow("Format:", self.format_combo)
        self.zip_check = QCheckBox("Pack each package into a ZIP file")
        opts.addRow("", self.zip_check)
        dest_row = QHBoxLayout()
        self.dest_edit = QLineEdit(self._game_settings().get("export_dir", ""))
        self.dest_edit.setPlaceholderText("Choose a destination folder")
        self.browse_btn = QPushButton("Browse…")
        self.browse_btn.setAutoDefault(False)
        dest_row.addWidget(self.dest_edit, 1)
        dest_row.addWidget(self.browse_btn)
        opts.addRow("Destination:", dest_row)
        self.dest_label = QLabel()                      # destination inside the game / a mod folder
        self.dest_label.setWordWrap(True)
        self.dest_label.setTextFormat(Qt.TextFormat.PlainText)
        self.dest_label.hide()
        opts.addRow("", self.dest_label)
        lay.addLayout(opts)

        self.warning_label = BannerLabel(role="banner-warning")
        self.warning_label.setWordWrap(True)
        self.warning_label.setTextFormat(Qt.TextFormat.RichText)
        self.warning_label.hide()
        lay.addWidget(self.warning_label)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.hide()                            # shown once an export runs
        lay.addWidget(self.progress)
        self.result_view = QPlainTextEdit()
        self.result_view.setReadOnly(True)
        self.result_view.setMaximumHeight(110)
        self.result_view.setMinimumHeight(self.fontMetrics().lineSpacing() * 3)
        self.result_view.hide()                         # shown with the first message
        lay.addWidget(self.result_view)

        buttons = QHBoxLayout()
        self.open_btn = QPushButton(icon("folder"), "Open folder")
        self.open_btn.setEnabled(False)
        self.cancel_label = QLabel()
        self.cancel_label.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.cancel_label, "muted")
        self.cancel_label.hide()
        self.export_btn = QPushButton(icon("export", "primary"), "Export")
        set_role(self.export_btn, "primary")
        self.export_btn.setDefault(True)
        self.cancel_btn = QPushButton(icon("cancel"), "Cancel")
        self.cancel_btn.hide()
        self.close_btn = QPushButton("Close")
        for b in (self.open_btn, self.cancel_btn, self.close_btn):
            b.setAutoDefault(False)
        buttons.addWidget(self.open_btn)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_label)
        buttons.addWidget(self.export_btn)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.close_btn)
        lay.addLayout(buttons)

        self._fill(packages)
        if load_error:
            self.result_view.setPlainText(load_error)
            self.result_view.show()
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.currentCellChanged.connect(lambda *_: self._show_details())
        self.permission_combo.currentIndexChanged.connect(lambda *_: self._save_permission())
        self.permission_note.editingFinished.connect(self._save_permission)
        self.format_combo.currentIndexChanged.connect(lambda *_: self._update_state())
        self.dest_edit.textChanged.connect(lambda *_: self._update_state())
        self.all_btn.clicked.connect(lambda: self._check_all(True))
        self.none_btn.clicked.connect(lambda: self._check_all(False))
        self.browse_btn.clicked.connect(self._browse)
        self.export_btn.clicked.connect(self.start_export)
        self.open_btn.clicked.connect(self.open_folder)
        self.cancel_btn.clicked.connect(self.cancel_export)
        self.close_btn.clicked.connect(self.reject)
        if self.table.rowCount():
            self.table.setCurrentCell(0, COL_NAME)
        self._show_details()
        self._update_warning()
        self._update_state()
        # room for everything incl. a two-line warning: the splitter never squeezes the table
        need = lay.minimumSize().height() + (0 if self.warning_label.isVisible() else 4 * self.fontMetrics().lineSpacing() + 12)
        self.setMinimumHeight(max(560, need))

    # ------------------------------------------------------------- packages
    def _game_settings(self) -> dict:
        """Config entry of this game (game instances have their own; mod ids repeat across games)."""
        return self.ws.cfg.game(getattr(self.ws, "game_id", None) or self.ws.plugin.id)

    def _permissions(self) -> dict:
        return self._game_settings().setdefault("permissions", {})

    def _fill(self, packages: list[str] | None) -> None:
        wanted = {p.strip().lower() for p in packages or [] if isinstance(p, str)}
        self._loading = True
        rows = sorted(self.units, key=lambda m: self.mods[m].name.lower())
        self.table.setRowCount(len(rows))
        for r, mid in enumerate(rows):
            mod = self.mods[mid]
            c = self.ws.memory.counts(self.units[mid])
            total, done = sum(c.values()), c["translated"] + c["reviewed"]
            name = QTableWidgetItem(mod.name)
            name.setData(Qt.ItemDataRole.UserRole, mid)
            name.setFlags(name.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            checked = mid.lower() in wanted or mod.name.lower() in wanted
            name.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
            name.setToolTip(mod.path)
            self.table.setItem(r, COL_NAME, name)
            done_item = QTableWidgetItem(f"{done:,} / {total:,}")
            done_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(r, COL_DONE, done_item)
            raw_author = mod.author
            author = QTableWidgetItem(raw_author) if raw_author else _MutedItem("unknown")
            self.table.setItem(r, COL_AUTHOR, author)
            self.table.setItem(r, COL_PERMISSION, QTableWidgetItem(self._permission_label(mid)))
        self._loading = False

    def _hint(self, mid: str) -> dict:
        if mid not in self._hints:
            try:
                self._hints[mid] = self.ws.plugin.export_hints(self.mods[mid])
            except (OSError, ValueError):
                self._hints[mid] = {"author": self.mods[mid].author, "url": self.mods[mid].url,
                                    "license_files": [], "license_lines": []}
        return self._hints[mid]

    def _permission_label(self, mid: str) -> str:
        p = self._permissions().get(mid) or {}
        return dict(PERMISSIONS).get(p.get("status", "unknown"), "Unknown")

    def _row_of(self, mid: str) -> int:
        for r in range(self.table.rowCount()):
            if self.table.item(r, COL_NAME).data(Qt.ItemDataRole.UserRole) == mid:
                return r
        return -1

    def current_package(self) -> str | None:
        r = self.table.currentRow()
        item = self.table.item(r, COL_NAME) if r >= 0 else None
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def selected_packages(self) -> list[str]:
        out = []
        for r in range(self.table.rowCount()):
            item = self.table.item(r, COL_NAME)
            if item.checkState() == Qt.CheckState.Checked:
                out.append(item.data(Qt.ItemDataRole.UserRole))
        return out

    def set_checked(self, mid: str, checked: bool) -> None:
        r = self._row_of(mid)
        if r >= 0:
            self.table.item(r, COL_NAME).setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)

    def _check_all(self, checked: bool) -> None:
        self._loading = True
        try:
            state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            for r in range(self.table.rowCount()):
                self.table.item(r, COL_NAME).setCheckState(state)
        finally:
            self._loading = False
        self._update_warning()
        self._update_state()

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._loading or item.column() != COL_NAME:
            return
        self._update_warning()
        self._update_state()

    # -------------------------------------------------------------- details
    def _show_details(self) -> None:
        mid = self.current_package()
        enabled = mid is not None and not self.is_running()
        self.permission_combo.setEnabled(enabled)
        self.permission_note.setEnabled(enabled)
        self._loading = True
        try:
            if not enabled:
                for w in (self.author_label, self.link_label, self.license_label):
                    w.clear()
                self.permission_combo.setCurrentIndex(0)
                self.permission_note.clear()
                return
            h = self._hint(mid)
            self.author_label.setText(h.get("author") or "unknown")
            url = h.get("url") or ""
            self.link_label.setText(f'<a href="{html.escape(url, quote=True)}">{html.escape(url)}</a>'
                                    if url.startswith(("http://", "https://")) else html.escape(url or "none"))
            parts = []
            if h.get("license_files"):
                parts.append("Licence files: " + ", ".join(h["license_files"]))
            parts += [f"“{line}”" for line in h.get("license_lines") or []]
            self.license_label.setText("\n".join(parts) or "No licence file or permission note found in the "
                                                          "package – ask the author.")
            p = self._permissions().get(mid) or {}
            i = self.permission_combo.findData(p.get("status", "unknown"))
            self.permission_combo.setCurrentIndex(max(i, 0))
            self.permission_note.setText(p.get("note", ""))
        finally:
            self._loading = False

    def _save_permission(self) -> None:
        mid = self.current_package()
        if self._loading or mid is None:
            return
        status = self.permission_combo.currentData() or "unknown"
        note = self.permission_note.text().strip()
        perms = self._permissions()
        if perms.get(mid) == {"status": status, "note": note}:
            return
        perms[mid] = {"status": status, "note": note}
        self.ws.settings["permissions"] = perms
        try:
            self.ws.cfg.save()
        except OSError as e:
            self.result_view.appendPlainText(f"Could not save the permission note: {e}")
            self.result_view.show()
        r = self._row_of(mid)
        if r >= 0:
            self.table.item(r, COL_PERMISSION).setText(self._permission_label(mid))

    # -------------------------------------------------------------- warning
    def content_hits(self, mid: str) -> list[str]:
        """Heuristic hits for sexual content involving animals in the package's English texts."""
        if mid not in self._hits:
            # exported strings first, then the rest of the package (it is the package that is shared,
            # and its translation grows)
            exported = [e["source"] for e in done_entries(self.units[mid], self.ws.memory)]
            seen = set(exported)
            rest = [u.source for u in self.units[mid] if u.translatable and u.source not in seen]
            self._hits[mid] = animal_sex_hits(self.mods[mid].name, exported + rest)
        return self._hits[mid]

    def flagged_packages(self) -> list[str]:
        return [mid for mid in self.selected_packages() if self.content_hits(mid)]

    def _update_warning(self) -> None:
        flagged = self.flagged_packages()
        if not flagged:
            self.warning_label.hide()
            self.warning_label.clear()
            return
        names = ", ".join(f"<b>{html.escape(self.mods[m].name)}</b>" for m in flagged)
        self.warning_label.setText(
            f"<b>Warning:</b> {names} seem{'s' if len(flagged) == 1 else ''} to contain sexual content "
            "involving animals. Distributing such content is illegal in some countries (e.g. Germany: "
            "§ 184a StGB). Keyword heuristic, can be wrong – you decide (hover for the hits).")
        self.warning_label.setToolTip("\n\n".join(
            f"{self.mods[m].name}:\n" + "\n".join("  " + h for h in self.content_hits(m)) for m in flagged))
        self.warning_label.show()

    # --------------------------------------------------------------- export
    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Export destination", self.dest_edit.text() or os.path.expanduser("~"))
        if path:
            self.dest_edit.setText(path)

    def is_running(self) -> bool:
        return self.job is not None

    def active_jobs(self) -> list[Job]:
        return [self.job] if self.job is not None and self.job.is_running() else []

    def _update_state(self) -> None:
        running = self.is_running()
        fmt = self.format_combo.currentData()
        self.zip_check.setEnabled(not running and fmt != LOKINGUAL_FILE)
        dest = self.dest_edit.text().strip()
        level, msg = dest_problem(os.path.abspath(os.path.expanduser(dest)), self.ws.install, self.mods) \
            if dest else ("", "")
        self.dest_label.setText(msg)
        set_role(self.dest_label, "error" if level == "error" else ("warning" if level else None))
        self.dest_label.setVisible(bool(msg))
        ok = bool(self.selected_packages()) and bool(dest) and level != "error"
        self.export_btn.setEnabled(not running and ok and bool(self.units))
        has_pkg = self.current_package() is not None
        self.permission_combo.setEnabled(not running and has_pkg)
        self.permission_note.setEnabled(not running and has_pkg)
        for w in (self.table, self.format_combo, self.dest_edit, self.browse_btn, self.all_btn, self.none_btn):
            w.setEnabled(not running)
        self.close_btn.setVisible(not running)
        self.close_btn.setEnabled(not running)
        self.cancel_btn.setVisible(running)
        self.cancel_btn.setEnabled(running and not self._cancelling)
        if not running:
            self.cancel_label.hide()

    def start_export(self) -> None:
        packages = self.selected_packages()
        dest = os.path.abspath(os.path.expanduser(self.dest_edit.text().strip()))
        if self.is_running() or not packages or not self.dest_edit.text().strip():
            return
        fmt = self.format_combo.currentData()
        zip_ = self.zip_check.isChecked() and fmt != LOKINGUAL_FILE
        self._game_settings()["export_dir"] = dest
        try:
            self.ws.cfg.save()
        except OSError:
            pass
        ws, mods, units, lang = self.ws, self.mods, self.units, self.ws.lang

        def run(log, should_stop, progress):
            out = []
            for i, mid in enumerate(packages, 1):
                if should_stop():
                    log("Export cancelled.")
                    break
                out += ws.plugin.export(ws.install, units, mods, ws.memory, lang, [mid], fmt, dest, zip_, log)
                progress((i, len(packages)))
            return out

        self.paths = []
        self.open_btn.setEnabled(False)
        self.result_view.clear()
        lang_name = LANG_NAMES.get(lang, lang)
        self.result_view.appendPlainText(f"Exporting {len(packages)} package(s) ({lang_name}) to {dest} …")
        for mid in self.flagged_packages():
            self.result_view.appendPlainText(f"Note: {self.mods[mid].name} was flagged by the content warning.")
        self.progress.setRange(0, len(packages))
        self.progress.setValue(0)
        self.progress.show()
        self.result_view.show()
        self._dest = dest
        self._cancelling = False
        self._close_after_finish = False
        self.job = Job(run, self)
        self.job.log.connect(self.result_view.appendPlainText)
        self.job.progress.connect(lambda p: self.progress.setValue(p[0]))
        self.job.done.connect(self._on_done)
        self.job.failed.connect(self._on_failed)
        self.job.finished.connect(self._on_finished)
        self._update_state()
        self.job.start()

    def _on_done(self, paths: list) -> None:
        self.paths = list(paths or [])
        if self.paths:
            self.result_view.appendPlainText(f"\nDone – {len(self.paths)} item(s) written:")
            for p in self.paths:
                self.result_view.appendPlainText("  " + p)
        else:
            self.result_view.appendPlainText("\nNothing was written (no translated strings in the selection).")
        self.open_btn.setEnabled(bool(self.paths))
        self.exported.emit(self.paths)

    def cancel_export(self) -> None:
        if self.job is None:
            return
        self._cancelling = True
        self.job.cancel()
        self.cancel_btn.setEnabled(False)
        self.cancel_label.setText("Cancelling after the current package…")
        self.cancel_label.show()

    def _on_failed(self, message: str) -> None:
        self.result_view.appendPlainText(f"ERROR: {message}")

    def _on_finished(self) -> None:
        job, self.job = self.job, None
        self._cancelling = False
        if job is not None:
            job.wait(5000)
            job.deleteLater()
        self.progress.setValue(self.progress.maximum())
        self._update_state()
        if self._close_after_finish:
            self._close_after_finish = False
            self.reject()

    def open_folder(self) -> None:
        dest = getattr(self, "_dest", "") or self.dest_edit.text().strip()
        if dest and os.path.isdir(dest):
            QDesktopServices.openUrl(QUrl.fromLocalFile(dest))

    # -------------------------------------------------------------- closing
    def reject(self) -> None:
        if self.is_running():
            self._close_after_finish = True
            self.cancel_export()
            return
        super().reject()

    def closeEvent(self, event) -> None:
        if self.is_running():
            event.ignore()
            self._close_after_finish = True
            self.cancel_export()
            return
        super().closeEvent(event)
