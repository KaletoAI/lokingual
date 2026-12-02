import os
import threading

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from lokingual.core.memory import REVIEWED, TRANSLATED
from lokingual.gui.translate_dialog import TranslateDialog

from .conftest_extra import URL, providers, set_providers  # noqa: F401  (fixture)


@pytest.fixture
def no_boxes(monkeypatch):
    """Fail loudly instead of blocking on a modal message box."""
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


def make(qtbot, workspace, packages=None, texts=None):
    dlg = TranslateDialog(workspace, packages, texts=texts)
    qtbot.addWidget(dlg)
    return dlg


def run(qtbot, dlg, timeout=10000, start=None):
    with qtbot.waitSignal(dlg.translated, timeout=timeout):
        (start or dlg.start)()
    assert not dlg.is_running()


def statuses(workspace, packages=None):
    return {r["status"] for r in workspace.strings(packages)}


def entries(workspace, packages=None):
    return {r["source"]: workspace.memory.get(r["source"]) for r in workspace.strings(packages)}


# ---------------------------------------------------------------- provider + defaults
def test_header_and_defaults(qtbot, providers, no_boxes):
    dlg = make(qtbot, providers, ["Alpha Mod"])
    assert dlg.provider() == "fake"
    assert dlg.provider_combo.currentText() == "fake — fake-model — In $0.50 / Out $1.50"
    assert [dlg.provider_combo.itemData(i) for i in range(dlg.provider_combo.count())] == ["fake", "strict", "other"]
    text = dlg.header.text()
    assert "Alpha Mod" in text and "4 strings" in text and "$" in text and "€" not in text
    assert "price unknown" not in text
    assert "(in " in text and " / out " in text and not hasattr(dlg, "estimate_label")   # shown once
    assert dlg.statuses() == {"open", "failed", "stale", "refused"}
    assert not dlg.status_checks[REVIEWED].isChecked() and dlg.reviewed_warning.isHidden()
    assert dlg.stop_btn.isEnabled() is False and dlg.refused_panel.isHidden()
    assert not hasattr(dlg, "fallback_list") and not hasattr(dlg, "model_combo")      # one provider = one model


def test_legacy_in_memory_provider_resolves_first_model(qtbot, workspace, no_boxes):
    dlg = make(qtbot, workspace)                                       # conftest: old {"models": [...]} entry
    assert dlg.provider_combo.currentText().startswith("fake — fake-model — ")
    assert dlg.start_btn.isEnabled()


def test_run_translates_and_records_model_and_provider(qtbot, providers, fake_llm, no_boxes):
    received = []
    dlg = make(qtbot, providers, ["Alpha Mod"])
    dlg.translated.connect(lambda: received.append(True))
    run(qtbot, dlg)
    assert received and statuses(providers, ["Alpha Mod"]) == {"translated"}
    assert dlg.last_result.stats.ok == 4 and set(fake_llm) == {"fake-model"}
    assert {(e["model"], e["provider"]) for e in entries(providers, ["Alpha Mod"]).values()} == {("fake-model", "fake")}
    assert "Translated: 4" in dlg.counters.text()
    assert "Finished" in dlg.summary.text() and "fallback" not in dlg.summary.text()
    assert dlg.start_btn.isEnabled() and not dlg.stop_btn.isEnabled()
    assert "0 strings" in dlg.header.text()                           # estimate refreshed after the run
    assert not no_boxes


def test_switching_provider_updates_estimate(qtbot, providers, no_boxes):
    dlg = make(qtbot, providers, ["Alpha Mod"])
    assert "$" in dlg.header.text()
    dlg.set_provider("other")                                          # no price
    assert "price unknown" in dlg.header.text() and "4 strings" in dlg.header.text()
    dlg.set_provider("strict")
    _, tokens = providers.total_todo(["Alpha Mod"])
    assert dlg.estimate(tokens) == pytest.approx((tokens * 1.0 + int(tokens * 1.3) * 2.0) / 1e6)


