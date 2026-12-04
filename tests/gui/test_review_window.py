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


def test_save_and_reset_error_restores_memory_and_keeps_edit(window, workspace, monkeypatch):
    errors = []
    monkeypatch.setattr(QMessageBox, "critical",
                        lambda _parent, title, text: errors.append((title, text)) or QMessageBox.StandardButton.Ok)
    _select_source(window, "happy alpha")
    first_src = window.current_row()["source"]
    real_save = workspace.memory.save
    monkeypatch.setattr(workspace.memory, "save", lambda: (_ for _ in ()).throw(OSError("permission denied")))
    window.translation_edit.setPlainText("unverloren")
    window.save_and_next()
    assert len(errors) == 1 and errors[0][0] == "Could not save"
    assert "permission denied" in errors[0][1] and "Your change is kept in this window; try again." in errors[0][1]
    assert window.current_row()["source"] == first_src
    assert window.translation_edit.toPlainText().startswith("unverloren")
    assert workspace.memory.get(first_src) is None and workspace.memory.status(first_src) == "open"

    # Let save succeed once, then fail during reset_current: RAM stays reviewed
    monkeypatch.setattr(workspace.memory, "save", real_save)
    assert window.save_current()
    saved_text = workspace.memory.get(first_src)["dst"]
    monkeypatch.setattr(workspace.memory, "save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    assert window.reset_current() is False
    assert len(errors) == 2 and "disk full" in errors[1][1]
    assert workspace.memory.status(first_src) == "reviewed"
    assert workspace.memory.get(first_src)["dst"] == saved_text
    assert window.current_row()["status"] == "reviewed"


def test_package_literally_named_all_packages(qtbot, workspace, monkeypatch):
    from tests.gui.conftest import ABOUT
    mod = os.path.join(workspace.install.path, "Mods", "literal_all")
    os.makedirs(os.path.join(mod, "About"))
    os.makedirs(os.path.join(mod, "Defs"))
    with open(os.path.join(mod, "About", "About.xml"), "w", encoding="utf-8") as f:
        f.write(ABOUT.format(name=ALL_PACKAGES, pid="literal_all"))
    with open(os.path.join(mod, "Defs", "d.xml"), "w", encoding="utf-8") as f:
        f.write("<Defs><ThoughtDef><defName>T_Lit</defName><label>only in literal all</label></ThoughtDef></Defs>")
    workspace.scan()
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    total = w.model.rowCount()
    assert total == 9 and w.proxy.rowCount() == 9
    assert w.package_combo.itemData(0) == ""
    pkg_idx = next(i for i in range(1, w.package_combo.count()) if w.package_combo.itemData(i) == ALL_PACKAGES)
    w.package_combo.setCurrentIndex(pkg_idx)
    assert _visible_sources(w) == ["only in literal all"]
    w.package_combo.setCurrentIndex(0)
    assert w.proxy.rowCount() == total
    # Direct callers passing ALL_PACKAGES to ReviewFilter.set_package still clear the filter
    filt = ReviewFilter()
    filt.setSourceModel(w.model)
    filt.set_package("Alpha Mod")
    assert filt.rowCount() == 4
    filt.set_package(ALL_PACKAGES)
    assert filt.rowCount() == total


def test_debounced_search_flushed_and_empty_search_immediate(qtbot, workspace, monkeypatch):
    import lokingual.gui.review_window as rw
    from PySide6.QtWidgets import QMenu
    monkeypatch.setattr(rw, "SEARCH_DELAY_ROWS", 0)
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    w.search_edit.setText("happy alpha")
    assert w._search_timer.isActive()
    assert w.proxy.rowCount() == 8                      # deferred until pause or flush
    assert w.shown_sources() == ["happy alpha"]         # shown_sources flushes immediately
    assert not w._search_timer.isActive() and w.proxy.rowCount() == 1

    # Clearing / empty search text applies immediately without waiting for timer
    w.search_edit.setText("")
    assert not w._search_timer.isActive() and w.proxy.rowCount() == 8

    # retranslate_shown flushes pending search
    emitted = []
    w.retranslate_requested.connect(emitted.append)
    w.search_edit.setText("happy beta")
    assert w._search_timer.isActive() and w.proxy.rowCount() == 8
    w.retranslate_shown()
    assert not w._search_timer.isActive() and emitted == [["happy beta"]]

    # Context menu flushes pending search before counting shown rows
    w.search_edit.setText("")
    w.search_edit.setText("feel good")
    assert w._search_timer.isActive() and w.proxy.rowCount() == 8
    menu_actions = []

    class SpyMenu(QMenu):
        def exec(self, *_a):
            menu_actions.extend(a.text() for a in self.actions())
            return None

    monkeypatch.setattr(rw, "QMenu", SpyMenu)
    w._context_menu(w.table.viewport().rect().center())
    assert not w._search_timer.isActive() and w.proxy.rowCount() == 2
    assert any("Re-translate all shown (2)" in t for t in menu_actions)


def test_standalone_is_top_level_window_and_embedded_is_widget(qtbot, workspace):
    standalone = ReviewWindow(workspace, None)
    qtbot.addWidget(standalone)
    assert standalone.isWindow()
    assert bool(standalone.windowFlags() & Qt.WindowType.Window)

    parent = QMessageBox()
    qtbot.addWidget(parent)
    embedded = ReviewWindow(workspace, None, parent, embedded=True)
    assert not embedded.isWindow()
    assert not bool(embedded.windowFlags() & Qt.WindowType.Window)


def test_memory_save_return_value_and_conditional_sync(qtbot, workspace, monkeypatch):
    mem = workspace.memory
    assert mem.save() is False
    mem.review("happy alpha", "eins")
    assert mem.save() is False

    other = TranslationMemory(mem.path, mem.lang)
    other.review("happy beta", "zwei")
    assert other.save() is False
    st = os.stat(other.path)
    os.utime(other.path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    assert mem.save() is True
    assert mem.save() is False

    # ReviewWindow._sync_rows_from_memory runs only when save() merged external changes
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    sync_calls = []
    real_sync = w._sync_rows_from_memory
    monkeypatch.setattr(w, "_sync_rows_from_memory", lambda: (sync_calls.append(1), real_sync()))

    _select_source(w, "happy alpha")
    w.translation_edit.setPlainText("eins neu")
    assert w.save_current()
    assert sync_calls == []

    other2 = TranslationMemory(mem.path, mem.lang)
    other2.review("I feel good about beta.", "extern")
    other2.save()
    st2 = os.stat(other2.path)
    os.utime(other2.path, ns=(st2.st_atime_ns, st2.st_mtime_ns + 1_000_000_000))

    w.translation_edit.setPlainText("eins nochmal")
    assert w.save_current()
    assert sync_calls == [1]


def test_workspace_entry_fields_hash_and_lazy_haystack(workspace):
    import lokingual.gui.review_window as rw
    from lokingual.core.units import text_hash
    from lokingual.core.workspace import Workspace

    assert not hasattr(rw, "_suggestion")
    rows = workspace.strings(similar=False)
    assert rows and all(r.get("hash") == text_hash(r["source"]) for r in rows)

    f_empty = Workspace.entry_fields("hello", None, {"similar": "hallo", "similar_source": "hello!"})
    assert f_empty["status"] == "open"
    assert (f_empty["suggestion_source"], f_empty["suggestion_text"]) == ("similar", "hallo")
    assert Workspace.suggestion_for({"source": "x", "status": "stale", "suggestion": "alt"}) == ("stale", "alt")

    # Haystack is built lazily on the first non-empty search
    model = ReviewModel(rows)
    proxy = ReviewFilter()
    proxy.setSourceModel(model)
    assert model._haystack is None
    proxy.set_status("open")
    proxy.set_text("   ")
    model.update_row(0, translation="probe")
    assert model._haystack is None

    proxy.set_text("probe")
    assert model._haystack is not None
    assert proxy.rowCount() == 1


def test_refused_wording_offers_last_output_and_batch_refusal_does_not(qtbot, workspace, monkeypatch):
    from lokingual.core.memory import BLOCKED_PREFIX, REFUSED
    from lokingual.core.translator import REASON_BATCH_REFUSED, REASON_BLOCKED

    workspace.memory.set(
        "happy alpha",
        "Ich werde dir nicht helfen.",
        REFUSED,
        "m1",
        "fake",
        reason='refusal wording: "nicht helfen"',
    )
    workspace.memory.set(
        "happy beta",
        "I'm sorry, I cannot assist with this batch.",
        REFUSED,
        "m1",
        "fake",
        reason=REASON_BATCH_REFUSED,
    )
    workspace.memory.set(
        "I feel good about alpha.",
        f"{BLOCKED_PREFIX} policy",
        REFUSED,
        "m1",
        "fake",
        reason=REASON_BLOCKED,
    )
    workspace.memory.save()

    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    w.status_combo.setCurrentText(ALL)

    # Whole-batch refusal -> not offered
    _select_source(w, "happy beta")
    assert not w.use_suggestion_btn.isEnabled()

    # Content-policy block -> not offered
    _select_source(w, "I feel good about alpha.")
    assert not w.use_suggestion_btn.isEnabled()

    # Wording refusal -> button enabled with last_output and updated tooltip; using and saving marks reviewed
    _select_source(w, "happy alpha")
    assert w.use_suggestion_btn.isEnabled()
    assert w.use_suggestion_btn.text() == "Use last model output"
    assert "last failed or refused attempt" in w.use_suggestion_btn.toolTip()
    assert "Ich werde dir nicht helfen." in w.use_suggestion_btn.toolTip()

    w.use_suggestion_btn.click()
    assert w.translation_edit.toPlainText() == "Ich werde dir nicht helfen."
    with qtbot.waitSignal(w.changed):
        w.save_btn.click()

    e = _reload(workspace).get("happy alpha")
    assert e["status"] == "reviewed"
    assert e["dst"] == "Ich werde dir nicht helfen."
    assert e["model"] == "human"
    assert "fail_reason" not in e

    # Workspace.revalidate promotes a stored failed entry whose missing edge codes are restored
    workspace.memory.set("{fi}« Нашла!»", "Gefunden!", "failed", "m1", "fake", reason="placeholder missing: {fi}")
    workspace.memory.save()
    assert workspace.revalidate() == 1
    e_fixed = _reload(workspace).get("{fi}« Нашла!»")
    assert e_fixed["status"] == "translated" and e_fixed["dst"] == "{fi}«Gefunden!»"


def test_package_combo_fits_all_packages(qtbot, workspace):
    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    w.show()
    fm = w.package_combo.fontMetrics()
    assert w.package_combo.minimumSizeHint().width() > fm.horizontalAdvance(ALL_PACKAGES)


def test_replace_in_translations(window, workspace, fake_llm, monkeypatch):
    workspace.translate(["fake-model"], log=lambda *_: None)
    window.reload_from_memory()
    done = [s for s in workspace.memory.entries.values() if s.get("status") == "translated"]
    assert done
    infos = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: infos.append(a[2]))

    def fake_dialog(shown, everything, find):
        from lokingual.gui.replace_dialog import ReplaceDialog
        d = ReplaceDialog(shown, everything, find, window)
        d.find_edit.setText("DE ")
        d.replace_edit.setText("XX ")
        d.all_rb.setChecked(True)
        d.update_preview()
        assert d.apply_btn.isEnabled()
        d.exec = lambda: True
        return d
    window._replace_dialog = fake_dialog
    window.open_replace()
    assert infos and "changed" in infos[-1]
    mem = _reload(workspace)
    dsts = [e["dst"] for e in mem.entries.values() if e.get("status") == "translated"]
    assert dsts and all(d.startswith("XX ") for d in dsts)
    assert os.path.exists(os.path.join(workspace.dir, f"memory-{workspace.lang}.before-replace.sqlite"))
    assert window.current_row()["translation"].startswith("XX") or window.current_row()["status"] != "translated"
    window.undo_replace()
    mem = _reload(workspace)
    assert all(e["dst"].startswith("DE ") for e in mem.entries.values() if e.get("status") == "translated")


def test_replace_dialog_invalid_regex(qtbot):
    from lokingual.gui.replace_dialog import ReplaceDialog
    d = ReplaceDialog([("a", "Sie")], [("a", "Sie")])
    qtbot.addWidget(d)
    d.regex_cb.setChecked(True)
    d.find_edit.setText("(")
    d.update_preview()
    assert not d.apply_btn.isEnabled() and "regular expression" in d.summary.text()
    d.regex_cb.setChecked(False)
    d.find_edit.setText("Sie")
    d.replace_edit.setText("du")
    d.update_preview()
    assert d.apply_btn.isEnabled() and d.preview.rowCount() == 1
    assert d.preview.item(0, 1).text() == "du"
