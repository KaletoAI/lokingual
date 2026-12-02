"""Regression tests for gaps found by adversarial verification after the first fix round."""
import time

import pytest
from PySide6.QtCore import QSettings

import lokingual.gui.main_window as mw
from lokingual.core.memory import TranslationMemory
from lokingual.core.workspace import Workspace, WorkspaceError


@pytest.fixture(autouse=True)
def isolated_qsettings(tmp_path, monkeypatch):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))


def _other_process(ws):
    return TranslationMemory(ws.memory.path, ws.lang)


# --------------------------------------------------------------- core merge
def test_reset_survives_other_process_save(workspace):
    workspace.memory.review("happy alpha", "fröhlich")
    workspace.memory.save()
    other = _other_process(workspace)               # loads the reviewed entry
    other.set("happy beta", "fröhlich beta", "translated")
    other.save()
    workspace.memory.reset("happy alpha")           # user resets after the other save
    workspace.memory.save()
    assert TranslationMemory(workspace.memory.path, "de").status("happy alpha") == "open"
    assert TranslationMemory(workspace.memory.path, "de").translation("happy beta") == "fröhlich beta"


def test_machine_result_does_not_beat_review(workspace):
    other = _other_process(workspace)
    workspace.memory.review("happy alpha", "human")
    other.set("happy alpha", "machine", "translated")   # other process doesn't know about the review
    other.save()
    time.sleep(0.01)
    workspace.memory.save()
    assert TranslationMemory(workspace.memory.path, "de").translation("happy alpha") == "human"


@pytest.mark.parametrize("content", ["[]", "null", '"x"', '{"entries": []}'])
def test_damaged_memory_file_is_a_workspace_error(cfg, content, tmp_path):
    ws = Workspace(cfg, "rimworld")
    ws.memory.save()
    with open(ws.memory.path, "w") as f:
        f.write(content)
    with pytest.raises(WorkspaceError):
        Workspace(cfg, "rimworld")


def test_main_window_survives_damaged_memory(qtbot, cfg):
    ws = Workspace(cfg, "rimworld")
    ws.memory.save()
    with open(ws.memory.path, "w") as f:
        f.write("[]")
    win = mw.MainWindow(cfg)                         # must not raise
    qtbot.addWidget(win)
    assert win.workspace is None


# --------------------------------------------------------------- review window
def _review(qtbot, workspace):
    from lokingual.gui.review_window import ReviewWindow
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    return w


def _select_source(w, source):
    for i in range(w.model.rowCount()):
        if w.model.row_dict(i)["source"] == source:
            w.select_source_row(i)
            return
    raise AssertionError(source)


@pytest.mark.parametrize("stored", ["Hallo Welt", "Zeile 1\r\nZeile 2", "a\rb"])
def test_normalised_text_is_not_dirty(qtbot, workspace, stored, monkeypatch):
    workspace.memory.review("happy alpha", stored)
    workspace.memory.save()
    w = _review(qtbot, workspace)
    asked = []
    monkeypatch.setattr(w, "_ask_unsaved", lambda: asked.append(1) or "cancel")
    _select_source(w, "happy alpha")
    assert not w.is_dirty()
    w.next_row()
    assert asked == []
    assert TranslationMemory(workspace.memory.path, "de").translation("happy alpha") == stored


def test_reset_asks_when_memory_says_reviewed(qtbot, workspace, monkeypatch):
    w = _review(qtbot, workspace)
    other = _other_process(workspace)
    other.review("happy alpha", "CLI reviewed")
    other.save()
    _select_source(w, "happy beta")
    w.translation_edit.setPlainText("beta übersetzt")
    assert w.save_current()                          # merge pulls the other review in
    asked = []
    monkeypatch.setattr(w, "_confirm_reset", lambda: asked.append(1) or False)
    _select_source(w, "happy alpha")
    w.reset_current()
    assert asked == [1]
    assert TranslationMemory(workspace.memory.path, "de").status("happy alpha") == "reviewed"


def test_rows_show_merged_entries(qtbot, workspace):
    w = _review(qtbot, workspace)
    other = _other_process(workspace)
    other.review("happy beta", "CLI beta")
    other.save()
    _select_source(w, "happy alpha")
    w.translation_edit.setPlainText("alpha")
    assert w.save_current()
    rows = {w.model.row_dict(i)["source"]: w.model.row_dict(i) for i in range(w.model.rowCount())}
    assert rows["happy beta"]["status"] == "reviewed" and rows["happy beta"]["translation"] == "CLI beta"


# --------------------------------------------------------------- main window
def test_shutdown_waits_for_running_translate_dialog(qtbot, workspace, fake_llm, monkeypatch):
    real = Workspace.translate

    def slow(self, *a, **kw):
        time.sleep(0.5)
        return real(self, *a, **kw)

    monkeypatch.setattr(Workspace, "translate", slow)
    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    win.open_translate()
    dialog = next(d for d in win._dialogs if hasattr(d, "job"))
    monkeypatch.setattr(dialog, "_confirm_missing_key", lambda *a: True, raising=False)
    dialog.start()
    assert dialog.job is not None and dialog.job.is_running()
    job = dialog.job
    win.shutdown()                                   # e.g. app.quit() without close event
    assert not job.is_running()


