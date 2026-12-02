"""Tests for the main window. Dialogs are replaced by stubs; nothing touches real user data."""
import os
import shutil
import threading
import time
import types

import pytest
from PySide6.QtCore import QItemSelectionModel, QSettings, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QDialog, QWidget

import lokingual.gui.main_window as mw


@pytest.fixture(autouse=True)
def isolated_qsettings(tmp_path, monkeypatch):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))
    return path


# ------------------------------------------------------------------ stubs
class StubTranslate(QDialog):
    translated = Signal()
    instances = []

    def __init__(self, workspace, packages, parent=None):
        super().__init__(parent)
        self.workspace, self.packages = workspace, packages
        StubTranslate.instances.append(self)


class StubReview(QWidget):
    changed = Signal()
    instances = []

    def __init__(self, workspace, packages, parent=None):
        super().__init__(parent)
        self.workspace, self.packages = workspace, packages
        StubReview.instances.append(self)


class StubSettings(QDialog):
    instances = []

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        StubSettings.instances.append(self)


@pytest.fixture
def stubs(monkeypatch):
    for name, attr, cls in (("translate_dialog", "TranslateDialog", StubTranslate),
                            ("review_window", "ReviewWindow", StubReview),
                            ("settings_dialog", "SettingsDialog", StubSettings)):
        cls.instances = []
        monkeypatch.setitem(__import__("sys").modules, f"lokingual.gui.{name}",
                            types.SimpleNamespace(**{attr: cls}))
    return types.SimpleNamespace(translate=StubTranslate, review=StubReview, settings=StubSettings)


def make_window(qtbot, cfg):
    win = mw.MainWindow(cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)      # initial status load
    return win


def table_rows(win):
    model = win.proxy
    cols = win.model.columns()
    return {model.index(r, 0).data(): {cols[c]: model.index(r, c).data() for c in range(len(cols))}
            for r in range(model.rowCount())}


def select_row(win, name):
    sel = win.table.selectionModel()
    for r in range(win.proxy.rowCount()):
        if win.proxy.index(r, 0).data() == name:
            sel.select(win.proxy.index(r, 0),
                       QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)


# ------------------------------------------------------------------ tests
def test_table_shows_packages_with_counts(qtbot, workspace):
    win = make_window(qtbot, workspace.cfg)
    assert win.windowTitle() == "Lokingual"
    assert win.stack.currentWidget() is win.table_page
    rows = table_rows(win)
    assert set(rows) == {"Alpha Mod", "Beta Mod"}
    assert rows["Alpha Mod"]["To do"] == "4" and rows["Alpha Mod"]["Done"] == "0"
    assert "~Cost" not in win.model.columns()
    assert "2 packages" in win.totals_label.text()
    assert "RimWorld" in win.game_combo.currentText() and "1.6" in win.game_combo.currentText()
    assert "German" in win.language_label.text()
    assert "strings in memory" in win.status_label.text()


def test_table_updates_after_translation_and_shows_cost(qtbot, workspace, fake_llm):
    workspace.cfg["providers"]["fake"]["prices"] = {"fake-model": {"in": 0.5, "out": 1.5}}
    workspace.translate(["fake-model"], packages=["Alpha Mod"], log=lambda *_: None)
    win = make_window(qtbot, workspace.cfg)
    rows = table_rows(win)
    assert rows["Alpha Mod"]["Done"] == "4" and rows["Alpha Mod"]["To do"] == "0"
    assert rows["Beta Mod"]["~Cost"].startswith(("$", "<$"))
    assert "$" in win.totals_label.text() and "€" not in win.totals_label.text()


def test_selection_label(qtbot, workspace):
    win = make_window(qtbot, workspace.cfg)
    assert win.selection_label.text() == "All packages"
    assert win.selected_packages() is None
    select_row(win, "Beta Mod")
    assert win.selection_label.text() == "1 selected"
    assert win.selected_packages() == ["Beta Mod"]
    select_row(win, "Alpha Mod")
    assert win.selection_label.text() == "2 selected"


