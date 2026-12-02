"""Dialog to add game instances of a plugin that serves several games (e.g. RPG Maker MV/MZ).

Works on a config dict (the real config or the settings draft); the caller saves it.
"""
from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout)

from ..core.config import find_game_by_path, install_title, is_multi_instance, norm_path
from ..core.games import FIND_DEPTH, add_installs, find_game_installs, probe_game

INSTALL_ROLE = Qt.ItemDataRole.UserRole


class NewGameDialog(QDialog):
    """Choose a plugin and a folder; OK adds the game in that folder or – when the folder holds
    several games – the checked ones of the list shown. ``added`` lists the new game ids."""

    def __init__(self, cfg: dict, plugins: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("New game")
        self.resize(640, 360)
        self.cfg = cfg
        self.plugins = {pid: p for pid, p in sorted(plugins.items(), key=lambda kv: kv[1].name)
                        if is_multi_instance(p)}
        self.added: list[str] = []
        self._found_for: tuple[str, str] | None = None      # (plugin id, normalised folder) of the list
        lay = QVBoxLayout(self)
        intro = QLabel("Add a game folder. If the folder holds several games, you can pick which ones to add.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        form = QFormLayout()
        self.plugin_combo = QComboBox()
        for pid, p in self.plugins.items():
            self.plugin_combo.addItem(p.name or pid, pid)
        form.addRow("Plugin:", self.plugin_combo)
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
        self.buttons.accepted.connect(self.add)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self.folder_edit.textChanged.connect(self._input_changed)
        self.plugin_combo.currentIndexChanged.connect(self._input_changed)
        if not self.plugins:
            for w in (self.plugin_combo, self.folder_edit, self.browse_button, self.ok_button):
                w.setEnabled(False)
            self.show_message("No installed plugin handles several games, so there is nothing to add here. "
                              "Games such as RimWorld are always listed; set their folder in Settings → Games.")
        else:
            self.show_message("")

    # ------------------------------------------------------------------ helpers
    def plugin(self):
        return self.plugins.get(self.plugin_combo.currentData())

    def show_message(self, text: str) -> None:
        self.message_label.setText(text)
        self.message_label.setVisible(bool(text))

    def _input_changed(self, *_args) -> None:
        if self._found_for is not None:
            self._found_for = None
            self.found_list.clear()
            self.found_list.hide()
        self.show_message("")

    def browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select game folder", self.folder_edit.text())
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

    def _add(self, plugin, installs) -> bool:
        added, notes = add_installs(self.cfg, plugin, installs)
        if not added:
            self.show_message(" ".join(notes) or "No new game added.")
            return False
        self.added = added
        self.accept()
        return True
