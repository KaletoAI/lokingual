"""Dialog to add a game: choose its folder, the plugin is found automatically. The plugin can also be chosen
by hand, e.g. for games found in Steam (RimWorld) or when several plugins know a game.

Works on a config dict (the real config or the settings draft); the caller saves it.
"""
from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout)

from ..core.config import add_single_game, install_title, is_game_added, is_multi_instance, norm_path
from ..core.games import (FIND_DEPTH, Detection, add_detected, detect_games, explain_folder, find_game_installs,
                          known_game, probe_game)
from .theme import set_role

INSTALL_ROLE = Qt.ItemDataRole.UserRole          # (plugin, install)
AUTO = ""                                        # plugin combo: find the plugin automatically


class NewGameDialog(QDialog):
    """Choose a folder (and a plugin, if it should not be detected); OK adds the game or – when the folder
    holds several games – the checked ones of the list shown. ``added`` lists the new game ids."""

    def __init__(self, cfg: dict, plugins: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("New game")
        self.resize(640, 360)
        self.cfg = cfg
        self.plugins = dict(sorted(plugins.items(), key=lambda kv: (kv[1].name or kv[0]).casefold()))
        self.added: list[str] = []
        self._auto_install = None
        self._found_for: tuple[str, str] | None = None      # (plugin id or AUTO, normalised folder)
        self._detected: Detection | None = None             # what was found there
        lay = QVBoxLayout(self)
        intro = QLabel("Choose the folder of the game; Lokingual finds the matching plugin. If the folder holds "
                       "several games, you can pick which ones to add. Games from Steam such as RimWorld need no "
                       "folder: choose them under Plugin.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        form = QFormLayout()
        self._form = form
        self.detected_label = QLabel()
        self.detected_label.setWordWrap(True)
        self.detected_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detected_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("Folder of the game (or a folder with several games)")
        self.browse_button = QPushButton("Browse…")
        self.browse_button.clicked.connect(self.browse)
        row = QHBoxLayout()
        row.addWidget(self.folder_edit, 1)
        row.addWidget(self.browse_button)
        form.addRow("Folder:", row)
        self.plugin_combo = QComboBox()
        self.plugin_combo.addItem("Detect automatically", AUTO)
        for pid, p in self.plugins.items():
            self.plugin_combo.addItem(p.name or pid, pid)
        if self.plugins and not any(is_multi_instance(p) or not is_game_added(cfg, pid)
                                    for pid, p in self.plugins.items()):
            self.plugin_combo.setCurrentIndex(1)        # nothing can be added: that plugin says why
        form.addRow("Plugin:", self.plugin_combo)
        form.addRow("", self.detected_label)
        lay.addLayout(form)
        self.found_list = QListWidget()
        self.found_list.hide()
        lay.addWidget(self.found_list, 1)
        self.message_label = QLabel()
        self.message_label.setWordWrap(True)
        self.message_label.setTextFormat(Qt.TextFormat.PlainText)
        self.message_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.message_label)
        lay.addStretch(0)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText("Add")
        set_role(self.ok_button, "primary")
        self.buttons.accepted.connect(self.add)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self.folder_edit.textChanged.connect(self._input_changed)
        self.plugin_combo.currentIndexChanged.connect(self._on_plugin_changed)
        self._on_plugin_changed()

    # ------------------------------------------------------------------ helpers
    def plugin(self):
        """The plugin chosen by hand, or None (automatic)."""
        return self.plugins.get(self.plugin_combo.currentData())

    def show_message(self, text: str) -> None:
        self.message_label.setText(text)
        self.message_label.setVisible(bool(text))

    def _show_detected(self, text: str) -> None:
        self.detected_label.setText(text)
        self._form.setRowVisible(self.detected_label, bool(text))

    def _clear_found(self) -> None:
        self._found_for = self._detected = None
        self.found_list.clear()
        self.found_list.hide()

    def _input_changed(self, *_args) -> None:
        self._clear_found()
        plugin = self.plugin()
        if plugin is None:
            self._show_detected("")
        elif not is_multi_instance(plugin) and is_game_added(self.cfg, plugin.id):
            return
        self.show_message("")

    def _on_plugin_changed(self, *_args) -> None:
        self._clear_found()
        self._auto_install = None
        self._show_detected("")
        self.show_message("")
        if not self.plugins:
            for w in (self.plugin_combo, self.folder_edit, self.browse_button, self.ok_button):
                w.setEnabled(False)
            self.show_message("No game plugins are installed.")
            return
        plugin = self.plugin()
        already = plugin is not None and not is_multi_instance(plugin) and is_game_added(self.cfg, plugin.id)
        for w in (self.folder_edit, self.browse_button, self.ok_button):
            w.setEnabled(not already)
        if plugin is None or is_multi_instance(plugin):
            self.folder_edit.setPlaceholderText("Folder of the game (or a folder with several games)")
            return
        try:
            installs = plugin.detect({})
        except Exception as e:
            installs = []
            det_err = str(e)
        else:
            det_err = ""
        self._auto_install = installs[0] if installs else None
        self.folder_edit.setPlaceholderText("Folder of the game")
        if self._auto_install is not None:
            ver = f" ({self._auto_install.version})" if self._auto_install.version else ""
            self._show_detected(f"Found: {self._auto_install.path}{ver}")
            self.folder_edit.setPlaceholderText("Leave empty to use the detected folder, or choose another folder")
        elif det_err:
            self._show_detected(f"Automatic detection failed: {det_err}")
        else:
            self._show_detected("Not found automatically – choose the game folder above.")
        if already:
            self.show_message(f"{plugin.name} is already added. You can change its folder in Settings → Games.")

    def browse(self) -> None:
        start = self.folder_edit.text() or (self._auto_install.path if self._auto_install is not None else "")
        folder = QFileDialog.getExistingDirectory(self, "Select game folder", start)
        if folder:
            self.folder_edit.setText(folder)
            if self.plugin() is None:
                self.detect()                           # show at once what was found

    # ------------------------------------------------------------------ search
    def _search(self, plugin, folder: str) -> Detection:
        if plugin is None:
            return detect_games(self.plugins, folder)
        try:
            inst = probe_game(plugin, folder)
            installs = [inst] if inst is not None else find_game_installs(plugin, folder, FIND_DEPTH)
        except Exception as e:                          # a broken game folder must not break the dialog
            return Detection(notes=[f"Could not read {folder}: {e}"])
        return Detection([(plugin, i) for i in installs], [] if installs else explain_folder([plugin], folder))

    def detect(self) -> Detection | None:
        """Look for games in the chosen folder and show the result. None: there is no such folder."""
        raw = self.folder_edit.text().strip()
        if not raw:
            self.show_message("Choose a folder first.")
            return None
        folder = os.path.abspath(os.path.expanduser(raw))
        plugin = self.plugin()
        what = (plugin.id if plugin is not None else AUTO, norm_path(folder))
        if self._found_for == what and self._detected is not None:
            return self._detected
        if os.path.isfile(folder):                      # the game's executable
            folder = os.path.dirname(folder)
        if not os.path.isdir(folder):
            self.show_message(f"{folder} is not a folder.")
            return None
        self._clear_found()
        QGuiApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            found = self._search(plugin, folder)
        finally:
            QGuiApplication.restoreOverrideCursor()
        self._found_for, self._detected = what, found
        notes = " ".join(found.notes)
        if not found.games:
            name = f"{plugin.name} game" if plugin is not None else "supported game"
            depth = f" (searched up to {FIND_DEPTH} folder levels deep)" if plugin is None or is_multi_instance(plugin) else ""
            self.show_message(f"No {name} found in {folder}{depth}. Choose another folder. {notes}".strip())
        elif len(found.games) > 1:
            self._show_found(folder, found)
        else:
            (p, inst), = found.games
            if plugin is None:
                self._show_detected(f"Found: {install_title(inst)} – {p.name or p.id}")
            known = known_game(self.cfg, p, inst)
            self.show_message(f"{inst.path} is already added as '{known}'. Choose another folder." if known else notes)
        return found

    def _show_found(self, folder: str, found: Detection) -> None:
        new, paths = 0, set()
        twins = False
        for plugin, inst in found.games:
            known = known_game(self.cfg, plugin, inst)
            label = f"{install_title(inst)} – {plugin.name or plugin.id} – {inst.path}" + (
                f"  (already added as {known})" if known else "")
            item = QListWidgetItem(label)
            item.setData(INSTALL_ROLE, (plugin, inst))
            if known:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable & ~Qt.ItemFlag.ItemIsEnabled)
                item.setCheckState(Qt.CheckState.Unchecked)
            else:
                twin = inst.path in paths               # a second plugin for the same game
                twins = twins or twin
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Unchecked if twin else Qt.CheckState.Checked)
                new += 1
            paths.add(inst.path)
            self.found_list.addItem(item)
        self.found_list.show()
        if new:
            text = f"{len(paths)} games found in {folder}. Check the ones to add, then press Add." if len(paths) > 1 \
                else "Several plugins know this game. Check the one to use, then press Add."
            if twins and len(paths) > 1:
                text += " Some games are listed once per plugin that knows them."
        else:
            text = f"All games found in {folder} are already added."
        self.show_message(" ".join([text, *found.notes]))

    def checked_games(self) -> list:
        """The checked (plugin, install) pairs."""
        out = []
        for i in range(self.found_list.count()):
            item = self.found_list.item(i)
            if item.flags() & Qt.ItemFlag.ItemIsEnabled and item.checkState() == Qt.CheckState.Checked:
                out.append(item.data(INSTALL_ROLE))
        return out

    # ------------------------------------------------------------------ OK
    def add(self) -> bool:
        """Add the game(s); the dialog stays open (with a message) when there is nothing to add."""
        if not self.plugins:
            return False
        plugin = self.plugin()
        if plugin is not None and not is_multi_instance(plugin):
            if is_game_added(self.cfg, plugin.id):
                self.show_message(f"{plugin.name} is already added. You can change its folder in Settings → Games.")
                return False
            if not self.folder_edit.text().strip():
                if self._auto_install is None:
                    self.show_message(f"{plugin.name} was not found automatically. Choose the game folder.")
                    return False
                self.added = [add_single_game(self.cfg, plugin.id)]
                self.accept()
                return True
        listed = self._found_for
        found = self.detect()
        if found is None or not found.games:
            return False
        games = found.games
        if len(games) > 1:
            if listed != self._found_for:               # the list is new: let the user choose first
                return False
            games = self.checked_games()
            if not games:
                self.show_message("Nothing checked. Check the games to add, or press Cancel.")
                return False
        elif known_game(self.cfg, *games[0]):
            return False                                # detect() says so
        added, notes = add_detected(self.cfg, games)
        if not added:
            self.show_message(" ".join(notes) or "No new game added.")
            return False
        self.added = added
        self.accept()
        return True
