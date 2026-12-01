"""Settings dialog: providers (+ API keys in the keyring), game folders, general options.

All config edits happen on a deep copy and are written back only on OK.
API keys are the exception: they go straight to the OS keyring when "Save key" is pressed.
"""
from __future__ import annotations

import copy
import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QMessageBox, QPushButton, QScrollArea, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from ..core import secrets as keystore
from ..core.config import Config
from ..plugins import load_plugins

BATCH_MIN, BATCH_MAX = 200, 20000
FORM_KEYS = ("url", "models", "price_per_1k")    # provider settings edited by the form; others are kept


class ProviderError(ValueError):
    """Invalid provider input (message is shown to the user)."""


def parse_provider(name: str, url: str, models: str, price: str) -> tuple[str, dict]:
    """Validate form input and return (name, provider settings). Raises ProviderError."""
    name, url = name.strip(), url.strip()
    if not name:
        raise ProviderError("The provider name must not be empty.")
    if not url.startswith(("http://", "https://")):
        raise ProviderError("The URL must start with http:// or https://.")
    model_list = [m.strip() for m in models.split(",") if m.strip()]
    data: dict = {"url": url}
    if model_list:                                  # optional: the Translate dialog lets the user type a model
        data["models"] = model_list
    price = price.strip().replace(",", ".")
    if price:
        try:
            value = float(price)
        except ValueError:
            raise ProviderError("The price must be a number (EUR per 1k tokens) or empty.") from None
        if value < 0:
            raise ProviderError("The price must not be negative.")
        data["price_per_1k"] = value
    return name, data


