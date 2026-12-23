"""Settings dialog: providers (+ API keys in the keyring), game folders, general options.

One provider = one model: a provider is {url, model, price {in, out} (USD per 1M tokens, optional),
context (optional)}; its API key lives in the keyring under the provider name. "Duplicate" copies a
provider (URL, and the key when OK is pressed) so only another model has to be picked.

All config edits happen on a deep copy and are written back only on OK.
API keys are the exception: they go straight to the OS keyring when "Save key" is pressed.
Enter never closes the dialog (OK only by click or Ctrl+Enter).

Reasoning: "Test reasoning…" sends a few tiny requests (after a cost confirmation) to find out which
request switch the provider's model honours; the result and the chosen mode are stored in the draft
(``providers[name]["reasoning"]``). A manual ``request_extra`` from the config file is shown and kept.
"""
from __future__ import annotations

import copy
import ipaddress
import json
import math
from decimal import Decimal
from urllib.parse import urlsplit

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QBrush, QColor, QIcon, QKeyEvent
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QFrame, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSpacerItem, QSpinBox, QTableWidget, QTableWidgetItem,
    QTabWidget, QVBoxLayout, QWidget,
)

from ..core import llm as _llm
from ..core import reasoning
from ..core import secrets as keystore
from ..core.config import (
    PARALLEL_MAX, PARALLEL_MIN, RPM_MAX, _UNSET, Config, clean_context, clean_parallel, clean_price, clean_rpm,
    duplicate_name, is_legacy_provider, make_provider, short_model, split_legacy_provider,
)
from ..core.config import (game_data_dir, game_display_name, game_ids, game_plugin_id, is_instance_id,
                           is_multi_instance, remove_game)
from ..core.games import game_word_wrap_info, source_language_choices, supports_word_wrap
from ..core.length import (
    DEFAULT_TIERS, MIN_EXTRA_MAX, MIN_EXTRA_MIN, PERCENT_MAX, PERCENT_MIN, UP_TO_MAX, UP_TO_MIN,
    Tier, clean_tiers, tiers_to_config,
)
from ..plugins import load_plugins
from ..core.llm import ModelInfo
from ..core.workspace import LANG_NAMES
from .icons import icon
from .model_picker import INFO_ROLE, InfoDelegate, SearchableCombo, chat_models, fetch_models, info_price
from .theme import apply_theme, current_mode, current_tokens, is_applied, set_role
from .util import approx_cost, format_price, short_price
from .workers import Job

BATCH_MIN, BATCH_MAX = 200, 20000
DEFAULT_BATCH = 2000
LENGTH_MIN, LENGTH_MAX = PERCENT_MIN, PERCENT_MAX
LENGTH_TOOLTIP = ("Every text is sent to the model with this character limit (initial translation and "
                  "re-translation). Translations that are still longer are kept and marked as too long in "
                  "the review. Short texts are usually UI labels: give them their own tier.")
# provider settings edited by the form; others (reasoning, request_extra, …) are kept
FORM_KEYS = ("url", "model", "price", "context", "batch_tokens", "temperature", "api", "parallel", "rpm")
DUPLICATE_DROPS = ("reasoning",)                          # not copied by "Duplicate" (tested for another model)
PARALLEL_TOOLTIP = (
    "How many batches are sent at the same time. Local servers like vLLM and most cloud APIs are "
    "much faster with 4–16; lower it if the provider answers with rate-limit errors. 1 = one after another. "
    "Set it to the provider's limit of concurrent requests (sessions), if it has one."
)
RPM_TOOLTIP = (
    "The provider's limit of requests per minute: lokingual never sends more within any 60 seconds and "
    "waits when the limit is reached (the wait shows in the log). All requests to this server count, "
    "also those of model tests and of other provider entries for it. 0 = no limit."
)
API_CHOICES = (
    ("openai", "OpenAI-compatible"),
    ("anthropic", "Claude (Anthropic Messages API)"),
)
REASONING_LABELS = {"default": "Model default", "off": "Off", "low": "Low", "medium": "Medium", "high": "High"}
RUN_TEST_FIRST = "Run the test first"
BATCH_HINT = "Smaller batches finish faster (gateway timeouts), larger batches have less overhead"
ANTHROPIC_API_HINT = "Switched to Claude (Anthropic Messages API) for api.anthropic.com"
ANTHROPIC_TEMP_HINT = "Claude 4.7+ models reject a temperature below 1"
CLAUDE_TEMP_NOTE = "Not used by the Claude API"
TEST_REASONING_TIP = ("Send a few tiny requests to find out which reasoning switch this "
                      "provider's model honours (asks first, shows the estimated cost)")
REFERENCE_LABEL = "Send the game's own translation as a hint"
REFERENCE_TOOLTIP = ("The model gets the existing translation (e.g. English) of each text as context. "
                     "It can help with ambiguous texts, but such translations are sometimes poor – "
                     "the model is told to translate from the original.")
WORD_WRAP_TOOLTIP = ("How translated messages get their line breaks when you deploy. Auto: Lokingual breaks "
                     "the lines to the length of the game's own message lines and splits a message that "
                     "gets too long for the window. Game plugin: <WordWrap> for the game's message plugin "
                     "(e.g. YEP_MessageCore) – other plugins of the game can switch it off. Off: the line "
                     "breaks of the translation.")
