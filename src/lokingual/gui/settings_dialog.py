"""Settings dialog: providers (+ API keys in the keyring), game folders, general options.

All config edits happen on a deep copy and are written back only on OK.
API keys are the exception: they go straight to the OS keyring when "Save key" is pressed.
"""
from __future__ import annotations

import copy
import os

from PySide6.QtCore import QLocale, Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSpinBox,
    QTabWidget, QVBoxLayout, QWidget,
)

from ..core import secrets as keystore
from ..core.config import Config
from ..plugins import load_plugins
from ..core.llm import ModelInfo
from .model_picker import INFO_ROLE, InfoDelegate, SearchableCombo, chat_models, fetch_models, info_price
from .util import clean_price, format_price

BATCH_MIN, BATCH_MAX = 200, 20000
PRICE_MAX = 1000.0                                  # USD per 1M tokens
FORM_KEYS = ("url", "models", "prices", "context")  # provider settings edited by the form; others are kept
OBSOLETE_KEYS = ("price_per_1k",)                   # old settings, dropped when a provider is saved


class ProviderError(ValueError):
    """Invalid provider input (message is shown to the user)."""


def _model_prices(models: list[str], prices: object) -> dict:
    """Valid {"in", "out"} prices (USD per 1M tokens) of the listed models."""
    if not isinstance(prices, dict):
        return {}
    out = {}
    for m in models:
        p = clean_price(prices.get(m))
        if p is not None:
            out[m] = p
    return out


def _model_context(models: list[str], context: object) -> dict:
    if not isinstance(context, dict):
        return {}
    return {m: int(context[m]) for m in models
            if isinstance(context.get(m), int) and not isinstance(context.get(m), bool) and context[m] > 0}


def form_part(data: dict) -> dict:
    """The form-edited part of stored provider settings, normalised like parse_provider's result."""
    models = data.get("models")
    models = [m for m in models if isinstance(m, str)] if isinstance(models, list) else []
    out: dict = {"url": data.get("url", "")}
    if models:
        out["models"] = models
    prices, context = _model_prices(models, data.get("prices")), _model_context(models, data.get("context"))
    if prices:
        out["prices"] = prices
    if context:
        out["context"] = context
    return out


def parse_provider(name: str, url: str, models: str | list[str], prices: dict | None = None,
                   context: dict | None = None) -> tuple[str, dict]:
    """Validate form input and return (name, provider settings). Raises ProviderError.

    `models`: list of model names (first = primary) or a comma-separated string.
    `prices`: {model: {"in": float, "out": float}} in USD per 1M tokens; kept for the listed models only.
    `context`: {model: context length}; kept for the listed models only."""
    name, url = name.strip(), url.strip()
    if not name:
        raise ProviderError("The provider name must not be empty.")
    if not url.startswith(("http://", "https://")):
        raise ProviderError("The URL must start with http:// or https://.")
    if isinstance(models, str):
        models = models.split(",")
    model_list = list(dict.fromkeys(m.strip() for m in models if m.strip()))
    data: dict = {"url": url}
    if model_list:                                  # optional: the Translate dialog lets the user type a model
        data["models"] = model_list
    model_prices = _model_prices(model_list, prices)
    if model_prices:
        data["prices"] = model_prices
    model_context = _model_context(model_list, context)
    if model_context:
        data["context"] = model_context
    return name, data


