"""Dialog to add a game (auto-detected single-instance plugins such as RimWorld, or folder-based
multi-instance plugins such as RPG Maker MV/MZ).

Works on a config dict (the real config or the settings draft); the caller saves it.
"""
from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout)

from ..core.config import (add_single_game, find_game_by_path, install_title, is_game_added, is_multi_instance,
                           norm_path)
from ..core.games import FIND_DEPTH, add_installs, find_game_installs, probe_game
from .theme import set_role

INSTALL_ROLE = Qt.ItemDataRole.UserRole


class NewGameDialog(QDialog):
    """Choose a plugin (and a folder when needed); OK adds the game or – when the folder holds
    several games – the checked ones of the list shown. ``added`` lists the new game ids."""

    def __init__(self, cfg: dict, plugins: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("New game")
        self.resize(640, 360)
        self.cfg = cfg
        self.plugins = dict(sorted(plugins.items(), key=lambda kv: (kv[1].name or kv[0]).casefold()))
        self.added: list[str] = []
        self._auto_install = None
        self._found_for: tuple[str, str] | None = None      # (plugin id, normalised folder) of the list
        lay = QVBoxLayout(self)
        intro = QLabel("Choose a game plugin. Auto-detected games can be added right away; "
                       "if a folder holds several games, you can pick which ones to add.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        form = QFormLayout()
        self._form = form
        self.plugin_combo = QComboBox()
        for pid, p in self.plugins.items():
            self.plugin_combo.addItem(p.name or pid, pid)
        first_open = next((pid for pid, p in self.plugins.items()
                           if is_multi_instance(p) or not is_game_added(cfg, pid)), None)
        if first_open is not None:
            idx = self.plugin_combo.findData(first_open)
            if idx >= 0:
                self.plugin_combo.setCurrentIndex(idx)
        form.addRow("Plugin:", self.plugin_combo)
        self.detected_label = QLabel()
        self.detected_label.setWordWrap(True)
        self.detected_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detected_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow("", self.detected_label)
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("Folder of the game (or a folder with several games)")
        self.browse_button = QPushButton("Browse…")
        self.browse_button.clicked.connect(self.browse)
        row = QHBoxLayout()
        row.addWidget(self.folder_edit, 1)
        row.addWidget(self.browse_button)
        form.addRow("Folder:", row)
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
        return self.plugins.get(self.plugin_combo.currentData())

    def show_message(self, text: str) -> None:
        self.message_label.setText(text)
        self.message_label.setVisible(bool(text))

    def _clear_found(self) -> None:
        if self._found_for is not None:
            self._found_for = None
            self.found_list.clear()
            self.found_list.hide()

    def _input_changed(self, *_args) -> None:
        self._clear_found()
        plugin = self.plugin()
        if plugin is not None and not is_multi_instance(plugin) and is_game_added(self.cfg, plugin.id):
            return
        self.show_message("")

    def _on_plugin_changed(self, *_args) -> None:
        self._clear_found()
        self._auto_install = None
        plugin = self.plugin()
        if plugin is None:
            for w in (self.plugin_combo, self.folder_edit, self.browse_button, self.ok_button):
                w.setEnabled(False)
            self._form.setRowVisible(self.detected_label, False)
            self.show_message("No game plugins are installed.")
            return
        if is_multi_instance(plugin):
            self._form.setRowVisible(self.detected_label, False)
            self.folder_edit.setEnabled(True)
            self.browse_button.setEnabled(True)
            self.folder_edit.setPlaceholderText("Folder of the game (or a folder with several games)")
            self.ok_button.setEnabled(True)
            self.show_message("")
            return
        already = is_game_added(self.cfg, plugin.id)
        try:
            installs = plugin.detect({})
        except Exception as e:
            installs = []
            det_err = str(e)
        else:
            det_err = ""
        self._auto_install = installs[0] if installs else None
        if self._auto_install is not None:
            ver = f" ({self._auto_install.version})" if self._auto_install.version else ""
            self.detected_label.setText(f"Found: {self._auto_install.path}{ver}")
            self.folder_edit.setPlaceholderText("Leave empty to use the detected folder, or choose another folder")
        elif det_err:
            self.detected_label.setText(f"Automatic detection failed: {det_err}")
            self.folder_edit.setPlaceholderText("Folder of the game")
        else:
            self.detected_label.setText("Not found automatically – choose the game folder below.")
            self.folder_edit.setPlaceholderText("Folder of the game")
        self._form.setRowVisible(self.detected_label, True)
        self.folder_edit.blockSignals(True)
        self.folder_edit.clear()
        self.folder_edit.blockSignals(False)
        self.folder_edit.setEnabled(not already)
        self.browse_button.setEnabled(not already)
        self.ok_button.setEnabled(not already)
        if already:
            self.show_message(f"{plugin.name} is already added. You can change its folder in Settings → Games.")
        else:
            self.show_message("")

    def browse(self) -> None:
        start = self.folder_edit.text() or (self._auto_install.path if self._auto_install is not None else "")
        folder = QFileDialog.getExistingDirectory(self, "Select game folder", start)
        if folder:
            self.folder_edit.setText(folder)

    def _show_found(self, plugin, folder: str, installs) -> None:
        self.found_list.clear()
        new = 0
        for inst in installs:
            known = find_game_by_path(self.cfg, plugin.id, inst.path)
            label = f"{install_title(inst)} – {inst.path}" + (f"  (already added as {known})" if known else "")
            item = QListWidgetItem(label)
            item.setData(INSTALL_ROLE, inst)
            if known:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable & ~Qt.ItemFlag.ItemIsEnabled)
                item.setCheckState(Qt.CheckState.Unchecked)
            else:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked)
                new += 1
            self.found_list.addItem(item)
        self.found_list.show()
        self._found_for = (plugin.id, norm_path(folder))
        if new:
            self.show_message(f"{len(installs)} games found in {folder}. Check the ones to add, then press Add.")
        else:
            self.show_message(f"All games found in {folder} are already added.")

    def checked_installs(self) -> list:
        out = []
        for i in range(self.found_list.count()):
            item = self.found_list.item(i)
            if item.flags() & Qt.ItemFlag.ItemIsEnabled and item.checkState() == Qt.CheckState.Checked:
                out.append(item.data(INSTALL_ROLE))
        return out

    # ------------------------------------------------------------------ OK
    def add(self) -> bool:
        """Add the game(s); the dialog stays open (with a message) when there is nothing to add."""
        plugin = self.plugin()
        if plugin is None:
            return False
        if not is_multi_instance(plugin):
            return self._add_single(plugin)
        raw = self.folder_edit.text().strip()
        if not raw:
            self.show_message("Choose a folder first.")
            return False
        folder = os.path.abspath(os.path.expanduser(raw))
        if self._found_for == (plugin.id, norm_path(folder)) and self.found_list.count():
            chosen = self.checked_installs()
            if not chosen:
                self.show_message("Nothing checked. Check the games to add, or press Cancel.")
                return False
            return self._add(plugin, chosen)
        if not os.path.isdir(folder):
            self.show_message(f"{folder} is not a folder.")
            return False
        try:
            inst = probe_game(plugin, folder)
            installs = [inst] if inst is not None else find_game_installs(plugin, folder, FIND_DEPTH)
        except Exception as e:                          # a broken game folder must not break the dialog
            self.show_message(f"Could not read {folder}: {e}")
            return False
        if not installs:
            self.show_message(f"No {plugin.name} game found in {folder} "
                              f"(searched up to {FIND_DEPTH} folder levels deep). Choose another folder.")
            return False
        if inst is None and len(installs) > 1:
            self._show_found(plugin, folder, installs)
            return False
        known = find_game_by_path(self.cfg, plugin.id, installs[0].path)
        if known is not None:
            self.show_message(f"{installs[0].path} is already added as '{known}'. Choose another folder.")
            return False
        return self._add(plugin, installs)

    def _add_single(self, plugin) -> bool:
        if is_game_added(self.cfg, plugin.id):
            self.show_message(f"{plugin.name} is already added. You can change its folder in Settings → Games.")
            return False
        raw = self.folder_edit.text().strip()
        if raw:
            folder = os.path.abspath(os.path.expanduser(raw))
            if not os.path.isdir(folder):
                self.show_message(f"{folder} is not a folder.")
                return False
            try:
                inst = probe_game(plugin, folder)
            except Exception as e:
                self.show_message(f"Could not read {folder}: {e}")
                return False
            if inst is None:
                self.show_message(f"No {plugin.name} game found in {folder}. Choose another folder.")
                return False
            add_single_game(self.cfg, plugin.id, inst.path)
        else:
            if self._auto_install is None:
                self.show_message(f"{plugin.name} was not found automatically. Choose the game folder.")
                return False
            add_single_game(self.cfg, plugin.id)
        self.added = [plugin.id]
        self.accept()
        return True

    def _add(self, plugin, installs) -> bool:
        added, notes = add_installs(self.cfg, plugin, installs)
        if not added:
            self.show_message(" ".join(notes) or "No new game added.")
            return False
        self.added = added
        self.accept()
        return True
