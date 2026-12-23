"""Behaviour fixes of the 2026-12 review: jobs that outlive their window, counters, save errors, sorting."""
import random
import sqlite3
import threading
import time

import pytest
from PySide6.QtCore import QSortFilterProxyModel, Qt
from PySide6.QtTest import QAbstractItemModelTester
from PySide6.QtWidgets import QMessageBox, QTableView

from lokingual.core.memory import REVIEWED, TRANSLATED
from lokingual.core.reuse import ReuseIndex
from lokingual.core.workspace import Workspace, WorkspaceError
from lokingual.gui import main_window as mw
from lokingual.gui import review_window as rw
from lokingual.gui import translate_dialog as td
from lokingual.gui.review_window import COLUMNS, GLOSSARY, ReviewFilter, ReviewModel, ReviewWindow
from lokingual.gui.settings_dialog import GeneralTab
from lokingual.gui.translate_dialog import TranslateDialog
from lokingual.gui.workers import Job, detach, running_jobs

from .conftest_extra import providers, set_providers  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    monkeypatch.setattr(ReviewWindow, "_confirm_reset", lambda self: True)
    monkeypatch.setattr(ReviewWindow, "_confirm_placeholders", lambda self, *a: True)


@pytest.fixture
def boxes(monkeypatch):
    shown = []
    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, _n=name, **k: shown.append((_n, a[1], a[2])))
    return shown


def _row(review, source):
    return next(i for i in range(review.model.rowCount()) if review.model.row_dict(i)["source"] == source)


def test_detached_job_ends_alone_and_reports_nothing(qtbot):
    entered, release, got = threading.Event(), threading.Event(), []

    def work(log, should_stop):
        entered.set()
        release.wait(5)
        return should_stop()

    job = Job(work)
    job.done.connect(got.append)
    job.finished.connect(lambda: got.append("finished"))
    job.start()
    assert entered.wait(5) and job in running_jobs()
    detach(job)
    assert job in running_jobs()
    release.set()
    qtbot.waitUntil(lambda: job not in running_jobs(), timeout=5000)
    qtbot.wait(20)
    assert got == []


def test_leaving_the_review_never_waits_or_runs_the_event_loop(qtbot, workspace, monkeypatch):
    """Waiting with processEvents() let a second game change run inside the first one."""
    monkeypatch.setattr(rw, "SYNC_INDEX_MAX", 0)
    entered, release = threading.Event(), threading.Event()
    real = Workspace.similar_snapshot

    def slow(self):
        entered.set()
        release.wait(5)
        return real(self)

    monkeypatch.setattr(Workspace, "similar_snapshot", slow)
    workspace.memory.set("extra", "Zusatz", TRANSLATED, "m")
    review = ReviewWindow(workspace, None)
    qtbot.addWidget(review)
    review.select_source_row(next(i for i in range(review.model.rowCount())
                                  if review.model.row_dict(i)["status"] == "open"))
    assert entered.wait(5) and review.active_jobs()
    ran = []
    from PySide6.QtCore import QTimer
    QTimer.singleShot(0, lambda: ran.append(1))
    t = time.monotonic()
    review.stop_jobs()
    assert time.monotonic() - t < 0.5 and not ran
    release.set()
    qtbot.waitUntil(lambda: not running_jobs(), timeout=5000)


def test_similar_suggestions_work_again_after_reload(qtbot, workspace, monkeypatch):
    monkeypatch.setattr(rw, "SYNC_INDEX_MAX", 0)
    src = next(r["source"] for r in workspace.strings()
               if r["source"].startswith("[INITIATOR_nameDef] waved at alpha"))
    workspace.memory.set("something translated", "etwas Übersetztes", TRANSLATED, "m")     # the first index needs a job
    review = ReviewWindow(workspace, None)
    qtbot.addWidget(review)
    review.select_source_row(_row(review, src))
    qtbot.waitUntil(lambda: review._similar_lookup is not None, timeout=5000)
    assert review.suggestion()[0] != "similar"
    workspace.memory.set("[INITIATOR_nameDef] waved at the alpha.", "[INITIATOR_nameDef] winkte dem Alpha zu.",
                         TRANSLATED, "m")
    qtbot.waitUntil(lambda: not running_jobs(), timeout=5000)      # the first index is finished long ago
    other = next(i for i in range(review.model.rowCount()) if review.model.row_dict(i)["source"] != src)
    review.select_source_row(other)
    review.reload_from_memory()
    review.select_source_row(_row(review, src))
    qtbot.waitUntil(lambda: review.suggestion()[0] == "similar", timeout=5000)


