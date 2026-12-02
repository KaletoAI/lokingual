import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from lokingual.core.memory import (
    FAILED,
    OPEN,
    REFUSED,
    REVIEWED,
    STALE,
    TRANSLATED,
    Selection,
    TranslationMemory,
)
from lokingual.core.units import TextUnit
from lokingual.gui.translate_dialog import TranslateDialog

from .conftest_extra import providers  # noqa: F401  (fixture)


@pytest.fixture
def no_boxes(monkeypatch):
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(
            QMessageBox,
            name,
            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No,
        )
    return shown


def make(qtbot, workspace, packages=None, texts=None):
    dlg = TranslateDialog(workspace, packages, texts=texts)
    qtbot.addWidget(dlg)
    return dlg


def test_memory_select_skipped_single_pass_and_filters(tmp_path):
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    units = [
        TextUnit("m1", "keyed", "K1", "open one"),
        TextUnit("m1", "keyed", "K2", "refused by a"),
        TextUnit("m2", "keyed", "K2b", "refused by a"),              # duplicate source across packages
        TextUnit("m1", "keyed", "K3", "refused by b"),
        TextUnit("m1", "keyed", "K4", "by a"),
        TextUnit("m1", "keyed", "K5", "by b"),
        TextUnit("m1", "keyed", "K6", "reviewed one"),
        TextUnit("m1", "keyed", "K7", "not translatable", translatable=False),
    ]
    mem.set("refused by a", "sorry", REFUSED, "a")
    mem.set("refused by b", "sorry", REFUSED, "b")
    mem.set("by a", "A", TRANSLATED, "a")
    mem.set("by a", "sorry", REFUSED, "a")                           # kept old translation, refused_by=["a"]
    mem.set("by b", "B", TRANSLATED, "b")
    mem.set("by b", "sorry", REFUSED, "a")                           # kept old translation, refused_by=["a"]
    mem.review("reviewed one", "R")
    mem.set("reviewed one", "sorry", REFUSED, "a", overwrite_reviewed=True)
    mem.set("not translatable", "sorry", REFUSED, "a")

    skipped = []
    out = mem.select(units, None, "a", skipped=skipped)
    assert out == ["open one", "refused by b"]
    assert skipped == ["refused by a"]                               # unique, excludes translated & untranslatable

    # Without a target model nothing is excluded by refused_by
    skipped_empty = []
    assert mem.select(units, None, "", skipped=skipped_empty) == ["open one", "refused by a", "refused by b"]
    assert skipped_empty == []

    # Unchecking REFUSED excludes "refused by a" by status, not because of model
    skipped_no_refused = []
    assert mem.select(units, Selection({OPEN, FAILED, STALE}), "a", skipped=skipped_no_refused) == ["open one"]
    assert skipped_no_refused == []

    # Model filter on DONE entries: "by a" is excluded by models={"b"}, only "by b" is skipped for refused_by
    skipped_model_filter = []
    assert mem.select(units, Selection({TRANSLATED}, {"b"}), "a", skipped=skipped_model_filter) == []
    assert skipped_model_filter == ["by b"]

    # Reviewed requires explicit opt-in before refused_by can be the sole reason for exclusion
    skipped_rev = []
    assert mem.select(units, Selection({REVIEWED}), "a", skipped=skipped_rev) == []
    assert skipped_rev == []
    assert mem.select(units, Selection({REVIEWED}, include_reviewed=True), "a", skipped=skipped_rev) == []
    assert skipped_rev == ["reviewed one"]

    # texts filter applies to skipped as well
    skipped_texts = []
    assert mem.select(units, Selection(texts={"open one"}), "a", skipped=skipped_texts) == ["open one"]
    assert skipped_texts == []


