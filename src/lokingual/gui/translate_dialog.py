"""Dialog that runs a translation (and optionally a deploy) for selected packages."""
from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QListWidget, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox,
                               QVBoxLayout, QWidget)

from ..core import secrets
from ..core.workspace import Workspace, WorkspaceError
from .model_picker import SearchableCombo, chat_models, fetch_models, info_price
from .util import OUTPUT_FACTOR, estimate_cost, format_cost, format_price, model_price
from .workers import Job

NO_PROVIDER_TEXT = "No LLM provider configured – open Settings to add one."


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


@dataclass
class RunResult:
    stats: object                      # RunStats
    build: object | None = None        # BuildResult when deployed
    stopped: bool = False


class TranslateDialog(QDialog):
    translated = Signal()

    def __init__(self, workspace: Workspace, packages: list[str] | None, parent: QWidget | None = None):
        super().__init__(parent)
        self.ws, self.packages = workspace, packages or None
        self.cfg = workspace.cfg
        self.job: Job | None = None
        self._fetch_job: Job | None = None         # model list download (independent of the run)
        self._fetch_provider = ""
        self._loaded_prices: dict[str, dict] = {}  # model -> price, from a model list loaded in this dialog
        self._todo: tuple[int, int] | None = None  # (strings, input tokens) still to translate
        self.last_result: RunResult | None = None
        self.setWindowTitle("Translate")
        self.resize(640, 640)
        self._build_ui()
        self._fill_providers()
        self._update_estimate()
        self._set_running(False)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        self.header = QLabel()
        self.header.setWordWrap(True)
        lay.addWidget(self.header)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        self.notice.setStyleSheet("color: #b00020; font-weight: bold;")
        self.notice.hide()
        lay.addWidget(self.notice)
        lay.addWidget(self._model_box())
        lay.addWidget(self._options_box())
        lay.addWidget(self._progress_box())
        self.log_view = QPlainTextEdit(readOnly=True)
        self.log_view.setMaximumBlockCount(5000)
        lay.addWidget(self.log_view, 1)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        lay.addWidget(self.summary)
        lay.addLayout(self._button_row())

    def _model_box(self) -> QGroupBox:
        box = QGroupBox("Provider and models")
        form = QFormLayout(box)
        self.provider_combo = QComboBox()
        self.provider_combo.currentTextChanged.connect(self._on_provider_changed)
        form.addRow("Provider:", self.provider_combo)
        self.model_combo = SearchableCombo()
        self.model_combo.lineEdit().setPlaceholderText("Type to search or enter a model name")
        self.model_combo.currentTextChanged.connect(lambda _t: self._show_header())
        self.load_models_btn = QPushButton("Load from server", clicked=self.load_models)
        self.load_models_btn.setToolTip("No models are stored for this provider – fetch the list from the server")
        primary_row = QHBoxLayout()
        primary_row.addWidget(self.model_combo, 1)
        primary_row.addWidget(self.load_models_btn)
        form.addRow("Primary model:", primary_row)
        self.fallback_list = QListWidget()
        self.fallback_list.setMaximumHeight(90)
        self.fallback_combo = SearchableCombo()
        self.fallback_combo.lineEdit().setPlaceholderText("Search a fallback model")
        self.fallback_combo.entered.connect(self._add_fallback)
        self.fallback_combo.picked.connect(self._add_fallback)
        self.add_btn = QPushButton("Add", clicked=lambda: self._add_fallback())
        self.remove_btn = QPushButton("Remove", clicked=self._remove_fallback)
        self.up_btn = QPushButton("Up", clicked=lambda: self._move_fallback(-1))
        self.down_btn = QPushButton("Down", clicked=lambda: self._move_fallback(1))
        row = QHBoxLayout()
        row.addWidget(self.fallback_combo, 1)
        for w in (self.add_btn, self.remove_btn, self.up_btn, self.down_btn):
            row.addWidget(w)
        col = QVBoxLayout()
        col.addWidget(QLabel("Used in order for strings the primary model refused."))
        col.addWidget(self.fallback_list)
        col.addLayout(row)
        form.addRow("Fallback models:", col)
        return box

    def _options_box(self) -> QGroupBox:
        box = QGroupBox("Options")
        form = QFormLayout(box)
        self.max_batches = QSpinBox(minimum=0, maximum=100000)
        self.max_batches.setSpecialValueText("unlimited")
        self.max_batches.setToolTip("Limit the number of batches, e.g. for a test run. 0 = unlimited.")
        form.addRow("Max batches:", self.max_batches)
        self.token_budget = QSpinBox(minimum=0, maximum=2_000_000_000, singleStep=10000)
        self.token_budget.setSpecialValueText("unlimited")
        self.token_budget.setToolTip("Stop once this many tokens (input + output) were used. 0 = unlimited.")
        form.addRow("Token budget:", self.token_budget)
        self.deploy_check = QCheckBox("Deploy after translation")
        self.deploy_check.setToolTip("Build the translation mod into the game after the run.")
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
        lay.addWidget(self.counters)
        self._show_counters(Progress(0, 0, 0, 0, 0, 0, 0, ""))
        return box

    def _button_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addStretch(1)
        self.start_btn = QPushButton("Start", clicked=self.start)
        self.stop_btn = QPushButton("Stop", clicked=self.stop)
        self.close_btn = QPushButton("Close", clicked=self.close)
        for b in (self.start_btn, self.stop_btn, self.close_btn):
            row.addWidget(b)
        self.start_btn.setDefault(True)
        return row

    # ---------------------------------------------------------- providers
    def _fill_providers(self) -> None:
        names = list(self.cfg.get("providers", {}))
        self.provider_combo.addItems(names)
        default = self.cfg.get("default_provider")
        if default in names:
            self.provider_combo.setCurrentText(default)
        self._on_provider_changed(self.provider_combo.currentText())
        if not names:
            self.notice.setText(NO_PROVIDER_TEXT)
            self.notice.show()

    def has_provider(self) -> bool:
        return bool(self.provider_combo.currentText().strip())

    def _provider_models(self, name: str) -> list[str]:
        return list(self.cfg.get("providers", {}).get(name, {}).get("models", []))

    def _provider(self) -> dict:
        p = self.cfg.get("providers", {}).get(self.provider_combo.currentText(), {})
        return p if isinstance(p, dict) else {}

    def price(self, model: str) -> dict | None:
        """{"in", "out"} USD per 1M tokens of `model` for the current provider (None = unknown)."""
        return model_price(self._provider(), model) or self._loaded_prices.get(model)

    def _price_labels(self, models: list[str]) -> dict[str, str]:
        return {m: format_price(self.price(m)) for m in models}

    def _on_provider_changed(self, name: str) -> None:
        self._loaded_prices = {}
        models = self._provider_models(name)
        labels = self._price_labels(models)
        self.model_combo.set_models(models, models[0] if models else "", labels)
        self.fallback_combo.set_models(models, "", labels)
        self.fallback_list.clear()
        self.load_models_btn.setVisible(bool(name) and not models)
        self._update_estimate()

    # ------------------------------------------------- models from server
    def load_models(self) -> None:
        """Fetch the provider's model list in the background (for providers without stored models)."""
        provider = self.provider_combo.currentText()
        url = self.cfg.get("providers", {}).get(provider, {}).get("url", "")
        if self._fetch_job is not None or not url:
            return
        try:
            key = secrets.get_key(provider)
        except Exception:                           # keyring unavailable: local servers need no key
            key = ""
        self._fetch_provider = provider
        self.load_models_btn.setEnabled(False)
        self.load_models_btn.setText("Loading…")
        self._fetch_job = fetch_models(url, key, self._on_models_loaded, self._on_models_failed,
                                       self._on_fetch_finished)

    def _on_models_loaded(self, infos: object) -> None:
        infos = chat_models(infos)
        if self.provider_combo.currentText() != self._fetch_provider:
            return
        self._loaded_prices = {i.id: p for i in infos if (p := info_price(i)) is not None}
        models = [i.id for i in infos]
        labels = self._price_labels(models)
        self.model_combo.set_models(models, None, labels)
        self.fallback_combo.set_models(models, None, labels)
        self._show_header()
        if not models:
            QMessageBox.information(self, "Load models",
                                    "The server returned no models. You can still type a model name.")
            return
        self.model_combo.setFocus()

    def _on_models_failed(self, message: str) -> None:
        QMessageBox.warning(self, "Load models", f"Could not load the model list.\n\n{message}")

    def _on_fetch_finished(self) -> None:
        self._fetch_job = None
        self.load_models_btn.setText("Load from server")
        self.load_models_btn.setEnabled(not self.is_running())

    def estimate(self, input_tokens: int) -> float | None:
        """Estimated USD cost with the primary model: input + (input × OUTPUT_FACTOR) output tokens."""
        primary = self.model_combo.currentText().strip()
        return estimate_cost(input_tokens, int(input_tokens * OUTPUT_FACTOR), self.price(primary))

    def run_cost(self, by_model: dict) -> float | None:
        """USD spent so far: each model's prompt/completion tokens at its own price; None if any is unknown."""
        total = 0.0
        for model, (prompt, completion) in by_model.items():
            if not (prompt or completion):
                continue
            cost = estimate_cost(prompt, completion, self.price(model))
            if cost is None:
                return None
            total += cost
        return total

    # ------------------------------------------------------------ fallback
    def _add_fallback(self, name: str | None = None) -> None:
        name = (self.fallback_combo.currentText() if name is None else name).strip()
        if name and name not in self.fallback_models():
            self.fallback_list.addItem(name)
        if name:
            self.fallback_combo.setCurrentText("")

    def _remove_fallback(self) -> None:
        row = self.fallback_list.currentRow()
        if row >= 0:
            self.fallback_list.takeItem(row)

    def _move_fallback(self, delta: int) -> None:
        row = self.fallback_list.currentRow()
        new = row + delta
        if row < 0 or not 0 <= new < self.fallback_list.count():
            return
        item = self.fallback_list.takeItem(row)
        self.fallback_list.insertItem(new, item)
        self.fallback_list.setCurrentRow(new)

    def fallback_models(self) -> list[str]:
        return [self.fallback_list.item(i).text() for i in range(self.fallback_list.count())]

    def models(self) -> list[str]:
        primary = self.model_combo.currentText().strip()
        return [m for m in [primary] + self.fallback_models() if m]

    # ------------------------------------------------------------ estimate
    def _update_estimate(self) -> None:
        what = ", ".join(self.packages) if self.packages else "all packages"
        try:
            self._todo = self.ws.total_todo(self.packages)
        except WorkspaceError as e:
            self._todo = None
            self.header.setText(f"<b>Packages:</b> {what}<br>{e}")
            return
        self._show_header()

    def _show_header(self) -> None:
        """Header text from the cached to-do totals and the primary model's price."""
        if self._todo is None:
            return
        what = ", ".join(self.packages) if self.packages else "all packages"
        strings, tokens = self._todo
        out = int(tokens * OUTPUT_FACTOR)
        text = (f"<b>Packages:</b> {what}<br><b>To translate:</b> {strings} strings, "
                f"~{tokens:,} input tokens, ~{out:,} output tokens")
        if self.has_provider() and self.model_combo.currentText().strip():
            cost = self.estimate(tokens)
            text += f", ~{format_cost(cost)}" if cost is not None else ", price unknown"
        self.header.setText(text)

    # ---------------------------------------------------------------- run
    def is_running(self) -> bool:
        return self.job is not None

    def start(self) -> None:
        if self.is_running():
            return
        if not self.has_provider():
            QMessageBox.warning(self, "Translate", NO_PROVIDER_TEXT)
            return
        models = self.models()
        if not models:
            QMessageBox.warning(self, "Translate", "Please choose a primary model.")
            return
        provider = self.provider_combo.currentText()
        if not secrets.get_key(provider) and not self._confirm_missing_key(provider):
            return
        self._reset_progress()
        job = Job(self._make_job(models, provider), self)
        job.log.connect(self.log_view.appendPlainText)
        job.progress.connect(self._on_progress)
        job.done.connect(self._on_done)
        job.failed.connect(self._on_failed)
        job.finished.connect(self._on_finished)
        self.job = job
        self._set_running(True)
        self.log_view.appendPlainText(f"Starting: {' -> '.join(models)} via {provider}")
        job.start()

    def _make_job(self, models: list[str], provider: str | None):
        ws, packages = self.ws, self.packages
        max_batches = self.max_batches.value() or None
        max_tokens = self.token_budget.value() or None
        deploy = self.deploy_check.isChecked()

        def run(log, should_stop, progress) -> RunResult:
            def on_batch(st, n, total, model):
                progress(Progress(st.ok, st.refused, st.failed, st.usage.prompt_tokens,
                                  st.usage.completion_tokens, n, total, model,
                                  {m: tuple(v) for m, v in st.by_model.items()}))
            stats = ws.translate(models, provider=provider, packages=packages, max_batches=max_batches,
                                 log=log, should_stop=should_stop, max_tokens=max_tokens, on_batch=on_batch)
            if should_stop():
                return RunResult(stats, stopped=True)
            build = None
            if deploy:
                log("Deploying translation …")
                build = ws.build()
            return RunResult(stats, build)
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
        self.progress.setRange(0, 0)               # busy until the first batch reports
        self.progress.setFormat("starting …")
        self._show_counters(Progress(0, 0, 0, 0, 0, 0, 0, ""))

    def _on_progress(self, p: object) -> None:
        if not isinstance(p, Progress):
            return
        self.progress.setRange(0, max(p.batch_count, 1))
        self.progress.setValue(p.batch_no)
        self.progress.setFormat(f"{p.model}: batch {p.batch_no}/{p.batch_count}")
        self._show_counters(p)

    def _show_counters(self, p: Progress) -> None:
        tokens = p.prompt_tokens + p.completion_tokens
        text = (f"Translated: {p.ok}   Refused: {p.refused}   Failed: {p.failed}   "
                f"Tokens used: {tokens:,} ({p.prompt_tokens:,} in / {p.completion_tokens:,} out)")
        cost = self.run_cost(p.by_model)
        if cost is not None and tokens:
            text += f"   Cost so far: ~{format_cost(cost)}"
        self.counters.setText(text)

    def _on_done(self, result: object) -> None:
        if not isinstance(result, RunResult):
            return
        self.last_result = result
        summary = self._summary(result)
        self.summary.setText(summary)
        self.log_view.appendPlainText(summary)

    def _summary(self, r: RunResult) -> str:
        st = r.stats
        tokens = st.usage.prompt_tokens + st.usage.completion_tokens
        parts = [f"{'Stopped' if r.stopped else 'Finished'}: {st.ok} translated, {st.refused} refused, "
                 f"{st.failed} failed, {tokens:,} tokens used."]
        cost = self.run_cost(getattr(st, "by_model", {}) or {})
        if cost is not None and tokens:
            parts.append(f"Cost: ~{format_cost(cost)}.")
        if st.budget_reached:
            parts.append("The token budget was reached – the run stopped early.")
        if st.refused and not self.fallback_models():
            parts.append("Some strings were refused – add a fallback model to translate them.")
        if r.build is not None:
            parts.append(self._build_summary(r.build))
        return " ".join(parts)

    @staticmethod
    def _build_summary(b) -> str:
        text = f"Deployed {b.entries} entries to {b.output_path}."
        if b.errors:
            text += f" {len(b.errors)} error(s): " + "; ".join(b.errors[:3])
        return text

    def _on_failed(self, message: str) -> None:
        self.log_view.appendPlainText(f"ERROR: {message}")
        self.summary.setText("The run failed – see the log.")
        self._show_error(message)

    def _show_error(self, message: str) -> None:
        QMessageBox.critical(self, "Translation failed", message)

    def _on_finished(self) -> None:
        job, self.job = self.job, None
        if job is not None:
            job.wait(5000)
            job.deleteLater()
        self._set_running(False)
        self.progress.setRange(0, max(self.progress.maximum(), 1))
        self.progress.setFormat("done")
        self._update_estimate()
        self.translated.emit()

    def _set_running(self, running: bool) -> None:
        for w in (self.start_btn, self.close_btn, self.provider_combo, self.model_combo, self.fallback_list,
                  self.fallback_combo, self.load_models_btn, self.add_btn, self.remove_btn, self.up_btn, self.down_btn,
                  self.max_batches, self.token_budget, self.deploy_check):
            w.setEnabled(not running)
        self.start_btn.setEnabled(not running and self.has_provider())
        self.stop_btn.setEnabled(running)

    # ------------------------------------------------------- confirmations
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
        super().closeEvent(event)

    def reject(self) -> None:                      # Escape key
        if self.is_running():
            if self._confirm_stop():
                self.stop()
            return
        super().reject()