OBSOLETE_KEYS = ("models", "prices", "price_per_1k")      # old multi-model settings, dropped when saved
NO_PROVIDERS_HINT = (
    "No provider yet. Press New to add one – for example Claude (https://api.anthropic.com), "
    "OpenAI, OpenRouter or a local server such as Ollama or LM Studio."
)
NO_GAMES_HINT = "No game added yet."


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
    except ValueError:
        raise ProviderError("The URL is invalid.") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise ProviderError("The URL must start with http:// or https://.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ProviderError("Do not put credentials in the URL – use the API key field.")
    try:
        _ = parts.port                              # ValueError if not numeric / out of range
    except ValueError:
        raise ProviderError("The URL has an invalid port (it must be a number, e.g. :8080).") from None
    if not parts.hostname:
        raise ProviderError("The URL has no host name (e.g. https://api.example.com/v1).")
    if parts.query or "?" in url:
        raise ProviderError("The URL must not contain a query string.")
    if parts.fragment or "#" in url:
        raise ProviderError("The URL must not contain a fragment.")
    return url.rstrip("/")


def _is_unencrypted_remote_url(url: str) -> bool:
    """True when ``url`` uses http:// to a non-loopback, non-private host."""
    url = (url or "").strip()
    if not url or any(c.isspace() for c in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() != "http" or not parts.hostname:
        return False
    host = parts.hostname
    try:
        addr = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        host = host.rstrip(".")
        return host.lower() != "localhost" and "." in host
    return not (addr.is_loopback or addr.is_private or addr.is_link_local)


def _valid_thousands(groups: list[str]) -> bool:
    return (len(groups) >= 2
            and groups[0].isdigit() and 1 <= len(groups[0]) <= 3 and int(groups[0]) > 0
            and all(len(g) == 3 and g.isdigit() for g in groups[1:]))


def parse_price(text: object, side: str = "") -> float | None:
    """A price field (USD per 1M tokens): '' = unknown (None). Raises ProviderError if not a number >= 0."""
    err = f"The {side} price must be a number (USD per 1M tokens), e.g. 0.80."
    if text is None:
        return None
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        value = float(text)
    else:
        t = str(text).strip().replace("$", "").strip()
        if not t:
            return None
        sign, body = (t[0], t[1:]) if t[:1] in "+-" else ("", t)
        if "," in body and "." in body:
            dec_sep = "," if body.rfind(",") > body.rfind(".") else "."
            thou_sep = "." if dec_sep == "," else ","
            if body.count(dec_sep) != 1:
                raise ProviderError(err)
            int_part, frac_part = body.split(dec_sep)
            if not frac_part.isdigit() or not _valid_thousands(int_part.split(thou_sep)):
                raise ProviderError(err)
            t = f"{sign}{int_part.replace(thou_sep, '')}.{frac_part}"
        elif "," in body:
            groups = body.split(",")
            if len(groups) > 2:
                if not _valid_thousands(groups):
                    raise ProviderError(err)
                t = sign + "".join(groups)
            elif _valid_thousands(groups):
                t = sign + "".join(groups)
            else:
                t = f"{sign}{groups[0]}.{groups[1]}"
        try:
            value = float(t)
        except ValueError:
            raise ProviderError(err) from None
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
                   context: object = None, batch_tokens: object = None,
                   temperature: object = _UNSET, api: object = _UNSET,
                   parallel: object = _UNSET, rpm: object = _UNSET) -> tuple[str, dict]:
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
    par = clean_parallel(parallel)
    par = par if isinstance(par, int) and par > PARALLEL_MIN else _UNSET
    return name, _with_batch(
        make_provider(url, (model or "").strip(), price, context, temperature=temperature, api=api, parallel=par,
                      rpm=rpm),
        batch_tokens,
    )


def _with_batch(provider: dict, batch_tokens: object) -> dict:
    """Add the provider's own batch size (tokens) if set; 0/None/invalid = the general default."""
    value = clean_context(batch_tokens)
    if value is not None:
        provider["batch_tokens"] = value
    return provider


def form_part(data: dict) -> dict:
    """The form-edited part of stored provider settings, normalised like parse_provider's result."""
    data = data if isinstance(data, dict) else {}
    url = data.get("url") if isinstance(data.get("url"), str) else ""
    model = data.get("model") if isinstance(data.get("model"), str) else ""
    temp = data["temperature"] if "temperature" in data else _UNSET
    api = data["api"] if "api" in data else _UNSET
    par = clean_parallel(data.get("parallel"))
    par = par if isinstance(par, int) and par > PARALLEL_MIN else _UNSET
    return _with_batch(
        make_provider(url.strip().rstrip("/"), model, data.get("price"), data.get("context"),
                      temperature=temp, api=api, parallel=par, rpm=data.get("rpm", _UNSET)),
        data.get("batch_tokens"),
    )


def custom_extra_text(pcfg: dict) -> str:
    """'custom: {...}' for a manual request_extra of a provider ('' if none)."""
    extra = (pcfg or {}).get("request_extra")
    if not isinstance(extra, dict) or not extra:
        return ""
    return "custom: " + json.dumps(extra, ensure_ascii=False, sort_keys=True)


def request_text(pcfg: dict) -> str:
    """What is added to every request of a provider: the effective body (reasoning switch of the
    stored test + manual request_extra, merged), then where each part comes from. '' if nothing."""
    extra, suffix, _note, mode = reasoning.request_options(pcfg or {})
    if not extra and not suffix:
        return ""
    head = json.dumps(extra, ensure_ascii=False, sort_keys=True) if extra else "{}"
    if suffix:
        head += f' + prompt suffix "{suffix}"'
    parts = []
    if mode != "default":
        r = (pcfg or {}).get("reasoning") or {}
        labels = {v.name: v.label for v in reasoning.VARIANTS}
        how = labels.get(r.get("off_variant", ""), "") if mode == "off" else r.get("effort_variant", "")
        parts.append(f"reasoning {mode}" + (f": {how}" if how else ""))
    custom = custom_extra_text(pcfg)
    if custom:
        parts.append(custom)
    return head + ("\n(" + " · ".join(parts) + ")" if parts else "")


def variant_works(r: "reasoning.VariantResult", base: "reasoning.VariantResult") -> str:
    """Text for the "Works?" column of the reasoning test table."""
    if r.status == "skipped":
        return "skipped"
    if r.status != "ok":
        return "not supported" if r.status == "unsupported" else "error"
    if not r.output_ok:
        return "no (broken output)"
    if r.level:
        return "answered"
    if r.kind == "hide":
        return "hides only"
    if base.status == "ok" and reasoning._clearly_lower(r, base):
        return "yes"
    return "no (ignored)"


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
    def __init__(self, draft: dict, parent=None, pending_key_copies: dict[str, str] | None = None):
        super().__init__(parent)
        self.draft = draft
        self.current: str | None = None          # name of the provider loaded into the form (None = new)
        self._loaded_models: dict[str, list[ModelInfo]] = {}   # server URL -> chat models from /models
        self._form_context: int | None = None    # context length of the form's model (read-only info)
        self._price_manual = False               # the user typed a price in this form: never auto-fill it
        self._temp_touched = False               # stored or user-edited temperature (do not auto-switch on URL edit)
        self._temp_auto_switched = False         # URL changed to api.anthropic.com while untouched -> store null
        self._api_touched = False                # stored or user-edited API type (do not auto-switch on URL edit)
        self._api_auto_switched = False          # URL changed to api.anthropic.com while untouched -> store anthropic
        self._api_keep_legacy_openai = False     # stored provider on api.anthropic.com without "api" stays openai
        self._duplicate_of: str | None = None    # new provider form started by "Duplicate" of this provider
        self._auto_name = ""                     # name suggested for a duplicate (follows the model until edited)
        self.pending_key_copies: dict[str, str] = dict(pending_key_copies or {})   # provider -> provider whose key is copied on OK
        self._migrated_copies: set[str] = set(pending_key_copies or ())
        self._fetch_job = None
        self._fetch_url = ""
        self._fetch_note: str | None = None
        self._probe_job: Job | None = None
        self._closed = False
        self.last_probe: reasoning.ProbeResult | None = None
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
        self.empty_hint = QLabel(NO_PROVIDERS_HINT)
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        set_role(self.empty_hint, "muted")
        self.empty_hint.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.empty_hint.hide()
        left = QVBoxLayout()
        left.addWidget(self.list, 1)
        left.addWidget(self.empty_hint, 1)
        row = QHBoxLayout()
        for b in (self.new_btn, self.duplicate_btn, self.remove_btn):
            row.addWidget(b)
        left.addLayout(row)

        right_box = QWidget()
        right = QVBoxLayout(right_box)
        right.setContentsMargins(0, 0, 0, 0)
        right.addWidget(self._provider_box())
        right.addWidget(self._reasoning_box())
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
             self.save_key_btn, self.remove_key_btn, self.test_reasoning_btn)
        _no_auto_default(self)

    def _provider_box(self) -> QGroupBox:
        box = QGroupBox("Provider")
        form = QFormLayout(box)
        self.name_edit = QLineEdit()
        self.name_edit.textEdited.connect(lambda _t: setattr(self, "_auto_name", ""))
        self.apply_btn = QPushButton("Apply provider")
        self.apply_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.apply_btn.clicked.connect(lambda: self.apply_form())
        form.addRow("Name:", self.name_edit)
        form.addRow("API:", self._api_widget())
        form.addRow("URL:", self._url_widget())
        form.addRow("Model:", self._model_widget())
        form.addRow("Price:", self._price_widget())
        self.context_label = QLabel()
        self.context_label.setTextFormat(Qt.TextFormat.PlainText)
        self.context_label.setToolTip("Context length reported by the server (read-only)")
        form.addRow("Context:", self.context_label)
        form.addRow("Temperature:", self._temperature_widget())
        form.addRow("Batch size (tokens):", self._batch_widget())
        form.addRow("Parallel requests:", self._parallel_widget())
        form.addRow("Requests per minute:", self._rpm_widget())
        form.addRow("", self.apply_btn)
        return box

    def _api_widget(self) -> QWidget:
        self.api_combo = QComboBox()
        for api_id, label in API_CHOICES:
            self.api_combo.addItem(label, api_id)
        self.api_combo.currentIndexChanged.connect(lambda _i: self._on_api_edited())
        self.api_hint = QLabel(ANTHROPIC_API_HINT)
        self.api_hint.setWordWrap(True)
        self.api_hint.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.api_hint, "muted")
        self.api_hint.hide()
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.api_combo)
        lay.addWidget(self.api_hint)
        return box

    def form_api(self) -> str:
        return self.api_combo.currentData() or "openai"

    def set_api(self, api: str) -> None:
        idx = self.api_combo.findData(api)
        if idx < 0:
            return
        self._api_touched = True
        self._api_auto_switched = False
        self._api_keep_legacy_openai = False
        self.api_hint.hide()
        if self.api_combo.currentIndex() != idx:
            self.api_combo.setCurrentIndex(idx)
        else:
            if self.form_api() == "openai" and not self._temp_touched:
                self._update_url_temperature()
            self._sync_api_state()

    def _set_api_widget(self, api: str) -> None:
        self.api_combo.blockSignals(True)
        idx = self.api_combo.findData(api)
        self.api_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.api_combo.blockSignals(False)

    def _load_api(self, data: dict) -> None:
        if "api" in data:
            self._api_touched = True
            self._api_auto_switched = False
            self._api_keep_legacy_openai = False
            self._set_api_widget(data["api"])
        else:
            self._api_touched = False
            self._api_auto_switched = False
            self._api_keep_legacy_openai = _llm.is_anthropic_url(data.get("url", ""))
            self._set_api_widget("openai")
        self.api_hint.hide()

    def _on_api_edited(self) -> None:
        self._api_touched = True
        self._api_auto_switched = False
        self._api_keep_legacy_openai = False
        self.api_hint.hide()
        if self.form_api() == "openai" and not self._temp_touched:
            self._update_url_temperature()
        self._sync_api_state()

    def _sync_api_state(self) -> None:
        is_claude = self.form_api() == "anthropic"
        self.url_edit.setPlaceholderText(
            "https://api.anthropic.com" if is_claude else "https://api.example.com/v1"
        )
        if is_claude:
            self.temp_default_check.setEnabled(False)
            self.temp_spin.setEnabled(False)
            self.temp_hint.setText(CLAUDE_TEMP_NOTE)
            self.temp_hint.setVisible(True)
        else:
            self.temp_default_check.setEnabled(True)
            self.temp_spin.setEnabled(not self.temp_default_check.isChecked())
            self.temp_hint.setText(ANTHROPIC_TEMP_HINT)
            self._refresh_openai_temp_hint()
        self._update_reasoning()

    def _url_widget(self) -> QWidget:
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://api.example.com/v1")
        self.url_edit.textChanged.connect(lambda _t: self._on_url_changed())
        self.url_warning = QLabel("Unencrypted connection: the API key is sent in clear text.")
        self.url_warning.setWordWrap(True)
        self.url_warning.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.url_warning, "warning")
        self.url_warning.hide()
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.url_edit)
        lay.addWidget(self.url_warning)
        return box

    def _on_url_changed(self) -> None:
        self._update_url_warning()
        self._update_url_api()
        self._update_url_temperature()
        self._refresh_picker()

    def _update_url_warning(self) -> None:
        self.url_warning.setVisible(_is_unencrypted_remote_url(self.url_edit.text()))

    def _update_url_api(self) -> None:
        if self._api_touched or self._api_keep_legacy_openai:
            return
        if _llm.is_anthropic_url(self.url_edit.text()):
            self._set_api_widget("anthropic")
            self._api_auto_switched = True
            self.api_hint.setVisible(True)
            self._sync_api_state()
        elif self._api_auto_switched or self.form_api() != "openai":
            self._set_api_widget("openai")
            self._api_auto_switched = False
            self.api_hint.hide()
            self._sync_api_state()

    def _temperature_widget(self) -> QWidget:
        self.temp_default_check = QCheckBox("Server default")
        self.temp_default_check.setToolTip("Do not send a temperature field – let the server use its own default")
        self.temp_spin = QDoubleSpinBox()
        self.temp_spin.setRange(_llm.TEMP_MIN, _llm.TEMP_MAX)
        self.temp_spin.setSingleStep(0.1)
        self.temp_spin.setDecimals(2)
        self.temp_spin.setValue(_llm.DEFAULT_TEMPERATURE)
        self.temp_default_check.toggled.connect(lambda _on: self._on_temp_edited())
        self.temp_spin.valueChanged.connect(lambda _v: self._on_temp_edited())
        self.temp_hint = QLabel(ANTHROPIC_TEMP_HINT)
        self.temp_hint.setWordWrap(True)
        self.temp_hint.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.temp_hint, "muted")
        self.temp_hint.hide()
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        row.addWidget(self.temp_default_check)
        row.addWidget(self.temp_spin)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(self.temp_hint)
        return box

    def _set_temperature_widgets(self, value: float | None) -> None:
        checked = value is None
        self.temp_default_check.blockSignals(True)
        self.temp_spin.blockSignals(True)
        self.temp_default_check.setChecked(checked)
        self.temp_spin.setValue(
            _llm.DEFAULT_TEMPERATURE if value is None else max(_llm.TEMP_MIN, min(_llm.TEMP_MAX, float(value)))
        )
        self.temp_spin.setEnabled(not checked)
        self.temp_spin.blockSignals(False)
        self.temp_default_check.blockSignals(False)

    def _load_temperature(self, data: dict) -> None:
        if "temperature" in data:
            self._temp_touched = True
            self._temp_auto_switched = False
            self._set_temperature_widgets(data["temperature"])
        else:
            self._temp_touched = False
            self._temp_auto_switched = False
            self._set_temperature_widgets(_llm.default_temperature(data.get("url", "")))
        self.temp_hint.hide()

    def _refresh_openai_temp_hint(self) -> None:
        if self.form_api() != "openai":
            return
        url = self.url_edit.text()
        if not _llm.is_anthropic_url(url):
            self.temp_hint.hide()
        elif self._temp_auto_switched:
            self.temp_hint.setVisible(True)
        elif self._temp_touched and not self.temp_default_check.isChecked() and self.temp_spin.value() < 1.0:
            self.temp_hint.setVisible(True)
        else:
            self.temp_hint.hide()

    def _update_url_temperature(self) -> None:
        if self.form_api() == "anthropic":
            return
        if self._temp_touched:
            self._refresh_openai_temp_hint()
            return
        if _llm.is_anthropic_url(self.url_edit.text()):
            self._set_temperature_widgets(None)
            self._temp_auto_switched = True
        else:
            self._set_temperature_widgets(_llm.DEFAULT_TEMPERATURE)
            self._temp_auto_switched = False
        self._refresh_openai_temp_hint()

    def _on_temp_edited(self) -> None:
        self._temp_touched = True
        checked = self.temp_default_check.isChecked()
        if self.form_api() == "openai":
            self.temp_spin.setEnabled(not checked)
            self._refresh_openai_temp_hint()

    def form_temperature(self) -> float | None:
        return None if self.temp_default_check.isChecked() else round(self.temp_spin.value(), 2)

    def _batch_widget(self) -> QWidget:
        """Provider's own batch size; the lowest value ("default") = the size from General."""
        self.batch_spin = QSpinBox()
        self.batch_spin.setRange(0, BATCH_MAX)
        self.batch_spin.setSingleStep(100)
        self.batch_spin.setSuffix(" tokens")
        self.batch_spin.setToolTip("Input tokens per request for this provider. \"default\" = the batch size "
                                   "from General.\n" + BATCH_HINT)
        self._update_batch_default()
        hint = QLabel(BATCH_HINT + ".")
        hint.setWordWrap(True)
        set_role(hint, "muted")
        self.batch_hint = hint
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        row.addWidget(self.batch_spin)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(hint)
        return box

    def _general_batch(self) -> int:
        return clean_context(self.draft.get("batch_tokens")) or DEFAULT_BATCH

    def _update_batch_default(self) -> None:
        """The empty value shows the general batch size (it may change in the General tab)."""
        self.batch_spin.setSpecialValueText(f"default ({self._general_batch():,} tokens)")

    def form_batch(self) -> int | None:
        return self.batch_spin.value() or None

    def set_batch(self, value: int | None) -> None:
        value = clean_context(value) or 0
        self.batch_spin.setMaximum(max(BATCH_MAX, value))      # a bigger size from the config file stays as is
        self.batch_spin.setValue(value)

    def _parallel_widget(self) -> QWidget:
        self.parallel_spin = QSpinBox()
        self.parallel_spin.setRange(PARALLEL_MIN, PARALLEL_MAX)
        self.parallel_spin.setValue(PARALLEL_MIN)
        self.parallel_spin.setToolTip(PARALLEL_TOOLTIP)
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.parallel_spin)
        row.addStretch(1)
        return box

    def _rpm_widget(self) -> QWidget:
        self.rpm_spin = QSpinBox()
        self.rpm_spin.setRange(0, RPM_MAX)
        self.rpm_spin.setSpecialValueText("no limit")
        self.rpm_spin.setValue(0)
        self.rpm_spin.setToolTip(RPM_TOOLTIP)
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.rpm_spin)
        row.addStretch(1)
        return box

    def form_rpm(self) -> int:
        return self.rpm_spin.value()

    def set_rpm(self, value) -> None:
        self.rpm_spin.setValue(clean_rpm(value, 0))

    def form_parallel(self) -> int:
        return self.parallel_spin.value()

    def set_parallel(self, value: int | None) -> None:
        self.parallel_spin.setValue(clean_parallel(value, PARALLEL_MIN))

    def _reasoning_box(self) -> QGroupBox:
        box = QGroupBox("Reasoning")
        form = QFormLayout(box)
        self.reasoning_combo = QComboBox()
        for mode in reasoning.MODES:
            self.reasoning_combo.addItem(REASONING_LABELS[mode], mode)
        self.reasoning_combo.setToolTip("How much the model may \"think\" before answering. Off/Low/Medium/High "
                                        "need a test that found a working switch for this model.")
        self.reasoning_combo.currentIndexChanged.connect(lambda _i: self._on_reasoning_mode())
        self.test_reasoning_btn = QPushButton("Test reasoning…")
        self.test_reasoning_btn.setToolTip("Send a few tiny requests to find out which reasoning switch this "
                                           "provider's model honours (asks first, shows the estimated cost)")
        self.test_reasoning_btn.clicked.connect(self.on_test_button)
        row = QHBoxLayout()
        row.addWidget(self.reasoning_combo, 1)
        row.addWidget(self.test_reasoning_btn)
        self.reasoning_status = QLabel()
        self.reasoning_status.setWordWrap(True)
        self.reasoning_status.setTextFormat(Qt.TextFormat.PlainText)
        self.custom_extra_label = QLabel()
        self.custom_extra_label.setWordWrap(True)
        self.custom_extra_label.setTextFormat(Qt.TextFormat.PlainText)
        self.custom_extra_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.custom_extra_label.setToolTip("Everything added to each request body: the reasoning switch chosen "
                                           "above plus a manual \"request_extra\" from the config file (kept).")
        form.addRow("Mode:", row)
        form.addRow("", self.reasoning_status)
        form.addRow("Request:", self.custom_extra_label)
        self._reasoning_form = form
        return box

    def _model_widget(self) -> QWidget:
        """Searchable picker (models loaded from the server, or typed freely) + "Load models"."""
        self.model_picker = SearchableCombo()
        self.model_picker.lineEdit().setPlaceholderText("Search, or type a model name")
        self.model_picker.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.model_picker.entered.connect(self.choose_model)
        self.model_picker.picked.connect(self.choose_model)
        self.load_models_btn = QPushButton("Load models")
        self.load_models_btn.setToolTip("Fetch the model list from the server to choose another model "
                                        "(uses the URL above and the API key)")
        self.load_models_btn.clicked.connect(self.load_models)
        self.models_status = QLabel()
        self.models_status.setWordWrap(True)
        self.models_status.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.models_status, "muted")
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
        self.price_status.setTextFormat(Qt.TextFormat.PlainText)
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
        note.setTextFormat(Qt.TextFormat.PlainText)
        self.key_status = QLabel()
        self.key_status.setWordWrap(True)
        self.key_status.setTextFormat(Qt.TextFormat.PlainText)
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
            self._show_empty()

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
        self.empty_hint.hide()
        self.list.show()
        self.form_scroll.show()
        self.current = name
        self._duplicate_of, self._auto_name = None, ""
        data = form_part(self.providers[name])
        self.name_edit.setText(name)
        self._load_api(data)
        self.url_edit.setText(data["url"])
        self._update_url_warning()
        self._set_form(data["model"], data.get("price"), data.get("context"))
        self._load_temperature(data)
        self.set_batch(data.get("batch_tokens"))
        self.set_parallel(data.get("parallel"))
        self.set_rpm(data.get("rpm"))
        self._update_key_state()
        self._sync_api_state()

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
            return (any(f.text().strip() for f in fields) or bool(self.form_model())
                    or bool(self.form_batch()) or self.form_parallel() != PARALLEL_MIN or self.form_rpm() != 0
                    or self._temp_touched or self._api_touched)
        try:
            name, data = self._parse_form()
        except ProviderError:
            return True
        return name != self.current or data != form_part(self.providers[self.current])

    def _parse_form(self, for_save: bool = False) -> tuple[str, dict]:
        api_val = self.form_api()
        if api_val != "openai" or self._api_touched or self._api_auto_switched:
            api: object = api_val
        else:
            api = _UNSET
        if self._temp_touched or (api_val == "openai" and self._temp_auto_switched):
            temp: object = self.form_temperature()
        elif for_save and api_val == "openai" and _llm.is_anthropic_url(self.url_edit.text()):
            temp = None
        else:
            temp = _UNSET
        return parse_provider(self.name_edit.text(), self.url_edit.text(), self.form_model(),
                              self.price_in_edit.text(), self.price_out_edit.text(), self._form_context,
                              self.form_batch(), temperature=temp, api=api,
                              parallel=self.form_parallel(), rpm=self.form_rpm())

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
            self._set_models_status(f"{len(loaded)} chat models available on the server – type to search.")
        else:
            self.model_picker.set_models([])
            self._set_models_status(""            # hint in the Load models tooltip: saves a line
                                       if self.form_model() else
                                       "Type a model name, or press \"Load models\" to pick from the server.")

    def _set_models_status(self, text: str, role: str = "muted") -> None:
        self.models_status.setText(text)
        set_role(self.models_status, role)
        self.models_status.setVisible(bool(text))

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
            self.price_status.setVisible(True)
            return
        if p_in is None and p_out is None:
            self.price_status.setText("Price unknown – no cost estimate.")
        elif p_in is None or p_out is None:
            self.price_status.setText("Enter both prices, or leave both empty.")
        else:
            self.price_status.setText(short_price({"in": p_in, "out": p_out}) + " per 1M tokens")
        # a valid price only repeats the two fields: the line is hidden then (saves height)
        self.price_status.setVisible(p_in is None or p_out is None)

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
            self._set_models_status(f"Keyring error ({e}) – trying without a key.")
        self.load_models_btn.setEnabled(False)
        self.load_models_btn.setText("Loading…")
        self.setCursor(Qt.CursorShape.BusyCursor)
        self._fetch_url = url
        self._fetch_note = None
        self._fetch_job = fetch_models(url, key, self._on_models_loaded, self._on_models_failed,
                                       self._on_fetch_finished, on_resolved=self._on_fetch_url_resolved,
                                       api=self.form_api())

    def is_loading_models(self) -> bool:
        return self._fetch_job is not None

    def active_jobs(self) -> list[Job]:
        return [j for j in (self._probe_job, self._fetch_job) if j is not None and j.is_running()]

    def _on_fetch_url_resolved(self, resolved_url: str, note: str) -> None:
        if self._closed:
            return
        orig_url = self._fetch_url
        resolved_url = resolved_url.strip().rstrip("/")
        self._fetch_url = resolved_url
        if self.url_edit.text().strip().rstrip("/") == orig_url:
            self._fetch_note = note
            self.url_edit.setText(resolved_url)

    def _on_models_loaded(self, models: object) -> None:
        if self._closed:
            return
        url = self._fetch_url
        note, self._fetch_note = self._fetch_note, None
        models = chat_models(models)
        self._loaded_models[url] = models
        if self.url_edit.text().strip().rstrip("/") != url:     # form changed meanwhile: keep for later
            return
        self._refresh_picker()
        if note:
            status = self.models_status.text()
            self._set_models_status(f"{note}\n{status}" if status else note, role="warning")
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
        if self._closed:
            return
        QMessageBox.warning(self, "Load models", f"Could not load the model list.\n\n{message}")

    def _on_fetch_finished(self) -> None:
        self._fetch_job = None
        if self._closed:
            return
        self.load_models_btn.setEnabled(True)
        self.load_models_btn.setText("Load models")
        self.unsetCursor()

    # ---------------------------------------------------------- reasoning
    def reasoning_state(self) -> reasoning.ReasoningState | None:
        """Reasoning state of the stored provider shown in the form (None for a new provider)."""
        if self.current not in self.providers:
            return None
        return reasoning.state(self.providers[self.current])

    def reasoning_mode(self) -> str:
        return self.reasoning_combo.currentData() or "default"

    def _update_reasoning(self) -> None:
        """Combo (untested options disabled), test status and a manual request_extra of the provider."""
        st = self.reasoning_state()
        allowed = set(st.modes) if st is not None else {"default"}
        tested = st is not None and bool(st.tested) and not st.stale
        model = self.reasoning_combo.model()
        self.reasoning_combo.blockSignals(True)
        for i in range(self.reasoning_combo.count()):
            mode = self.reasoning_combo.itemData(i)
            item = model.item(i)
            ok = mode in allowed
            item.setEnabled(ok)
            if ok:
                tip = ""
            elif tested:
                tip = "The last test found no working switch for this – run the test again to retry"
            else:
                tip = RUN_TEST_FIRST
            item.setToolTip(tip)
        mode = st.mode if st is not None else "default"
        self.reasoning_combo.setCurrentIndex(max(0, self.reasoning_combo.findData(mode)))
        self.reasoning_combo.blockSignals(False)
        stored = st is not None
        is_claude = self.form_api() == "anthropic"
        self.reasoning_combo.setEnabled(stored and not self.is_testing())
        if is_claude:
            self.test_reasoning_btn.setEnabled(False)
            self.test_reasoning_btn.setToolTip(reasoning.CLAUDE_NO_TEST_MSG)
        else:
            self.test_reasoning_btn.setEnabled(stored or self.is_testing())
            self.test_reasoning_btn.setToolTip(TEST_REASONING_TIP)
        self.reasoning_status.setText(self._reasoning_text(st))
        custom = request_text(self.providers.get(self.current, {})) if stored else ""
        self.custom_extra_label.setText(custom)
        self._reasoning_form.setRowVisible(self.custom_extra_label, bool(custom))

    def _reasoning_text(self, st: reasoning.ReasoningState | None) -> str:
        if self.is_testing():
            return "Testing… (the result is stored in the draft – press OK to save it)"
        if self.form_api() == "anthropic":
            if st is None:
                return "Apply the provider first, then choose the effort level."
            if st.note:
                return st.note
            return "Claude API: choose the effort level directly (no test needed)."
        if st is None:
            return "Apply the provider first, then run the test."
        if st.stale or st.note:
            return st.note
        if not st.tested:
            return "Not tested yet – the model's default is used. " + RUN_TEST_FIRST + " to switch reasoning off."
        found = []
        if "off" in st.modes:
            labels = {v.name: v.label for v in reasoning.VARIANTS}
            found.append(f"off via {labels.get(st.off_variant, st.off_variant) or 'a switch'}")
        if any(m in st.modes for m in reasoning.LEVELS):
            found.append(f"effort levels via {st.effort_variant}")
        what = "; ".join(found) if found else "no working switch found"
        return f"Tested {st.tested} with {st.model}: {what}."

    def _on_reasoning_mode(self) -> None:
        if self.current not in self.providers:
            return
        try:
            reasoning.set_mode(self.providers[self.current], self.reasoning_mode())
        except ValueError as e:
            QMessageBox.warning(self, "Reasoning", str(e))
        self._update_reasoning()

    def set_reasoning_mode(self, mode: str) -> bool:
        """Choose a mode like the user would (False if that option is disabled)."""
        index = self.reasoning_combo.findData(mode)
        if index < 0 or not self.reasoning_combo.model().item(index).isEnabled():
            return False
        self.reasoning_combo.setCurrentIndex(index)
        return True

    def is_testing(self) -> bool:
        return self._probe_job is not None

    def on_test_button(self) -> None:
        if self.is_testing():
            self.stop_test()
        else:
            self.test_reasoning()

    def confirm_probe(self, model: str, est: reasoning.ProbeEstimate) -> bool:
        """Ask before the test sends requests (tests patch this)."""
        cost = approx_cost(est.usd) if est.usd is not None else "unknown (no price set)"
        answer = QMessageBox.question(
            self, "Test reasoning",
            f"The test sends up to {est.requests} small requests to {model} "
            f"(about {est.prompt_tokens:,} input + {est.completion_tokens:,} output tokens at most).\n\n"
            f"Estimated cost: {cost}\n\nRun the test?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def test_reasoning(self) -> bool:
        """Confirm the cost, then probe the stored provider's model in the background. False = not started."""
        if self.is_testing():
            return False
        if self.form_dirty() and not self.apply_form():
            return False
        name = self.current
        if name not in self.providers:
            QMessageBox.warning(self, "Test reasoning", "Apply the provider first.")
            return False
        data = form_part(self.providers[name])
        if _llm.provider_api(data) == "anthropic":
            return False
        if not data["model"]:
            QMessageBox.warning(self, "Test reasoning", "Choose a model for this provider first.")
            return False
        est = reasoning.estimate_probe_cost(data.get("price"))
        if not self.confirm_probe(data["model"], est):
            return False
        try:
            key = self._fetch_key()
        except Exception:                           # keyring failure: try without a key
            key = ""
        lang = self.draft.get("target_language", "")
        language = LANG_NAMES.get(lang, lang) or "German"
        orig_url = data["url"]
        model = data["model"]

        def run(log, should_stop):
            resolved_url, note = _llm.resolve_api_url(orig_url, key)
            client = _llm.make_client({**data, "url": resolved_url}, key)   # without the provider's current switches
            _llm.attach_run(client, should_stop, log)
            res = reasoning.probe(client, model, language=language, log=log, should_stop=should_stop)
            return res, resolved_url, note
        job = Job(run, self)
        job.done.connect(lambda payload, n=name, u=orig_url: self._on_probe_done(n, payload, u))
        job.failed.connect(self._on_probe_failed)
        job.finished.connect(self._on_probe_finished)
        self._probe_job = job
        self.test_reasoning_btn.setText("Stop test")
        self.test_reasoning_btn.setIcon(icon("stop"))
        self._update_reasoning()
        self.setCursor(Qt.CursorShape.BusyCursor)
        job.start()
        return True

    def stop_test(self) -> None:
        if self._probe_job is not None:
            self._probe_job.cancel()
            self.reasoning_status.setText("Stopping after the current request…")
            self.test_reasoning_btn.setEnabled(False)

    def wait_for_test(self, ms: int = 30000) -> None:
        """Stop a running test and wait for it (closing the dialog)."""
        job = self._probe_job
        if job is not None:
            job.cancel()
            job.wait(ms)

    def _on_probe_done(self, name: str, payload: object, orig_url: str = "") -> None:
        if self._closed:
            return
        if isinstance(payload, tuple) and len(payload) == 3:
            result, resolved_url, note = payload
        else:
            result, resolved_url, note = payload, "", None
        if not isinstance(result, reasoning.ProbeResult):
            return
        if note and self.current == name and self.url_edit.text().strip().rstrip("/") == orig_url:
            self.url_edit.setText(resolved_url.strip().rstrip("/"))
            status = self.models_status.text()
            self._set_models_status(f"{note}\n{status}" if status else note, role="warning")
        self.last_probe = result
        if name in self.providers:
            stored = self.providers[name]
            if stored.get("model") == result.model:     # the form may have changed the model meanwhile
                stored["reasoning"] = result.to_config()
        self.show_probe_result(result)

    def show_probe_result(self, result: reasoning.ProbeResult) -> None:
        """Result table (tests patch this to avoid the modal dialog)."""
        dialog = ProbeResultDialog(result, self)
        dialog.exec()
        dialog.deleteLater()

    def _on_probe_failed(self, message: str) -> None:
        if self._closed:
            return
        QMessageBox.warning(self, "Test reasoning", f"The reasoning test failed.\n\n{message}")

    def _on_probe_finished(self) -> None:
        job, self._probe_job = self._probe_job, None
        if job is not None:
            job.wait(5000)
            job.deleteLater()
        self.unsetCursor()
        self.test_reasoning_btn.setText("Test reasoning…")
        self.test_reasoning_btn.setIcon(QIcon())
        self._update_reasoning()

    # ------------------------------------------------------------ actions
    def on_new(self) -> None:
        """"New" button: keep unapplied edits unless the user applies or discards them."""
        if self._resolve_unsaved():
            self.new_provider()

    def _show_empty(self) -> None:
        self.current = None
        self._duplicate_of, self._auto_name = None, ""
        self._set_list_row(None)
        self._load_api({"url": ""})
        for f in (self.name_edit, self.url_edit):
            f.clear()
        self._update_url_warning()
        self._set_form("", None, None)
        self._load_temperature({"url": ""})
        self.set_batch(None)
        self.set_parallel(None)
        self.set_rpm(None)
        self._update_key_state()
        self._sync_api_state()
        self.list.hide()
        self.form_scroll.hide()
        self.empty_hint.show()

    def new_provider(self) -> None:
        self.empty_hint.hide()
        self.list.show()
        self.form_scroll.show()
        self.current = None
        self._duplicate_of, self._auto_name = None, ""
        self._set_list_row(None)
        self._load_api({"url": ""})
        for f in (self.name_edit, self.url_edit):
            f.clear()
        self._update_url_warning()
        self._set_form("", None, None)
        self._load_temperature({"url": ""})
        self.set_batch(None)
        self.set_parallel(None)
        self.set_rpm(None)
        self.name_edit.setFocus()
        self._update_key_state()
        self._sync_api_state()

    def duplicate_provider(self) -> None:
        """Start a copy of the selected provider: same URL (and API key on OK), pick another model."""
        source = self.current
        if source is None or not self._resolve_unsaved():
            return
        data = form_part(self.providers[source])
        self.new_provider()
        self._duplicate_of = source
        self._load_api(data)
        self.url_edit.setText(data["url"])
        self._load_temperature(data)
        self.set_batch(data.get("batch_tokens"))
        self.set_parallel(data.get("parallel"))
        self.set_rpm(data.get("rpm"))
        self._sync_api_state()
        self._auto_name = duplicate_name(source, "", self.providers)
        self.name_edit.setText(self._auto_name)
        self._update_key_state()
        self._set_models_status("Pick the model for the copy." if self._loaded_for_url() is not None
                                   else "Pick the model for the copy – press \"Load models\" to list them.")
        self.open_picker()
        if self._loaded_for_url() is None and self.isVisible():
            self.load_models()

    def apply_form(self, select: str | None = None) -> bool:
        """Validate the form and store it in the draft. Returns False (and warns) if invalid.

        `select`: provider to show afterwards (default: the applied one)."""
        try:
            name, data = self._parse_form(for_save=True)
            if name != self.current and name in self.providers:
                raise ProviderError(f"A provider named \"{name}\" already exists.")
        except ProviderError as e:
            QMessageBox.warning(self, "Invalid provider", str(e))
            return False
        old = self.current
        extra = {}
        if old is not None:
            extra = {k: v for k, v in self.providers[old].items() if k not in FORM_KEYS + OBSOLETE_KEYS}
        elif self._duplicate_of in self.providers:
            # a copy keeps manual request fields, but not the reasoning test (made for the other model)
            source = self.providers[self._duplicate_of]
            extra = {k: copy.deepcopy(v) for k, v in source.items()
                     if k not in FORM_KEYS + OBSOLETE_KEYS + DUPLICATE_DROPS}
            test = source.get("reasoning")
            if isinstance(test, dict) and test.get("model") == data["model"]:
                extra["reasoning"] = copy.deepcopy(test)        # same model: the test still applies
        if old is not None and old != name:
            self.providers.pop(old)
            if self.draft.get("default_provider") == old:
                self.draft["default_provider"] = name
            if old in self.pending_key_copies:
                self.pending_key_copies[name] = self.pending_key_copies.pop(old)
            if old in self._migrated_copies:
                self._migrated_copies.discard(old)
                self._migrated_copies.add(name)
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
        if keystore.has_env_key(old):               # key comes from the environment, not the keyring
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


class _ProbeItem(QTableWidgetItem):
    def __init__(self, text: str, chosen: bool = False):
        super().__init__(text)
        self._chosen = chosen

    def data(self, role: int = Qt.ItemDataRole.DisplayRole):
        if self._chosen and role == Qt.ItemDataRole.BackgroundRole:
            return QBrush(QColor(current_tokens().success_bg))
        return super().data(role)


class ProbeResultDialog(QDialog):
    """Table of a reasoning test: variant, works?, reasoning tokens, output tokens, seconds."""
    HEADERS = ("Variant", "Works?", "Reasoning tokens", "Output tokens", "Seconds")

    def __init__(self, result: reasoning.ProbeResult, parent=None):
        super().__init__(parent)
        self.result = result
        self.setWindowTitle(f"Reasoning test – {result.model}")
        lay = QVBoxLayout(self)
        head = QLabel(self._headline(result))
        head.setWordWrap(True)
        head.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(head)
        specs = self._row_specs(result)
        self.table = QTableWidget(len(specs), len(self.HEADERS))
        self.table.setHorizontalHeaderLabels(list(self.HEADERS))
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)      # no "focused" first cell on open
        for r, (values, chosen) in enumerate(specs):
            for c, v in enumerate(values):
                item = _ProbeItem(v, chosen=chosen)
                if c >= 2:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if chosen:                                       # the switch that will be used
                    f = item.font()
                    f.setBold(True)
                    item.setFont(f)
                self.table.setItem(r, c, item)
        hdr = self.table.horizontalHeader()
        hdr.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in range(1, len(self.HEADERS)):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        # as tall as the rows (up to 14, then it scrolls): no half-empty table
        fit = hdr.sizeHint().height() + self.table.verticalHeader().defaultSectionSize() * min(len(specs), 14) \
            + 2 * self.table.frameWidth() + 6
        self.table.setMinimumHeight(min(fit, 260))
        self.table.setMaximumHeight(fit)
        lay.addWidget(self.table)
        notes = [n for n in result.notes]
        if notes:
            note = QLabel("\n".join(notes))
            note.setWordWrap(True)
            note.setTextFormat(Qt.TextFormat.PlainText)
            lay.addWidget(note)
        foot = QLabel("The result is stored in the settings draft – press OK in Settings to save it.")
        foot.setWordWrap(True)
        lay.addWidget(foot)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        lay.addWidget(buttons)
        buttons.button(QDialogButtonBox.StandardButton.Close).setFocus()
        self.resize(720, self.sizeHint().height())

    @staticmethod
    def _headline(r: reasoning.ProbeResult) -> str:
        parts = []
        parts.append(f"Best 'off' switch: {r.off.label}." if r.off else "No working 'off' switch found.")
        parts.append(f"Effort levels via {r.effort_variant}." if r.effort else "No working effort levels found.")
        if r.stopped:
            parts.append("The test was stopped early.")
        pt, ct = r.usage
        parts.append(f"Tokens used by the test: {pt:,} in / {ct:,} out.")
        return " ".join(parts)

    @staticmethod
    def _row_specs(r: reasoning.ProbeResult) -> list[tuple[tuple[str, ...], bool]]:
        def row(v: reasoning.VariantResult, label: str, works: str) -> tuple[str, ...]:
            ok = v.status == "ok"
            # a timeout/HTTP error took real time; "not supported" was answered at once
            secs = f"{v.seconds:.1f}" if ok or v.status == "http_error" else "–"
            return (label, works, f"{v.reasoning_tokens:,}" if ok else "–",
                    f"{v.completion_tokens:,}" if ok else "–", secs)
        base = r.baseline
        out: list[tuple[tuple[str, ...], bool]] = [
            (row(base, "Baseline (no switch)", "baseline" if base.status == "ok" else variant_works(base, base)), False)
        ]
        chosen_off = r.off.name if r.off else ""
        for v in r.results:
            works = variant_works(v, base)
            is_chosen = bool(chosen_off) and v.name == chosen_off
            if is_chosen:
                works += " (chosen)"
            out.append((row(v, v.label, works), is_chosen))
        for v in r.effort_results:
            works = variant_works(v, base)
            is_chosen = bool(r.effort) and v.name == r.effort_variant
            if is_chosen:
                works = "yes (used)"
            out.append((row(v, f"{v.label} = {v.level}", works), is_chosen))
        return out

    @classmethod
    def rows(cls, r: reasoning.ProbeResult) -> list[tuple[str, ...]]:
        return [cells for cells, _chosen in cls._row_specs(r)]


