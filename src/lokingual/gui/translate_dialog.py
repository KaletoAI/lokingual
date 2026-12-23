"""Dialog that runs a translation (and optionally a deploy) for selected packages.

A run uses exactly one provider (= one model). "What to translate" picks the entries by status and,
for translated/reviewed ones, by the model that made the current translation. Strings the provider
refused are offered for another provider afterwards – never automatically.
"""
from __future__ import annotations

import html
from dataclasses import dataclass, field

from PySide6.QtCore import QCoreApplication, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
                               QScrollArea, QSpinBox, QVBoxLayout, QWidget)

from ..core import secrets
from ..core.length import UP_TO_MAX, Tier, describe_tiers
from ..core.memory import FAILED, LEGACY, OPEN, REFUSED, REVIEWED, STALE, TODO, TRANSLATED, Selection
from ..core.workspace import ProviderInfo, Workspace, WorkspaceError
from .icons import icon
from .settings_dialog import BATCH_HINT, BATCH_MAX, BATCH_MIN, LENGTH_TOOLTIP
from .theme import set_role
from .util import NO_MODEL, OUTPUT_FACTOR, SAVE_ERRORS, ElidedCombo, FitScrollBody, approx_cost, model_label, plural, provider_label
from .widgets import BannerLabel
from .workers import Job, detach

NO_PROVIDER_TEXT = "No LLM provider configured – open Settings → Providers to add one."
STATUS_CHOICES = ((OPEN, "Open"), (FAILED, "Failed"), (STALE, "Stale"), (REFUSED, "Refused"),
                  (TRANSLATED, "Translated"), (REVIEWED, "Reviewed"))
MODEL_ROLE = Qt.ItemDataRole.UserRole + 2
REUSE_DELAY_MS = 300               # an option changed while a slow check runs: wait for further changes
REUSE_GRACE_MS = 150               # wait this long for the reuse check before showing "checking…"
REASONING_WARN_SHARE = 0.3          # warn when reasoning tokens exceed this share of the output tokens
REASONING_WARNING = ("This model spends most output tokens on reasoning. Turn reasoning off: "
                     "Settings > Providers > Test reasoning…, then Mode: Off.")
PROVIDER_TOOLTIP = ("A run uses exactly this provider and its model – there is no automatic "
                    "fallback to another one.")


@dataclass
class Progress:
    """Snapshot of the run statistics after a batch (safe to pass between threads)."""
    ok: int
    refused: int
    failed: int
    prompt_tokens: int
    completion_tokens: int
    batch_no: int
    batch_count: int
    model: str
    by_model: dict = field(default_factory=dict)   # model -> (prompt_tokens, completion_tokens)
    reasoning_tokens: int = 0                      # part of completion_tokens spent on reasoning
    plan_total: int = 0                            # batches of the full plan (0 = unknown: batch_count)
    limit: int = 0                                 # "Max batches" of the run (0 = unlimited)


@dataclass
class RunResult:
    stats: object                      # RunStats
    build: object | None = None        # BuildResult when deployed
    stopped: bool = False
    provider: str = ""
    deploy_error: str = ""             # the translation finished, the deploy after it failed