class ProvidersTab(QWidget):
    def __init__(self, draft: dict, parent=None):
        super().__init__(parent)
        self.draft = draft
        self.current: str | None = None          # name of the provider loaded into the form (None = new)
        self._build_ui()
        self._reload_list()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        self.list = QListWidget()
        self.list.currentTextChanged.connect(self._on_select)
        self.new_btn = QPushButton("New")
        self.remove_btn = QPushButton("Remove")
        self.new_btn.clicked.connect(self.on_new)
        self.remove_btn.clicked.connect(self.remove_provider)
        left = QVBoxLayout()
        left.addWidget(self.list)
        row = QHBoxLayout()
        row.addWidget(self.new_btn)
        row.addWidget(self.remove_btn)
        left.addLayout(row)

        right = QVBoxLayout()
        right.addWidget(self._provider_box())
        right.addWidget(self._key_box())
        right.addStretch(1)

        top = QHBoxLayout()
        top.addLayout(left, 1)
        top.addLayout(right, 2)
        default_row = QFormLayout()
        self.default_combo = QComboBox()
        self.default_combo.currentTextChanged.connect(self._on_default)
        default_row.addRow("Default provider:", self.default_combo)
        outer = QVBoxLayout(self)
        outer.addLayout(top)
        outer.addLayout(default_row)

    def _provider_box(self) -> QGroupBox:
        box = QGroupBox("Provider")
        form = QFormLayout(box)
        self.name_edit = QLineEdit()
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://api.example.com/v1")
        self.models_edit = QLineEdit()
        self.models_edit.setPlaceholderText("optional: primary-model, fallback-model, ...")
        self.price_edit = QLineEdit()
        self.price_edit.setPlaceholderText("optional, EUR per 1k input tokens")
        self.apply_btn = QPushButton("Apply provider")
        self.apply_btn.clicked.connect(self.apply_form)
        form.addRow("Name:", self.name_edit)
        form.addRow("URL:", self.url_edit)
        form.addRow("Models:", self.models_edit)
        form.addRow("Price per 1k tokens:", self.price_edit)
        form.addRow("", self.apply_btn)
        return box

    def _key_box(self) -> QGroupBox:
        box = QGroupBox("API key")
        lay = QVBoxLayout(box)
        note = QLabel("API keys are stored in the system keyring immediately when you press \"Save key\" "
                      "(not in the config file, and not undone by Cancel). "
                      f"Keyring backend: {keystore.backend_name()}")
        note.setWordWrap(True)
        self.key_status = QLabel()
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.setPlaceholderText("Enter a new API key")
        self.save_key_btn = QPushButton("Save key")
        self.remove_key_btn = QPushButton("Remove key")
        self.save_key_btn.clicked.connect(self.save_key)
        self.remove_key_btn.clicked.connect(self.remove_key)
        row = QHBoxLayout()
        row.addWidget(self.key_edit, 1)
        row.addWidget(self.save_key_btn)
        row.addWidget(self.remove_key_btn)
        lay.addWidget(note)
        lay.addWidget(self.key_status)
        lay.addLayout(row)
        return box

    # ------------------------------------------------------------ state
    @property
    def providers(self) -> dict:
        return self.draft.setdefault("providers", {})

    def _reload_list(self, select: str | None = None) -> None:
        self.list.blockSignals(True)
        self.list.clear()
        self.list.addItems(sorted(self.providers))
        self.list.blockSignals(False)
        self._reload_default()
        target = select if select in self.providers else (self.list.item(0).text() if self.list.count() else None)
        if target:
            self._set_list_row(target)
            self._load(target)
        else:
            self.new_provider()

    def _reload_default(self) -> None:
        self.default_combo.blockSignals(True)
        self.default_combo.clear()
        self.default_combo.addItems(sorted(self.providers))
        default = self.draft.get("default_provider", "")
        if default not in self.providers:
            default = next(iter(sorted(self.providers)), "")
            self.draft["default_provider"] = default
        self.default_combo.setCurrentText(default)
        self.default_combo.blockSignals(False)

    def _on_default(self, name: str) -> None:
        self.draft["default_provider"] = name

    def _set_list_row(self, name: str | None) -> None:
        """Select `name` in the list (None = no selection) without triggering _on_select."""
        self.list.blockSignals(True)
        names = [self.list.item(i).text() for i in range(self.list.count())]
        self.list.setCurrentRow(names.index(name) if name in names else -1)
        self.list.blockSignals(False)

    def _on_select(self, name: str) -> None:
        """List selection changed by the user."""
        if name not in self.providers or name == self.current:
            return
        if not self._resolve_unsaved(select=name):
            self._set_list_row(self.current)         # keep the form and the previous selection
            return
        self._set_list_row(name)
        self._load(name)

    def _load(self, name: str) -> None:
        self.current = name
        data = self.providers[name]
        self.name_edit.setText(name)
        self.url_edit.setText(data.get("url", ""))
        self.models_edit.setText(", ".join(data.get("models", [])))
        price = data.get("price_per_1k")
        self.price_edit.setText("" if price is None else str(price))
        self._update_key_state()

    def ask_unsaved(self) -> str:
        """Ask what to do with unapplied form edits: "apply", "discard" or "cancel"."""
        btn = QMessageBox.StandardButton
        answer = QMessageBox.question(
            self, "Unapplied changes",
            "The provider form has changes that were not applied yet.",
            btn.Apply | btn.Discard | btn.Cancel, btn.Apply)
        return {btn.Apply: "apply", btn.Discard: "discard"}.get(answer, "cancel")

    def _resolve_unsaved(self, select: str | None = None) -> bool:
        """Handle pending form edits before the form is replaced. False = stay on the current form."""
        if not self.form_dirty():
            return True
        choice = self.ask_unsaved()
        if choice == "apply":
            return self.apply_form(select=select)
        return choice == "discard"

    def _update_key_state(self) -> None:
        stored = self.current is not None
        has_key = stored and bool(keystore.get_key(self.current))
        if not stored:
            self.key_status.setText("Apply the provider first, then save its key.")
        else:
            self.key_status.setText("Key stored" if has_key else "No key")
        self.key_edit.clear()
        self.key_edit.setEnabled(stored)
        self.save_key_btn.setEnabled(stored)
        self.remove_key_btn.setEnabled(has_key)
        self.remove_btn.setEnabled(stored)

    def form_dirty(self) -> bool:
        """True if the form holds input that differs from the stored provider."""
        fields = (self.name_edit, self.url_edit, self.models_edit, self.price_edit)
        if self.current is None:
            return any(f.text().strip() for f in fields)
        try:
            name, data = parse_provider(*(f.text() for f in fields))
        except ProviderError:
            return True
        stored = {k: v for k, v in self.providers[self.current].items() if k in FORM_KEYS and v not in (None, [])}
        return name != self.current or data != stored

    # ------------------------------------------------------------ actions
    def on_new(self) -> None:
        """"New" button: keep unapplied edits unless the user applies or discards them."""
        if self._resolve_unsaved():
            self.new_provider()

    def new_provider(self) -> None:
        self.current = None
        self._set_list_row(None)
        for f in (self.name_edit, self.url_edit, self.models_edit, self.price_edit):
            f.clear()
        self.name_edit.setFocus()
        self._update_key_state()

    def apply_form(self, select: str | None = None) -> bool:
        """Validate the form and store it in the draft. Returns False (and warns) if invalid.

        `select`: provider to show afterwards (default: the applied one)."""
        try:
            name, data = parse_provider(self.name_edit.text(), self.url_edit.text(),
                                        self.models_edit.text(), self.price_edit.text())
            if name != self.current and name in self.providers:
                raise ProviderError(f"A provider named \"{name}\" already exists.")
        except ProviderError as e:
            QMessageBox.warning(self, "Invalid provider", str(e))
            return False
        old = self.current
        extra = {}
        if old is not None:
            extra = {k: v for k, v in self.providers[old].items() if k not in FORM_KEYS}
        if old is not None and old != name:
            self.providers.pop(old)
            if self.draft.get("default_provider") == old:
                self.draft["default_provider"] = name
        self.providers[name] = {**extra, **data}
        if old is not None and old != name:
            self._offer_key_move(old, name)
        self._reload_list(select=select or name)
        return True

    def _offer_key_move(self, old: str, new: str) -> None:
        """After a rename: offer to move the API key stored under the old name."""
        if os.environ.get(keystore._env_name(old)):  # key comes from the environment, not the keyring
            return
        key = keystore.get_key(old)
        if not key:
            return
        answer = QMessageBox.question(
            self, "Move API key",
            f"Move the API key of \"{old}\" to \"{new}\" in the keyring now?\n"
            "(This happens immediately and is not undone by Cancel.)")
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            keystore.set_key(new, key)
            keystore.delete_key(old)
        except Exception as e:                      # SecretsError or an unexpected keyring failure
            self._key_error(e)

    def remove_provider(self) -> None:
        name = self.current
        if name is None:
            return
        self.providers.pop(name, None)
        if keystore.get_key(name):
            answer = QMessageBox.question(
                self, "Remove provider",
                f"Also delete the API key of \"{name}\" from the keyring now?\n"
                "(This happens immediately and is not undone by Cancel.)")
            if answer == QMessageBox.StandardButton.Yes:
                try:
                    keystore.delete_key(name)
                except Exception as e:
                    self._key_error(e)
        self.current = None
        self._reload_list()

    def _key_error(self, e: Exception) -> None:
        msg = str(e) if isinstance(e, keystore.SecretsError) else f"Keyring error: {e}"
        QMessageBox.warning(self, "API key", msg)

    def save_key(self) -> None:
        key = self.key_edit.text().strip()
        if self.current is None or not key:
            return
        try:
            keystore.set_key(self.current, key)
        except Exception as e:                      # SecretsError (keyring unavailable) or unexpected
            self._key_error(e)
            return                                  # keep the typed key so the user can retry
        self._update_key_state()

    def remove_key(self) -> None:
        if self.current is not None:
            try:
                keystore.delete_key(self.current)
            except Exception as e:
                self._key_error(e)
        self._update_key_state()                    # status reflects what is actually stored