def test_scan_via_job_fills_table(qtbot, cfg):
    win = make_window(qtbot, cfg)
    assert win.stack.currentWidget() is win.empty_page
    assert not win.translate_action.isEnabled() and not win.build_action.isEnabled()
    win.start_scan()
    assert win.is_busy() and not win.scan_action.isEnabled()
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    assert win.stack.currentWidget() is win.table_page
    assert set(table_rows(win)) == {"Alpha Mod", "Beta Mod"}
    assert "Alpha Mod" in win.log_view.toPlainText()
    assert win.build_action.isEnabled()


def test_build_via_job_writes_output(qtbot, workspace, fake_llm):
    win = make_window(qtbot, workspace.cfg)
    win.workspace.translate(["fake-model"], log=lambda *_: None)
    win.start_build()
    qtbot.waitUntil(lambda: not win.is_busy() and win._message_box is not None, timeout=10000)
    text = win._message_box.text()
    assert "Output:" in text and "entries" in text
    out = text.split("Output: ", 1)[1].splitlines()[0]
    assert os.path.exists(out)
    assert out.startswith(str(workspace.install.path))


def test_job_failure_shows_message(qtbot, workspace, monkeypatch):
    win = make_window(qtbot, workspace.cfg)

    def boom():
        raise mw.WorkspaceError("Something broke.")
    monkeypatch.setattr(win.workspace, "build", boom)
    win.start_build()
    qtbot.waitUntil(lambda: not win.is_busy() and win._message_box is not None, timeout=10000)
    assert "Something broke." in win._message_box.text()


def test_missing_game_shows_error_state(qtbot, cfg, monkeypatch, stubs):
    from lokingual.plugins.rimworld import RimWorldPlugin
    monkeypatch.setattr(RimWorldPlugin, "detect", lambda self, settings: [])
    win = make_window(qtbot, cfg)
    assert win.workspace is None
    assert win.stack.currentWidget() is win.error_page
    assert "not found" in win.error_label.text()
    assert "not found" in win.game_combo.currentText()
    assert not win.scan_action.isEnabled()
    win.error_page.property("button").click()
    assert len(stubs.settings.instances) == 1


def test_translate_opens_dialog_with_selection(qtbot, workspace, stubs):
    win = make_window(qtbot, workspace.cfg)
    select_row(win, "Alpha Mod")
    win.translate_action.trigger()
    assert len(stubs.translate.instances) == 1
    dlg = stubs.translate.instances[0]
    assert dlg.workspace is win.workspace and dlg.packages == ["Alpha Mod"]
    called = []
    monkey_refresh = win.refresh
    win.refresh = lambda: (called.append(1), monkey_refresh())
    dlg.translated.emit()
    dlg.reject()
    assert len(called) == 2


def test_review_opens_window_and_blocks_conflicting_actions(qtbot, workspace, stubs):
    win = make_window(qtbot, workspace.cfg)
    win.review_action.trigger()
    assert len(stubs.review.instances) == 1
    rev = stubs.review.instances[0]
    assert rev.packages is None and rev.workspace is win.workspace
    assert not win.scan_action.isEnabled() and not win.build_action.isEnabled()
    win.review_action.trigger()                      # second click raises the existing window
    assert len(stubs.review.instances) == 1
    rev.changed.emit()
    rev.close()
    qtbot.waitUntil(lambda: win._review is None, timeout=5000)
    assert win.scan_action.isEnabled()


def test_settings_accept_recreates_workspace(qtbot, workspace, stubs):
    win = make_window(qtbot, workspace.cfg)
    old = win.workspace
    win.settings_action.trigger()
    assert len(stubs.settings.instances) == 1
    assert stubs.settings.instances[0].cfg is workspace.cfg
    stubs.settings.instances[0].accept()
    assert win.workspace is not None and win.workspace is not old