class ProvidersTab(QWidget):
    def __init__(self, draft: dict, parent=None):
        super().__init__(parent)
        self.draft = draft
        self.current: str | None = None          # name of the provider loaded into the form (None = new)
        self._loaded_models: dict[str, list[ModelInfo]] = {}   # server URL -> chat models from /models
        self._form_prices: dict[str, dict] = {}     # model -> {"in", "out"} USD per 1M (form state)
        self._form_context: dict[str, int] = {}     # model -> context length (form state)
        self._fetch_job = None
        self._fetch_url = ""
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
        self.apply_btn = QPushButton("Apply provider")
        self.apply_btn.clicked.connect(self.apply_form)
        form.addRow("Name:", self.name_edit)
        form.addRow("URL:", self.url_edit)
        form.addRow("Models:", self._models_widget())
        form.addRow("Model price:", self._price_widget())
        form.addRow("", self.apply_btn)
        return box

    def _models_widget(self) -> QWidget:
        """Searchable picker (models loaded from the server or typed freely) + ordered list of chosen models."""
        self.model_picker = SearchableCombo()
        self.model_picker.lineEdit().setPlaceholderText("Search, or type a model name")
        self.model_picker.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.model_picker.entered.connect(self.add_model)
        self.model_picker.picked.connect(self.add_model)
        self.load_models_btn = QPushButton("Load models")
        self.load_models_btn.setToolTip("Fetch the model list from the server (uses the URL above and the API key)")
        self.load_models_btn.clicked.connect(self.load_models)
        self.add_model_btn = QPushButton("Add")
        self.add_model_btn.clicked.connect(lambda: self.add_model(self.model_picker.currentText()))
        self.models_list = QListWidget()
        self.models_list.setItemDelegate(InfoDelegate(self.models_list))
        self.models_list.currentRowChanged.connect(lambda _r: self._show_price())
        self.models_list.setMaximumHeight(110)
        self.models_list.setToolTip("The first model is the default primary model; the others are offered "
                                    "as fallbacks in the Translate dialog.")
        self.remove_model_btn = QPushButton("Remove")
        self.model_up_btn = QPushButton("Up")
        self.model_down_btn = QPushButton("Down")
        self.remove_model_btn.clicked.connect(self.remove_model)
        self.model_up_btn.clicked.connect(lambda: self.move_model(-1))
        self.model_down_btn.clicked.connect(lambda: self.move_model(1))
        self.models_status = QLabel()
        self.url_edit.textChanged.connect(lambda _t: self._refresh_picker())
        self.models_status.setWordWrap(True)

        pick_row = QHBoxLayout()
        pick_row.addWidget(self.model_picker, 1)
        pick_row.addWidget(self.add_model_btn)
        status_row = QHBoxLayout()
        status_row.addWidget(self.models_status, 1)
        status_row.addWidget(self.load_models_btn)
        buttons = QVBoxLayout()
        for b in (self.remove_model_btn, self.model_up_btn, self.model_down_btn):
            buttons.addWidget(b)
        buttons.addStretch(1)
        list_row = QHBoxLayout()
        list_row.addWidget(self.models_list, 1)
        list_row.addLayout(buttons)
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(status_row)
        lay.addLayout(pick_row)
        lay.addLayout(list_row)
        return box

    def _price_widget(self) -> QWidget:
        """In/Out price (USD per 1M tokens) of the model selected in the models list."""
        def spin() -> QDoubleSpinBox:
            box = QDoubleSpinBox()
            box.setRange(0.0, PRICE_MAX)
            box.setDecimals(4)
            box.setPrefix("$")
            locale = QLocale(QLocale.Language.English, QLocale.Country.UnitedStates)   # English UI: "0.80"
            locale.setNumberOptions(QLocale.NumberOption.OmitGroupSeparator)
            box.setLocale(locale)
            box.setSingleStep(0.1)
            box.valueChanged.connect(lambda _v: self._price_edited())
            return box
        self.price_in_spin, self.price_out_spin = spin(), spin()
        self.price_in_spin.setToolTip("Input (prompt) price of the selected model, USD per 1 million tokens")
        self.price_out_spin.setToolTip("Output (completion) price of the selected model, USD per 1 million tokens")
        self.price_clear_btn = QPushButton("Unknown")
        self.price_clear_btn.setToolTip("Forget the price of the selected model (no cost estimate)")
        self.price_clear_btn.clicked.connect(self.clear_price)
        self.price_status = QLabel()
        row = QHBoxLayout()
        row.addWidget(QLabel("In"))
        row.addWidget(self.price_in_spin)
        row.addWidget(QLabel("Out"))
        row.addWidget(self.price_out_spin)
        row.addWidget(QLabel("per 1M tokens, USD"))
        row.addWidget(self.price_clear_btn)
        row.addStretch(1)
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(row)
        lay.addWidget(self.price_status)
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
        stored = form_part(data)
        self._form_prices = copy.deepcopy(stored.get("prices", {}))
        self._form_context = dict(stored.get("context", {}))
        self.set_form_models(stored.get("models", []))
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
            self.key_status.setText("New provider: the typed key is used by \"Load models\"; "
                                    "\"Save key\" applies the provider and stores the key.")
        else:
            self.key_status.setText("Key stored" if has_key else "No key")
        self.key_edit.clear()
        self.key_edit.setEnabled(True)              # also for a new provider (Load models needs the key)
        self.save_key_btn.setEnabled(True)
        self.remove_key_btn.setEnabled(has_key)
        self.remove_btn.setEnabled(stored)

    def form_dirty(self) -> bool:
        """True if the form holds input that differs from the stored provider."""
        if self.current is None:
            fields = (self.name_edit, self.url_edit)
            return any(f.text().strip() for f in fields) or bool(self.form_models())
        try:
            name, data = self._parse_form()
        except ProviderError:
            return True
        return name != self.current or data != form_part(self.providers[self.current])

    def _parse_form(self) -> tuple[str, dict]:
        return parse_provider(self.name_edit.text(), self.url_edit.text(), self.form_models(),
                              self._form_prices, self._form_context)

    # ------------------------------------------------------------ models
    def form_models(self) -> list[str]:
        """Models chosen in the form, in order (first = primary)."""
        return [self.models_list.item(i).text() for i in range(self.models_list.count())]

    def set_form_models(self, models: list[str]) -> None:
        self.models_list.clear()
        for m in models:
            self._append_model(m)
        if models:
            self.models_list.setCurrentRow(0)       # its price is shown in the editors
        self._refresh_picker(text="")
        self._show_price()

    def _append_model(self, name: str) -> None:
        item = QListWidgetItem(name)
        self.models_list.addItem(item)
        self._label_item(item)

    def _label_item(self, item: QListWidgetItem) -> None:
        label = format_price(self._form_prices.get(item.text()))
        item.setData(INFO_ROLE, label)
        item.setToolTip(f"{item.text()}: {label}")

    def model_entry(self, row: int) -> str:
        """Text shown for a selected model (name + price)."""
        item = self.models_list.item(row)
        return f"{item.text()}  —  {item.data(INFO_ROLE)}"

    def _loaded_for_url(self) -> list[ModelInfo] | None:
        return self._loaded_models.get(self.url_edit.text().strip().rstrip("/"))

    def _loaded_info(self, name: str) -> ModelInfo | None:
        return next((i for i in self._loaded_for_url() or [] if i.id == name), None)

    def _refresh_picker(self, text: str | None = None) -> None:
        """Offer the models loaded from the server for the form's URL (else the chosen ones) in the picker."""
        loaded = self._loaded_for_url()
        if loaded is not None:
            self.model_picker.set_models([i.id for i in loaded], text,
                                         {i.id: format_price(info_price(i)) for i in loaded})
            self.models_status.setText(f"{len(loaded)} chat models available on the server – type to search.")
        else:
            models = sorted(self.form_models(), key=str.lower)
            self.model_picker.set_models(models, text, {m: format_price(self._form_prices.get(m)) for m in models})
            self.models_status.setText("Type a model name, or press \"Load models\" to pick from the server.")

    def add_model(self, name: str) -> None:
        name = (name or "").strip()
        if not name:
            return
        if name not in self.form_models():
            self._take_loaded_info(name)
            self._append_model(name)
        self.models_list.setCurrentRow(self.form_models().index(name))
        self.model_picker.setCurrentText("")

    def _take_loaded_info(self, name: str) -> bool:
        """Copy the server's price/context of `name` into the form unless a price is already set.
        Returns True if something changed."""
        info = self._loaded_info(name)
        if info is None:
            return False
        changed = False
        price = info_price(info)
        if price is not None and name not in self._form_prices:
            self._form_prices[name] = price
            changed = True
        if info.context_length and self._form_context.get(name) != info.context_length:
            self._form_context[name] = info.context_length
            changed = True
        return changed

    # ------------------------------------------------------------ prices
    def selected_model(self) -> str | None:
        item = self.models_list.currentItem()
        return item.text() if item is not None else None

    def _show_price(self) -> None:
        """Put the selected model's price into the In/Out editors."""
        model = self.selected_model()
        price = self._form_prices.get(model) if model else None
        for spin, key in ((self.price_in_spin, "in"), (self.price_out_spin, "out")):
            spin.blockSignals(True)
            spin.setValue(min(price[key], PRICE_MAX) if price else 0.0)
            spin.setEnabled(model is not None)
            spin.blockSignals(False)
        self.price_clear_btn.setEnabled(price is not None)
        if model is None:
            self.price_status.setText("Select a model to edit its price.")
        else:
            self.price_status.setText(f"{model}: {format_price(price)}")

    def _price_edited(self) -> None:
        model = self.selected_model()
        if model is None:
            return
        self.set_price(model, self.price_in_spin.value(), self.price_out_spin.value())

    def set_price(self, model: str, price_in: float, price_out: float) -> None:
        """Manually set a model's price (USD per 1M tokens); overrides the price loaded from the server."""
        self._form_prices[model] = {"in": float(price_in), "out": float(price_out)}
        self._refresh_labels()

    def clear_price(self) -> None:
        model = self.selected_model()
        if model is not None:
            self._form_prices.pop(model, None)
            self._refresh_labels()
            self._show_price()

    def form_prices(self) -> dict:
        """Prices of the chosen models as the form would store them."""
        return _model_prices(self.form_models(), self._form_prices)

    def _refresh_labels(self) -> None:
        for i in range(self.models_list.count()):
            self._label_item(self.models_list.item(i))
        model = self.selected_model()
        price = self._form_prices.get(model) if model else None
        self.price_clear_btn.setEnabled(price is not None)
        if model is not None:
            self.price_status.setText(f"{model}: {format_price(price)}")

    def remove_model(self) -> None:
        row = self.models_list.currentRow()
        if row >= 0:
            self.models_list.takeItem(row)

    def move_model(self, delta: int) -> None:
        row = self.models_list.currentRow()
        new = row + delta
        if row < 0 or not 0 <= new < self.models_list.count():
            return
        item = self.models_list.takeItem(row)
        self.models_list.insertItem(new, item)
        self.models_list.setCurrentRow(new)

    def _fetch_key(self) -> str:
        """Key for loading models: the typed (unsaved) key, else the stored one."""
        typed = self.key_edit.text().strip()
        if typed:
            return typed
        return keystore.get_key(self.current) if self.current is not None else ""

    def load_models(self) -> None:
        """Fetch the model list from the server in the background."""
        if self._fetch_job is not None:
            return
        url = self.url_edit.text().strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            QMessageBox.warning(self, "Load models", "Enter the provider URL (http:// or https://) first.")
            return
        try:
            key = self._fetch_key()
        except Exception as e:                      # keyring failure: try without a key
            key = ""
            self.models_status.setText(f"Keyring error ({e}) – trying without a key.")
        self.load_models_btn.setEnabled(False)
        self.load_models_btn.setText("Loading…")
        self.setCursor(Qt.CursorShape.BusyCursor)
        self._fetch_url = url
        self._fetch_job = fetch_models(url, key, self._on_models_loaded, self._on_models_failed,
                                       self._on_fetch_finished)

    def is_loading_models(self) -> bool:
        return self._fetch_job is not None

    def _on_models_loaded(self, models: object) -> None:
        url = self._fetch_url
        models = chat_models(models)
        self._loaded_models[url] = models
        if self.url_edit.text().strip().rstrip("/") != url:     # form changed meanwhile: keep for later
            return
        if any([self._take_loaded_info(m) for m in self.form_models()]):   # prices for chosen models
            self._refresh_labels()
            self._show_price()
        self._refresh_picker()
        if not models:
            QMessageBox.information(self, "Load models",
                                    "The server returned no models. You can still type a model name.")
            return
        self.model_picker.setFocus()
        self.model_picker.completer().setCompletionPrefix(self.model_picker.currentText())
        if self.isVisible():
            self.model_picker.completer().complete()

    def _on_models_failed(self, message: str) -> None:
        QMessageBox.warning(self, "Load models", f"Could not load the model list.\n\n{message}")

    def _on_fetch_finished(self) -> None:
        self._fetch_job = None
        self.load_models_btn.setEnabled(True)
        self.load_models_btn.setText("Load models")
        self.unsetCursor()

    # ------------------------------------------------------------ actions
    def on_new(self) -> None:
        """"New" button: keep unapplied edits unless the user applies or discards them."""
        if self._resolve_unsaved():
            self.new_provider()

    def new_provider(self) -> None:
        self.current = None
        self._set_list_row(None)
        for f in (self.name_edit, self.url_edit):
            f.clear()
        self._form_prices, self._form_context = {}, {}
        self.set_form_models([])
        self.name_edit.setFocus()
        self._update_key_state()

    def apply_form(self, select: str | None = None) -> bool:
        """Validate the form and store it in the draft. Returns False (and warns) if invalid.

        `select`: provider to show afterwards (default: the applied one)."""
        try:
            name, data = self._parse_form()
            if name != self.current and name in self.providers:
                raise ProviderError(f"A provider named \"{name}\" already exists.")
        except ProviderError as e:
            QMessageBox.warning(self, "Invalid provider", str(e))
            return False
        old = self.current
        extra = {}
        if old is not None:
            extra = {k: v for k, v in self.providers[old].items() if k not in FORM_KEYS + OBSOLETE_KEYS}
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
        if not key:
            return
        if self.current is None:                    # new provider: apply (validate) it first
            if not self.apply_form():
                return
            self.key_edit.setText(key)              # applying reloads the form, which clears the field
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
        self.resize(820, 540)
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
        for data in self.draft.get("providers", {}).values():
            if isinstance(data, dict):
                for key in OBSOLETE_KEYS:
                    data.pop(key, None)
        self.cfg.clear()
        self.cfg.update(copy.deepcopy(self.draft))
        self.cfg.save()
        super().accept()
