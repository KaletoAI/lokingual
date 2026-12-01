"""Settings dialog: providers (+ API keys in the keyring), game folders, general options.

One provider = one model: a provider is {url, model, price {in, out} (USD per 1M tokens, optional),
context (optional)}; its API key lives in the keyring under the provider name. "Duplicate" copies a
provider (URL, and the key when OK is pressed) so only another model has to be picked.

All config edits happen on a deep copy and are written back only on OK.
API keys are the exception: they go straight to the OS keyring when "Save key" is pressed.
Enter never closes the dialog (OK only by click or Ctrl+Enter).
"""
from __future__ import annotations

import copy
import math
import os
from decimal import Decimal
from urllib.parse import urlsplit

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSpinBox,
    QTabWidget, QVBoxLayout, QWidget,
)

from ..core import secrets as keystore
from ..core.config import Config, clean_price, duplicate_name, is_legacy_provider, make_provider, \
    short_model
from ..plugins import load_plugins
from ..core.llm import ModelInfo
from .model_picker import INFO_ROLE, InfoDelegate, SearchableCombo, chat_models, fetch_models, info_price
from .util import format_price, short_price

BATCH_MIN, BATCH_MAX = 200, 20000
FORM_KEYS = ("url", "model", "price", "context")          # provider settings edited by the form; others are kept
OBSOLETE_KEYS = ("models", "prices", "price_per_1k")      # old multi-model settings, dropped when saved


class ProviderError(ValueError):
    """Invalid provider input (message is shown to the user)."""


def validate_url(url: str) -> str:
    """Check a provider URL and return it normalised (no trailing slash). Raises ProviderError."""
    url = (url or "").strip()
    if not url:
        raise ProviderError("Enter the provider URL, e.g. https://api.example.com/v1.")
    if any(c.isspace() for c in url):
        raise ProviderError("The URL must not contain spaces.")
    try:
        parts = urlsplit(url)
        _ = parts.port                              # ValueError if not numeric / out of range
    except ValueError:
        raise ProviderError("The URL has an invalid port (it must be a number, e.g. :8080).") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise ProviderError("The URL must start with http:// or https://.")
    if not parts.hostname:
        raise ProviderError("The URL has no host name (e.g. https://api.example.com/v1).")
    return url.rstrip("/")


def parse_price(text: object, side: str = "") -> float | None:
    """A price field (USD per 1M tokens): '' = unknown (None). Raises ProviderError if not a number >= 0."""
    if text is None:
        return None
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        value = float(text)
    else:
        t = str(text).strip().replace("$", "").replace(",", ".").strip()
        if not t:
            return None
        try:
            value = float(t)
        except ValueError:
            raise ProviderError(f"The {side} price must be a number (USD per 1M tokens), e.g. 0.80.") from None
    if not math.isfinite(value) or value < 0:
        raise ProviderError(f"The {side} price must be a number of 0 or more.")
    return value


def price_text(value: float | None) -> str:
    """Exact text of a stored price for the editor (round-trips: 1.2345678e-06 -> '0.0000012345678')."""
    if value is None:
        return ""
    text = format(Decimal(repr(float(value))), "f")
    whole, _, frac = text.partition(".")
    return f"{whole}.{frac.ljust(2, '0')}"                 # '0.3' -> '0.30', like the price summary


def parse_provider(name: str, url: str, model: str, price_in: object = None, price_out: object = None,
                   context: object = None) -> tuple[str, dict]:
    """Validate form input and return (name, provider settings). Raises ProviderError.

    Prices are USD per 1M tokens; both empty = unknown. Only one of them filled is an error (the other
    is never assumed to be 0)."""
    name = (name or "").strip()
    if not name:
        raise ProviderError("The provider name must not be empty.")
    url = validate_url(url)
    p_in, p_out = parse_price(price_in, "input"), parse_price(price_out, "output")
    if (p_in is None) != (p_out is None):
        raise ProviderError("Enter both the input and the output price, or leave both empty (price unknown).")
    price = {"in": p_in, "out": p_out} if p_in is not None else None
    return name, make_provider(url, (model or "").strip(), price, context)


