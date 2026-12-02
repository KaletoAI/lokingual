"""Reuse line of the translate dialog and reused translations in the review."""
import pytest
from PySide6.QtWidgets import QMessageBox

from lokingual.core.memory import REUSE, TRANSLATED
from lokingual.gui.review_window import ReviewWindow, model_info
from lokingual.gui.translate_dialog import TranslateDialog

from .conftest_extra import providers, set_providers  # noqa: F401  (fixture)


@pytest.fixture
def no_boxes(monkeypatch):
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


@pytest.fixture(autouse=True)
def _no_review_prompts(monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    monkeypatch.setattr(ReviewWindow, "_confirm_reset", lambda self: True)


def _reusable(ws):
    ws.memory.set("hello {3} from alpha.", "Hallo {3} von alpha.", TRANSLATED, "m", "p")
    ws.memory.save()


def test_reuse_line_and_apply(qtbot, providers, no_boxes, monkeypatch):
    _reusable(providers)
    dlg = TranslateDialog(providers, ["Alpha Mod"])
    qtbot.addWidget(dlg)
    rep = dlg.reuse_report()
    assert rep.exact == 1
    text = dlg.reuse_label.text()
    assert "1 string can reuse existing translations (exact after normalising)" in text
    assert "similar translations (used as context)" in text and "saves ~" in text
    assert dlg.reuse_btn.isEnabled() and "4 strings" in dlg.header.text()
    asked = []
    monkeypatch.setattr(dlg, "_confirm_reuse", lambda r: asked.append(r) or False)
    assert dlg.apply_reuse() == 0 and asked and providers.memory.status("Hello {0} from alpha") == "open"
    monkeypatch.setattr(dlg, "_confirm_reuse", lambda r: True)
    emitted = []
    dlg.translated.connect(lambda: emitted.append(True))
    assert dlg.apply_reuse() == 1 and emitted
    e = providers.memory.get("Hello {0} from alpha")
    assert (e["dst"], e["model"]) == ("Hallo {0} von alpha", REUSE)
    assert "3 strings" in dlg.header.text()                              # estimate refreshed
    assert dlg.reuse_report().exact == 0 and not dlg.reuse_btn.isEnabled()
    assert "no existing translations" in dlg.reuse_label.text()
    assert not no_boxes


def test_review_shows_reused_translations(qtbot, workspace):
    _reusable(workspace)
    assert workspace.apply_reuse() == 1
    win = ReviewWindow(workspace, None)
    qtbot.addWidget(win)
    labels = [win.model_combo.itemText(i) for i in range(win.model_combo.count())]
    assert "reused translations (1)" in labels
    assert win.set_model_filter(REUSE) and win.proxy.rowCount() == 1
    win.select_proxy_row(0)
    assert "reused from: hello {3} from alpha." in win.model_info_label.text()
    row = win.current_row()
    assert model_info(row).startswith("reuse") and row["reused_from"] == "hello {3} from alpha."


def test_review_offers_similar_suggestion(qtbot, workspace):
    src = next(r["source"] for r in workspace.strings() if r["source"].startswith("[INITIATOR_nameDef] waved at alpha"))
    workspace.memory.set("[INITIATOR_nameDef] waved at the alpha.", "[INITIATOR_nameDef] winkte dem Alpha zu.",
                         TRANSLATED, "m")
    win = ReviewWindow(workspace, None)
    qtbot.addWidget(win)
    rows = [i for i in range(win.model.rowCount()) if win.model.row_dict(i)["source"] == src]
    assert win.select_source_row(rows[0])
    assert win.suggestion() == ("similar", "[INITIATOR_nameDef] winkte dem Alpha zu.")
    assert win.use_suggestion_btn.text() == "Use similar translation" and win.use_suggestion_btn.isEnabled()
    assert "similar string: [INITIATOR_nameDef] waved at the alpha." in win.suggestion_label.text()
    win.use_suggestion()
    assert win.translation_edit.toPlainText() == "[INITIATOR_nameDef] winkte dem Alpha zu."


def test_review_builds_large_reuse_index_in_worker(qtbot, workspace, monkeypatch):
    """A large reuse index is built off the GUI thread; the similar suggestion appears when ready."""
    from lokingual.gui import review_window as rwmod
    monkeypatch.setattr(rwmod, "SYNC_INDEX_MAX", 0)
    src = next(r["source"] for r in workspace.strings() if r["source"].startswith("[INITIATOR_nameDef] waved at alpha"))
    workspace.memory.set("[INITIATOR_nameDef] waved at the alpha.", "[INITIATOR_nameDef] winkte dem Alpha zu.",
                         TRANSLATED, "m")
    workspace._reuse = None
    win = ReviewWindow(workspace, None)
    qtbot.addWidget(win)
    row = next(i for i in range(win.model.rowCount()) if win.model.row_dict(i)["source"] == src)
    assert win.select_source_row(row)
    assert win._similar_job is not None
    qtbot.waitUntil(lambda: win.suggestion()[0] == "similar", timeout=10000)
    assert "similar string: [INITIATOR_nameDef] waved at the alpha." in win.suggestion_label.text()
    win.close()
    assert not win._similar_job.is_running()


def test_worker_pauses_while_gui_is_busy(qtbot, monkeypatch):
    """CPU-bound loops in a worker yield the GIL while the GUI thread's heartbeat is late, but not
    while the GUI thread only waits for the job, and never for longer than WORKER_MAX_PAUSE."""
    import threading
    import time
    from lokingual.core import workspace as wsmod
    from lokingual.gui.workers import Job, _beat
    monkeypatch.setattr(wsmod, "WORKER_MAX_PAUSE", 0.3)
    assert not wsmod._Breather().active                                # main thread: never pauses

    def loop(log, should_stop):
        b, t, most = wsmod._Breather(should_stop), time.perf_counter(), 0.0
        while time.perf_counter() - t < 0.2:
            b.tick()
            most = max(most, b.waited)
        return most

    first = []
    job = Job(loop)
    job.done.connect(first.append)
    job.start()
    beat = _beat()
    assert beat.users >= 1 and wsmod.foreground_busy == beat.busy
    time.sleep(0.15)                                                   # GUI thread busy: no heartbeat
    assert beat.busy()
    qtbot.waitUntil(lambda: bool(first), timeout=5000)
    assert 0 < first[0] <= 0.3 + wsmod.WORKER_PAUSE                    # paused, but bounded
    done = []
    job2 = Job(loop)
    job2.done.connect(done.append)
    job2.start()
    assert job2.wait(5000)                                             # waiting is not "busy"
    qtbot.waitUntil(lambda: bool(done), timeout=5000)
    assert done[0] == 0
    qtbot.waitUntil(lambda: beat.users == 0, timeout=5000)
    assert not beat.busy()
    assert threading.current_thread() is threading.main_thread()