def test_close_refused_by_review_keeps_window_open(qtbot, workspace, monkeypatch):
    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    win.show()
    win.open_review()
    review = win._review
    _select_source(review, "happy alpha")
    review.translation_edit.setPlainText("unsaved")
    monkeypatch.setattr(review, "_ask_unsaved", lambda: "cancel")
    assert not win.close()
    assert win.isVisible() and win._review is review and review.isVisible()
    assert win.central_stack.currentWidget() is win.review_page
    assert review.translation_edit.toPlainText() == "unsaved"
    monkeypatch.setattr(review, "_ask_unsaved", lambda: "discard")
    assert win.close()


def test_settings_keep_request_extra(qtbot, cfg):
    from lokingual.gui.settings_dialog import SettingsDialog
    from lokingual.core.config import Config
    name = cfg.provider_names()[0]
    cfg["providers"][name]["request_extra"] = {"thinking": {"type": "disabled"}}
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    dlg.accept()
    assert Config(cfg.path)["providers"][name].get("request_extra") == {"thinking": {"type": "disabled"}}


def test_translate_dialog_reasoning_override_and_selected_mode(qtbot, workspace, fake_llm, monkeypatch):
    from lokingual.gui.translate_dialog import TranslateDialog
    from lokingual.core.workspace import Workspace
    name = workspace.cfg.provider_names()[0]
    p = workspace.cfg["providers"][name]
    p["reasoning"] = {"mode": "off", "model": workspace.cfg.provider(name)["model"], "off": {"reasoning_effort": "none"},
                      "effort": {lv: {"reasoning_effort": lv} for lv in ("low", "medium", "high")}}
    seen = {}
    real = Workspace.translate
    def spy(self, *a, **kw):
        seen["mode"] = kw.get("reasoning_mode")
        return real(self, *a, **kw)
    monkeypatch.setattr(Workspace, "translate", spy)
    texts = ["happy alpha", "I feel good about alpha."]
    workspace.memory.review("happy alpha", "fröhlich"); workspace.memory.save()
    d = TranslateDialog(workspace, None, texts=texts)
    qtbot.addWidget(d)
    d.set_provider(name) if hasattr(d, "set_provider") else None
    assert [d.reasoning_combo.itemData(i) for i in range(d.reasoning_combo.count())] == ["default", "off", "low", "medium", "high"]
    assert d.reasoning_combo.currentData() == "off" and d.reasoning_mode() is None
    # selected mode: no status checkboxes, a summary and an opt-in for the reviewed one
    assert all(not c.isVisible() for c in d.status_checks.values())
    assert "2 selected strings" in d.selected_label.text()
    assert not d.include_reviewed_check.isHidden()
    d.set_reasoning_mode("high")
    monkeypatch.setattr(d, "_confirm_missing_key", lambda *a: True, raising=False)
    d.start()
    qtbot.waitUntil(lambda: not d.is_running(), timeout=10000)
    assert seen["mode"] == "high"


def test_review_opens_on_failed_and_refused(qtbot, workspace):
    from lokingual.gui.review_window import ReviewWindow, ATTENTION
    workspace.memory.set("happy alpha", "kaputt", "failed", "m")
    workspace.memory.set("happy beta", "I'm sorry, I can't", "refused", "m")
    workspace.memory.save()
    w = ReviewWindow(workspace, None); qtbot.addWidget(w)
    assert w.status_combo.currentData() == ATTENTION
    shown = {w.proxy.index(i, 1).data() for i in range(w.proxy.rowCount())}
    assert shown == {"happy alpha", "happy beta"}
    w.status_combo.setCurrentIndex(0)                          # "All" still available
    assert w.proxy.rowCount() > 2


def test_review_opens_on_all_without_problems(qtbot, workspace):
    from lokingual.gui.review_window import ReviewWindow, ALL
    w = ReviewWindow(workspace, None); qtbot.addWidget(w)
    assert w.status_combo.currentData() == ALL


def test_close_waits_for_reuse_check_only(qtbot, workspace, monkeypatch):
    """Closing while only a reuse check runs (no translation) stops it and waits, without asking."""
    real = Workspace.reuse_report

    def slow(self, *a, should_stop=lambda: False, **kw):
        t = time.monotonic()
        while time.monotonic() - t < 1.0 and not should_stop():
            time.sleep(0.01)
        return real(self, *a, should_stop=should_stop, **kw)

    monkeypatch.setattr(Workspace, "reuse_report", slow)
    monkeypatch.setattr(mw.MainWindow, "_confirm_cancel", lambda self: pytest.fail("must not ask"))
    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    win.open_translate()
    dialog = next(d for d in win._dialogs if hasattr(d, "_reuse_jobs"))
    jobs = [j for j in dialog._reuse_jobs if j.is_running()]
    assert jobs and not win._running_dialog_jobs()
    waits = []
    real_wait = win._wait_for
    monkeypatch.setattr(win, "_wait_for", lambda job, text: waits.append(text) or real_wait(job, text))
    assert win.close()
    assert all(not j.is_running() for j in jobs)
    assert waits and all(t == "Stopping the reuse check…" for t in waits)