def form_part(data: dict) -> dict:
    """The form-edited part of stored provider settings, normalised like parse_provider's result."""
    data = data if isinstance(data, dict) else {}
    url = data.get("url") if isinstance(data.get("url"), str) else ""
    model = data.get("model") if isinstance(data.get("model"), str) else ""
    return make_provider(url.strip().rstrip("/"), model, data.get("price"), data.get("context"))


def _no_auto_default(widget: QWidget) -> None:
    """No button of `widget` may react to Enter (only clicks / Ctrl+Enter close the dialog)."""
    for b in widget.findChildren(QPushButton):
        b.setAutoDefault(False)
        b.setDefault(False)


def _fit(*buttons: QPushButton) -> None:
    """Never squeeze a button below the width its text needs."""
    for b in buttons:
        b.setMinimumWidth(b.sizeHint().width())


class ProvidersTab(QWidget):
    def __init__(self, draft: dict, parent=None):
        super().__init__(parent)
        self.draft = draft
        self.current: str | None = None          # name of the provider loaded into the form (None = new)
        self._loaded_models: dict[str, list[ModelInfo]] = {}   # server URL -> chat models from /models
        self._form_context: int | None = None    # context length of the form's model (read-only info)
        self._price_manual = False               # the user typed a price in this form: never auto-fill it
        self._duplicate_of: str | None = None    # new provider form started by "Duplicate" of this provider
        self._auto_name = ""                     # name suggested for a duplicate (follows the model until edited)
        self.pending_key_copies: dict[str, str] = {}   # provider -> provider whose key is copied on OK
        self._fetch_job = None
        self._fetch_url = ""
        self._build_ui()
        self._reload_list()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        self.list = QListWidget()
        # names are elided in the middle, the short model stays visible at the right: no sideways scrolling
        self.list.setItemDelegate(InfoDelegate(self.list, fit_view=True))
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.list.currentTextChanged.connect(self._on_select)
        self.new_btn = QPushButton("New")
        self.duplicate_btn = QPushButton("Duplicate")
        self.duplicate_btn.setToolTip("Copy the selected provider (URL and API key) to use it with another model")
        self.remove_btn = QPushButton("Remove")
        self.new_btn.clicked.connect(self.on_new)
        self.duplicate_btn.clicked.connect(self.duplicate_provider)
        self.remove_btn.clicked.connect(self.remove_provider)
        left = QVBoxLayout()
        left.addWidget(self.list)
        row = QHBoxLayout()
        for b in (self.new_btn, self.duplicate_btn, self.remove_btn):
            row.addWidget(b)
        left.addLayout(row)

        right_box = QWidget()
        right = QVBoxLayout(right_box)
        right.setContentsMargins(0, 0, 0, 0)
        right.addWidget(self._provider_box())
        right.addWidget(self._key_box())
        right.addStretch(1)
        # small windows: the form scrolls vertically instead of squashing its rows
        self.form_scroll = QScrollArea()
        self.form_scroll.setWidgetResizable(True)
        self.form_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.form_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.form_scroll.setWidget(right_box)

        top = QHBoxLayout()
        top.addLayout(left, 2)
        top.addWidget(self.form_scroll, 5)
        default_row = QFormLayout()
        self.default_combo = QComboBox()
        self.default_combo.currentTextChanged.connect(self._on_default)
        default_row.addRow("Default provider:", self.default_combo)
        outer = QVBoxLayout(self)
        outer.addLayout(top)
        outer.addLayout(default_row)
        _fit(self.new_btn, self.duplicate_btn, self.remove_btn, self.load_models_btn, self.apply_btn,
             self.save_key_btn, self.remove_key_btn)
        _no_auto_default(self)

    def _provider_box(self) -> QGroupBox:
        box = QGroupBox("Provider")
        form = QFormLayout(box)
        self.name_edit = QLineEdit()
        self.name_edit.textEdited.connect(lambda _t: setattr(self, "_auto_name", ""))
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://api.example.com/v1")
        self.url_edit.textChanged.connect(lambda _t: self._refresh_picker())
        self.apply_btn = QPushButton("Apply provider")
        self.apply_btn.clicked.connect(lambda: self.apply_form())
        form.addRow("Name:", self.name_edit)
        form.addRow("URL:", self.url_edit)
        form.addRow("Model:", self._model_widget())
        form.addRow("Price:", self._price_widget())
        self.context_label = QLabel()
        self.context_label.setToolTip("Context length reported by the server (read-only)")
        form.addRow("Context:", self.context_label)
        form.addRow("", self.apply_btn)
        return box

    def _model_widget(self) -> QWidget:
        """Searchable picker (models loaded from the server, or typed freely) + "Load models"."""
        self.model_picker = SearchableCombo()
        self.model_picker.lineEdit().setPlaceholderText("Search, or type a model name")
        self.model_picker.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.model_picker.entered.connect(self.choose_model)
        self.model_picker.picked.connect(self.choose_model)
        self.load_models_btn = QPushButton("Load models")
        self.load_models_btn.setToolTip("Fetch the model list from the server (uses the URL above and the API key)")
        self.load_models_btn.clicked.connect(self.load_models)
        self.models_status = QLabel()
        self.models_status.setWordWrap(True)
        pick_row = QHBoxLayout()
        pick_row.addWidget(self.model_picker, 1)
        pick_row.addWidget(self.load_models_btn)
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(pick_row)
        lay.addWidget(self.models_status)
        return box

    def _price_widget(self) -> QWidget:
        """In/Out price (USD per 1M tokens); both empty = unknown."""
        def edit(tip: str) -> QLineEdit:
            e = QLineEdit()
            e.setPlaceholderText("unknown")
            e.setToolTip(tip)
            e.setMaximumWidth(120)
            e.textEdited.connect(lambda _t: self._on_price_typed())
            e.textChanged.connect(lambda _t: self._show_price_status())
            return e
        self.price_in_edit = edit("Input (prompt) price, USD per 1 million tokens – empty = unknown")
        self.price_out_edit = edit("Output (completion) price, USD per 1 million tokens – empty = unknown")
        self.price_status = QLabel()
        row = QHBoxLayout()
        row.addWidget(QLabel("In $"))
        row.addWidget(self.price_in_edit)
        row.addWidget(QLabel("Out $"))
        row.addWidget(self.price_out_edit)
        row.addWidget(QLabel("per 1M tokens"))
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
                      "or Enter in the key field (not in the config file, and not undone by Cancel). "
                      f"Keyring backend: {keystore.backend_name()}")
        note.setWordWrap(True)
        self.key_status = QLabel()
        self.key_status.setWordWrap(True)
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.setPlaceholderText("Enter a new API key")
        self.key_edit.returnPressed.connect(self.save_key)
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
        for name in sorted(self.providers):
            item = QListWidgetItem(name)
            data = form_part(self.providers[name])
            item.setData(INFO_ROLE, short_model(data["model"]) or "no model")
            item.setToolTip(f"{name}\nModel: {data['model'] or '(none)'}\n{format_price(data.get('price'))}")
            self.list.addItem(item)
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
        self._duplicate_of, self._auto_name = None, ""
        data = form_part(self.providers[name])
        self.name_edit.setText(name)
        self.url_edit.setText(data["url"])
        self._set_form(data["model"], data.get("price"), data.get("context"))
        self._update_key_state()

    def _set_form(self, model: str, price: dict | None, context: int | None) -> None:
        self.model_picker.setCurrentText(model)
        self._set_price(price)
        self._form_context = context
        self._price_manual = False
        self._refresh_picker()
        self._show_context()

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

    def keys_to_reenter(self) -> list[str]:
        lst = self.draft.get("keys_to_reenter")
        return lst if isinstance(lst, list) else []

    def _update_key_state(self) -> None:
        stored = self.current is not None
        try:
            has_key = stored and bool(keystore.get_key(self.current))
        except Exception:                           # keyring failure: treat as "no key"
            has_key = False
        source = self._key_source()
        if not stored and source:
            self.key_status.setText(f"Duplicate of \"{source}\": its API key is copied when you press OK "
                                    "(or type another key).")
        elif not stored:
            self.key_status.setText("New provider: the typed key is used by \"Load models\"; "
                                    "\"Save key\" applies the provider and stores the key.")
        elif has_key:
            self.key_status.setText("Key stored")
        elif source:
            self.key_status.setText(f"The API key of \"{source}\" is copied when you press OK.")
        elif self.current in self.keys_to_reenter():
            self.key_status.setText("No key – the key could not be copied automatically. Please enter it again.")
        else:
            self.key_status.setText("No key")
        self.key_edit.clear()
        self.key_edit.setEnabled(True)              # also for a new provider (Load models needs the key)
        self.save_key_btn.setEnabled(True)
        self.remove_key_btn.setEnabled(has_key)
        self.remove_btn.setEnabled(stored)
        self.duplicate_btn.setEnabled(stored)

    def _key_source(self) -> str | None:
        """Provider whose key the current form will get on OK (a pending duplicate), else None."""
        if self.current is None:
            return self._duplicate_of
        return self.pending_key_copies.get(self.current)

    def form_dirty(self) -> bool:
        """True if the form holds input that differs from the stored provider."""
        if self.current is None:
            if self._duplicate_of is not None:
                return True                         # a started duplicate counts as unapplied
            fields = (self.name_edit, self.url_edit, self.price_in_edit, self.price_out_edit)
            return any(f.text().strip() for f in fields) or bool(self.form_model())
        try:
            name, data = self._parse_form()
        except ProviderError:
            return True
        return name != self.current or data != form_part(self.providers[self.current])

    def _parse_form(self) -> tuple[str, dict]:
        return parse_provider(self.name_edit.text(), self.url_edit.text(), self.form_model(),
                              self.price_in_edit.text(), self.price_out_edit.text(), self._form_context)

    # ------------------------------------------------------------ model
    def form_model(self) -> str:
        return self.model_picker.currentText().strip()

    def _loaded_for_url(self) -> list[ModelInfo] | None:
        return self._loaded_models.get(self.url_edit.text().strip().rstrip("/"))

    def _loaded_info(self, name: str) -> ModelInfo | None:
        return next((i for i in self._loaded_for_url() or [] if i.id == name), None)

    def _refresh_picker(self) -> None:
        """Offer the models loaded from the server for the form's URL in the picker."""
        loaded = self._loaded_for_url()
        if loaded is not None:
            self.model_picker.set_model_infos(loaded)
            self.models_status.setText(f"{len(loaded)} chat models available on the server – type to search.")
        else:
            self.model_picker.set_models([])
            self.models_status.setText("Press \"Load models\" to choose another model from the server."
                                       if self.form_model() else
                                       "Type a model name, or press \"Load models\" to pick from the server.")

    def choose_model(self, name: str) -> None:
        """A model was picked (or typed + Enter): take the server's price/context unless typed by hand."""
        name = (name or "").strip()
        if self.model_picker.currentText().strip() != name:
            self.model_picker.setCurrentText(name)
        info = self._loaded_info(name)
        stored = form_part(self.providers[self.current]) if self.current in self.providers else None
        same_as_stored = stored is not None and stored["model"] == name
        if not self._price_manual:
            if info is not None and info_price(info) is not None:
                self._set_price(info_price(info))
            elif same_as_stored:
                self._set_price(stored.get("price"))
            else:
                self._set_price(None)
        if info is not None and info.context_length:
            self._form_context = info.context_length
        elif same_as_stored:
            self._form_context = stored.get("context")
        else:
            self._form_context = None
        self._show_context()
        if self.current is None and self._duplicate_of is not None and self.name_edit.text() == self._auto_name:
            self._auto_name = duplicate_name(self._duplicate_of, name, self.providers)
            self.name_edit.setText(self._auto_name)

    def _show_context(self) -> None:
        c = self._form_context
        self.context_label.setText(f"{c:,} tokens" if c else "unknown")

    # ------------------------------------------------------------ price
    def _set_price(self, price: dict | None) -> None:
        price = clean_price(price)
        for edit, key in ((self.price_in_edit, "in"), (self.price_out_edit, "out")):
            edit.setText(price_text(price[key]) if price else "")
        self._show_price_status()

    def _on_price_typed(self) -> None:
        self._price_manual = True

    def set_price(self, price_in: object, price_out: object) -> None:
        """Type a price by hand (USD per 1M tokens; '' = empty); wins over prices loaded from the server."""
        self.price_in_edit.setText("" if price_in is None else str(price_in))
        self.price_out_edit.setText("" if price_out is None else str(price_out))
        self._price_manual = True

    def form_price(self) -> dict | None:
        """The price the form would store (None = unknown or incomplete)."""
        try:
            p_in = parse_price(self.price_in_edit.text(), "input")
            p_out = parse_price(self.price_out_edit.text(), "output")
        except ProviderError:
            return None
        return {"in": p_in, "out": p_out} if p_in is not None and p_out is not None else None

    def _show_price_status(self) -> None:
        try:
            p_in = parse_price(self.price_in_edit.text(), "input")
            p_out = parse_price(self.price_out_edit.text(), "output")
        except ProviderError as e:
            self.price_status.setText(str(e))
            return
        if p_in is None and p_out is None:
            self.price_status.setText("Price unknown – no cost estimate.")
        elif p_in is None or p_out is None:
            self.price_status.setText("Enter both prices, or leave both empty.")
        else:
            self.price_status.setText(short_price({"in": p_in, "out": p_out}) + " per 1M tokens")

    # ------------------------------------------------------- load models
    def _fetch_key(self) -> str:
        """Key for loading models: the typed (unsaved) key, else the stored one (or the duplicated one's)."""
        typed = self.key_edit.text().strip()
        if typed:
            return typed
        if self.current is not None:
            key = keystore.get_key(self.current)
            if key:
                return key
        source = self._key_source()
        source = self.pending_key_copies.get(source, source) if source else source
        return keystore.get_key(source) if source else ""

    def load_models(self) -> None:
        """Fetch the model list from the server in the background."""
        if self._fetch_job is not None:
            return
        try:
            url = validate_url(self.url_edit.text())
        except ProviderError as e:
            QMessageBox.warning(self, "Load models", f"Enter a valid provider URL first.\n\n{e}")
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
        self._refresh_picker()
        info = self._loaded_info(self.form_model())
        if info is not None and not self._price_manual and self.form_price() is None and info_price(info):
            self._set_price(info_price(info))       # price of the chosen model, if none is set yet
        if info is not None and info.context_length and not self._form_context:
            self._form_context = info.context_length
            self._show_context()
        if not models:
            QMessageBox.information(self, "Load models",
                                    "The server returned no models. You can still type a model name.")
            return
        self.open_picker()

    def open_picker(self) -> None:
        """Focus the model field and show the model list (if loaded)."""
        self.model_picker.setFocus()
        if self._loaded_for_url() and self.isVisible():
            self.model_picker.completer().setCompletionPrefix(self.model_picker.currentText())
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
        self._duplicate_of, self._auto_name = None, ""
        self._set_list_row(None)
        for f in (self.name_edit, self.url_edit):
            f.clear()
        self._set_form("", None, None)
        self.name_edit.setFocus()
        self._update_key_state()

    def duplicate_provider(self) -> None:
        """Start a copy of the selected provider: same URL (and API key on OK), pick another model."""
        source = self.current
        if source is None or not self._resolve_unsaved():
            return
        data = form_part(self.providers[source])
        self.new_provider()
        self._duplicate_of = source
        self.url_edit.setText(data["url"])
        self._auto_name = duplicate_name(source, "", self.providers)
        self.name_edit.setText(self._auto_name)
        self._update_key_state()
        self.models_status.setText("Pick the model for the copy." if self._loaded_for_url() is not None
                                   else "Pick the model for the copy – press \"Load models\" to list them.")
        self.open_picker()
        if self._loaded_for_url() is None and self.isVisible():
            self.load_models()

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
            if old in self.pending_key_copies:
                self.pending_key_copies[name] = self.pending_key_copies.pop(old)
            self._rename_reenter(old, name)
        self.providers[name] = {**extra, **data}
        if old is None and self._duplicate_of is not None:     # a copy of a copy gets the original's key
            self.pending_key_copies[name] = self.pending_key_copies.get(self._duplicate_of, self._duplicate_of)
        if not self.draft.get("default_provider"):
            self.draft["default_provider"] = name
        if old is not None and old != name:
            self._offer_key_move(old, name)
        self._reload_list(select=select or name)
        return True

    def _rename_reenter(self, old: str, new: str) -> None:
        lst = self.keys_to_reenter()
        if old in lst:
            lst[lst.index(old)] = new

    def _key_entered(self, name: str) -> None:
        lst = self.keys_to_reenter()
        if name in lst:
            lst.remove(name)
        if not lst:
            self.draft.pop("keys_to_reenter", None)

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
            # copies of `old` waiting for OK now take the key from its new place
            for target, source in self.pending_key_copies.items():
                if source == old:
                    self.pending_key_copies[target] = new
            keystore.delete_key(old)
        except Exception as e:                      # SecretsError or an unexpected keyring failure
            self._key_error(e)

    def remove_provider(self) -> None:
        name = self.current
        if name is None:
            return
        self.providers.pop(name, None)
        self.pending_key_copies.pop(name, None)
        self._key_entered(name)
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

    def save_key(self) -> bool:
        """Store the typed key (Enter in the key field does the same). Returns True if stored."""
        key = self.key_edit.text().strip()
        if not key:
            return False
        if self.current is None:                    # new provider: apply (validate) it first
            if not self.apply_form():
                return False
            self.key_edit.setText(key)              # applying reloads the form, which clears the field
        try:
            keystore.set_key(self.current, key)
        except Exception as e:                      # SecretsError (keyring unavailable) or unexpected
            self._key_error(e)
            return False                            # keep the typed key so the user can retry
        self.pending_key_copies.pop(self.current, None)   # an own key replaces the copy of a duplicate
        self._key_entered(self.current)
        self._update_key_state()
        return True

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
        self.resize(900, 600)
        self.cfg = cfg
        providers = cfg.get("providers")
        if hasattr(cfg, "migrate") and isinstance(providers, dict) and any(
                is_legacy_provider(p) or not isinstance(p, dict) for p in providers.values()):
            cfg.migrate()                           # old entries (several models): one provider per model
        self.draft = copy.deepcopy(dict(cfg))
        plugins = load_plugins()
        self.providers_tab = ProvidersTab(self.draft)
        self.games_tab = GamesTab(self.draft, plugins)
        self.general_tab = GeneralTab(self.draft, plugins)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.providers_tab, "Providers")
        self.tabs.addTab(self.games_tab, "Games")
        self.tabs.addTab(self.general_tab, "General")
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setToolTip("Save the settings (Ctrl+Enter)")
        lay = QVBoxLayout(self)
        lay.addWidget(self.tabs)
        lay.addWidget(self.buttons)
        _no_auto_default(self)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _no_auto_default(self)                      # QDialogButtonBox makes OK the default when shown

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """Enter never closes the dialog; Ctrl+Enter = OK."""
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.accept()
            return
        super().keyPressEvent(event)

    def ask_save_typed_key(self) -> str:
        """An API key was typed but not saved: "save", "discard" or "cancel" (tests patch this)."""
        b = QMessageBox.StandardButton
        answer = QMessageBox.question(self, "Unsaved API key", "Save the typed key?",
                                      b.Save | b.Discard | b.Cancel, b.Save)
        return {b.Save: "save", b.Discard: "discard"}.get(answer, "cancel")

    def accept(self) -> None:
        tab = self.providers_tab
        if tab.key_edit.text().strip():
            choice = self.ask_save_typed_key()
            if choice == "cancel" or (choice == "save" and not tab.save_key()):
                self.tabs.setCurrentWidget(tab)
                return
        if tab.form_dirty() and not tab.apply_form():
            self.tabs.setCurrentWidget(tab)
            return
        self.games_tab.write_back()
        self.general_tab.write_back()
        for data in self.draft.get("providers", {}).values():
            if isinstance(data, dict):
                for key in OBSOLETE_KEYS:
                    data.pop(key, None)
        self.cfg.clear()
        self.cfg.update(copy.deepcopy(self.draft))
        failed = self._copy_keys()
        self.cfg.save()
        if failed:
            QMessageBox.warning(self, "API key",
                                "The API key could not be copied to: " + ", ".join(failed)
                                + ".\nPlease enter the key for these providers in Settings > Providers.")
        super().accept()

    def _copy_keys(self) -> list[str]:
        """Copy the keys of duplicated providers (pending since "Duplicate"). Returns the names that failed."""
        failed = []
        for target, source in self.providers_tab.pending_key_copies.items():
            if target not in self.cfg.get("providers", {}):
                continue
            try:
                ok = keystore.copy_key(source, target)
                # no key in the keyring although the source has one (environment only): flag it too
                problem = not ok and bool(keystore.get_key(source))
            except Exception:                       # SecretsError or an unexpected keyring failure
                problem = True
            if problem:
                failed.append(target)
                lst = self.cfg.setdefault("keys_to_reenter", [])
                if target not in lst:
                    lst.append(target)
        self.providers_tab.pending_key_copies.clear()
        return failed