def test_geometry_and_last_game_saved(qtbot, workspace, isolated_qsettings):
    win = make_window(qtbot, workspace.cfg)
    win.close()
    s = QSettings(isolated_qsettings, QSettings.Format.IniFormat)
    assert s.value("last_game") == "rimworld"
    assert s.value("geometry") is not None


def test_close_while_busy_asks_and_waits(qtbot, cfg, monkeypatch):
    win = make_window(qtbot, cfg)
    monkeypatch.setattr(win, "_confirm_cancel", lambda: False)
    win.show()
    win.start_scan()
    if not win.is_busy():
        pytest.skip("job finished too fast")
    assert win.close() is False                      # refused: job keeps running
    monkeypatch.setattr(win, "_confirm_cancel", lambda: True)
    job = win._job
    assert win.close() is True
    assert not job.is_running() and not win.is_busy()


def test_app_main(monkeypatch, cfg):
    import lokingual.gui.app as app
    from PySide6.QtWidgets import QApplication
    monkeypatch.setattr(app, "Config", lambda: cfg)
    monkeypatch.setattr(QApplication, "exec", lambda self: 0)
    shut = []
    monkeypatch.setattr(mw.MainWindow, "shutdown", lambda self: shut.append(self))
    assert app.main() == 0
    assert QApplication.instance().applicationName() == "Lokingual"
    assert len(shut) == 1                                # running jobs are waited for after the event loop


# ------------------------------------------------------------------ review findings
def test_close_during_build_waits_with_dialog(qtbot, workspace, monkeypatch):
    """#1/#4: Build cannot be cancelled – closing must wait (modal dialog), never accept while it runs."""
    win = make_window(qtbot, workspace.cfg)
    release = threading.Event()

    def slow_build():
        release.wait(5)
        return None
    monkeypatch.setattr(win.workspace, "build", slow_build)
    monkeypatch.setattr(win, "_confirm_cancel", lambda: pytest.fail("Build cannot be cancelled – no question"))
    win.show()
    win.start_build()
    assert win.is_busy() and not win.cancel_button.isEnabled()
    job = win._job
    seen = []

    def check_dialog():
        dlg = win._wait_dialog
        seen.append(dlg is not None and dlg.isVisible() and job.is_running())
        if dlg is not None:
            assert not dlg.close()                         # user cannot close the wait dialog
            dlg.reject()
            assert dlg.isVisible()
            ev = QCloseEvent()                             # window-manager close while waiting: refused
            QApplication.sendEvent(win, ev)
            assert not ev.isAccepted()
        release.set()
    QTimer.singleShot(400, check_dialog)
    assert win.close() is True
    assert seen == [True]
    assert not job.is_running() and not win.is_busy()
    assert not win._wait_dialog.isVisible()


def test_close_while_scan_runs_waits_without_time_limit(qtbot, cfg, monkeypatch):
    """#1: cancel, then keep waiting until the worker really ended (old code gave up after a timeout)."""
    win = make_window(qtbot, cfg)
    monkeypatch.setattr(win, "_confirm_cancel", lambda: True)

    def stubborn_scan(only_active=False, log=None, should_stop=None):
        while not should_stop():
            time.sleep(0.01)
        time.sleep(0.5)                                     # takes a while to wind down
        raise mw.WorkspaceError("Scan cancelled.")
    monkeypatch.setattr(win.workspace, "scan", stubborn_scan)
    win.start_scan()
    job = win._job
    assert win.close() is True
    assert not job.is_running() and win._job is None


def test_wait_dialog_cannot_be_closed_by_user(qtbot):
    dlg = mw.WaitDialog("Please wait")
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.reject()
    assert not dlg.close() and dlg.isVisible()
    dlg.finish()
    assert not dlg.isVisible()