# ---------------------------------------------------------------- refused: offered, never automatic
def test_refused_strings_offered_for_another_provider_only_on_click(qtbot, providers, fake_llm, no_boxes):
    dlg = make(qtbot, providers, ["Alpha Mod"])
    dlg.set_provider("strict")
    run(qtbot, dlg)
    assert set(fake_llm) == {"refuser"}                                # no automatic second provider
    assert statuses(providers, ["Alpha Mod"]) == {"refused"}
    assert sorted(dlg.last_result.stats.refused_texts) == sorted(dlg.retry_texts()) and len(dlg.retry_texts()) == 4
    assert not dlg.refused_panel.isHidden()
    assert dlg.refused_label.text() == "4 strings were refused by strict. Translate them with another provider?"
    choices = [dlg.retry_combo.itemData(i) for i in range(dlg.retry_combo.count())]
    assert choices == ["fake", "other"]                                # the refusing provider is not offered
    assert dlg.retry_btn.text() == "Translate refused with fake" and dlg.retry_btn.isEnabled()
    assert "4 strings" in dlg.retry_estimate.text() and "$" in dlg.retry_estimate.text()
    dlg.retry_combo.setCurrentIndex(1)
    assert dlg.retry_btn.text() == "Translate refused with other" and "price unknown" in dlg.retry_estimate.text()
    dlg.retry_combo.setCurrentIndex(0)
    calls_before = len(fake_llm)
    qtbot.wait(50)
    assert len(fake_llm) == calls_before                               # still nothing without the click
    run(qtbot, dlg, start=dlg.retry_btn.click)
    assert set(fake_llm[calls_before:]) == {"fake-model"}
    assert statuses(providers, ["Alpha Mod"]) == {"translated"}
    assert dlg.provider() == "fake" and dlg.refused_panel.isHidden()
    e = next(iter(entries(providers, ["Alpha Mod"]).values()))
    assert e["model"] == "fake-model" and "refuser" in e["refused_by"]


def test_refused_without_other_provider(qtbot, providers, fake_llm, no_boxes):
    set_providers(providers.cfg, {"strict": {"url": URL, "model": "refuser"}}, keys={"strict": "k"})
    dlg = make(qtbot, providers, ["Alpha Mod"])
    run(qtbot, dlg)
    assert "refused by strict" in dlg.refused_label.text() and "Add another provider" in dlg.refused_label.text()
    assert dlg.retry_btn.isHidden() and dlg.retry_combo.isHidden()


def test_refused_status_counts_only_strings_the_model_did_not_refuse(qtbot, providers, fake_llm, no_boxes):
    dlg = make(qtbot, providers, ["Alpha Mod"])
    dlg.set_provider("strict")
    run(qtbot, dlg)
    assert "0 strings" in dlg.header.text()                            # strict refused them all already
    dlg.set_provider("other")
    assert "4 strings" in dlg.header.text()


# ---------------------------------------------------------------- what to translate
def test_status_checkboxes_drive_estimate(qtbot, providers, fake_llm, no_boxes):
    providers.translate("fake", packages=["Alpha Mod"], log=lambda *_: None)
    dlg = make(qtbot, providers)
    assert "4 strings" in dlg.header.text()                            # Beta Mod still open
    dlg.set_statuses({"translated"})
    assert "4 strings" in dlg.header.text()                            # Alpha Mod's translations
    dlg.set_statuses(set())
    assert "0 strings" in dlg.header.text()
    dlg.start()
    assert not dlg.is_running() and no_boxes and "at least one status" in no_boxes[-1][1][2]


def test_retranslate_translations_of_one_model(qtbot, providers, fake_llm, no_boxes):
    providers.translate("fake", packages=["Alpha Mod"], log=lambda *_: None)
    providers.translate("other", packages=["Beta Mod"], log=lambda *_: None)
    dlg = make(qtbot, providers)
    labels = {m: item.text() for m, item in dlg.model_items().items()}
    assert labels == {"fake-model": "fake-model (4)", "other-model": "other-model (4)"}
    assert not dlg.model_list.isEnabled()                              # Translated is not checked yet
    dlg.set_statuses({TRANSLATED})
    assert dlg.model_list.isEnabled()
    assert "8 strings" in dlg.header.text()                            # none checked = any model
    dlg.set_model_filter(["fake-model"])
    assert dlg.selection().models == {"fake-model"} and "4 strings" in dlg.header.text()
    dlg.set_provider("other")
    del fake_llm[:]
    run(qtbot, dlg)
    assert set(fake_llm) == {"other-model"}
    alpha = entries(providers, ["Alpha Mod"]).values()
    assert {e["model"] for e in alpha} == {"other-model"}
    assert {e["provider"] for e in entries(providers, ["Beta Mod"]).values()} == {"other"}