class GamesTab(QWidget):
    """One box per game (single-instance plugins and added game instances); \"Add game…\" adds game
    instances, \"Remove\" drops one from the draft (its data folder stays). Applied on OK."""

    def __init__(self, draft: dict, plugins: dict, parent=None):
        super().__init__(parent)
        self.draft = draft
        self.plugins = plugins
        self.path_edits: dict[str, QLineEdit] = {}
        self.source_combos: dict[str, QComboBox] = {}
        self.wrap_combos: dict[str, QComboBox] = {}
        self.reference_checks: dict[str, QCheckBox] = {}
        self.remove_buttons: dict[str, QPushButton] = {}
        self.boxes: dict[str, QGroupBox] = {}
        self.removed: list[str] = []
        top = QHBoxLayout()
        self.empty_hint = QLabel(NO_GAMES_HINT)
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.empty_hint, "muted")
        top.addWidget(self.empty_hint, 1)
        self._top_spacer = QWidget()
        self._top_spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        top.addWidget(self._top_spacer, 1)
        self.add_button = QPushButton("Add game…")
        self.add_button.setToolTip("Add a game")
        self.add_button.clicked.connect(self.add_game)
        self.add_button.setEnabled(bool(plugins))
        top.addWidget(self.add_button)
        self.inner = QWidget()
        self._boxes_layout = QVBoxLayout(self.inner)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.inner)
        self._empty_spacer = QWidget()
        self._empty_spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        outer = QVBoxLayout(self)
        outer.addLayout(top)
        outer.addWidget(self.scroll, 1)
        outer.addWidget(self._empty_spacer, 1)
        self._build_boxes()

    # ------------------------------------------------------------------ boxes
    def _build_boxes(self) -> None:
        lay = self._boxes_layout
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self.path_edits.clear()
        self.source_combos.clear()
        self.wrap_combos.clear()
        self.reference_checks.clear()
        self.remove_buttons.clear()
        self.boxes.clear()
        ids = game_ids(self.draft, self.plugins)
        has_games = bool(ids)
        self.empty_hint.setVisible(not has_games)
        self._top_spacer.setVisible(has_games)
        self.scroll.setVisible(has_games)
        self._empty_spacer.setVisible(not has_games)
        for gid in ids:
            box = self._game_box(gid, self.plugins[game_plugin_id(gid)])
            self.boxes[gid] = box
            lay.addWidget(box)
        lay.addStretch(1)

    def _game_box(self, gid: str, plugin) -> QGroupBox:
        instance = is_instance_id(gid)
        box = QGroupBox(game_display_name(self.draft, self.plugins, gid) if instance else (plugin.name or gid))
        form = QFormLayout(box)
        install, text = self._detect(gid, plugin)
        detected = QLabel(text)
        detected.setTextFormat(Qt.TextFormat.PlainText)
        detected.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        detected.setWordWrap(True)
        edit = QLineEdit(self._entry(gid).get("game_path", ""))
        edit.setPlaceholderText("folder of the game (required)" if instance else "empty = detect automatically")
        browse = QPushButton("Browse...")
        browse.clicked.connect(lambda _=False, p=gid: self.browse(p))
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        row.addWidget(browse)
        form.addRow("Detected:", detected)
        form.addRow("Game folder:", row)
        self.path_edits[gid] = edit
        langs = source_language_choices(plugin, install)
        if len(langs) > 1:
            combo = QComboBox()
            for lang in langs:
                combo.addItem(lang, lang)
            stored = self._entry(gid).get("source_language")
            if isinstance(stored, str) and combo.findData(stored) >= 0:
                combo.setCurrentIndex(combo.findData(stored))
            combo.setToolTip("Language the game's texts are translated from")
            form.addRow("Source language:", combo)
            self.source_combos[gid] = combo
        if supports_word_wrap(plugin):
            wrap_combo = QComboBox()
            wrap_info = game_word_wrap_info(plugin, install)
            if wrap_info is None:
                plugin_text = "Word wrap by the game's plugin"
            elif wrap_info:
                plugin_text = f"Word wrap by the game's plugin ({wrap_info})"
            else:
                plugin_text = "Word wrap by the game's plugin (none found)"
            wrap_combo.addItem("Auto – Lokingual breaks the lines", "auto")
            wrap_combo.addItem(plugin_text, "wordwrap")
            wrap_combo.addItem("Off – keep the translation's line breaks", "off")
            stored_wrap = self._entry(gid).get("word_wrap")
            idx = wrap_combo.findData(stored_wrap) if isinstance(stored_wrap, str) else -1
            wrap_combo.setCurrentIndex(idx if idx >= 0 else 0)
            wrap_combo.setToolTip(WORD_WRAP_TOOLTIP)
            form.addRow("Word wrap:", wrap_combo)
            self.wrap_combos[gid] = wrap_combo
        if is_multi_instance(plugin):            # games with their own translations (RPG Maker SRD)
            ref_check = QCheckBox(REFERENCE_LABEL)
            ref_check.setChecked(self._entry(gid).get("use_reference") is True)
            ref_check.setToolTip(REFERENCE_TOOLTIP)
            form.addRow("", ref_check)
            self.reference_checks[gid] = ref_check
        remove = QPushButton("Remove")
        remove.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        _fit(remove)
        remove.setToolTip("Remove this game from Lokingual (its translation memory and scan stay on disk)")
        remove.clicked.connect(lambda _=False, p=gid: self.remove_game(p))
        form.addRow("", remove)
        self.remove_buttons[gid] = remove
        return box

    def _entry(self, gid: str) -> dict:
        games = self.draft.get("games") if isinstance(self.draft.get("games"), dict) else {}
        entry = games.get(gid)
        return entry if isinstance(entry, dict) else {}

    def _detect(self, gid: str, plugin) -> tuple[object, str]:
        """(first install or None, \"Detected:\" text). Single-instance plugins: what automatic
        detection finds (without the manual folder); game instances: the game in their folder."""
        settings = dict(self._entry(gid))
        auto = dict(settings)
        if not is_instance_id(gid):
            auto.pop("game_path", None)
        try:
            installs = plugin.detect(auto)
        except Exception as e:                      # detection must never break the dialog
            return None, f"Detection failed: {e}"
        install = installs[0] if installs else None
        if auto != settings:                        # the game actually used: the manual folder
            try:
                found = plugin.detect(settings)
                install = found[0] if found else None
            except Exception:
                install = None
        if not installs:
            return install, "Not found"
        first = installs[0]
        return install, f"{first.path} ({first.version})" if first.version else first.path

    def _detected(self, plugin) -> str:
        return self._detect(plugin.id, plugin)[1]

    def browse(self, pid: str) -> None:
        edit = self.path_edits[pid]
        folder = QFileDialog.getExistingDirectory(self, "Select game folder", edit.text())
        if folder:
            edit.setText(folder)

    # ------------------------------------------------------------------ add / remove
    def add_game(self) -> list[str]:
        from .new_game_dialog import NewGameDialog
        self._sync_draft()
        dialog = NewGameDialog(self.draft, self.plugins, self)
        try:
            added = list(dialog.added) if dialog.exec() == QDialog.DialogCode.Accepted else []
        finally:
            dialog.deleteLater()
        if added:
            self._build_boxes()
        return added

    def confirm_remove(self, name: str, folder: str) -> bool:
        """Ask before removing a game (tests patch this)."""
        b = QMessageBox.StandardButton
        answer = QMessageBox.question(
            self, "Remove game",
            f"Remove '{name}' from Lokingual? Its translation memory and scan stay on disk in {folder}; "
            f"the game folder is not touched.", b.Yes | b.No, b.No)
        return answer == b.Yes

    def remove_game(self, gid: str) -> bool:
        name = game_display_name(self.draft, self.plugins, gid)
        if not self.confirm_remove(name, game_data_dir(gid)):
            return False
        self._sync_draft()
        try:
            remove_game(self.draft, gid)
        except (KeyError, ValueError):
            return False
        self.removed.append(gid)
        self._build_boxes()
        return True

    # ------------------------------------------------------------------ write back
    def _sync_draft(self) -> None:
        """Copy the edited fields into the draft (no checks)."""
        games = self.draft.setdefault("games", {})
        for pid, edit in self.path_edits.items():
            path = edit.text().strip()
            settings = games.setdefault(pid, {})
            if path:
                settings["game_path"] = path
            elif not is_instance_id(pid):
                settings.pop("game_path", None)
        for gid, combo in self.source_combos.items():
            games.setdefault(gid, {})["source_language"] = combo.currentData()
        for gid, combo in self.wrap_combos.items():
            settings = games.setdefault(gid, {})
            val = combo.currentData()
            if val != "auto" or "word_wrap" in settings:
                settings["word_wrap"] = val
        for gid, check in self.reference_checks.items():
            settings = games.setdefault(gid, {})
            if check.isChecked():
                settings["use_reference"] = True
            elif "use_reference" in settings:
                settings["use_reference"] = False

    def write_back(self) -> bool:
        empty = [gid for gid, edit in self.path_edits.items() if is_instance_id(gid) and not edit.text().strip()]
        if empty:
            names = ", ".join(game_display_name(self.draft, self.plugins, g) for g in empty)
            QMessageBox.warning(self, "Game folder missing",
                                f"Set the game folder of {names}, or remove the game.")
            return False
        self._sync_draft()
        return True