def test_reuse_index_is_built_once_for_all_threads_and_can_be_cancelled(workspace, monkeypatch):
    for i in range(50):
        workspace.memory.set(f"text number {i}", f"Text Nummer {i}", TRANSLATED, "m")
    real, builds, gate = ReuseIndex.from_memory.__func__, [], threading.Event()

    def counted(cls, memory, tick=None):
        builds.append(1)
        gate.wait(5)
        return real(cls, memory, tick)

    monkeypatch.setattr(ReuseIndex, "from_memory", classmethod(counted))
    stop, cancelled, got = threading.Event(), [], []

    def cancelled_build():
        try:
            workspace.reuse_index(stop.is_set)
        except WorkspaceError:
            cancelled.append(1)

    first = threading.Thread(target=cancelled_build)
    first.start()
    while not builds:
        time.sleep(0.005)
    others = [threading.Thread(target=lambda: got.append(workspace.reuse_index())) for _ in range(3)]
    for t in others:
        t.start()
    stop.set()
    gate.set()
    for t in (first, *others):
        t.join(10)
    assert cancelled == [1] and len(got) == 3 and len({id(i) for i in got}) == 1
    assert len(builds) == 2                                # the cancelled one and one for all others


def test_option_changes_during_a_slow_reuse_check_start_one_more_check(qtbot, providers, monkeypatch):  # noqa: F811
    monkeypatch.setattr(td, "REUSE_GRACE_MS", 10)
    monkeypatch.setattr(td, "REUSE_DELAY_MS", 50)
    checks, release = [], threading.Event()
    real = Workspace.reuse_report

    def slow(self, *a, should_stop=lambda: False, **kw):
        checks.append(1)
        while not release.is_set() and not should_stop():
            time.sleep(0.005)
        return real(self, *a, should_stop=should_stop, **kw)

    monkeypatch.setattr(Workspace, "reuse_report", slow)
    dlg = TranslateDialog(providers, None)
    qtbot.addWidget(dlg)
    for value in (5, 6, 7, 8):
        dlg.src_min_spin.setValue(value)
    assert len(checks) == 1 and "checking" in dlg.reuse_label.text()
    release.set()
    qtbot.waitUntil(lambda: dlg.reuse_report() is not None, timeout=5000)
    assert len(checks) == 2


def test_restricted_review_updates_all_packages_with_the_same_text(qtbot, workspace, monkeypatch):
    units = workspace.load_scan()[1]
    a, b = list(units)[:2]
    shared = next(u for u in units[a] if u.translatable and not set("{[") & set(u.source))
    units[b].append(type(shared)(**{**shared.__dict__, "mod_id": b}))
    names = {workspace.load_scan()[0][m].name for m in (a, b)}
    assert set(workspace.packages_of(shared.source)) >= names
    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    win.workspace._scan = workspace._scan
    win.refresh()
    win._create_review([a])
    win._show_review_page()
    review = win._review
    review.status_combo.setCurrentIndex(0)
    review.select_source_row(_row(review, shared.source))
    review.translation_edit.setPlainText("Geteilt")
    assert review.save_current()
    shown = {r.name: (r.todo, r.reviewed) for r in win.model.rows()}
    assert shown == {r.name: (r.todo, r.reviewed) for r in win.workspace.status()}


@pytest.mark.parametrize("action", ["save_current", "reset_current", "clear_manual_limit"])
def test_database_errors_while_saving_are_shown_and_rolled_back(qtbot, workspace, boxes, monkeypatch, action):
    src = next(r["source"] for r in workspace.strings() if not set("{[") & set(r["source"]))
    workspace.memory.review(src, "Alt")
    workspace.memory.set_max_chars(src, 40)
    workspace.memory.save()
    review = ReviewWindow(workspace, None)
    qtbot.addWidget(review)
    review.status_combo.setCurrentIndex(0)
    review.select_source_row(_row(review, src))
    if action == "save_current":
        review.translation_edit.setPlainText("Neu")

    def locked():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(workspace.memory, "save", locked)
    assert getattr(review, action)() is False
    assert boxes and boxes[0][0] == "critical" and "database is locked" in boxes[0][2]
    e = workspace.memory.get(src)
    assert (e["dst"], e["status"], e["max_chars"]) == ("Alt", REVIEWED, 40)


