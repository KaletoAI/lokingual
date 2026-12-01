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
    win.open_review()
    review = win._review
    _select_source(review, "happy alpha")
    review.translation_edit.setPlainText("unsaved")
    monkeypatch.setattr(review, "_ask_unsaved", lambda: "cancel")
    assert not win.close()
    assert win._review is review and review.isVisible()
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
