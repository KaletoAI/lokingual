"""GUI tests for displaying failure/refusal reasons in ReviewWindow and TranslateDialog."""
from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from lokingual.core.llm import OpenAICompatible, Usage
from lokingual.core.memory import FAILED, REFUSED
from lokingual.core.units import text_hash
from lokingual.gui.review_window import ALL, COL_SOURCE, COL_STATUS, ReviewWindow
from lokingual.gui.translate_dialog import TranslateDialog

from .conftest_extra import providers  # noqa: F401 (fixture)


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


def _select_by_source(w: ReviewWindow, source: str) -> int:
    for i in range(w.proxy.rowCount()):
        if w.proxy.index(i, COL_SOURCE).data(Qt.ItemDataRole.ToolTipRole) == source:
            w.select_proxy_row(i)
            return i
    raise AssertionError(f"source not visible: {source}")


def test_review_window_shows_reason_and_handles_legacy_entries(qtbot, workspace, monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    monkeypatch.setattr(ReviewWindow, "_confirm_reset", lambda self: True)

    mem = workspace.memory
    src_fail = "Hello {0} from alpha"
    src_ref = "happy alpha"
    src_old = "happy beta"
    src_open = "I feel good about beta."

    mem.set(src_fail, "Hallo von alpha", FAILED, "m1", "fake", reason="placeholder missing: {0}")
    mem.set(src_ref, "I'm sorry, I can't help with that.", REFUSED, "m1", "fake",
            reason='refusal wording: "I can\'t help"')
    # Simulate an older entry on disk without fail_reason
    mem.entries[text_hash(src_old)] = {
        "src": src_old,
        "status": FAILED,
        "attempt_model": "old-m",
        "last_output": "broken",
        "ts": 1.0,
    }
    mem.save()

    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    w.show()
    qtbot.waitExposed(w)
    w.status_combo.setCurrentText(ALL)

    # 1. Failed entry with reason -> detail panel and status cell tooltip show Reason
    p_fail = _select_by_source(w, src_fail)
    assert not w.reason_label.isHidden()
    assert w.reason_label.text() == "placeholder missing: {0}"
    assert w.proxy.index(p_fail, COL_STATUS).data(Qt.ItemDataRole.ToolTipRole) == (
        "Reason: placeholder missing: {0}"
    )

    # 2. Refused entry with reason -> detail panel and status cell tooltip show Reason
    p_ref = _select_by_source(w, src_ref)
    assert not w.reason_label.isHidden()
    assert w.reason_label.text() == 'refusal wording: "I can\'t help"'
    assert w.proxy.index(p_ref, COL_STATUS).data(Qt.ItemDataRole.ToolTipRole) == (
        'Reason: refusal wording: "I can\'t help"'
    )

    # 3. Legacy failed entry without fail_reason -> shows nothing
    p_old = _select_by_source(w, src_old)
    assert w.reason_label.isHidden()
    assert w.proxy.index(p_old, COL_STATUS).data(Qt.ItemDataRole.ToolTipRole) is None

    # 4. Open entry -> shows nothing
    p_open = _select_by_source(w, src_open)
    assert w.reason_label.isHidden()
    assert w.proxy.index(p_open, COL_STATUS).data(Qt.ItemDataRole.ToolTipRole) is None

    # 5. Saving failed row as reviewed clears fail_reason and hides Reason row
    p_fail = _select_by_source(w, src_fail)
    w.translation_edit.setPlainText("Hallo {0} von alpha")
    assert w.save_current() is True
    assert w.reason_label.isHidden()
    assert w.proxy.index(p_fail, COL_STATUS).data(Qt.ItemDataRole.ToolTipRole) is None


def test_translate_dialog_appends_failure_lines_after_summary(qtbot, providers, no_boxes, monkeypatch):
    def partial_fail_chat(self, model, system, user):
        out = []
        for ln in user.splitlines():
            if ln.startswith("#"):
                continue
            parts = ln.split("\t")
            item_id, text = parts[0], parts[-1]
            if "{0}" in text:
                out.append(f"{item_id}\tHallo ohne Platzhalter")
            elif "waved" in text:
                out.append(f"{item_id}\tI'm sorry, I can't help with that.")
            else:
                out.append(f"{item_id}\tDE {text}")
        return "\n".join(out), Usage(12, 14)

    monkeypatch.setattr(OpenAICompatible, "chat", partial_fail_chat)

    dlg = TranslateDialog(providers, ["Alpha Mod"])
    qtbot.addWidget(dlg)
    with qtbot.waitSignal(dlg.translated, timeout=10000):
        dlg.start()

    # Summary label stays concise (without "  failed:" lines)
    assert dlg.summary.text().startswith("Finished: 2 translated, 1 refused, 1 failed")
    assert "failed:" not in dlg.summary.text()

    # Log view keeps per-batch line and appends failure lines right after the summary
    lines = dlg.log_view.toPlainText().splitlines()
    assert any(ln.startswith("  batch 1/1: 2 ok, 1 refused, 1 failed") for ln in lines)
    fin_idx = next(i for i, ln in enumerate(lines) if ln.startswith("Finished: "))
    after = lines[fin_idx + 1:]
    assert len(after) == 2
    assert any("  failed: placeholder missing: {0} – Hello {0} from alpha" == ln for ln in after)
    assert any('  failed: refusal wording: "I can\'t help" – [INITIATOR_nameDef] waved at alpha.' == ln for ln in after)
    assert not no_boxes