def _rows(n=300):
    out = []
    for i in range(n):
        done = i % 3 != 0
        out.append({"source": f"{'aBcÄ'[i % 4]} text {i * 7 % 50}", "translation": f"T{i % 11}" if done else "",
                    "status": "translated" if done else "open", "model": f"m{i % 2}", "packages": [f"P{i % 5}"]})
    return out


class QtFilter(QSortFilterProxyModel):
    """What ReviewFilter was before: Qt's own sorting, as the reference."""
    def __init__(self, ours):
        super().__init__()
        self.ours = ours

    def lessThan(self, a, b):                      # noqa: N802
        rows, col = self.sourceModel(), a.column()
        return ReviewFilter._sort_key(rows.row_dict(a.row()), col) < ReviewFilter._sort_key(rows.row_dict(b.row()), col)

    def filterAcceptsRow(self, row, _parent):      # noqa: N802
        return self.ours.filterAcceptsRow(row)

    def rows(self):
        return [self.mapToSource(self.index(r, 0)).row() for r in range(self.rowCount())]


@pytest.mark.parametrize("seed", range(6))
def test_sorting_and_filtering_equal_qt_and_keep_the_selection(qtbot, seed):
    rnd = random.Random(seed)
    model, ours = ReviewModel(_rows(120)), ReviewFilter()
    QAbstractItemModelTester(ours, QAbstractItemModelTester.FailureReportingMode.Fatal, ours)
    ours.setSourceModel(model)
    qt = QtFilter(ours)
    qt.setSourceModel(model)
    view = QTableView()
    qtbot.addWidget(view)
    view.setModel(ours)
    for _ in range(150):
        act = rnd.randrange(6)
        if act == 0:
            col, order = rnd.randrange(-1, len(COLUMNS)), rnd.choice(list(Qt.SortOrder))
            ours.sort(col, order)
            qt.sort(col, order)
        elif act == 1:
            ours.set_status(rnd.choice([rw.ALL, "open", "translated"]))
            qt.invalidate()
        elif act == 2:
            ours.set_text(rnd.choice(["", "text 1", "t3", "nothing at all"]))
            qt.invalidate()
        elif act == 3 and ours.rowCount():
            view.selectRow(rnd.randrange(ours.rowCount()))
        else:
            row = rnd.randrange(model.rowCount())
            kept = {ours.mapToSource(i).row() for i in view.selectionModel().selectedRows()} - {row}
            model.update_row(row, translation=rnd.choice(["", "T3", "zz", "aa"]),
                             status=rnd.choice(["open", "translated"]))
            assert kept <= {ours.mapToSource(i).row() for i in view.selectionModel().selectedRows()}
        got = [ours.mapToSource(ours.index(r, 0)).row() for r in range(ours.rowCount())]
        assert sorted(got) == sorted(qt.rows())
        col = ours._sort_col
        if col >= 0:
            keys = [ReviewFilter._sort_key(model.row_dict(r), col) for r in got]
            assert keys == sorted(keys, reverse=ours._desc)
            assert keys == [ReviewFilter._sort_key(model.row_dict(r), col) for r in qt.rows()]
        else:
            assert got == sorted(got)
        for r, s in enumerate(got):
            assert ours.mapFromSource(model.index(s, 1)).row() == r


def test_second_sort_keeps_the_first_as_order_within_equal_values(qapp):
    model, proxy = ReviewModel(_rows()), ReviewFilter()
    proxy.setSourceModel(model)
    proxy.sort(rw.COL_SRC_CHARS, Qt.SortOrder.DescendingOrder)
    proxy.sort(rw.COL_STATUS, Qt.SortOrder.AscendingOrder)
    rows = [model.row_dict(proxy.mapToSource(proxy.index(r, 0)).row()) for r in range(proxy.rowCount())]
    assert rows == sorted(rows, key=lambda r: (r["status"], -len(r["source"])))