def test_cancelled_scan_is_not_an_error(qtbot, workspace, monkeypatch):
    """#2: a user-requested cancel shows 'Scan cancelled' instead of a 'Scan failed' box."""
    win = make_window(qtbot, workspace.cfg)

    def scan(only_active=False, log=None, should_stop=None):
        while not should_stop():
            time.sleep(0.01)
        raise mw.WorkspaceError("Scan cancelled.")
    monkeypatch.setattr(win.workspace, "scan", scan)
    win.start_scan()
    assert win.cancel_button.isEnabled()
    win.cancel_button.click()
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    assert win._message_box is None
    assert "Scan cancelled." in win.log_view.toPlainText()
    assert "Scan cancelled" in win.statusBar().currentMessage()
    assert win.stack.currentWidget() is win.table_page          # previous scan still shown


def test_status_is_read_in_background(qtbot, workspace, monkeypatch):
    """#3: an uncached scan is parsed in a Job (busy indicator), not on the GUI thread."""
    threads = []
    original = mw.Workspace.status

    def slow_status(self):
        threads.append(threading.current_thread())
        time.sleep(0.3)
        return original(self)
    monkeypatch.setattr(mw.Workspace, "status", slow_status)
    monkeypatch.setattr(mw, "LOAD_GRACE_MS", 0)
    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    assert win.is_busy() and win.stack.currentWidget() is win.loading_page
    assert win.progress.maximum() == 0                          # busy indicator
    assert not win.translate_action.isEnabled()
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    assert win.stack.currentWidget() is win.table_page
    assert set(table_rows(win)) == {"Alpha Mod", "Beta Mod"}
    assert threads and threading.main_thread() not in threads
    threads.clear()
    win.start_scan()                                            # rows after a scan come from the job too
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    assert threads and threading.main_thread() not in threads
    assert win.stack.currentWidget() is win.table_page


def test_scan_from_other_game_folder_shows_scan_now(qtbot, workspace, stubs):
    """#5: after the game folder changes in Settings the old scan is not reused."""
    win = make_window(qtbot, workspace.cfg)
    assert win.stack.currentWidget() is win.table_page
    old = workspace.install.path
    new = os.path.join(os.path.dirname(old), "RimWorldCopy")
    shutil.copytree(old, new)
    workspace.cfg.game("rimworld")["game_path"] = new
    win.settings_action.trigger()
    stubs.settings.instances[0].accept()
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    assert win.stack.currentWidget() is win.empty_page
    assert "different game folder" in win.empty_label.text()
    assert not win.translate_action.isEnabled() and not win.build_action.isEnabled()
    assert not win.review_action.isEnabled() and win.scan_action.isEnabled()


def test_totals_count_shared_strings_once(qtbot, workspace):
    """#6: the footer uses workspace.total_todo – strings shared by packages are counted once."""
    from tests.gui.conftest import ABOUT, DEFS, KEYED
    mod = os.path.join(workspace.install.path, "Mods", "gamma")
    for sub, name, text in (("About", "About.xml", ABOUT.format(name="Gamma Mod", pid="gamma")),
                            ("Defs", "d.xml", DEFS.format(pid="alpha")),
                            (os.path.join("Languages", "English", "Keyed"), "k.xml", KEYED.format(pid="alpha"))):
        os.makedirs(os.path.join(mod, sub))
        with open(os.path.join(mod, sub, name), "w") as f:
            f.write(text)
    workspace.scan()
    win = make_window(qtbot, workspace.cfg)
    rows = table_rows(win)
    assert rows["Gamma Mod"]["To do"] == "4"
    text = win.totals_label.text()
    assert "3 packages" in text and "8 unique strings" in text          # not 12
    _, tokens = win.workspace.total_todo()
    assert f"~{tokens:,} tokens" in text
    select_row(win, "Alpha Mod")
    select_row(win, "Gamma Mod")
    assert "Selection: 2 packages" in win.totals_label.text()
    assert "4 unique strings" in win.totals_label.text()