class GeneralTab(QWidget):
    APPEARANCE_CHOICES = (("system", "Follow system"), ("light", "Light"), ("dark", "Dark"))
    TIER_HEADERS = ("Up to (chars)", "+ %", "Min + chars")

    def __init__(self, draft: dict, plugins: dict, parent=None, on_theme_preview=None):
        super().__init__(parent)
        self.draft = draft
        self._on_theme_preview = on_theme_preview
        self.lang_combo = QComboBox()
        for code, name in sorted(self._languages(plugins).items()):
            self.lang_combo.addItem(f"{code} – {name}" if name else code, code)
        current = draft.get("target_language", "")
        if current and self.lang_combo.findData(current) < 0:
            self.lang_combo.addItem(current, current)
        self.lang_combo.setCurrentIndex(max(0, self.lang_combo.findData(current)))
        self.lang_combo.setMaximumWidth(460)
        self.batch_spin = QSpinBox()
        batch = int(draft.get("batch_tokens", 2000))
        self.batch_spin.setRange(min(BATCH_MIN, max(1, batch)), max(BATCH_MAX, batch))   # keep a size set elsewhere
        self.batch_spin.setSingleStep(100)
        self.batch_spin.setSuffix(" tokens")
        self.batch_spin.setValue(batch)
        self.batch_spin.setMaximumWidth(460)
        raw_limit = draft.get("length_limit", True)
        limit_on = raw_limit if isinstance(raw_limit, bool) else bool(raw_limit)
        self.length_check = QCheckBox("Limit translation length")
        self.length_check.setChecked(limit_on)
        self.length_check.setToolTip(LENGTH_TOOLTIP)
        self.tiers_table = QTableWidget(0, len(self.TIER_HEADERS))
        self.tiers_table.setHorizontalHeaderLabels(list(self.TIER_HEADERS))
        self.tiers_table.verticalHeader().setVisible(False)
        self.tiers_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tiers_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tiers_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tiers_table.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.tiers_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.tiers_table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.tiers_table.setMaximumWidth(460)
        self.tiers_table.setToolTip(LENGTH_TOOLTIP)
        self.tiers_table.itemSelectionChanged.connect(self._update_tier_buttons)
        self.add_tier_btn = QPushButton("Add tier")
        self.remove_tier_btn = QPushButton("Remove tier")
        for b in (self.add_tier_btn, self.remove_tier_btn):
            b.setAutoDefault(False)
            b.setDefault(False)
        _fit(self.add_tier_btn, self.remove_tier_btn)
        self.add_tier_btn.clicked.connect(self.add_tier)
        self.remove_tier_btn.clicked.connect(self.remove_tier)
        self.tiers_warning = QLabel()
        self.tiers_warning.setWordWrap(True)
        self.tiers_warning.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.tiers_warning, "warning")
        self.tiers_warning.hide()
        self.length_check.toggled.connect(self._on_length_toggled)
        self._set_tiers(clean_tiers(draft.get("length_tiers", DEFAULT_TIERS)))
        self._on_length_toggled(limit_on)
        btn_row = QHBoxLayout()
        btn_row.addWidget(self.add_tier_btn)
        btn_row.addWidget(self.remove_tier_btn)
        btn_row.addStretch(1)
        length_box = QVBoxLayout()
        length_box.setContentsMargins(0, 0, 0, 0)
        length_box.addWidget(self.length_check)
        length_box.addWidget(self.tiers_table)
        length_box.addLayout(btn_row)
        length_box.addWidget(self.tiers_warning)
        self.theme_combo = QComboBox()
        for mode, label in self.APPEARANCE_CHOICES:
            self.theme_combo.addItem(label, mode)
        theme_idx = self.theme_combo.findData(draft.get("theme", "system"))
        self.theme_combo.setCurrentIndex(theme_idx if theme_idx >= 0 else 0)
        self.theme_combo.setMaximumWidth(460)
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        form = QFormLayout(self)
        form.addRow("Target language:", self.lang_combo)
        form.addRow("Batch size:", self.batch_spin)
        form.addRow("Max length:", length_box)
        form.addRow("Appearance:", self.theme_combo)
        form.setItem(
            form.rowCount(),
            QFormLayout.ItemRole.SpanningRole,
            QSpacerItem(0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding),
        )

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
            for r in range(self.tiers_table.rowCount()):
                for c in range(self.tiers_table.columnCount()):
                    if self.tiers_table.cellWidget(r, c) is obj:
                        if self.tiers_table.currentRow() != r:
                            self.tiers_table.selectRow(r)
                        break
        return super().eventFilter(obj, event)

    def _on_length_toggled(self, on: bool) -> None:
        self.tiers_table.setEnabled(on)
        self.add_tier_btn.setEnabled(on)
        self._update_tier_buttons()

    def _can_remove_tier(self) -> bool:
        n = self.tiers_table.rowCount()
        row = self.tiers_table.currentRow()
        return n > 1 and 0 <= row < n - 1

    def _update_tier_buttons(self) -> None:
        self.remove_tier_btn.setEnabled(self.length_check.isChecked() and self._can_remove_tier())

    def _update_table_height(self) -> None:
        hdr_h = self.tiers_table.horizontalHeader().sizeHint().height()
        row_h = max(self.tiers_table.verticalHeader().defaultSectionSize(), 30)
        self.tiers_table.verticalHeader().setDefaultSectionSize(row_h)
        visible = max(1, min(self.tiers_table.rowCount(), 6))
        h = hdr_h + row_h * visible + 2 * self.tiers_table.frameWidth() + 4
        self.tiers_table.setMinimumHeight(h)
        self.tiers_table.setMaximumHeight(h)

    def _set_tiers(self, tiers: list[Tier] | tuple[Tier, ...], select_row: int | None = None) -> None:
        self.tiers_table.setRowCount(0)
        self.tiers_table.setRowCount(len(tiers))
        for r, (up_to, pct, min_extra) in enumerate(tiers):
            if up_to is None:
                item = QTableWidgetItem("longer")
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                self.tiers_table.setItem(r, 0, item)
            else:
                up_spin = QSpinBox()
                up_spin.setRange(UP_TO_MIN, UP_TO_MAX)
                up_spin.setValue(up_to)
                up_spin.installEventFilter(self)
                up_spin.valueChanged.connect(lambda _v: self._on_tiers_edited())
                self.tiers_table.setCellWidget(r, 0, up_spin)
            pct_spin = QSpinBox()
            pct_spin.setRange(PERCENT_MIN, PERCENT_MAX)
            pct_spin.setSuffix(" %")
            pct_spin.setValue(pct)
            pct_spin.installEventFilter(self)
            pct_spin.valueChanged.connect(lambda _v: self._on_tiers_edited())
            self.tiers_table.setCellWidget(r, 1, pct_spin)
            min_spin = QSpinBox()
            min_spin.setRange(MIN_EXTRA_MIN, MIN_EXTRA_MAX)
            min_spin.setValue(min_extra)
            min_spin.installEventFilter(self)
            min_spin.valueChanged.connect(lambda _v: self._on_tiers_edited())
            self.tiers_table.setCellWidget(r, 2, min_spin)
        self._update_table_height()
        if select_row is None:
            select_row = max(0, len(tiers) - 2) if len(tiers) > 1 else 0
        if len(tiers):
            self.tiers_table.selectRow(max(0, min(select_row, len(tiers) - 1)))
        self._update_tier_buttons()
        self._update_duplicate_warning()

    def raw_tiers(self) -> list[Tier]:
        out: list[Tier] = []
        for r in range(self.tiers_table.rowCount()):
            up_w = self.tiers_table.cellWidget(r, 0)
            pct_w = self.tiers_table.cellWidget(r, 1)
            min_w = self.tiers_table.cellWidget(r, 2)
            up_to = up_w.value() if isinstance(up_w, QSpinBox) else None
            pct = pct_w.value() if isinstance(pct_w, QSpinBox) else 0
            min_extra = min_w.value() if isinstance(min_w, QSpinBox) else 0
            out.append((up_to, pct, min_extra))
        return out

    def duplicate_up_tos(self) -> list[int]:
        seen: set[int] = set()
        dups: list[int] = []
        for up_to, _, _ in self.raw_tiers():
            if up_to is None:
                continue
            if up_to in seen and up_to not in dups:
                dups.append(up_to)
            seen.add(up_to)
        return dups

    def _update_duplicate_warning(self) -> bool:
        dups = self.duplicate_up_tos()
        if dups:
            vals = ", ".join(str(v) for v in dups)
            self.tiers_warning.setText(
                f"Duplicate 'Up to' value ({vals} chars) – give each tier a distinct character count."
            )
            self.tiers_warning.setVisible(True)
            return False
        self.tiers_warning.clear()
        self.tiers_warning.setVisible(False)
        return True

    def _on_tiers_edited(self) -> None:
        self._update_duplicate_warning()

    def add_tier(self) -> None:
        cur = self.raw_tiers()
        if not cur:
            cur = list(DEFAULT_TIERS)
        open_tier = cur[-1]
        bounded = cur[:-1]
        if bounded and bounded[-1][0] is not None:
            prev_up, prev_pct, prev_min = bounded[-1]
            new_tier: Tier = (min(UP_TO_MAX, prev_up + 20), prev_pct, prev_min)
        else:
            new_tier = (20, open_tier[1], open_tier[2])
        self._set_tiers([*bounded, new_tier, open_tier], select_row=len(bounded))

    def remove_tier(self) -> None:
        if not self._can_remove_tier():
            return
        row = self.tiers_table.currentRow()
        cur = self.raw_tiers()
        del cur[row]
        next_sel = min(row, len(cur) - 2) if len(cur) > 1 else 0
        self._set_tiers(cur, select_row=next_sel)

    def _on_theme_changed(self, _index: int = 0) -> None:
        mode = self.theme_combo.currentData() or "system"
        self.draft["theme"] = mode
        if self._on_theme_preview is not None:
            self._on_theme_preview(mode)
        else:
            app = QApplication.instance()
            if isinstance(app, QApplication):
                apply_theme(app, mode)

    @staticmethod
    def _languages(plugins: dict) -> dict[str, str]:
        langs: dict[str, str] = {}
        for plugin in plugins.values():
            for code, name in plugin.languages.items():
                langs.setdefault(code, name)
        return langs

    def write_back(self) -> bool:
        if not self._update_duplicate_warning():
            return False
        code = self.lang_combo.currentData()
        if code:
            self.draft["target_language"] = code
        self.draft["batch_tokens"] = self.batch_spin.value()
        self.draft["length_limit"] = self.length_check.isChecked()
        cleaned = clean_tiers(self.raw_tiers())
        self.draft["length_tiers"] = tiers_to_config(cleaned)
        self.draft.pop("length_percent", None)
        self.draft["theme"] = self.theme_combo.currentData() or "system"
        self._set_tiers(cleaned)
        return True