def test_refusal_keeps_old_translation(qtbot, providers, fake_llm, no_boxes):
    providers.translate("fake", packages=["Alpha Mod"], log=lambda *_: None)
    before = {s: e["dst"] for s, e in entries(providers, ["Alpha Mod"]).items()}
    dlg = make(qtbot, providers, ["Alpha Mod"])
    dlg.set_statuses({TRANSLATED})
    dlg.set_provider("strict")
    run(qtbot, dlg)
    after = entries(providers, ["Alpha Mod"])
    assert {s: e["dst"] for s, e in after.items()} == before
    assert {e["status"] for e in after.values()} == {"translated"}
    assert all("refuser" in e["refused_by"] and e["model"] == "fake-model" for e in after.values())
    assert "4 strings were refused by strict" in dlg.refused_label.text()


def test_reviewed_requires_confirmation(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    providers.memory.review("happy alpha", "fröhlich")
    dlg = make(qtbot, providers, ["Alpha Mod"])
    labels = {m: item.text() for m, item in dlg.model_items().items()}
    assert labels == {"human": "reviewed by hand (1)"}
    asked = []
    monkeypatch.setattr(dlg, "_confirm_reviewed", lambda: asked.append(1) or False)
    dlg.status_checks[REVIEWED].setChecked(True)
    assert asked and not dlg.status_checks[REVIEWED].isChecked() and dlg.reviewed_warning.isHidden()
    assert not dlg.selection().include_reviewed
    monkeypatch.setattr(dlg, "_confirm_reviewed", lambda: True)
    dlg.set_statuses({REVIEWED})
    assert dlg.status_checks[REVIEWED].isChecked() and not dlg.reviewed_warning.isHidden()
    sel = dlg.selection()
    assert sel.include_reviewed and sel.statuses == {REVIEWED}
    assert "1 string," in dlg.header.text()
    run(qtbot, dlg)
    e = providers.memory.get("happy alpha")
    assert e["status"] == "translated" and e["dst"] == "DE happy alpha" and e["previous"]["dst"] == "fröhlich"


def test_confirm_reviewed_default_is_no(qtbot, providers, monkeypatch):
    dlg = make(qtbot, providers)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.No)
    dlg.status_checks[REVIEWED].click()
    assert not dlg.status_checks[REVIEWED].isChecked()


def test_texts_limit_the_run(qtbot, providers, fake_llm, no_boxes):
    providers.translate("fake", packages=["Alpha Mod"], log=lambda *_: None)
    dlg = make(qtbot, providers, texts=["happy alpha", "happy beta"])
    assert "limited to 2 selected" in dlg.header.text() and "2 strings" in dlg.header.text()
    assert TRANSLATED in dlg.statuses()                                # selected rows include translated ones
    dlg.set_provider("other")
    run(qtbot, dlg)
    assert providers.memory.get("happy alpha")["model"] == "other-model"
    assert providers.memory.get("happy beta")["model"] == "other-model"
    assert providers.memory.get("I feel good about alpha.")["model"] == "fake-model"


# ---------------------------------------------------------------- options
def test_max_batches(qtbot, providers, fake_llm, no_boxes):
    providers.cfg["batch_tokens"] = 20                    # one string per batch
    dlg = make(qtbot, providers)
    dlg.max_batches.setValue(2)
    run(qtbot, dlg)
    assert len(fake_llm) == 2 and dlg.last_result.stats.batches == 2
    assert "translated" in statuses(providers) and "open" in statuses(providers)


def test_token_budget(qtbot, providers, fake_llm, no_boxes):
    providers.cfg["batch_tokens"] = 20
    dlg = make(qtbot, providers)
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