def test_cost_uses_shared_format(qtbot, workspace):
    """#7: cost column and footer use gui.util.format_cost/estimate_cost."""
    from lokingual.gui.util import estimate_cost, format_cost
    price = {"in": 2000.0, "out": 4000.0}
    workspace.cfg["providers"]["fake"]["prices"] = {"fake-model": price,                 # first model counts
                                                    "fake-fallback": {"in": 1.0, "out": 1.0}}
    win = make_window(qtbot, workspace.cfg)
    st = next(r for r in win.model.rows() if r.name == "Beta Mod")
    expected = format_cost(estimate_cost(st.tokens, int(st.tokens * 1.3), price))
    assert expected.startswith("$") and table_rows(win)["Beta Mod"]["~Cost"] == expected
    _, tokens = win.workspace.total_todo()
    assert win.totals_label.text().endswith("~" + format_cost(estimate_cost(tokens, int(tokens * 1.3), price)))


def test_no_cost_column_when_default_provider_unpriced(qtbot, workspace):
    """One provider = one model: only the default provider's own price counts."""
    workspace.cfg["providers"]["fake"] = {"url": "http://fake.invalid/v1", "model": "fake-model"}
    workspace.cfg["providers"]["other"] = {"url": "http://fake.invalid/v1", "model": "x",
                                           "price": {"in": 1.0, "out": 1.0}}
    win = make_window(qtbot, workspace.cfg)
    assert "~Cost" not in win.model.columns() and "$" not in win.totals_label.text()
    assert not hasattr(mw, "cost")