def _migrate_draft(draft: dict) -> dict[str, str]:
    """Convert legacy multi-model provider entries in ``draft`` in place; return deferred
    ``{target: source}`` keyring copies to perform on OK."""
    providers = draft.get("providers")
    if not isinstance(providers, dict):
        draft["providers"] = {}
        return {}
    if not any(is_legacy_provider(p) or not isinstance(p, dict) for p in providers.values()):
        return {}
    new: dict[str, dict] = {}
    copies: dict[str, str] = {}
    taken = set(providers)
    for name, data in providers.items():
        if isinstance(data, dict) and not is_legacy_provider(data):
            new[name] = data
            continue
        for i, (pname, pdata) in enumerate(split_legacy_provider(name, data, taken | set(new))):
            new[pname] = pdata
            taken.add(pname)
            if i == 0:
                continue
            try:
                has_key = bool(keystore.get_key(name))
            except Exception:
                has_key = False
                keyring_failed = True
            else:
                keyring_failed = not has_key and bool(keystore.last_error)
            if keyring_failed:
                lst = draft.get("keys_to_reenter")
                if not isinstance(lst, list):
                    lst = []
                    draft["keys_to_reenter"] = lst
                if pname not in lst:
                    lst.append(pname)
                continue
            if has_key:
                copies[pname] = name
    draft["providers"] = new
    return copies