def test_sorting_100k_rows_is_fast(qapp):
    model, proxy = ReviewModel(_rows(100_000)), ReviewFilter()
    proxy.setSourceModel(model)
    view = QTableView()
    view.setModel(proxy)
    t = time.perf_counter()
    proxy.sort(rw.COL_SOURCE, Qt.SortOrder.AscendingOrder)
    assert time.perf_counter() - t < 1.5
    assert proxy.rowCount() == 100_000


def test_glossary_filter_checks_many_rows_in_a_worker(qtbot, workspace, monkeypatch):
    class Term:
        term = "alpha"

        def expected(self):
            return "Alpha"

    class Glossary:
        def problems(self, source, translation):
            assert threading.current_thread() is not threading.main_thread()
            return [Term()] if "alpha" in source else []

    for r in workspace.strings():
        workspace.memory.set(r["source"], "DE " + r["source"], TRANSLATED, "m")
    monkeypatch.setattr(ReviewWindow, "_load_glossary", lambda self: Glossary())
    monkeypatch.setattr(ReviewWindow, "_show_info", lambda self, r: None)
    monkeypatch.setattr(rw, "GLOSSARY_JOB_ROWS", 1)
    review = ReviewWindow(workspace, None)
    qtbot.addWidget(review)
    review.status_combo.setCurrentIndex(review.status_combo.findData(GLOSSARY))
    assert review.count_label.text() == "checking…"
    qtbot.waitUntil(lambda: review._glossary_job is None, timeout=5000)
    want = sum("alpha" in r["source"] for r in workspace.strings())
    assert 0 < want < review.model.rowCount() and review.proxy.rowCount() == want
    assert review.count_label.text().startswith(f"{want} / ")


def test_model_filter_counts_follow_a_save_and_keep_the_choice(qtbot, workspace):
    src = workspace.strings()[0]["source"]
    workspace.memory.set(src, "DE", TRANSLATED, "modelX")
    review = ReviewWindow(workspace, None)
    qtbot.addWidget(review)
    review.status_combo.setCurrentIndex(0)
    assert review.set_model_filter("modelX") and "(1)" in review.model_combo.currentText()
    review.select_source_row(_row(review, src))
    assert review.reset_current()
    assert review.model_combo.currentData() == "modelX" and "(0)" in review.model_combo.currentText()
    assert review.current_row()["source"] == src


def test_deploy_error_keeps_the_result_of_the_translation(qtbot, providers, fake_llm, boxes, monkeypatch):  # noqa: F811
    def broken(self):
        raise PermissionError("game folder is read-only")

    monkeypatch.setattr(Workspace, "build", broken)
    monkeypatch.setattr(TranslateDialog, "_confirm_missing_key", lambda self, p: True)
    dlg = TranslateDialog(providers, ["Alpha Mod"])
    qtbot.addWidget(dlg)
    dlg.deploy_check.setChecked(True)
    dlg.start()
    qtbot.waitUntil(lambda: not dlg.is_running(), timeout=10000)
    assert dlg.last_result.stats.ok > 0 and dlg.summary.text().startswith("Finished: ")
    assert "Deploy failed: game folder is read-only" in dlg.summary.text()
    assert [b[1] for b in boxes] == ["Deploy failed"]


def test_modal_dialogs_are_deleted_after_use(qtbot, workspace, monkeypatch):
    from lokingual.gui.glossary_dialog import GlossaryDialog
    monkeypatch.setattr(GlossaryDialog, "exec", lambda self: 0)
    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    win.open_glossary()
    assert not win._dialogs
    qtbot.waitUntil(lambda: not win.findChildren(GlossaryDialog), timeout=2000)


def test_general_tab_keeps_a_big_batch_size(qtbot, cfg):
    tab = GeneralTab({"batch_tokens": 50000}, {})
    qtbot.addWidget(tab)
    assert tab.batch_spin.value() == 50000


def _alpha_glossary():
    class Term:
        term = "alpha"

        def expected(self):
            return "Alpha"

    class Glossary:
        def problems(self, source, translation):
            assert threading.current_thread() is not threading.main_thread()
            gate.wait(5)
            return [Term()] if "alpha" in source else []

    gate = threading.Event()
    return Glossary(), gate