@pytest.mark.parametrize("exc", [OSError("Permission denied"), ValueError("Expecting value"),
                                 UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")])
def test_open_errors_show_error_state(qtbot, cfg, monkeypatch, exc):
    """#8: errors other than WorkspaceError while opening are shown, not raised."""
    def broken(*_a, **_k):
        raise exc
    monkeypatch.setattr(mw, "Workspace", broken)
    win = make_window(qtbot, cfg)
    assert win.workspace is None
    assert win.stack.currentWidget() is win.error_page
    assert str(exc) in win.error_label.text()


def test_status_read_error_shows_error_state(qtbot, workspace, monkeypatch):
    """#8: a damaged/unreadable scan while refreshing is shown in the error state."""
    def broken(self):
        raise OSError("disk on fire")
    monkeypatch.setattr(mw.Workspace, "status", broken)
    win = make_window(qtbot, workspace.cfg)
    assert win.stack.currentWidget() is win.error_page
    assert "disk on fire" in win.error_label.text()
    assert not win.translate_action.isEnabled()
    assert win._message_box is None


def test_util_cost_helpers():
    from lokingual.gui.util import estimate_cost, format_cost, format_price, model_price
    assert format_cost(0.42) == "$0.42" and format_cost(0.004) == "<$0.01" and format_cost(None) == ""
    assert format_cost(0) == "$0.00" and format_cost(1234.5) == "$1,234.50"
    assert estimate_cost(1_000_000, 500_000, {"in": 0.8, "out": 1.6}) == pytest.approx(1.6)
    assert estimate_cost(10, 10, None) is None and estimate_cost(10, 10, {"in": "x", "out": 1}) is None
    assert format_price({"in": 0.8, "out": 1.6}) == "In $0.80 / Out $1.60 per 1M"
    assert format_price(None) == "price unknown"
    assert model_price({"prices": {"m": {"in": 1, "out": 2}}}, "m") == {"in": 1.0, "out": 2.0}
    assert model_price({"prices": "junk"}, "m") is None and model_price({"price_per_1k": 0.5}, "m") is None


def test_shutdown_waits_for_review_similar_and_settings_models_jobs(qtbot, workspace, monkeypatch):
    import lokingual.gui.review_window as rw
    from lokingual.core.llm import ModelInfo, OpenAICompatible
    from lokingual.core.memory import TRANSLATED
    from lokingual.gui import model_picker
    monkeypatch.setattr(rw, "SYNC_INDEX_MAX", 0)
    workspace.memory.set("extra translated string", "übersetzt", TRANSLATED, "m")
    workspace._reuse = None
    sim_entered, sim_release = threading.Event(), threading.Event()
    mod_entered, mod_release = threading.Event(), threading.Event()
    real_sim = mw.Workspace.similar_snapshot

    def slow_similar(self):
        sim_entered.set()
        sim_release.wait(5)
        return real_sim(self)

    def slow_models(self, timeout=20):
        mod_entered.set()
        mod_release.wait(5)
        return [ModelInfo("m1")]

    monkeypatch.setattr(mw.Workspace, "similar_snapshot", slow_similar)
    monkeypatch.setattr(OpenAICompatible, "list_model_infos", slow_models)
    win = make_window(qtbot, workspace.cfg)
    win.open_review()
    review = win._review
    open_row = next(i for i in range(review.model.rowCount()) if review.model.row_dict(i)["status"] == "open")
    review.select_source_row(open_row)
    assert sim_entered.wait(5)
    assert len(review.active_jobs()) == 1
    sim_job = review._similar_job

    # Open Settings directly (actions are disabled while reviewing, or open via open_settings after hiding)
    from lokingual.gui.settings_dialog import SettingsDialog
    dlg = SettingsDialog(workspace.cfg, win)
    win._keep(dlg)
    dlg.providers_tab.load_models()
    assert mod_entered.wait(5)
    assert len(dlg.active_jobs()) == 1 and len(model_picker.active_jobs()) == 1
    mod_job = dlg.providers_tab._fetch_job

    QTimer.singleShot(300, lambda: (sim_release.set(), mod_release.set()))
    win.shutdown()
    assert not sim_job.is_running()
    assert not mod_job.is_running()
    review.close()
    dlg.close()


def test_workers_wants_progress_details_and_redaction(qtbot, workspace, monkeypatch):
    from lokingual.core.llm import AuthError
    from lokingual.gui.workers import Job, _wants_progress

    def kw_only(log, should_stop, *, timeout=5):
        return timeout

    def three_pos(log, should_stop, progress=None):
        return progress

    def var_pos(*args):
        return len(args)

    assert _wants_progress(kw_only) is False
    assert _wants_progress(three_pos) is True
    assert _wants_progress(var_pos) is True

    res = []
    j1 = Job(kw_only)
    j1.done.connect(res.append)
    j1.start()
    qtbot.waitUntil(lambda: bool(res), timeout=5000)
    assert res == [5]

    got_var = []
    j2 = Job(var_pos)
    j2.done.connect(got_var.append)
    j2.start()
    qtbot.waitUntil(lambda: bool(got_var), timeout=5000)
    assert got_var == [3]

    # AuthError redaction
    auth_msgs = []
    j_auth = Job(lambda log, stop: (_ for _ in ()).throw(
        AuthError("401 with bearer my-secret-jwt and key sk-abcdefgh12345678")))
    j_auth.failed.connect(auth_msgs.append)
    j_auth.start()
    qtbot.waitUntil(lambda: bool(auth_msgs), timeout=5000)
    assert "my-secret-jwt" not in auth_msgs[0]
    assert "abcdefgh12345678" not in auth_msgs[0]
    assert j_auth.details == ""

    # Unexpected error: main text has no traceback, details holds redacted traceback, MainWindow sets detailedText
    win = make_window(qtbot, workspace.cfg)

    def crash():
        raise RuntimeError("boom Authorization: Bearer super-secret-token key=sk-SECRETKEY123456")

    monkeypatch.setattr(win.workspace, "build", crash)
    win.start_build()
    qtbot.waitUntil(lambda: not win.is_busy() and win._message_box is not None, timeout=10000)
    main_text = win._message_box.text()
    detailed = win._message_box.detailedText()
    assert "Traceback" not in main_text
    assert "Unexpected error: boom" in main_text
    assert "Traceback" in detailed
    for leak in ("super-secret-token", "SECRETKEY123456"):
        assert leak not in main_text
        assert leak not in detailed
