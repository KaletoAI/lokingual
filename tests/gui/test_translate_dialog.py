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
    workspace.cfg["providers"]["fake"]["prices"] = {"fake-model": {"in": 0.5, "out": 1.5}}
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    assert dlg.provider_combo.currentText() == "fake"
    assert dlg.model_combo.currentText() == "fake-model"
    text = dlg.header.text()
    assert "Alpha Mod" in text and "4 strings" in text and "$" in text and "€" not in text
    assert "price unknown" not in text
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
    price = {"in": 500.0, "out": 1000.0}
    workspace.cfg["providers"]["fake"]["prices"] = {"fake-model": price}
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    _, tokens = workspace.total_todo(["Alpha Mod"])
    assert format_cost(estimate_cost(tokens, int(tokens * 1.3), price)) in dlg.header.text()
    run(qtbot, dlg)
    st = dlg.last_result.stats
    expected = format_cost(estimate_cost(st.usage.prompt_tokens, st.usage.completion_tokens, price))
    assert expected.startswith("$")
    assert f"Cost so far: ~{expected}" in dlg.counters.text()
    assert f"Cost: ~{expected}." in dlg.summary.text()
    assert "€" not in dlg.counters.text() + dlg.summary.text()


def test_estimate_uses_primary_model_price(qtbot, workspace, no_boxes):
    workspace.cfg["providers"]["fake"]["prices"] = {"fake-model": {"in": 1.0, "out": 2.0},
                                                    "fake-fallback": {"in": 100.0, "out": 200.0}}
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    _, tokens = workspace.total_todo(["Alpha Mod"])
    expected = (tokens * 1.0 + int(tokens * 1.3) * 2.0) / 1e6
    assert dlg.estimate(tokens) == pytest.approx(expected)
    dlg.model_combo.setCurrentText("fake-fallback")            # header follows the primary model
    assert dlg.estimate(tokens) == pytest.approx((tokens * 100.0 + int(tokens * 1.3) * 200.0) / 1e6)
    dlg.model_combo.setCurrentText("unpriced-model")
    assert dlg.estimate(tokens) is None and "price unknown" in dlg.header.text()


def test_header_price_unknown_without_prices(qtbot, workspace, no_boxes):
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    assert "price unknown" in dlg.header.text() and "$" not in dlg.header.text()


def test_live_cost_with_two_models_of_different_prices(qtbot, workspace, fake_llm, no_boxes):
    """Refused strings go to the fallback; each model's tokens are charged at its own price."""
    from lokingual.gui.util import format_cost
    workspace.cfg["providers"]["fake"]["models"] = ["refuser", "fake-model"]
    workspace.cfg["providers"]["fake"]["prices"] = {"refuser": {"in": 1000.0, "out": 2000.0},
                                                    "fake-model": {"in": 10.0, "out": 30.0}}
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    dlg.fallback_combo.setCurrentText("fake-model")
    dlg.add_btn.click()
    assert dlg.models() == ["refuser", "fake-model"]
    run(qtbot, dlg)
    by_model = dlg.last_result.stats.by_model
    assert set(by_model) == {"refuser", "fake-model"}
    (rp, rc), (fp, fc) = by_model["refuser"], by_model["fake-model"]
    assert (fp, fc) != (0, 0) and fc / fp == pytest.approx(12 / 10)         # fake_llm: Usage(10, 12) per batch
    expected = (rp * 1000.0 + rc * 2000.0 + fp * 10.0 + fc * 30.0) / 1e6
    assert dlg.run_cost(by_model) == pytest.approx(expected)
    assert f"Cost so far: ~{format_cost(expected)}" in dlg.counters.text()
    assert f"Cost: ~{format_cost(expected)}." in dlg.summary.text()


def test_live_cost_unknown_price_shows_tokens_only(qtbot, workspace, fake_llm, no_boxes):
    workspace.cfg["providers"]["fake"]["prices"] = {"fake-model": {"in": 1.0, "out": 2.0}}
    workspace.cfg["providers"]["fake"]["models"] = ["refuser", "fake-model"]
    dlg = make(qtbot, workspace, ["Alpha Mod"])
    dlg.fallback_combo.setCurrentText("fake-model")
    dlg.add_btn.click()
    run(qtbot, dlg)
    assert "Tokens used:" in dlg.counters.text() and "Cost" not in dlg.counters.text()
    assert "Cost" not in dlg.summary.text()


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


# ---------------------------------------------------------------- searchable model combos
def test_model_combos_are_searchable(qtbot, workspace, no_boxes):
    from PySide6.QtCore import Qt
    dlg = make(qtbot, workspace)
    for combo in (dlg.model_combo, dlg.fallback_combo):
        completer = combo.completer()
        assert completer.filterMode() == Qt.MatchFlag.MatchContains
        assert completer.caseSensitivity() == Qt.CaseSensitivity.CaseInsensitive
        assert combo.items() == ["fake-model", "fake-fallback"]
    dlg.fallback_combo.lineEdit().clear()
    qtbot.keyClicks(dlg.fallback_combo.lineEdit(), "FALL")
    c = dlg.fallback_combo.completer()
    assert [c.completionModel().index(i, 0).data() for i in range(c.completionCount())] == ["fake-fallback"]
    c.activated[str].emit("fake-fallback")                         # picked from the search popup
    qtbot.waitUntil(lambda: dlg.fallback_models() == ["fake-fallback"], timeout=2000)
    dlg.fallback_combo.setCurrentText("typed-fallback")
    qtbot.keyClick(dlg.fallback_combo, Qt.Key.Key_Return)          # Enter adds free text, no run starts
    assert dlg.fallback_models() == ["fake-fallback", "typed-fallback"]
    assert not dlg.is_running()
    assert dlg.load_models_btn.isHidden()                         # models are stored for "fake"


def test_load_models_from_server_when_none_stored(qtbot, workspace, no_boxes, monkeypatch):
    from lokingual.core.llm import ModelInfo, OpenAICompatible
    calls = []
    infos = [ModelInfo("b-model", 1.0, 2.0), ModelInfo("a-model"), ModelInfo("speech", chat=False)]
    monkeypatch.setattr(OpenAICompatible, "list_model_infos",
                        lambda self, timeout=20: calls.append((self.base_url, self.api_key)) or infos)
    workspace.cfg["providers"]["fake"].pop("models")
    dlg = make(qtbot, workspace)
    assert dlg.model_combo.currentText() == "" and not dlg.load_models_btn.isHidden()
    dlg.load_models_btn.click()
    qtbot.waitUntil(lambda: dlg._fetch_job is None, timeout=5000)
    assert calls == [("http://fake.invalid/v1", "test-key")]
    assert dlg.model_combo.items() == ["b-model", "a-model"] and dlg.fallback_combo.items() == ["b-model", "a-model"]
    assert dlg.load_models_btn.isEnabled() and not no_boxes
    assert dlg.model_combo.entries() == ["b-model  —  In $1.00 / Out $2.00 per 1M", "a-model  —  price unknown"]
    dlg.model_combo.setCurrentText("b-model")                      # loaded prices feed the estimate
    assert "price unknown" not in dlg.header.text()
