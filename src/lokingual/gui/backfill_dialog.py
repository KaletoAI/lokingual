"""Tools > "Assign model to translations without model…": record a provider's model on old entries.

Translations made before Lokingual recorded the model (model "" or "legacy") get the model of the
chosen provider. Reviewed translations are never changed. Nothing happens without the click on
"Assign".
"""
from __future__ import annotations

import html

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QMessageBox, QPushButton,
                               QVBoxLayout, QWidget)

from ..core.workspace import Workspace, WorkspaceError
from .icons import icon
from .theme import set_role
from .util import SAVE_ERRORS, provider_label


class BackfillDialog(QDialog):
    def __init__(self, workspace: Workspace, count: int, parent: QWidget | None = None):
        super().__init__(parent)
        self.ws, self.count = workspace, count
        self.assigned = 0
        self.setWindowTitle("Assign model to translations without model")
        lay = QVBoxLayout(self)
        intro = QLabel(f"<b>{count:,}</b> translation{'s' if count != 1 else ''} in the translation memory of "
                       f"{html.escape(workspace.plugin.name)} {'have' if count != 1 else 'has'} no recorded model "
                       "(made before Lokingual stored the model).<br><br>"
                       "Assign the model of this provider to them? Reviewed translations are not changed; "
                       "the entries are marked as \"backfilled\".")
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.TextFormat.RichText)          # the plugin name is html-escaped
        lay.addWidget(intro)
        form = QFormLayout()
        self.provider_combo = QComboBox()
        self.provider_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.provider_combo.setMinimumContentsLength(30)
        providers = workspace.cfg.get("providers") or {}
        for name in providers:
            try:
                info = workspace.provider_info(name)
            except WorkspaceError:
                continue
            if info.model:
                self.provider_combo.addItem(provider_label(info), name)
        default = workspace.cfg.get("default_provider")
        index = self.provider_combo.findData(default)
        if index >= 0:
            self.provider_combo.setCurrentIndex(index)
        form.addRow("Provider:", self.provider_combo)
        lay.addLayout(form)
        self.buttons = QDialogButtonBox()
        self.assign_btn = QPushButton(f"Assign to {count:,} translation{'s' if count != 1 else ''}")
        set_role(self.assign_btn, "primary")
        self.assign_btn.setAutoDefault(False)
        self.buttons.addButton(self.assign_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        cancel = self.buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        cancel.setIcon(icon("cancel"))
        cancel.setAutoDefault(False)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        if self.provider_combo.count() == 0:
            self.assign_btn.setEnabled(False)
            note = QLabel("No provider with a model is configured – add one in Settings first.")
            note.setWordWrap(True)
            lay.insertWidget(2, note)

    def provider(self) -> str:
        return self.provider_combo.currentData() or ""

    def accept(self) -> None:
        provider = self.provider()
        if not provider:
            return
        try:
            self.assigned = self.ws.backfill_model(provider)
        except (WorkspaceError, *SAVE_ERRORS) as e:
            QMessageBox.warning(self, "Assign model", f"Could not assign the model.\n\n{e}")
            return
        super().accept()