def test_workspace_strings_for_forwards_skipped(providers):
    alpha_srcs = [r["source"] for r in providers.strings(["Alpha Mod"], similar=False)]
    for src in alpha_srcs[:2]:
        providers.memory.set(src, "I'm sorry", REFUSED, "refuser", "strict")

    skipped = []
    todo = providers.strings_for(Selection(packages=["Alpha Mod"]), "strict", skipped=skipped)
    assert len(todo) == 2 and skipped == alpha_srcs[:2]

    skipped_none = []
    todo_all = providers.strings_for(Selection(packages=["Alpha Mod"]), None, skipped=skipped_none)
    assert len(todo_all) == 4 and skipped_none == []


def test_refused_hint_shown_for_refusing_provider_and_hidden_for_other(qtbot, providers, no_boxes):
    alpha_srcs = [r["source"] for r in providers.strings(["Alpha Mod"], similar=False)]
    for src in alpha_srcs:
        providers.memory.set(src, "I'm sorry", REFUSED, "refuser", "strict")

    dlg = make(qtbot, providers, ["Alpha Mod"])
    # Default provider is "fake" (model "fake-model"), which did not refuse them
    assert REFUSED in dlg.statuses()
    assert "4 strings" in dlg.header.text()
    assert dlg.skipped_hint.isHidden() and dlg.skipped_hint.text() == ""

    # Switching to "strict" (model "refuser") skips all 4 and explains why
    dlg.set_provider("strict")
    assert "0 strings" in dlg.header.text()
    assert not dlg.skipped_hint.isHidden()
    assert dlg.skipped_hint.property("role") == "warning"
    assert dlg.skipped_hint.textFormat() == Qt.TextFormat.PlainText
    hint = dlg.skipped_hint.text()
    assert hint.startswith("4 strings skipped:")
    assert "strict" in hint and "refuser" in hint
    assert hint.endswith("refused them before. Choose another provider to translate them.")

    # Unticking Refused means 0 strings match regardless of model -> no skipped hint
    dlg.set_statuses({OPEN, FAILED, STALE})
    assert "0 strings" in dlg.header.text()
    assert dlg.skipped_hint.isHidden() and dlg.skipped_hint.text() == ""

    # Ticking Refused again restores the hint; switching to "other" clears it and counts > 0
    dlg.set_statuses({REFUSED})
    assert not dlg.skipped_hint.isHidden() and "4 strings skipped:" in dlg.skipped_hint.text()
    dlg.set_provider("other")
    assert "4 strings" in dlg.header.text()
    assert dlg.skipped_hint.isHidden() and dlg.skipped_hint.text() == ""


def test_refused_hint_singular_partial_and_selected_mode(qtbot, providers, no_boxes, monkeypatch):
    alpha_srcs = [r["source"] for r in providers.strings(["Alpha Mod"], similar=False)]
    providers.memory.set(alpha_srcs[0], "I'm sorry", REFUSED, "refuser", "strict")

    # Partial skip: 3 open strings to translate + 1 refused string skipped (singular plural())
    dlg = make(qtbot, providers, ["Alpha Mod"])
    dlg.set_provider("strict")
    assert "3 strings" in dlg.header.text()
    assert not dlg.skipped_hint.isHidden()
    assert dlg.skipped_hint.text().startswith("1 string skipped:")

    # Single-pass guarantee: _update_estimate runs memory.select only once
    calls = []
    orig_select = providers.memory.select

    def spy_select(*a, **k):
        calls.append(1)
        return orig_select(*a, **k)

    monkeypatch.setattr(providers.memory, "select", spy_select)
    dlg._update_estimate()
    assert len(calls) == 1

    # "Re-translate selected" mode with a refused string
    dlg_sel = make(qtbot, providers, ["Alpha Mod"], texts=[alpha_srcs[0]])
    dlg_sel.set_provider("strict")
    assert "0 strings" in dlg_sel.header.text()
    assert not dlg_sel.skipped_hint.isHidden()
    assert "1 string skipped:" in dlg_sel.skipped_hint.text()
    dlg_sel.set_provider("other")
    assert "1 string," in dlg_sel.header.text()
    assert dlg_sel.skipped_hint.isHidden()