class TranslateDialog(QDialog):
    translated = Signal()

    def __init__(self, workspace: Workspace, packages: list[str] | None, parent: QWidget | None = None,
                 texts: list[str] | None = None, max_chars: dict[str, int] | None = None):
        """`texts`: limit the run to these source strings (e.g. rows selected in the review window).
        `max_chars`: manual per-text character limits for this run."""
        super().__init__(parent)
        self.ws, self.packages = workspace, packages or None
        self.cfg = workspace.cfg
        self.texts = set(texts) if texts else None
        self.max_chars: dict[str, int] | None = dict(max_chars) if max_chars else None
        self.job: Job | None = None
        self._todo: tuple[int, int] | None = None  # (strings, input tokens) the current selection sends
        self._retry: list[str] = []                # strings the last run's provider refused
        self._retry_from = ""                      # ... and that provider
        self._plan: tuple[int, int, float, int] | None = None   # (texts, batches, texts/batch, tokens)
        self.last_result: RunResult | None = None
        self.setWindowTitle("Translate" if self.texts is None else "Re-translate selected strings")
        self.resize(700, 760)
        self._constructing = True                  # filling the widgets: estimate once at the end
        self._build_ui()
        self._fill_providers()
        self._fill_models()
        self._constructing = False
        self._update_estimate()
        self._set_running(False)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        self.header = QLabel()
        self.header.setWordWrap(True)
        self.header.setTextFormat(Qt.TextFormat.RichText)      # every interpolated value is html-escaped
        outer.addWidget(self.header)
        self.skipped_hint = QLabel()
        self.skipped_hint.setWordWrap(True)
        self.skipped_hint.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.skipped_hint, "warning")
        self.skipped_hint.hide()
        outer.addWidget(self.skipped_hint)
        # the body scrolls on small screens; header and the Start/Stop/Close row stay visible
        body = FitScrollBody()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)
        self.notice = BannerLabel(role="banner-error")
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.hide()
        lay.addWidget(self.notice)
        lay.addWidget(self._provider_box())
        lay.addWidget(self._what_box())
        lay.addWidget(self._options_box())
        lay.addWidget(self._progress_box())
        self.log_view = QPlainTextEdit(readOnly=True)
        self.log_view.setMaximumBlockCount(5000)
        self.log_view.setMinimumHeight(60)
        lay.addWidget(self.log_view, 1)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.summary)
        lay.addWidget(self._refused_panel())
        self.body_scroll = QScrollArea()
        self.body_scroll.setWidgetResizable(True)
        self.body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.body_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body_scroll.setWidget(body)
        outer.addWidget(self.body_scroll, 1)
        outer.addLayout(self._button_row())

    def _provider_box(self) -> QGroupBox:
        box = QGroupBox("Provider")
        form = QFormLayout(box)
        self.provider_combo = ElidedCombo()
        # long "name — model — price" entries must not force the dialog wider than the screen
        self.provider_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.provider_combo.setMinimumContentsLength(30)
        self.provider_combo.setToolTip(PROVIDER_TOOLTIP)
        self.provider_combo.currentIndexChanged.connect(lambda _i: self._on_provider_changed())
        form.addRow("Provider:", self.provider_combo)
        return box

    def _what_box(self) -> QGroupBox:
        box = QGroupBox("What to translate")
        lay = QVBoxLayout(box)
        self.selected_label = QLabel()                 # used instead of the status filter for selected strings
        self.selected_label.setWordWrap(True)
        self.selected_label.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.selected_label)
        self.include_reviewed_check = QCheckBox()
        self.include_reviewed_check.toggled.connect(self._on_include_reviewed)
        lay.addWidget(self.include_reviewed_check)
        row = QHBoxLayout()
        self.status_checks: dict[str, QCheckBox] = {}
        for status, label in STATUS_CHOICES:
            check = QCheckBox(label)
            check.setChecked(status in TODO or (self.texts is not None and status == TRANSLATED))
            check.toggled.connect(lambda on, s=status: self._on_status_toggled(s, on))
            self.status_checks[status] = check
            row.addWidget(check)
        row.addStretch(1)
        lay.addLayout(row)
        self.status_checks[TRANSLATED].setToolTip("Re-translate entries that already have a machine translation. "
                                                  "The old translation stays until a valid new one arrives.")
        self.status_checks[REVIEWED].setToolTip("Re-translate translations a human reviewed (asks first).")
        self.status_checks[REFUSED].setToolTip("Strings refused before – only those this provider's model has "
                                               "not refused yet.")
        self.reviewed_warning = QLabel("Reviewed translations will be replaced when the new translation is valid.")
        set_role(self.reviewed_warning, "warning")
        self.reviewed_warning.setWordWrap(True)
        self.reviewed_warning.hide()
        lay.addWidget(self.reviewed_warning)
        self.models_label = QLabel("Only translations by model (applies to Translated/Reviewed; none checked = any):")
        self.models_label.setWordWrap(True)
        lay.addWidget(self.models_label)
        self.model_list = QListWidget()
        self.model_list.setMaximumHeight(100)
        self.model_list.itemChanged.connect(lambda _i: self._update_estimate())
        lay.addWidget(self.model_list)
        reuse_row = QHBoxLayout()
        self.reuse_label = QLabel()
        self.reuse_label.setWordWrap(True)
        self.reuse_label.setTextFormat(Qt.TextFormat.PlainText)
        self.reuse_label.setToolTip("Strings that equal an already translated one after normalising (case, spaces, "
                                    "trailing punctuation, pawn placeholder names) can take over its translation. "
                                    "Very similar translated strings are sent to the model as context.")
        self.reuse_btn = QPushButton("Apply reuse", clicked=self.apply_reuse)
        self.reuse_btn.setAutoDefault(False)
        self.reuse_btn.setToolTip("Take over the existing translations for the equal strings (asks first). "
                                  "They are marked with the model \"reuse\" in the review.")
        reuse_row.addWidget(self.reuse_label, 1)
        reuse_row.addWidget(self.reuse_btn)
        lay.addLayout(reuse_row)
        self._reuse = None                             # last ReuseReport
        self.reuse_job: Job | None = None              # the running reuse check (latest selection)
        self._reuse_jobs: list[Job] = []               # all reuse checks whose thread may still run
        self._reuse_args: tuple[str | None, list[str] | None] = (None, None)
        self._reuse_timer = QTimer(self)
        self._reuse_timer.setSingleShot(True)
        self._reuse_timer.setInterval(REUSE_DELAY_MS)
        self._reuse_timer.timeout.connect(self._check_reuse)
        self._status_row_widgets = [self.status_checks[s] for s in self.status_checks]
        self._setup_selected_mode()
        return box

    def _setup_selected_mode(self) -> None:
        """Re-translate selected strings: no status filter (it would only confuse) – the selection
        itself decides; only reviewed translations need an explicit opt-in."""
        selected = self.texts is not None
        self.selected_label.setVisible(selected)
        self.include_reviewed_check.setVisible(False)
        if not selected:
            return
        for check in self._status_row_widgets:
            check.hide()
        counts: dict[str, int] = {}
        for text in self.texts:
            st = self.ws.memory.status(text)
            counts[st] = counts.get(st, 0) + 1
        parts = ", ".join(f"{n} {st}" for st, n in sorted(counts.items(), key=lambda x: -x[1]))
        self.selected_label.setText(f"{plural(len(self.texts), 'selected string')} will be translated again "
                                    f"({parts}). Existing translations stay until a valid new one arrives.")
        reviewed = counts.get(REVIEWED, 0)
        self.include_reviewed_check.setText(f"Also re-translate the {plural(reviewed, 'reviewed translation')}")
        self.include_reviewed_check.setVisible(reviewed > 0)
        for status, check in self.status_checks.items():
            check.blockSignals(True)
            check.setChecked(status != REVIEWED)
            check.blockSignals(False)

    def _on_include_reviewed(self, on: bool) -> None:
        if on and not self._confirm_reviewed():
            self.include_reviewed_check.blockSignals(True)
            self.include_reviewed_check.setChecked(False)
            self.include_reviewed_check.blockSignals(False)
            on = False
        check = self.status_checks[REVIEWED]
        check.blockSignals(True)
        check.setChecked(on)
        check.blockSignals(False)
        self.reviewed_warning.setVisible(on)
        self._update_estimate()

    def _options_box(self) -> QGroupBox:
        box = QGroupBox("Options")
        form = QFormLayout(box)
        self.batch_spin = QSpinBox(minimum=BATCH_MIN, maximum=BATCH_MAX, singleStep=100)
        self.batch_spin.setSuffix(" tokens")
        self.batch_spin.setToolTip("Input tokens per request for this run (prefilled from the provider, else "
                                   "from Settings > General).\n" + BATCH_HINT + ".")
        self.batch_spin.valueChanged.connect(lambda _v: self._update_plan())
        self.plan_label = QLabel()
        self.plan_label.setWordWrap(True)
        self.plan_label.setTextFormat(Qt.TextFormat.PlainText)
        batch_row = QHBoxLayout()
        batch_row.addWidget(self.batch_spin)
        batch_row.addWidget(self.plan_label, 1)
        form.addRow("Batch size:", batch_row)
        self.max_batches = QSpinBox(minimum=0, maximum=100000)
        self.max_batches.setSpecialValueText("unlimited")
        self.max_batches.setToolTip("Limit the number of batches, e.g. for a test run. 0 = unlimited.")
        self.max_batches_of = QLabel()
        self.max_batches_of.setTextFormat(Qt.TextFormat.PlainText)
        max_row = QHBoxLayout()
        max_row.addWidget(self.max_batches)
        max_row.addWidget(self.max_batches_of)
        max_row.addStretch(1)
        form.addRow("Max batches:", max_row)
        self.token_budget = QSpinBox(minimum=0, maximum=2_000_000_000, singleStep=10000)
        self.token_budget.setSpecialValueText("unlimited")
        self.token_budget.setToolTip("Stop once this many tokens (input + output) were used. 0 = unlimited.")
        form.addRow("Token budget:", self.token_budget)
        self.src_length_row = QWidget()
        src_len_lay = QHBoxLayout(self.src_length_row)
        src_len_lay.setContentsMargins(0, 0, 0, 0)
        self.src_min_spin = QSpinBox(minimum=0, maximum=UP_TO_MAX)
        self.src_min_spin.setSpecialValueText("any")
        self.src_min_spin.setSuffix(" chars")
        self.src_min_spin.setToolTip("Minimum source length in characters (0 = no lower bound)")
        self.src_min_spin.valueChanged.connect(lambda _v: self._update_estimate())
        self.src_max_spin = QSpinBox(minimum=0, maximum=UP_TO_MAX)
        self.src_max_spin.setSpecialValueText("any")
        self.src_max_spin.setSuffix(" chars")
        self.src_max_spin.setToolTip("Maximum source length in characters (0 = no upper bound)")
        self.src_max_spin.valueChanged.connect(lambda _v: self._update_estimate())
        src_len_lay.addWidget(QLabel("from"))
        src_len_lay.addWidget(self.src_min_spin)
        src_len_lay.addWidget(QLabel("to"))
        src_len_lay.addWidget(self.src_max_spin)
        src_len_lay.addStretch(1)
        form.addRow("Source length:", self.src_length_row)
        if self.texts is not None:
            self.src_min_spin.hide()
            self.src_max_spin.hide()
            form.setRowVisible(self.src_length_row, False)
        length_on, _ = self.ws.length_settings()
        length_tip = f"{LENGTH_TOOLTIP}\nFor this run only (default in Settings > General)."
        self.length_check = QCheckBox("Limit length")
        self.length_check.setChecked(length_on)
        self.length_check.setToolTip(length_tip)
        self.length_check.toggled.connect(lambda _on: self._on_length_changed())
        self.length_hint = QLabel()
        self.length_hint.setWordWrap(True)
        self.length_hint.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.length_hint, "muted")
        if self.max_chars:
            self.length_check.hide()
        self._update_length_hint()
        length_row = QHBoxLayout()
        length_row.addWidget(self.length_check)
        length_row.addWidget(self.length_hint, 1)
        form.addRow("Max length:", length_row)
        self.reasoning_combo = QComboBox()
        self.reasoning_combo.setToolTip("Reasoning for this run only (e.g. raise the effort to re-translate hard "
                                        "strings). The default is set in Settings > Providers.")
        self.reasoning_combo.currentIndexChanged.connect(lambda _i: self._update_reasoning_hint())
        self.reasoning_hint = QLabel()
        self.reasoning_hint.setWordWrap(True)
        self.reasoning_hint.setTextFormat(Qt.TextFormat.PlainText)
        set_role(self.reasoning_hint, "muted")
        reasoning_row = QHBoxLayout()
        reasoning_row.addWidget(self.reasoning_combo)
        reasoning_row.addWidget(self.reasoning_hint, 1)
        form.addRow("Reasoning:", reasoning_row)
        self.deploy_check = QCheckBox("Deploy after translation")
        self.deploy_check.setToolTip("Write the translation mod into the game after the run. You can also deploy "
                                     "any time with \"Deploy\" in the main window.")
        form.addRow("", self.deploy_check)
        return box

    def _progress_box(self) -> QGroupBox:
        box = QGroupBox("Progress")
        lay = QVBoxLayout(box)
        self.progress = QProgressBar()
        self.progress.setFormat("idle")
        self.progress.setValue(0)
        lay.addWidget(self.progress)
        self.counters = QLabel()
        self.counters.setWordWrap(True)
        self.counters.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.counters)
        self.reasoning_warning = BannerLabel(REASONING_WARNING, role="banner-warning")
        self.reasoning_warning.setWordWrap(True)
        self.reasoning_warning.hide()
        lay.addWidget(self.reasoning_warning)
        self._show_counters(Progress(0, 0, 0, 0, 0, 0, 0, ""))
        return box

    def _refused_panel(self) -> QFrame:
        """Offer to translate the strings the last provider refused with another provider (on click only)."""
        self.refused_panel = QFrame()
        self.refused_panel.setFrameShape(QFrame.Shape.StyledPanel)
        lay = QVBoxLayout(self.refused_panel)
        self.refused_label = QLabel()
        self.refused_label.setWordWrap(True)
        self.refused_label.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.refused_label)
        row = QHBoxLayout()
        self.retry_combo = ElidedCombo()
        self.retry_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.retry_combo.setMinimumContentsLength(20)
        self.retry_combo.currentIndexChanged.connect(lambda _i: self._update_retry())
        self.retry_combo.currentTextChanged.connect(self.retry_combo.setToolTip)
        self.retry_btn = QPushButton("Translate refused", clicked=self.start_retry)
        self.retry_btn.setAutoDefault(False)
        row.addWidget(self.retry_combo, 1)
        row.addWidget(self.retry_btn)
        lay.addLayout(row)
        self.retry_estimate = QLabel()
        self.retry_estimate.setWordWrap(True)
        self.retry_estimate.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.retry_estimate)
        self.refused_panel.hide()
        return self.refused_panel

    def _button_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addStretch(1)
        self.start_btn = QPushButton(icon("translate", "primary"), "Start", clicked=self.start)
        set_role(self.start_btn, "primary")
        self.stop_btn = QPushButton(icon("stop"), "Stop", clicked=self.stop)
        self.close_btn = QPushButton("Close", clicked=self.close)
        for b in (self.start_btn, self.stop_btn, self.close_btn):
            row.addWidget(b)
            b.setAutoDefault(False)
        return row

    # ---------------------------------------------------------- providers
    def provider_names(self) -> list[str]:
        p = self.cfg.get("providers")
        return list(p) if isinstance(p, dict) else []

    def provider_info(self, name: str | None = None) -> ProviderInfo | None:
        name = self.provider() if name is None else name
        if not name:
            return None
        try:
            return self.ws.provider_info(name)
        except WorkspaceError:
            return None

    def _fill_providers(self) -> None:
        names = self.provider_names()
        self.provider_combo.blockSignals(True)
        for name in names:
            info = self.provider_info(name)
            self.provider_combo.addItem(provider_label(info) if info else name, name)
        default = self.cfg.get("default_provider")
        if default in names:
            self.provider_combo.setCurrentIndex(names.index(default))
        self.provider_combo.blockSignals(False)
        self._on_provider_changed()

    def provider(self) -> str:
        """Name of the chosen provider ('' if none)."""
        return self.provider_combo.currentData() or ""

    def set_provider(self, name: str) -> bool:
        index = self.provider_combo.findData(name)
        if index >= 0:
            self.provider_combo.setCurrentIndex(index)
        return index >= 0

    def has_provider(self) -> bool:
        return bool(self.provider())

    def _provider_problem(self) -> str | None:
        """Why no run can start with the chosen provider (None = fine)."""
        if not self.provider_names():
            return NO_PROVIDER_TEXT
        info = self.provider_info()
        if info is None:
            return "Choose a provider."
        if not info.model:
            return f"Provider \"{info.name}\" has no model – choose one in Settings."
        return None

    def _on_provider_changed(self) -> None:
        current = self.provider_combo.currentText()
        self.provider_combo.setToolTip(f"{current}\n{PROVIDER_TOOLTIP}" if current else PROVIDER_TOOLTIP)
        problem = self._provider_problem()
        self.notice.setText(problem or "")
        self.notice.setVisible(problem is not None)
        self._fill_batch_size()
        self._fill_reasoning()
        self._update_estimate()
        if not self.is_running():
            self.start_btn.setEnabled(problem is None)

    # ------------------------------------------------------------ reasoning
    MODE_LABELS = {"default": "Model default", "off": "Off", "low": "Low", "medium": "Medium", "high": "High"}

    def _fill_reasoning(self) -> None:
        """Modes the provider's reasoning test proved (+ model default); preselect the stored one."""
        combo = self.reasoning_combo
        combo.blockSignals(True)
        combo.clear()
        provider = self.provider() if self.provider_info() is not None else None
        try:
            state = self.ws.reasoning_state(provider) if provider else None
        except (WorkspaceError, KeyError, TypeError, ValueError):
            state = None
        modes = list(getattr(state, "modes", None) or ["default"])
        for m in modes:
            combo.addItem(self.MODE_LABELS.get(m, m), m)
        current = getattr(state, "effective", "default") if state else "default"
        combo.setCurrentIndex(max(0, combo.findData(current)))
        self._reasoning_default = current
        self._reasoning_untested = state is None or not getattr(state, "tested", None) or getattr(state, "stale", False)
        combo.blockSignals(False)
        self._update_reasoning_hint()

    def _update_reasoning_hint(self) -> None:
        mode = self.reasoning_mode()
        if getattr(self, "_reasoning_untested", False) and self.reasoning_combo.count() <= 1:
            text = "Run \"Test reasoning…\" in Settings > Providers to choose Off/Low/Medium/High."
        elif mode is None:
            text = "as set in Settings"
        else:
            text = "this run only (Settings: " + self.MODE_LABELS.get(self._reasoning_default, "?") + ")"
        self.reasoning_hint.setText(text)

    def reasoning_mode(self) -> str | None:
        """Mode chosen for this run, None when it equals the provider's stored mode."""
        mode = self.reasoning_combo.currentData()
        return None if mode is None or mode == getattr(self, "_reasoning_default", "default") else mode

    def set_reasoning_mode(self, mode: str) -> None:
        index = self.reasoning_combo.findData(mode)
        if index >= 0:
            self.reasoning_combo.setCurrentIndex(index)

    # ----------------------------------------------------------- max length
    def length_rule(self) -> tuple[Tier, ...] | None:
        """Configured tier rule for this run, or None when the length limit is off."""
        return self.ws.length_settings()[1] if self.length_check.isChecked() else None

    def _on_length_changed(self) -> None:
        self._update_length_hint()
        self._update_plan()

    def _update_length_hint(self) -> None:
        if self.max_chars:
            if len(self.max_chars) == 1:
                n = next(iter(self.max_chars.values()))
                self.length_hint.setText(f"Manual limit: {plural(n, 'character')}")
            else:
                self.length_hint.setText(f"Manual limits for {plural(len(self.max_chars), 'string')}")
        else:
            _, tiers = self.ws.length_settings()
            self.length_hint.setText(f"{describe_tiers(tiers)} (Settings > General)")

    # ------------------------------------------------------------ batches
    def _fill_batch_size(self) -> None:
        """Batch size of the chosen provider (its own, else the general one)."""
        provider = self.provider() if self.provider_info() is not None else None
        try:
            value = self.ws.batch_tokens_for(provider)
        except (WorkspaceError, KeyError, TypeError, ValueError):
            value = self.cfg.get("batch_tokens") or 2000
        value = max(1, int(value))
        self.batch_spin.blockSignals(True)
        # a smaller size set elsewhere (CLI, config file) is kept, never silently raised
        self.batch_spin.setMinimum(min(BATCH_MIN, value))
        self.batch_spin.setMaximum(max(BATCH_MAX, value))
        self.batch_spin.setValue(value)
        self.batch_spin.blockSignals(False)

    def batch_tokens(self) -> int:
        return self.batch_spin.value()

    def plan(self) -> tuple[int, int, float, int] | None:
        """(texts, batches, texts per batch, input tokens) of the current selection, None if unknown."""
        return self._plan

    def _update_plan(self, texts: list[str] | None = None) -> None:
        """``texts``: the strings of the selection when the caller has them already."""
        if not hasattr(self, "plan_label") or self._constructing:
            return
        provider = self.provider() if self.provider_info() is not None else None
        try:
            self._plan = self.ws.batch_plan(self.selection(), provider, self.batch_tokens(), texts=texts,
                                            length_rule=self.length_rule(), max_chars=self.max_chars)
        except WorkspaceError:
            self._plan = None
        if self._plan is None:
            self.plan_label.setText("")
            self.max_batches_of.setText("")
            return
        texts, batches, per_batch, tokens = self._plan
        if not texts:
            self.plan_label.setText("nothing to translate")
            self.max_batches_of.setText("of 0")
            return
        per_tokens = round(tokens / batches) if batches else 0
        self.plan_label.setText(f"{plural(texts, 'text')} → ~{plural(batches, 'batch', 'batches')} of "
                                f"~{per_batch:g} texts (~{per_tokens:,} tokens each)")
        self.max_batches_of.setText(f"of {batches:,}")

    # ------------------------------------------------------------ selection
    def _fill_models(self) -> None:
        """Models that made the current translations within the packages (with counts)."""
        try:
            counts = self.ws.models(self.packages)
        except WorkspaceError:
            counts = {}
        merged: dict[str, int] = {}
        for model, n in counts.items():
            key = NO_MODEL if model in (NO_MODEL, LEGACY) else model
            merged[key] = merged.get(key, 0) + n
        self.model_list.blockSignals(True)
        self.model_list.clear()
        for model, n in sorted(merged.items(), key=lambda kv: (-kv[1], kv[0])):
            item = QListWidgetItem(model_label(model, n))
            item.setData(MODEL_ROLE, model)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setToolTip(f"Only re-translate translations made by {model_label(model)}")
            self.model_list.addItem(item)
        self.model_list.blockSignals(False)
        self._update_model_filter_state()

    def model_items(self) -> dict[str, QListWidgetItem]:
        return {self.model_list.item(i).data(MODEL_ROLE): self.model_list.item(i)
                for i in range(self.model_list.count())}

    def set_model_filter(self, models: list[str]) -> None:
        """Check exactly `models` in the "only translations by model" list."""
        self.model_list.blockSignals(True)
        for model, item in self.model_items().items():
            item.setCheckState(Qt.CheckState.Checked if model in models else Qt.CheckState.Unchecked)
        self.model_list.blockSignals(False)
        self._update_estimate()

    def checked_models(self) -> set[str] | None:
        models = {m for m, item in self.model_items().items() if item.checkState() == Qt.CheckState.Checked}
        return models or None

    def statuses(self) -> set[str]:
        return {s for s, check in self.status_checks.items() if check.isChecked()}

    def set_statuses(self, statuses: set[str] | list[str]) -> None:
        """Check exactly these statuses (Reviewed still asks for confirmation)."""
        for s, check in self.status_checks.items():
            check.setChecked(s in statuses)

    def _on_status_toggled(self, status: str, on: bool) -> None:
        if status == REVIEWED and on and not self._confirm_reviewed():
            check = self.status_checks[REVIEWED]
            check.blockSignals(True)
            check.setChecked(False)
            check.blockSignals(False)
        self.reviewed_warning.setVisible(self.status_checks[REVIEWED].isChecked())
        self._update_model_filter_state()
        self._update_estimate()

    def _update_model_filter_state(self) -> None:
        active = (self.texts is None and bool(self.statuses() & {TRANSLATED, REVIEWED})
                  and self.model_list.count() > 0)
        self.model_list.setEnabled(active)
        self.models_label.setEnabled(active)
        # only takes room when it applies (Translated/Reviewed checked and there are translations)
        self.model_list.setVisible(active)
        self.models_label.setVisible(active)

    def selection(self) -> Selection:
        """What the Start button translates."""
        statuses = self.statuses()
        include_reviewed = REVIEWED in statuses
        models = self.checked_models() if statuses & {TRANSLATED, REVIEWED} and self.texts is None else None
        src_min = (self.src_min_spin.value() or None) if self.texts is None else None
        src_max = (self.src_max_spin.value() or None) if self.texts is None else None
        return Selection(statuses, models, self.packages, include_reviewed,
                         set(self.texts) if self.texts is not None else None,
                         src_min=src_min, src_max=src_max)

    # ------------------------------------------------------------ estimate
    def cost(self, prompt_tokens: int, completion_tokens: int, provider: str | None = None,
             cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> float | None:
        info = self.provider_info(provider)
        return info.cost(prompt_tokens, completion_tokens, cache_read_tokens, cache_write_tokens) \
            if info is not None else None

    def estimate(self, input_tokens: int, provider: str | None = None) -> float | None:
        """Estimated USD cost: input + (input × OUTPUT_FACTOR) output tokens at the provider's price."""
        return self.cost(input_tokens, int(input_tokens * OUTPUT_FACTOR), provider)

    def _estimate_text(self, strings: int, tokens: int, provider: str | None = None) -> str:
        out = int(tokens * OUTPUT_FACTOR)
        text = f"{plural(strings, 'string')}, ~{tokens:,} input + ~{out:,} output tokens"
        info = self.provider_info(provider)
        if info is not None and info.price_in is not None and info.price_out is not None:
            c_in, c_out = tokens * info.price_in / 1e6, out * info.price_out / 1e6
            text += f", {approx_cost(c_in + c_out)} (in {approx_cost(c_in)} / out {approx_cost(c_out)})"
        elif info is not None:
            text += ", price unknown"
        return text

    def _update_estimate(self) -> None:
        if not hasattr(self, "model_list") or self._constructing:
            return
        what = ", ".join(self.packages) if self.packages else "all packages"
        if self.texts is not None:
            what += f" – limited to {plural(len(self.texts), 'selected string')}"
        what = html.escape(what)
        provider = self.provider() or None
        if provider is not None and self.provider_info(provider) is None:
            provider = None
        skipped: list[str] = []
        sel = self.selection()
        try:
            texts = self.ws.strings_for(sel, provider, skipped=skipped)     # once for estimate, plan and reuse
            self._todo = self.ws.estimate(sel, provider, texts=texts)
        except WorkspaceError as e:
            self._todo = None
            self.header.setText(f"<b>Packages:</b> {what}<br>{html.escape(str(e))}")
            self.skipped_hint.clear()
            self.skipped_hint.hide()
            return
        strings, tokens = self._todo
        self.header.setText(f"<b>Packages:</b> {what}<br><b>To translate:</b> "
                            + html.escape(self._estimate_text(strings, tokens, provider)))
        if skipped:
            info = self.provider_info(provider)
            who = f"{info.name} ({info.model})" if info and info.model else (provider or "")
            self.skipped_hint.setText(
                f"{plural(len(skipped), 'string')} skipped: {who} refused them before. "
                "Choose another provider to translate them."
            )
            self.skipped_hint.show()
        else:
            self.skipped_hint.clear()
            self.skipped_hint.hide()
        self._update_plan(texts)
        self._update_reuse(provider, texts)

    # --------------------------------------------------------------- reuse
    def reuse_report(self):
        """The last ReuseReport of the selection (None if unknown)."""
        return self._reuse

    def _update_reuse(self, provider: str | None = None, texts: list[str] | None = None) -> None:
        """Check the reuse of the current selection in a worker (seconds for ~100k strings the
        first time); a fast check is shown at once, a slow one says "checking…" meanwhile. While a
        slow one runs, further changes are collected before the next check starts."""
        slow = self._reuse_timer.isActive() or any(j.is_running() for j in self._reuse_jobs)
        self._stop_reuse()
        self._reuse = None
        self.reuse_btn.setEnabled(False)
        self.reuse_label.setText("Reuse: checking existing translations…")
        self._reuse_args = (provider, texts)
        if slow:
            self._reuse_timer.start()
        else:
            self._check_reuse()

    def _check_reuse(self) -> None:
        provider, texts = self._reuse_args
        ws, selection = self.ws, self.selection()
        job = Job(lambda log, should_stop: ws.reuse_report(selection, provider, should_stop=should_stop,
                                                           texts=texts), self)
        job.done.connect(self._on_reuse_done)
        job.failed.connect(self._on_reuse_failed)
        job.finished.connect(self._on_reuse_finished)
        self.reuse_job = job
        self._reuse_jobs.append(job)
        job.start()
        if job.wait(REUSE_GRACE_MS):               # fast check: deliver its result now (no flicker)
            QCoreApplication.sendPostedEvents()

    def _on_reuse_done(self, rep) -> None:
        if self.sender() is self.reuse_job:        # results of an older selection are dropped
            self._show_reuse(rep)

    def _on_reuse_failed(self, _message: str) -> None:
        if self.sender() is self.reuse_job:
            self._show_reuse(None)

    def _on_reuse_finished(self) -> None:
        job = self.sender()
        if job in self._reuse_jobs:
            self._reuse_jobs.remove(job)
            job.wait(1000)
            job.deleteLater()
        if job is self.reuse_job:
            self.reuse_job = None

    def _stop_reuse(self) -> list[Job]:
        """Cancel the running and the planned reuse check without waiting. Returns the jobs
        whose threads may still be ending."""
        self._reuse_timer.stop()
        self.reuse_job = None
        jobs, self._reuse_jobs[:] = list(self._reuse_jobs), []
        for job in jobs:
            detach(job)
        return jobs

    def _show_reuse(self, rep) -> None:
        self._reuse = rep
        if rep is None or not (rep.exact or rep.fuzzy):
            self.reuse_label.setText("Reuse: no existing translations fit these strings.")
        else:
            text = (f"Reuse: {plural(rep.exact, 'string')} can reuse existing translations (exact after "
                    f"normalising), {rep.fuzzy:,} {'has' if rep.fuzzy == 1 else 'have'} similar translations "
                    f"(used as context)")
            if rep.exact:
                text += f" – saves ~{rep.saved_tokens:,} input tokens"
            self.reuse_label.setText(text)
        self.reuse_btn.setEnabled(bool(rep and rep.exact) and not self.is_running())

    def apply_reuse(self) -> int:
        """Give the equal strings the existing translations (after confirmation). Returns the count."""
        rep = self._reuse
        if self.is_running() or rep is None or not rep.exact or not self._confirm_reuse(rep):
            return 0
        try:
            n = self.ws.apply_reuse(self.selection())
        except (WorkspaceError, *SAVE_ERRORS) as e:
            self._show_error(str(e), "Could not reuse translations")
            return 0
        self.log_view.appendPlainText(f"Reused existing translations for {plural(n, 'string')}.")
        self._fill_models()
        self._update_estimate()
        self.translated.emit()
        return n

    # ---------------------------------------------------------------- run
    def is_running(self) -> bool:
        return self.job is not None

    def active_jobs(self) -> list[Job]:
        jobs = [self.job] if self.job is not None else []
        jobs.extend(self._reuse_jobs)
        return [j for j in jobs if j.is_running()]

    def start(self) -> None:
        """Run the "What to translate" selection with the chosen provider."""
        self._start(self.provider(), self.selection())

    def start_retry(self) -> None:
        """Translate the strings the last provider refused with the provider chosen in the panel."""
        provider = self.retry_combo.currentData() or ""
        if not provider or not self._retry:
            return
        self.set_provider(provider)
        include_reviewed = REVIEWED in self.statuses()
        self._start(provider, Selection.retry(self._retry, include_reviewed=include_reviewed,
                                              packages=self.packages))

    def _start(self, provider: str, selection: Selection) -> None:
        if self.is_running():
            return
        problem = self._provider_problem()
        if problem is not None or not provider:
            QMessageBox.warning(self, "Translate", problem or NO_PROVIDER_TEXT)
            return
        if not selection.statuses:
            QMessageBox.warning(self, "Translate", "Choose at least one status under \"What to translate\".")
            return
        if not secrets.get_key(provider) and not self._confirm_missing_key(provider):
            return
        ending = self._stop_reuse()
        info = self.provider_info(provider)
        self._reset_progress()
        translate = self._make_job(provider, selection)

        def run(log, should_stop, progress) -> RunResult:
            for check in ending:                   # cancelled reuse checks: let them end first
                while not check.wait(200):
                    pass
            return translate(log, should_stop, progress)

        job = Job(run, self)
        job.log.connect(self.log_view.appendPlainText)
        job.progress.connect(self._on_progress)
        job.done.connect(self._on_done)
        job.failed.connect(self._on_failed)
        job.finished.connect(self._on_finished)
        self.job = job
        self._set_running(True)
        self.log_view.appendPlainText(f"Starting: {info.model if info else '?'} via {provider}")
        job.start()

    def _make_job(self, provider: str, selection: Selection):
        ws = self.ws
        max_batches = self.max_batches.value() or None
        max_tokens = self.token_budget.value() or None
        deploy = self.deploy_check.isChecked()
        batch_tokens = self.batch_tokens()
        reasoning_mode = self.reasoning_mode() if provider == self.provider() else None
        length_rule = self.length_rule()
        max_chars = dict(self.max_chars) if self.max_chars is not None else None
        try:
            plan_total = ws.batch_plan(selection, provider, batch_tokens,
                                       length_rule=length_rule, max_chars=max_chars)[1]
        except WorkspaceError:
            plan_total = 0

        def run(log, should_stop, progress) -> RunResult:
            def on_batch(st, n, total, model):
                progress(Progress(st.ok, st.refused, st.failed, st.usage.prompt_tokens,
                                  st.usage.completion_tokens, n, total, model,
                                  {m: tuple(v) for m, v in st.by_model.items()},
                                  getattr(st.usage, "reasoning_tokens", 0) or 0,
                                  max(plan_total, total), max_batches or 0))
            stats = ws.translate(provider, selection, max_batches=max_batches, batch_tokens=batch_tokens, log=log,
                                 should_stop=should_stop, max_tokens=max_tokens, on_batch=on_batch,
                                 reasoning_mode=reasoning_mode, length_rule=length_rule,
                                 max_chars=max_chars)
            if should_stop():
                return RunResult(stats, stopped=True, provider=provider)
            build = None
            if deploy:
                log("Deploying translation …")
                try:
                    build = ws.build()
                except Exception as e:             # the paid translations are saved: still show the result
                    return RunResult(stats, provider=provider, deploy_error=str(e) or type(e).__name__)
            return RunResult(stats, build, provider=provider)
        return run

    def stop(self) -> None:
        if self.job is not None:
            self.job.cancel()
            self.stop_btn.setEnabled(False)
            self.log_view.appendPlainText("Stopping after the current batch …")

    # ----------------------------------------------------------- feedback
    def _reset_progress(self) -> None:
        self.summary.clear()
        self.last_result = None
        self._retry, self._retry_from = [], ""
        self.refused_panel.hide()
        self.progress.setRange(0, 0)               # busy until the first batch reports
        self.progress.setFormat("starting …")
        self._show_counters(Progress(0, 0, 0, 0, 0, 0, 0, ""))

    def _on_progress(self, p: object) -> None:
        if not isinstance(p, Progress):
            return
        self.progress.setRange(0, max(p.batch_count, 1))
        self.progress.setValue(p.batch_no)
        self.progress.setFormat(self.progress_text(p))
        self._show_counters(p)

    @staticmethod
    def progress_text(p: Progress) -> str:
        """'model: Batch n / M' (M = the full plan) plus '(limit X)' when Max batches limits the run."""
        total = p.plan_total or p.batch_count
        text = f"Batch {p.batch_no} / {total}"
        if p.limit and p.limit < total:
            text += f" (limit {p.limit})"
        return f"{p.model}: {text}" if p.model else text

    def run_cost(self, prompt_tokens: int, completion_tokens: int) -> float | None:
        """USD spent by the running/last run (its provider's price; None if unknown)."""
        provider = self.last_result.provider if self.last_result is not None else self.provider()
        return self.cost(prompt_tokens, completion_tokens, provider)

    def _show_counters(self, p: Progress) -> None:
        tokens = p.prompt_tokens + p.completion_tokens
        out = f"{p.completion_tokens:,} out"
        if p.reasoning_tokens:
            out += f", of which reasoning: {p.reasoning_tokens:,}"
        # two fixed lines (results / tokens + cost) instead of one that wraps at a random place
        text = (f"Translated: {p.ok}   Refused: {p.refused}   Failed: {p.failed}\n"
                f"Tokens used: {tokens:,} ({p.prompt_tokens:,} in / {out})")
        cost = self.run_cost(p.prompt_tokens, p.completion_tokens) if tokens else None
        if cost is not None:
            text += f" · Cost so far: {approx_cost(cost)}"
        self.counters.setText(text)
        heavy = p.completion_tokens > 0 and p.reasoning_tokens > REASONING_WARN_SHARE * p.completion_tokens
        self.reasoning_warning.setVisible(heavy)

    def _on_done(self, result: object) -> None:
        if not isinstance(result, RunResult):
            return
        self.last_result = result
        summary = self._summary(result)
        self.summary.setText(summary)
        self.log_view.appendPlainText(summary)
        for line in getattr(result.stats, "failure_lines", lambda: ())():
            self.log_view.appendPlainText(line)
        refused = list(getattr(result.stats, "refused_texts", []) or [])
        if refused:
            self._offer_retry(refused, result.provider)
        if result.deploy_error:
            self._show_error("The translation is finished and saved, but it could not be deployed:\n\n"
                             f"{result.deploy_error}", "Deploy failed")

    def _summary(self, r: RunResult) -> str:
        st = r.stats
        tokens = st.usage.prompt_tokens + st.usage.completion_tokens
        parts = [f"{'Stopped' if r.stopped else 'Finished'}: {st.ok} translated, {st.refused} refused, "
                 f"{st.failed} failed, {tokens:,} tokens used."]
        cost = self.cost(st.usage.prompt_tokens, st.usage.completion_tokens, r.provider,
                         st.usage.cache_read_tokens, st.usage.cache_write_tokens) if tokens else None
        if cost is not None:
            parts.append(f"Cost: {approx_cost(cost)}.")
        if st.budget_reached:
            parts.append("The token budget was reached – the run stopped early.")
        if r.build is not None:
            parts.append(self._build_summary(r.build))
        if r.deploy_error:
            parts.append(f"Deploy failed: {r.deploy_error}")
        over = getattr(st, "too_long", 0) or 0
        if over > 0:
            if over == 1:
                parts.append(f"{plural(over, 'translation')} is longer than its limit – "
                             "it is marked as too long in the review.")
            else:
                parts.append(f"{plural(over, 'translation')} are longer than their limit – "
                             "they are marked as too long in the review.")
        return " ".join(parts)

    @staticmethod
    def _build_summary(b) -> str:
        text = f"Deployed {b.entries} entries to {b.output_path}."
        if b.errors:
            text += f" {len(b.errors)} error(s): " + "; ".join(b.errors[:3])
        for w in getattr(b, "warnings", []) or []:
            text += f" ⚠ {w}"
        return text

    # ------------------------------------------------------- refused strings
    def _offer_retry(self, texts: list[str], provider: str) -> None:
        """Show "N strings were refused by X. Translate them with another provider?" – nothing runs by itself."""
        self._retry, self._retry_from = list(texts), provider
        others = [n for n in self.provider_names() if n != provider]
        self.retry_combo.blockSignals(True)
        self.retry_combo.clear()
        for name in others:
            info = self.provider_info(name)
            self.retry_combo.addItem(provider_label(info) if info else name, name)
        self.retry_combo.blockSignals(False)
        n = len(texts)
        what = f"{plural(n, 'string')} {'were' if n != 1 else 'was'} refused by {provider}."
        if others:
            self.refused_label.setText(f"{what} Translate them with another provider?")
        else:
            self.refused_label.setText(f"{what} Add another provider (e.g. with Duplicate in Settings) "
                                       "to translate them.")
        self.retry_combo.setVisible(bool(others))
        self.retry_btn.setVisible(bool(others))
        self.refused_panel.show()
        self._update_retry()
        self.body_scroll.ensureWidgetVisible(self.refused_panel)     # small windows: bring the offer into view

    def _update_retry(self) -> None:
        provider = self.retry_combo.currentData() or ""
        if not provider or not self._retry:
            self.retry_estimate.setText("")
            self.retry_btn.setEnabled(False)
            return
        self.retry_btn.setText(f"Translate refused with {provider}")
        include_reviewed = REVIEWED in self.statuses()
        sel = Selection.retry(self._retry, include_reviewed=include_reviewed, packages=self.packages)
        try:
            strings, tokens = self.ws.estimate(sel, provider)
        except WorkspaceError as e:
            self.retry_estimate.setText(str(e))
            self.retry_btn.setEnabled(False)
            return
        info = self.provider_info(provider)
        problem = "" if info is not None and info.model else " – this provider has no model"
        self.retry_estimate.setText("Estimate: " + self._estimate_text(strings, tokens, provider) + problem)
        if strings < len(self._retry) and not problem:
            self.retry_estimate.setText(self.retry_estimate.text()
                                        + f" ({len(self._retry) - strings:,} were refused by its model before)")
        self.retry_btn.setEnabled(strings > 0 and not problem and not self.is_running())

    def retry_texts(self) -> list[str]:
        return list(self._retry)

    # ----------------------------------------------------------- errors / end
    def _on_failed(self, message: str) -> None:
        self.log_view.appendPlainText(f"ERROR: {message}")
        details = getattr(self.sender(), "details", "")
        if details:
            self.log_view.appendPlainText(details.rstrip())
        self.summary.setText("The run failed – see the log.")
        self._show_error(message)

    def _show_error(self, message: str, title: str = "Translation failed") -> None:
        QMessageBox.critical(self, title, message)

    def _on_finished(self) -> None:
        job, self.job = self.job, None
        if job is not None:
            job.wait(5000)
            job.deleteLater()
        self._set_running(False)
        self.progress.setRange(0, max(self.progress.maximum(), 1))
        self.progress.setFormat("done")
        self._fill_models()
        self._update_estimate()
        if self.refused_panel.isVisible():
            self._update_retry()
        self.translated.emit()

    def _set_running(self, running: bool) -> None:
        widgets = [self.close_btn, self.provider_combo, self.model_list, self.max_batches, self.token_budget,
                   self.src_min_spin, self.src_max_spin, self.batch_spin, self.length_check, self.reasoning_combo,
                   self.include_reviewed_check, self.deploy_check, self.retry_combo, *self.status_checks.values()]
        for w in widgets:
            w.setEnabled(not running)
        self.reuse_btn.setEnabled(not running and bool(self._reuse and self._reuse.exact))
        if not running:
            self._update_model_filter_state()
        self.start_btn.setEnabled(not running and self._provider_problem() is None)
        self.retry_btn.setEnabled(not running and bool(self._retry) and bool(self.retry_combo.currentData()))
        self.stop_btn.setEnabled(running)

    # ------------------------------------------------------- confirmations
    def _confirm_reviewed(self) -> bool:
        """Ask before including reviewed translations (tests patch this)."""
        answer = QMessageBox.warning(
            self, "Re-translate reviewed translations",
            "Reviewed translations were checked by a human.\n\nIf you include them, a valid new machine "
            "translation replaces the reviewed text (the old one is kept as \"previous\").\n\nInclude them?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_reuse(self, rep) -> bool:
        """Ask before taking over existing translations (tests patch this)."""
        examples = "\n".join(f"• {src[:60]}  ←  {old[:60]}" for src, old, _ in rep.examples[:5])
        answer = QMessageBox.question(
            self, "Reuse existing translations",
            f"{plural(rep.exact, 'string')} equal an already translated string after normalising (case, "
            f"spaces, trailing punctuation, placeholder names) and can take over its translation"
            + (f", for example:\n\n{examples}" if examples else ".")
            + "\n\nThey are marked as translated by \"reuse\" and can be checked in the review "
              "(Model filter). Reuse them?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes)
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_missing_key(self, provider: str) -> bool:
        answer = QMessageBox.warning(
            self, "No API key",
            f"No API key is stored for provider '{provider}'.\n\nLocal servers often need no key; "
            "otherwise add one in Settings.\n\nStart anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_stop(self) -> bool:
        answer = QMessageBox.question(
            self, "Translation running",
            "A translation is still running. Stop it after the current batch?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    # ------------------------------------------------------------ closing
    def closeEvent(self, event: QCloseEvent) -> None:
        if self.is_running():
            event.ignore()
            if self._confirm_stop():
                self.stop()
            return
        self._stop_reuse()
        super().closeEvent(event)

    def reject(self) -> None:                      # Escape key
        if self.is_running():
            if self._confirm_stop():
                self.stop()
            return
        super().reject()

    def done(self, result: int) -> None:
        self._stop_reuse()
        super().done(result)