def test_stop(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    providers.cfg["batch_tokens"] = 20
    gate, entered = _gate_llm(monkeypatch)
    dlg = make(qtbot, providers)
    with qtbot.waitSignal(dlg.translated, timeout=10000):
        dlg.start()
        assert dlg.is_running() and not dlg.start_btn.isEnabled() and dlg.stop_btn.isEnabled()
        assert not dlg.provider_combo.isEnabled() and not dlg.status_checks["open"].isEnabled()
        assert entered.wait(5)
        dlg.stop_btn.click()
        gate.set()
    assert not dlg.is_running()
    assert len(fake_llm) == 1
    assert dlg.last_result.stopped and "Stopped" in dlg.summary.text()
    assert dlg.start_btn.isEnabled() and dlg.close_btn.isEnabled() and not dlg.stop_btn.isEnabled()


def test_close_while_running_is_prevented(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    providers.cfg["batch_tokens"] = 20
    gate, entered = _gate_llm(monkeypatch)
    dlg = make(qtbot, providers)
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


def test_deploy(qtbot, providers, fake_llm, no_boxes):
    dlg = make(qtbot, providers)
    assert dlg.deploy_check.text() == "Deploy after translation" and not dlg.deploy_check.isChecked()
    dlg.deploy_check.setChecked(True)
    run(qtbot, dlg)
    build = dlg.last_result.build
    assert build is not None and build.entries > 0 and os.path.exists(build.output_path)
    assert "Deployed" in dlg.summary.text()


def test_enter_does_not_start(qtbot, providers, fake_llm, no_boxes):
    dlg = make(qtbot, providers)
    dlg.show()
    qtbot.keyClick(dlg, Qt.Key.Key_Return)
    assert not dlg.is_running() and not fake_llm and dlg.isVisible()


def test_missing_key_warns(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    dlg = make(qtbot, providers)
    dlg.start()                                           # box answered "No"
    assert not dlg.is_running() and no_boxes[0][0] == "warning" and not fake_llm
    monkeypatch.setattr(dlg, "_confirm_missing_key", lambda p: True)
    run(qtbot, dlg)
    assert fake_llm


def test_error_is_shown(qtbot, providers, no_boxes, monkeypatch):
    from lokingual.core.llm import AuthError, OpenAICompatible

    def chat(self, *a):
        raise AuthError("401 bad key")

    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    dlg = make(qtbot, providers)
    run(qtbot, dlg)
    assert no_boxes and no_boxes[0][0] == "critical"
    assert "ERROR" in dlg.log_view.toPlainText() and "API key" in dlg.log_view.toPlainText()
    assert dlg.start_btn.isEnabled()


def test_cost_uses_shared_format(qtbot, providers, fake_llm, no_boxes):
    from lokingual.gui.util import estimate_cost, format_cost
    price = {"in": 500.0, "out": 1000.0}
    providers.cfg["providers"]["fake"]["price"] = price
    dlg = make(qtbot, providers, ["Alpha Mod"])
    _, tokens = providers.total_todo(["Alpha Mod"])
    assert format_cost(estimate_cost(tokens, int(tokens * 1.3), price)) in dlg.header.text()
    run(qtbot, dlg)
    st = dlg.last_result.stats
    expected = format_cost(estimate_cost(st.usage.prompt_tokens, st.usage.completion_tokens, price))
    assert expected.startswith("$")
    assert f"Cost so far: ~{expected}" in dlg.counters.text()
    assert f"Cost: ~{expected}." in dlg.summary.text()
    assert "€" not in dlg.counters.text() + dlg.summary.text()


def test_unknown_price_shows_tokens_only(qtbot, providers, fake_llm, no_boxes):
    dlg = make(qtbot, providers, ["Alpha Mod"])
    dlg.set_provider("other")
    assert "price unknown" in dlg.header.text() and "$" not in dlg.header.text()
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
    dlg.start()
    assert not dlg.is_running() and not fake_llm
    assert no_boxes and "No LLM provider configured" in no_boxes[0][1][2]


def test_provider_without_model_cannot_start(qtbot, providers, fake_llm, no_boxes):
    providers.cfg["providers"]["fake"]["model"] = ""
    dlg = make(qtbot, providers)
    assert "has no model" in dlg.notice.text() and not dlg.start_btn.isEnabled()
    assert "(no model)" in dlg.provider_combo.currentText()
    dlg.set_provider("other")
    assert dlg.notice.isHidden() and dlg.start_btn.isEnabled()


def test_provider_present_hides_notice(qtbot, providers, no_boxes):
    dlg = make(qtbot, providers)
    assert dlg.notice.isHidden() and dlg.start_btn.isEnabled()


def test_translate_called_with_valid_kwargs(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    """The dialog must only use parameters Workspace.translate actually has, and pass one provider."""
    import inspect
    sig = inspect.signature(type(providers).translate)
    calls = []
    original = providers.translate

    def spy(*a, **k):
        sig.bind(providers, *a, **k)                      # raises TypeError on unknown kwargs
        calls.append((a, k))
        return original(*a, **k)

    monkeypatch.setattr(providers, "translate", spy)
    dlg = make(qtbot, providers)
    dlg.token_budget.setValue(100000)
    run(qtbot, dlg)
    (args, kwargs), = calls
    assert args[0] == "fake" and not isinstance(args[0], list)
    assert kwargs["max_tokens"] == 100000 and "token_budget" not in kwargs
    assert dlg.last_result is not None and "Finished" in dlg.summary.text()


# ---------------------------------------------------------------- header / layout
def test_header_shows_tiny_cost_and_escapes_html(qtbot, providers, no_boxes):
    """'<$0.01' must not be swallowed as an HTML tag; package names with & or < stay intact."""
    dlg = make(qtbot, providers, ["Alpha <Mod> & Co"])
    dlg.packages = ["Alpha <Mod> & Co"]
    dlg._update_estimate()
    from PySide6.QtGui import QTextDocument
    doc = QTextDocument()
    doc.setHtml(dlg.header.text())
    assert "Alpha <Mod> & Co" in doc.toPlainText()
    dlg = make(qtbot, providers, ["Alpha Mod"])
    doc.setHtml(dlg.header.text())
    shown = doc.toPlainText()
    assert shown.rstrip().endswith(")") and "under $0.01 (in under $0.01 / out under $0.01)" in shown
    assert "~<" not in shown and shown.count("4 strings") == 1


def test_dialog_fits_small_screens_with_long_provider_names(qtbot, providers, no_boxes):
    long = "hub · dolphin-mistral-24b-venice-edition"
    providers.cfg["providers"][long] = {"url": URL, "model": "openrouter/cognitivecomputations/"
                                                             "dolphin-mistral-24b-venice-edition",
                                        "price": {"in": 0.0, "out": 0.0}}
    dlg = make(qtbot, providers, None)
    dlg.set_provider(long)
    hint = dlg.minimumSizeHint()
    assert hint.width() <= 700 and hint.height() <= 500, hint
    dlg._offer_retry(["happy alpha"], "fake")
    hint = dlg.minimumSizeHint()
    assert hint.width() <= 700 and hint.height() <= 500, hint
    dlg.resize(700, 500)
    dlg.show()
    qtbot.waitExposed(dlg)
    assert dlg.close_btn.isVisible() and dlg.start_btn.geometry().bottom() < dlg.height()


def test_model_filter_list_hidden_until_it_applies(qtbot, providers, fake_llm, no_boxes):
    run(qtbot, make(qtbot, providers, ["Alpha Mod"]))
    dlg = make(qtbot, providers, None)
    dlg.show()
    assert dlg.model_list.isHidden() and dlg.models_label.isHidden()
    dlg.set_statuses({TRANSLATED})
    assert not dlg.model_list.isHidden() and dlg.model_list.isEnabled()


def test_start_stops_running_reuse_check_before_translating(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    import time
    reuse_entered = threading.Event()
    reuse_running_at_translate = []
    real_reuse = type(providers).reuse_report
    real_translate = type(providers).translate

    def slow_reuse(self, *a, should_stop=lambda: False, **kw):
        reuse_entered.set()
        while not should_stop():
            time.sleep(0.01)
        time.sleep(0.05)
        return real_reuse(self, *a, should_stop=should_stop, **kw)

    monkeypatch.setattr(type(providers), "reuse_report", slow_reuse)
    dlg = make(qtbot, providers, ["Alpha Mod"])
    assert reuse_entered.wait(5)
    reuse_jobs = list(dlg._reuse_jobs)
    assert reuse_jobs and all(j.is_running() for j in reuse_jobs)

    def spy_translate(self, *a, **kw):
        reuse_running_at_translate.append(any(j.is_running() for j in reuse_jobs))
        return real_translate(self, *a, **kw)

    monkeypatch.setattr(type(providers), "translate", spy_translate)
    run(qtbot, dlg)
    assert reuse_running_at_translate == [False]


def test_reasoning_and_include_reviewed_disabled_while_running(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    providers.memory.review("happy alpha", "fröhlich")
    providers.memory.save()
    gate, entered = _gate_llm(monkeypatch)
    dlg = make(qtbot, providers, texts=["happy alpha", "happy beta"])
    assert not dlg.include_reviewed_check.isHidden()
    assert dlg.reasoning_combo.isEnabled() and dlg.include_reviewed_check.isEnabled()
    dlg.start()
    try:
        assert entered.wait(5)
        assert not dlg.reasoning_combo.isEnabled()
        assert not dlg.include_reviewed_check.isEnabled()
    finally:
        gate.set()
    qtbot.waitUntil(lambda: not dlg.is_running(), timeout=10000)
    assert dlg.reasoning_combo.isEnabled() and dlg.include_reviewed_check.isEnabled()
