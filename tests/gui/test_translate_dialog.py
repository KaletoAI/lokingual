import os
import threading

import pytest
from PySide6.QtWidgets import QMessageBox

from lokingual.gui.translate_dialog import TranslateDialog


@pytest.fixture
def no_boxes(monkeypatch):
    """Fail loudly instead of blocking on a modal message box."""
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


def make(qtbot, workspace, packages=None):
    dlg = TranslateDialog(workspace, packages)
    qtbot.addWidget(dlg)
    return dlg


def run(qtbot, dlg, timeout=10000):
    with qtbot.waitSignal(dlg.translated, timeout=timeout):
        dlg.start()
    assert not dlg.is_running()


def statuses(workspace, packages=None):
    return {r["status"] for r in workspace.strings(packages)}


def test_header_and_defaults(qtbot, workspace, no_boxes):
    workspace.cfg["providers"]["fake"]["price_per_1k"] = 0.5
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    assert dlg.provider_combo.currentText() == "fake"
    assert dlg.model_combo.currentText() == "fake-model"
    text = dlg.header.text()
    assert "Alpha Mod" in text and "4 strings" in text and " €" in text and "EUR" not in text
    assert dlg.stop_btn.isEnabled() is False


def test_run_translates(qtbot, workspace, fake_llm, no_boxes):
    received = []
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    dlg.translated.connect(lambda: received.append(True))
    run(qtbot, dlg)
    assert received and statuses(workspace, ["Alpha Mod"]) == {"translated"}
    assert dlg.last_result.stats.ok == 4
    assert "Translated: 4" in dlg.counters.text()
    assert "Finished" in dlg.summary.text()
    assert dlg.start_btn.isEnabled() and not dlg.stop_btn.isEnabled()
    assert not no_boxes


def test_fallback_chain(qtbot, workspace, fake_llm, no_boxes):
    dlg = make(qtbot, workspace)
    dlg.model_combo.setCurrentText("refuser")
    dlg.fallback_combo.setCurrentText("fake-model")
    dlg.add_btn.click()
    dlg.add_btn.click()                                   # duplicates are ignored
    assert dlg.fallback_models() == ["fake-model"]
    assert dlg.models() == ["refuser", "fake-model"]
    run(qtbot, dlg)
    assert "refuser" in fake_llm and "fake-model" in fake_llm
    assert statuses(workspace) == {"translated"}
    assert "add a fallback" not in dlg.summary.text()


def test_refused_without_fallback_hints(qtbot, workspace, fake_llm, no_boxes):
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    dlg.model_combo.setCurrentText("refuser")
    run(qtbot, dlg)
    assert "add a fallback model" in dlg.summary.text()


def test_fallback_list_order(qtbot, workspace, no_boxes):
    dlg = make(qtbot, workspace)
    for m in ("a", "b", "c"):
        dlg.fallback_combo.setCurrentText(m)
        dlg.add_btn.click()
    dlg.fallback_list.setCurrentRow(2)
    dlg.up_btn.click()
    assert dlg.fallback_models() == ["a", "c", "b"]
    dlg.down_btn.click()
    assert dlg.fallback_models() == ["a", "b", "c"]
    dlg.fallback_list.setCurrentRow(0)
    dlg.remove_btn.click()
    assert dlg.fallback_models() == ["b", "c"]


def test_max_batches(qtbot, workspace, fake_llm, no_boxes):
    workspace.cfg["batch_tokens"] = 20                    # one string per batch
    dlg = make(qtbot, workspace)
    dlg.max_batches.setValue(2)
    run(qtbot, dlg)
    assert len(fake_llm) == 2 and dlg.last_result.stats.batches == 2
    assert "translated" in statuses(workspace) and "open" in statuses(workspace)


def test_token_budget(qtbot, workspace, fake_llm, no_boxes):
    workspace.cfg["batch_tokens"] = 20
    dlg = make(qtbot, workspace)
    dlg.token_budget.setValue(30)                         # each fake call uses 22 tokens
    run(qtbot, dlg)
    assert len(fake_llm) == 2
    assert dlg.last_result.stats.budget_reached and "budget" in dlg.summary.text()


def _gate_llm(monkeypatch):
    """Make every LLM call wait until the gate opens."""
    from lokingual.core.llm import OpenAICompatible
    gate, entered = threading.Event(), threading.Event()
    original = OpenAICompatible.chat

    def chat(self, *a):
        entered.set()
        gate.wait(10)
        return original(self, *a)

    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    return gate, entered


def test_stop(qtbot, workspace, fake_llm, no_boxes, monkeypatch):
    workspace.cfg["batch_tokens"] = 20
    gate, entered = _gate_llm(monkeypatch)
    dlg = make(qtbot, workspace)
    with qtbot.waitSignal(dlg.translated, timeout=10000):
        dlg.start()
        assert dlg.is_running() and not dlg.start_btn.isEnabled() and dlg.stop_btn.isEnabled()
        assert entered.wait(5)
        dlg.stop_btn.click()
        gate.set()
    assert not dlg.is_running()
    assert len(fake_llm) == 1
    assert dlg.last_result.stopped and "Stopped" in dlg.summary.text()
    assert dlg.start_btn.isEnabled() and dlg.close_btn.isEnabled() and not dlg.stop_btn.isEnabled()