class GamesTab(QWidget):
    def __init__(self, draft: dict, plugins: dict, parent=None):
        super().__init__(parent)
        self.draft = draft
        self.path_edits: dict[str, QLineEdit] = {}
        inner = QWidget()
        lay = QVBoxLayout(inner)
        for pid, plugin in sorted(plugins.items(), key=lambda kv: kv[1].name):
            lay.addWidget(self._game_box(pid, plugin))
        lay.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        outer = QVBoxLayout(self)
        outer.addWidget(scroll)

    def _game_box(self, pid: str, plugin) -> QGroupBox:
        box = QGroupBox(plugin.name or pid)
        form = QFormLayout(box)
        detected = QLabel(self._detected(plugin))
        detected.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        detected.setWordWrap(True)
        edit = QLineEdit(self.draft.get("games", {}).get(pid, {}).get("game_path", ""))
        edit.setPlaceholderText("empty = detect automatically")
        browse = QPushButton("Browse...")
        browse.clicked.connect(lambda _=False, p=pid: self.browse(p))
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        row.addWidget(browse)
        form.addRow("Detected:", detected)
        form.addRow("Game folder:", row)
        self.path_edits[pid] = edit
        return box

    def _detected(self, plugin) -> str:
        settings = dict(self.draft.get("games", {}).get(plugin.id, {}))
        settings.pop("game_path", None)
        try:
            installs = plugin.detect(settings)
        except Exception as e:                      # detection must never break the dialog
            return f"Detection failed: {e}"
        if not installs:
            return "Not found"
        first = installs[0]
        return f"{first.path} ({first.version})" if first.version else first.path

    def browse(self, pid: str) -> None:
        edit = self.path_edits[pid]
        folder = QFileDialog.getExistingDirectory(self, "Select game folder", edit.text())
        if folder:
            edit.setText(folder)

    def write_back(self) -> None:
        games = self.draft.setdefault("games", {})
        for pid, edit in self.path_edits.items():
            path = edit.text().strip()
            settings = games.setdefault(pid, {})
            if path:
                settings["game_path"] = path
            else:
                settings.pop("game_path", None)