class SettingsDialog(QDialog):
    def __init__(self, cfg: Config, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(900, 600)
        self.cfg = cfg
        self._closed = False
        self._initial_theme = current_mode() if is_applied() else (cfg.get("theme") or "system")
        self._theme_previewed = False
        self.draft = copy.deepcopy(dict(cfg))
        migrated_copies = _migrate_draft(self.draft)
        plugins = load_plugins()
        self.providers_tab = ProvidersTab(self.draft, pending_key_copies=migrated_copies)
        self.games_tab = GamesTab(self.draft, plugins)
        self.general_tab = GeneralTab(self.draft, plugins, on_theme_preview=self._preview_theme)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.providers_tab, "Providers")
        self.tabs.addTab(self.games_tab, "Games")
        self.tabs.addTab(self.general_tab, "General")
        self.tabs.currentChanged.connect(lambda _i: self._sync_batch_default())
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        ok_btn = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok_btn.setToolTip("Save the settings (Ctrl+Enter)")
        set_role(ok_btn, "primary")
        cancel_btn = self.buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel_btn.setIcon(icon("cancel"))
        lay = QVBoxLayout(self)
        lay.addWidget(self.tabs)
        lay.addWidget(self.buttons)
        _no_auto_default(self)

    def _sync_batch_default(self) -> None:
        """The provider's "default" batch text follows the (unsaved) General batch size."""
        self.draft["batch_tokens"] = self.general_tab.batch_spin.value()
        self.draft["length_limit"] = self.general_tab.length_check.isChecked()
        if self.general_tab._update_duplicate_warning():
            self.draft["length_tiers"] = tiers_to_config(self.general_tab.raw_tiers())
            self.draft.pop("length_percent", None)
        self.providers_tab._update_batch_default()

    def active_jobs(self) -> list[Job]:
        return self.providers_tab.active_jobs()

    def showEvent(self, event) -> None:
        self._closed = False
        self.providers_tab._closed = False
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

    def _test_running(self) -> bool:
        """A reasoning test runs: the dialog stays open (offers to stop it)."""
        tab = self.providers_tab
        if not tab.is_testing():
            return False
        self.tabs.setCurrentWidget(tab)
        answer = QMessageBox.question(self, "Reasoning test running",
                                      "A reasoning test is still running. Stop it?",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            tab.stop_test()
        return True

    def _preview_theme(self, mode: str) -> None:
        self._theme_previewed = True
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_theme(app, mode)

    def _restore_theme(self) -> None:
        if self._theme_previewed:
            self._theme_previewed = False
            app = QApplication.instance()
            if isinstance(app, QApplication):
                apply_theme(app, self._initial_theme)

    def done(self, result: int) -> None:
        self._closed = True
        self.providers_tab._closed = True
        super().done(result)

    def reject(self) -> None:
        if self._test_running():
            return
        self._restore_theme()
        super().reject()

    def closeEvent(self, event) -> None:
        if self.providers_tab.is_testing():
            event.ignore()
            self._test_running()
            return
        super().closeEvent(event)
        if event.isAccepted():
            self._closed = True
            self.providers_tab._closed = True
            if self.result() != QDialog.DialogCode.Accepted:
                self._restore_theme()

    def accept(self) -> bool:
        tab = self.providers_tab
        if self._test_running():
            return False
        if tab.key_edit.text().strip():
            choice = self.ask_save_typed_key()
            if choice == "cancel" or (choice == "save" and not tab.save_key()):
                self.tabs.setCurrentWidget(tab)
                return False
        if tab.form_dirty() and not tab.apply_form():
            self.tabs.setCurrentWidget(tab)
            return False
        if not self.general_tab.write_back():
            self.tabs.setCurrentWidget(self.general_tab)
            return False
        if not self.games_tab.write_back():
            self.tabs.setCurrentWidget(self.games_tab)
            return False
        for data in self.draft.get("providers", {}).values():
            if isinstance(data, dict):
                for key in OBSOLETE_KEYS:
                    data.pop(key, None)
        snapshot = copy.deepcopy(dict(self.cfg))
        pending_backup = dict(self.providers_tab.pending_key_copies)
        migrated_backup = set(self.providers_tab._migrated_copies)
        self.cfg.clear()
        self.cfg.update(copy.deepcopy(self.draft))
        failed = self._copy_keys()
        try:
            self.cfg.save()
        except (OSError, ValueError) as e:
            self.cfg.clear()
            self.cfg.update(snapshot)
            self.providers_tab.pending_key_copies = pending_backup
            self.providers_tab._migrated_copies = migrated_backup
            QMessageBox.critical(
                self, "Could not save",
                f"The settings could not be saved: {e}\n\nYour change is kept in this window; try again.")
            return False
        warn = [t for t in failed if t not in migrated_backup]
        if warn:
            QMessageBox.warning(self, "API key",
                                "The API key could not be copied to: " + ", ".join(warn)
                                + ".\nPlease enter the key for these providers in Settings > Providers.")
        super().accept()
        return True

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
                lst = self.cfg.get("keys_to_reenter")
                if not isinstance(lst, list):
                    lst = []
                    self.cfg["keys_to_reenter"] = lst
                if target not in lst:
                    lst.append(target)
        self.providers_tab.pending_key_copies.clear()
        self.providers_tab._migrated_copies.clear()
        return failed
