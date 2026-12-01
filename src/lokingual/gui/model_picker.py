"""Searchable model combo box and loading the model list from a provider (off the GUI thread)."""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QComboBox, QCompleter, QStyledItemDelegate, QStyleOptionViewItem, QWidget

from ..core.llm import ModelInfo, OpenAICompatible
from .workers import Job

LIST_TIMEOUT = 20                     # seconds for GET /models
_running: set[Job] = set()            # keeps fetch jobs alive until their thread ends (even if the dialog closes)
INFO_ROLE = Qt.ItemDataRole.UserRole + 1   # extra text shown after a model name (e.g. its price)


def entry_text(index: QModelIndex | QPersistentModelIndex) -> str:
    """What a model entry shows: its name, plus the INFO_ROLE text (price) if set."""
    name = index.data(Qt.ItemDataRole.DisplayRole) or ""
    info = index.data(INFO_ROLE)
    return f"{name}  —  {info}" if info else str(name)


class InfoDelegate(QStyledItemDelegate):
    """Shows the INFO_ROLE text next to the model name without changing the item text (used for matching)."""

    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        super().initStyleOption(option, index)
        option.text = entry_text(index)


class SearchableCombo(QComboBox):
    """Editable combo box whose typed text filters the models (substring, case-insensitive).

    Free text is allowed. Enter is handled here (``entered`` is emitted with the current text) so it never
    triggers the dialog's default button; picking a model from the completer popup or the drop-down list
    emits ``picked``.
    """
    entered = Signal(str)
    picked = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setMaxVisibleItems(20)
        completer = QCompleter(self.model(), self)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        completer.setMaxVisibleItems(15)
        self.setCompleter(completer)
        self._picked: str | None = None
        completer.activated[str].connect(self._on_pick)
        self.textActivated.connect(self._on_pick)
        self._delegate = InfoDelegate(self)
        self.setItemDelegate(self._delegate)
        completer.popup().setItemDelegate(InfoDelegate(completer.popup()))

    def _on_pick(self, text: str) -> None:
        """A mouse pick fires both the completer and the combo; emit ``picked`` once, after Qt set the text."""
        if self._picked is None:
            QTimer.singleShot(0, self._emit_picked)
        self._picked = text

    def _emit_picked(self) -> None:
        text, self._picked = self._picked, None
        if text and text.strip():
            self.picked.emit(text.strip())

    def set_models(self, models: list[str], text: str | None = None, info: dict[str, str] | None = None) -> None:
        """Replace the offered models; keeps the typed text unless `text` is given.

        `info`: optional extra text per model (e.g. its price), shown next to the name."""
        keep = self.currentText() if text is None else text
        self.blockSignals(True)
        self.clear()
        self.addItems(models)
        if info:
            for i, name in enumerate(models):
                if name in info:
                    self.setItemData(i, info[name], INFO_ROLE)
        self.blockSignals(False)
        self.setCurrentText(keep)

    def entries(self) -> list[str]:
        """The texts the drop-down shows (model name + price info)."""
        return [entry_text(self.model().index(i, 0)) for i in range(self.count())]

    def items(self) -> list[str]:
        return [self.itemText(i) for i in range(self.count())]

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            self.entered.emit(self.currentText().strip())
            return
        super().keyPressEvent(event)


def fetch_models(url: str, key: str, on_done: Callable[[list], None], on_failed: Callable[[str], None],
                 on_finished: Callable[[], None] | None = None) -> Job:
    """Load the model list (list[ModelInfo], with prices if known) of an OpenAI-compatible server in a
    background Job.

    The Job has no parent and stays referenced until its thread ends, so closing the dialog that started it
    is safe. Callbacks run on the GUI thread."""
    def run(log, should_stop):
        return OpenAICompatible(url, key).list_model_infos(timeout=LIST_TIMEOUT)

    job = Job(run)
    job.done.connect(on_done)
    job.failed.connect(on_failed)
    if on_finished is not None:
        job.finished.connect(on_finished)

    def cleanup() -> None:
        job.wait(1000)
        _running.discard(job)
        job.deleteLater()
    job.finished.connect(cleanup)
    _running.add(job)
    job.start()
    return job


def chat_models(infos: object) -> list[ModelInfo]:
    """The chat models of a fetch result (tolerates plain model names)."""
    if not isinstance(infos, list):
        return []
    out = []
    for i in infos:
        if isinstance(i, str) and i.strip():
            out.append(ModelInfo(i.strip()))
        elif isinstance(i, ModelInfo) and i.chat:
            out.append(i)
    return out


def info_price(info: ModelInfo) -> dict | None:
    """{"in", "out"} (USD per 1M tokens) of a ModelInfo, or None unless both prices are known."""
    if info.input_per_m is None or info.output_per_m is None:
        return None
    return {"in": info.input_per_m, "out": info.output_per_m}