class GeneralTab(QWidget):
    def __init__(self, draft: dict, plugins: dict, parent=None):
        super().__init__(parent)
        self.draft = draft
        self.lang_combo = QComboBox()
        for code, name in sorted(self._languages(plugins).items()):
            self.lang_combo.addItem(f"{code} – {name}" if name else code, code)
        current = draft.get("target_language", "")
        if current and self.lang_combo.findData(current) < 0:
            self.lang_combo.addItem(current, current)
        self.lang_combo.setCurrentIndex(max(0, self.lang_combo.findData(current)))
        self.batch_spin = QSpinBox()
        self.batch_spin.setRange(BATCH_MIN, BATCH_MAX)
        self.batch_spin.setSingleStep(100)
        self.batch_spin.setSuffix(" tokens")
        self.batch_spin.setValue(int(draft.get("batch_tokens", 2000)))
        form = QFormLayout(self)
        form.addRow("Target language:", self.lang_combo)
        form.addRow("Batch size:", self.batch_spin)

    @staticmethod
    def _languages(plugins: dict) -> dict[str, str]:
        langs: dict[str, str] = {}
        for plugin in plugins.values():
            for code, name in plugin.languages.items():
                langs.setdefault(code, name)
        return langs

    def write_back(self) -> None:
        code = self.lang_combo.currentData()
        if code:
            self.draft["target_language"] = code
        self.draft["batch_tokens"] = self.batch_spin.value()


class SettingsDialog(QDialog):
    def __init__(self, cfg: Config, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(720, 480)
        self.cfg = cfg
        self.draft = copy.deepcopy(dict(cfg))
        plugins = load_plugins()
        self.providers_tab = ProvidersTab(self.draft)
        self.games_tab = GamesTab(self.draft, plugins)
        self.general_tab = GeneralTab(self.draft, plugins)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.providers_tab, "Providers")
        self.tabs.addTab(self.games_tab, "Games")
        self.tabs.addTab(self.general_tab, "General")
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(self.tabs)
        lay.addWidget(buttons)

    def accept(self) -> None:
        if self.providers_tab.form_dirty() and not self.providers_tab.apply_form():
            self.tabs.setCurrentWidget(self.providers_tab)
            return
        self.games_tab.write_back()
        self.general_tab.write_back()
        self.cfg.clear()
        self.cfg.update(copy.deepcopy(self.draft))
        self.cfg.save()
        super().accept()