def test_close_while_running_is_prevented(qtbot, workspace, fake_llm, no_boxes, monkeypatch):
    workspace.cfg["batch_tokens"] = 20
    gate, entered = _gate_llm(monkeypatch)
    dlg = make(qtbot, workspace)
    dlg.show()
    asked = []
    monkeypatch.setattr(dlg, "_confirm_stop", lambda: asked.append(1) or False)
    dlg.start()
    try:
        assert entered.wait(5)
        assert dlg.close() is False and dlg.isVisible() and dlg.is_running()
        dlg.reject()
        assert dlg.isVisible() and dlg.is_running() and len(asked) == 2
        monkeypatch.setattr(dlg, "_confirm_stop", lambda: True)
        assert dlg.close() is False                       # stops, but stays open until finished
    finally:
        gate.set()
    qtbot.waitUntil(lambda: not dlg.is_running(), timeout=10000)
    assert dlg.last_result.stopped
    assert dlg.close() is True


def test_deploy(qtbot, workspace, fake_llm, no_boxes):
    dlg = make(qtbot, workspace)
    dlg.deploy_check.setChecked(True)
    run(qtbot, dlg)
    build = dlg.last_result.build
    assert build is not None and build.entries > 0 and os.path.exists(build.output_path)
    assert "Deployed" in dlg.summary.text()


def test_missing_key_warns(qtbot, workspace, fake_llm, no_boxes, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    dlg = make(qtbot, workspace)
    dlg.start()                                           # box answered "No"
    assert not dlg.is_running() and no_boxes[0][0] == "warning" and not fake_llm
    monkeypatch.setattr(dlg, "_confirm_missing_key", lambda p: True)
    run(qtbot, dlg)
    assert fake_llm


def test_error_is_shown(qtbot, workspace, no_boxes, monkeypatch):
    from lokingual.core.llm import AuthError, OpenAICompatible

    def chat(self, *a):
        raise AuthError("401 bad key")

    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    dlg = make(qtbot, workspace)
    run(qtbot, dlg)
    assert no_boxes and no_boxes[0][0] == "critical"
    assert "ERROR" in dlg.log_view.toPlainText() and "API key" in dlg.log_view.toPlainText()
    assert dlg.start_btn.isEnabled()


def test_cost_uses_shared_format(qtbot, workspace, fake_llm, no_boxes):
    from lokingual.gui.util import estimate_cost, format_cost
    workspace.cfg["providers"]["fake"]["price_per_1k"] = 0.5
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    _, tokens = workspace.total_todo(["Alpha Mod"])
    assert format_cost(estimate_cost(tokens, 0.5)) in dlg.header.text()
    run(qtbot, dlg)
    st = dlg.last_result.stats
    expected = format_cost(estimate_cost(st.usage.prompt_tokens, 0.5))
    assert f"Cost so far: ~{expected}" in dlg.counters.text()
    assert f"Cost: ~{expected}." in dlg.summary.text()
    assert "EUR" not in dlg.counters.text() + dlg.summary.text()


def test_no_provider_configured(qtbot, workspace, fake_llm, no_boxes):
    workspace.cfg["providers"].clear()
    workspace.cfg["default_provider"] = None
    dlg = make(qtbot, workspace)
    assert "No LLM provider configured" in dlg.notice.text() and "Settings" in dlg.notice.text()
    assert not dlg.notice.isHidden()
    assert not dlg.start_btn.isEnabled()
    dlg.model_combo.setCurrentText("typed-model")          # a typed model alone must not start a run
    dlg.start()
    assert not dlg.is_running() and not fake_llm
    assert no_boxes and "No LLM provider configured" in no_boxes[0][1][2]


def test_provider_present_hides_notice(qtbot, workspace, no_boxes):
    dlg = make(qtbot, workspace)
    assert dlg.notice.isHidden() and dlg.start_btn.isEnabled()


def test_translate_called_with_valid_kwargs(qtbot, workspace, fake_llm, no_boxes, monkeypatch):
    """The dialog must only use parameters Workspace.translate actually has (token_budget was renamed)."""
    import inspect
    sig = inspect.signature(type(workspace).translate)
    assert "token_budget" not in sig.parameters and "batch_tokens" in sig.parameters
    calls = []
    original = workspace.translate

    def spy(*a, **k):
        sig.bind(workspace, *a, **k)                      # raises TypeError on unknown kwargs
        calls.append(k)
        return original(*a, **k)

    monkeypatch.setattr(workspace, "translate", spy)
    dlg = make(qtbot, workspace)
    dlg.token_budget.setValue(100000)
    run(qtbot, dlg)
    assert calls and calls[0]["max_tokens"] == 100000 and "token_budget" not in calls[0]
    assert dlg.last_result is not None and "Finished" in dlg.summary.text()
