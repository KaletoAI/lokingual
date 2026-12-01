import os
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from lokingual.core.memory import TranslationMemory
from lokingual.gui.review_window import (ALL, ALL_PACKAGES, COL_SOURCE, COL_STATUS, ReviewFilter, ReviewModel,
                                         ReviewWindow)


@pytest.fixture
def window(qtbot, workspace, monkeypatch):
    # never show a real modal prompt (offscreen it would block); tests that care override these
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    monkeypatch.setattr(ReviewWindow, "_confirm_reset", lambda self: True)
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    return w


def _answer(w: ReviewWindow, answer: str) -> list:
    """Make the unsaved-changes prompt answer ``answer``; returns the list of prompts shown."""
    asked = []
    w._ask_unsaved = lambda: asked.append(w.current_row()["source"]) or answer
    return asked


def _visible_sources(w: ReviewWindow) -> list[str]:
    return [w.proxy.index(i, COL_SOURCE).data(Qt.ItemDataRole.ToolTipRole) for i in range(w.proxy.rowCount())]


def _select_source(w: ReviewWindow, needle: str) -> None:
    for i, src in enumerate(_visible_sources(w)):
        if needle in src:
            w.select_proxy_row(i)
            return
    raise AssertionError(needle)


def _reload(ws) -> TranslationMemory:
    return TranslationMemory(ws.memory.path, ws.lang)


def test_lists_all_strings(window):
    assert window.model.rowCount() == 8 and window.proxy.rowCount() == 8
    assert window.current_row() is not None
    assert window.source_edit.toPlainText() == window.current_row()["source"]


def test_package_selection(qtbot, workspace):
    w = ReviewWindow(workspace, ["Alpha Mod"])
    qtbot.addWidget(w)
    assert w.model.rowCount() == 4
    assert [w.package_combo.itemText(i) for i in range(w.package_combo.count())] == [ALL_PACKAGES, "Alpha Mod"]


def test_filters(window, workspace, fake_llm):
    workspace.translate(["fake-model"], packages=["Alpha Mod"], log=lambda *_: None)
    window.model.set_rows(workspace.strings())

    window.status_combo.setCurrentText("Translated")
    assert window.proxy.rowCount() == 4
    window.status_combo.setCurrentText("Open")
    assert window.proxy.rowCount() == 4
    assert all("beta" in s for s in _visible_sources(window))
    window.status_combo.setCurrentText(ALL)

    window.search_edit.setText("FEEL GOOD")             # case-insensitive, source
    assert window.proxy.rowCount() == 2
    window.search_edit.setText("DE happy")              # translation
    assert _visible_sources(window) == ["happy alpha"]
    window.search_edit.clear()

    window.package_combo.setCurrentText("Beta Mod")
    assert window.proxy.rowCount() == 4 and all("beta" in s for s in _visible_sources(window))
    window.search_edit.setText("nothing matches this")
    assert window.proxy.rowCount() == 0 and "0 / 8" in window.count_label.text()


def test_save_as_reviewed_persists(qtbot, window, workspace):
    _select_source(window, "happy alpha")
    window.translation_edit.setPlainText("fröhlich alpha")
    with qtbot.waitSignal(window.changed):
        window.save_btn.click()
    e = _reload(workspace).get("happy alpha")
    assert e["status"] == "reviewed" and e["dst"] == "fröhlich alpha" and e["model"] == "human"
    assert window.current_row()["status"] == "reviewed"
    idx = window.proxy.mapFromSource(window.model.index(window._current, COL_STATUS))
    assert idx.data() == "reviewed"


def test_reset_to_open_keeps_suggestion(qtbot, window, workspace):
    _select_source(window, "happy alpha")
    window.translation_edit.setPlainText("fröhlich alpha")
    window.save_current()
    with qtbot.waitSignal(window.changed):
        window.reset_btn.click()
    e = _reload(workspace).get("happy alpha")
    assert e["status"] == "open" and e["suggestion"] == "fröhlich alpha" and "dst" not in e
    r = window.current_row()
    assert r["status"] == "open" and r["suggestion"] == "fröhlich alpha" and r["translation"] == ""
    assert window.use_suggestion_btn.isEnabled()
    window.use_suggestion_btn.click()
    assert window.translation_edit.toPlainText() == "fröhlich alpha"


@pytest.mark.parametrize("answer, saved", [(QMessageBox.StandardButton.No, False),
                                           (QMessageBox.StandardButton.Yes, True)])