def test_running_glossary_check_shows_nothing_and_never_checks_in_the_window(qtbot, workspace, monkeypatch):
    """"Re-translate all shown" must not get the rows of the filter before."""
    glossary, gate = _alpha_glossary()
    for r in workspace.strings():
        workspace.memory.set(r["source"], "DE " + r["source"], TRANSLATED, "m")
    monkeypatch.setattr(ReviewWindow, "_load_glossary", lambda self: glossary)
    monkeypatch.setattr(rw, "GLOSSARY_JOB_ROWS", 1)
    monkeypatch.setattr(ReviewWindow, "_show_info", lambda self, r: None)
    review = ReviewWindow(workspace, None)
    qtbot.addWidget(review)
    review.status_combo.setCurrentIndex(0)
    row = next(i for i in range(review.model.rowCount()) if "alpha" in review.model.row_dict(i)["source"])
    review.select_source_row(row)
    review.status_combo.setCurrentIndex(review.status_combo.findData(GLOSSARY))
    assert review.shown_sources() == [] and review.count_label.text() == "checking…"
    review.src_min_spin.setValue(2)                        # another filter meanwhile: no check in this thread
    gate.set()
    qtbot.waitUntil(lambda: review._glossary_job is None, timeout=5000)
    assert review.shown_sources() and all("alpha" in s for s in review.shown_sources())
    assert review._current == row                          # the open row is open again
    gate.clear()
    review.glossary_changed()                              # saved glossary: checked in the worker again
    review.src_min_spin.setValue(0)
    assert review.shown_sources() == []
    review.status_combo.setCurrentIndex(0)                 # leaving the filter stops the check
    assert not review.model.glossary_pending and review.proxy.rowCount() == review.model.rowCount()
    gate.set()
    qtbot.waitUntil(lambda: not running_jobs(), timeout=5000)


def test_similar_suggestion_arrives_for_a_row_with_unsaved_text(qtbot, workspace, monkeypatch):
    monkeypatch.setattr(rw, "SYNC_INDEX_MAX", 0)
    src = next(r["source"] for r in workspace.strings()
               if r["source"].startswith("[INITIATOR_nameDef] waved at alpha"))
    workspace.memory.set("[INITIATOR_nameDef] waved at the alpha.", "[INITIATOR_nameDef] winkte dem Alpha zu.",
                         TRANSLATED, "m")
    review = ReviewWindow(workspace, None)
    qtbot.addWidget(review)
    review.select_source_row(_row(review, src))
    review.translation_edit.setPlainText("angefangen")
    review.reload_from_memory()                            # the first index is still being built
    qtbot.waitUntil(lambda: review.current_row().get("suggestion_source") == "similar", timeout=5000)
    assert review.translation_edit.toPlainText() == "angefangen"


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_progress_text_is_readable_and_focus_is_visible(qapp, qtbot, mode):
    from PySide6.QtWidgets import QCheckBox, QLineEdit, QProgressBar, QRadioButton, QTabBar, QVBoxLayout, QWidget

    from lokingual.gui import theme
    theme.apply_theme(qapp, mode)
    try:
        box = QWidget()
        qtbot.addWidget(box)
        lay = QVBoxLayout(box)
        other, bar, tabs = QLineEdit(), QProgressBar(), QTabBar()
        tabs.addTab("One")
        tabs.addTab("Two")
        bar.setValue(100)
        bar.setTextVisible(False)
        targets = [QCheckBox("a"), QRadioButton("b"), tabs]
        for w in (other, bar, *targets):
            lay.addWidget(w)
        box.show()
        qtbot.waitExposed(box)
        chunk = bar.grab().toImage().pixelColor(bar.width() // 2, bar.height() // 2).name()
        a, b = sorted(map(theme.relative_luminance, (chunk, theme.current_tokens().text)))
        assert (b + 0.05) / (a + 0.05) >= 4.5
        for w in targets:
            other.setFocus()
            qapp.processEvents()
            before = w.grab().toImage()
            w.setFocus(Qt.FocusReason.TabFocusReason)
            qapp.processEvents()
            assert w.grab().toImage() != before, type(w).__name__
    finally:
        theme.apply_theme(qapp, "light")