def test_placeholder_warning(window, workspace, monkeypatch, answer, saved):
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a) or answer)
    _select_source(window, "waved at alpha")
    window.translation_edit.setPlainText("winkte alpha zu.")   # [INITIATOR_nameDef] missing
    assert window.save_current() is saved
    assert len(asked) == 1 and "[INITIATOR_nameDef]" in asked[0][2]
    status = _reload(workspace).status(window.current_row()["source"])
    assert status == ("reviewed" if saved else "open")


def test_no_warning_when_placeholders_match(window, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: pytest.fail("unexpected warning"))
    _select_source(window, "Hello {0} from alpha")
    window.translation_edit.setPlainText("Hallo {0} von alpha")
    assert window.save_current()


def test_save_and_next_with_status_filter(window, workspace, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    window.status_combo.setCurrentText("Open")
    window.select_proxy_row(1)
    first, second = _visible_sources(window)[1:3]
    window.translation_edit.setPlainText("Übersetzt")
    window.save_and_next()
    assert _reload(workspace).status(first) == "reviewed"
    assert window.proxy.rowCount() == 7               # reviewed row left the "open" filter
    assert window.current_row()["source"] == second   # editor moved to the row that took its place
    assert window.table.currentIndex().row() == 1


def test_next_and_ctrl_enter(qtbot, window, workspace, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    window.show()
    window.select_proxy_row(0)
    window.next_btn.click()
    assert window.table.currentIndex().row() == 1
    src = window.current_row()["source"]
    window.translation_edit.setPlainText("x")
    window.translation_edit.setFocus()
    qtbot.keyClick(window.translation_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert _reload(workspace).status(src) == "reviewed"
    assert window.table.currentIndex().row() == 2


def test_empty_translation_not_saved(window, workspace, monkeypatch):
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    window.translation_edit.setPlainText("  ")
    assert not window.save_current()
    assert _reload(workspace).status(window.current_row()["source"]) == "open"


def test_model_is_fast_for_many_rows(qtbot):
    rows = [{"source": f"Source text number {i} {{0}}", "translation": f"Text {i}" if i % 2 else "",
             "status": "translated" if i % 2 else "open", "model": "m", "suggestion": "", "last_output": "",
             "refused_by": [], "context": "", "packages": ["Pkg A" if i % 3 else "Pkg B"]} for i in range(20000)]
    t0 = time.perf_counter()
    model = ReviewModel(rows)
    proxy = ReviewFilter()
    proxy.setSourceModel(model)
    assert proxy.rowCount() == 20000
    proxy.set_status("open")
    assert proxy.rowCount() == 10000
    proxy.set_text("number 1999")
    assert proxy.rowCount() == 5                       # open (even) rows 19990..19998
    proxy.set_package("Pkg B")
    proxy.set_text("")
    proxy.set_status(ALL)
    assert proxy.rowCount() == len([i for i in range(20000) if i % 3 == 0])
    model.update_row(0, status="reviewed")
    assert model.index(0, COL_STATUS).data() == "reviewed"
    assert time.perf_counter() - t0 < 3.0


# ------------------------------------------------------------ unsaved edits
def test_no_prompt_when_not_dirty(window):
    asked = _answer(window, "cancel")
    window.select_proxy_row(0)
    window.next_btn.click()
    window.translation_edit.setPlainText("x")
    window.translation_edit.setPlainText(window.current_row()["translation"])   # back to stored text
    window.next_btn.click()
    assert asked == [] and window.table.currentIndex().row() == 2


@pytest.mark.parametrize("how", ["select", "click", "next"])
def test_unsaved_edit_cancel_keeps_row(window, workspace, how):
    window.select_proxy_row(0)
    src = window.current_row()["source"]
    asked = _answer(window, "cancel")
    window.translation_edit.setPlainText("halb fertig")
    if how == "select":
        window.select_proxy_row(3)
    elif how == "click":                                # user clicks another row in the table
        window.table.selectionModel().setCurrentIndex(
            window.proxy.index(3, 0), window.table.selectionModel().SelectionFlag.ClearAndSelect)
    else:
        window.next_btn.click()
    assert asked == [src]
    assert window.current_row()["source"] == src and window.table.currentIndex().row() == 0
    assert window.translation_edit.toPlainText() == "halb fertig"
    assert _reload(workspace).status(src) == "open"


def test_unsaved_edit_discard(window, workspace):
    window.select_proxy_row(0)
    src = window.current_row()["source"]
    asked = _answer(window, "discard")
    window.translation_edit.setPlainText("halb fertig")
    window.next_btn.click()
    assert asked == [src] and window.table.currentIndex().row() == 1
    assert window.current_row()["source"] != src
    assert _reload(workspace).status(src) == "open"


def test_unsaved_edit_save(qtbot, window, workspace):
    window.select_proxy_row(0)
    src, target = _visible_sources(window)[0], _visible_sources(window)[3]
    _answer(window, "save")
    window._confirm_placeholders = lambda *a: True
    window.translation_edit.setPlainText("gespeichert")
    with qtbot.waitSignal(window.changed):
        window.table.selectionModel().setCurrentIndex(
            window.proxy.index(3, 0), window.table.selectionModel().SelectionFlag.ClearAndSelect)
    e = _reload(workspace).get(src)
    assert e["status"] == "reviewed" and e["dst"] == "gespeichert"
    assert window.current_row()["source"] == target


def test_unsaved_edit_on_close(window):
    window.show()
    asked = _answer(window, "cancel")
    window.translation_edit.setPlainText("halb fertig")
    window.close()
    assert asked and window.isVisible()
    _answer(window, "discard")
    window.close()
    assert not window.isVisible()


def test_filter_change_keeps_unsaved_edit(window):
    _select_source(window, "happy alpha")
    asked = _answer(window, "cancel")
    window.translation_edit.setPlainText("fröhlich")
    window.search_edit.setText("beta")                  # the edited row leaves the filter
    assert asked == []
    assert window.current_row()["source"] == "happy alpha"
    assert window.translation_edit.toPlainText() == "fröhlich"
    assert window.save_current()


# ------------------------------------------------------------------ reset
@pytest.mark.parametrize("confirm, status", [(False, "reviewed"), (True, "open")])
def test_reset_reviewed_asks(window, workspace, confirm, status):
    asked = []
    window._confirm_reset = lambda: asked.append(1) or confirm
    _select_source(window, "happy alpha")
    window.translation_edit.setPlainText("fröhlich alpha")
    window.save_current()
    window.reset_btn.click()
    assert asked == [1]
    assert _reload(workspace).status("happy alpha") == status
    assert window.current_row()["status"] == status


def test_reset_not_reviewed_does_not_ask(window, workspace, fake_llm):
    workspace.translate(["fake-model"], packages=["Alpha Mod"], log=lambda *_: None)
    window.model.set_rows(workspace.strings())
    window._confirm_reset = lambda: pytest.fail("unexpected confirmation")
    _select_source(window, "happy alpha")
    assert window.current_row()["status"] == "translated"
    window.reset_btn.click()
    assert _reload(workspace).status("happy alpha") == "open"


# ---------------------------------------------------- next with sort/filter
def test_save_and_next_in_sorted_table(window, workspace):
    window.table.sortByColumn(COL_SOURCE, Qt.SortOrder.AscendingOrder)
    window.table.sortByColumn(COL_STATUS, Qt.SortOrder.AscendingOrder)   # saved row moves to the end
    before = _visible_sources(window)
    window.select_proxy_row(0)
    window.translation_edit.setPlainText("Übersetzt {0}" if "{0}" in before[0] else "Übersetzt")
    window._confirm_placeholders = lambda *a: True
    window.save_and_next()
    assert _reload(workspace).status(before[0]) == "reviewed"
    assert _visible_sources(window)[-1] == before[0]            # re-sorted
    assert window.current_row()["source"] == before[1]          # not skipped
    assert window.table.currentIndex().row() == 0


def test_save_twice_after_row_left_filter_keeps_next(window, workspace):
    window._confirm_placeholders = lambda *a: True
    window.status_combo.setCurrentText("Open")
    window.select_proxy_row(1)
    first, second = _visible_sources(window)[1:3]
    window.translation_edit.setPlainText("eins")
    assert window.save_current()                        # row leaves the "open" filter
    assert not window.table.currentIndex().isValid()
    window.translation_edit.setPlainText("zwei")
    assert window.save_current()                        # second action on the hidden row
    assert _reload(workspace).get(first)["dst"] == "zwei"
    window.next_btn.click()
    assert window.current_row()["source"] == second


# ------------------------------------------------------ concurrent saves
def test_save_keeps_changes_of_other_process(window, workspace):
    other = _reload(workspace)
    other.review("happy beta", "fröhlich beta (CLI)")
    other.save()
    st = os.stat(other.path)
    os.utime(other.path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))   # make the change visible
    _select_source(window, "happy alpha")
    window.translation_edit.setPlainText("fröhlich alpha")
    assert window.save_current()
    disk = _reload(workspace)
    assert disk.get("happy alpha")["dst"] == "fröhlich alpha"
    assert disk.get("happy beta")["dst"] == "fröhlich beta (CLI)"
    assert window.current_row()["translation"] == "fröhlich alpha"
    assert window.current_row()["status"] == "reviewed"
