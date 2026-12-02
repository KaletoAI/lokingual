"""End-to-end GUI flow with the real dialogs: translate -> review -> build. Uses only the isolated fixtures."""
import os

import pytest
from PySide6.QtCore import QItemSelectionModel, QSettings, Qt
from PySide6.QtWidgets import QMessageBox

import lokingual.gui.main_window as mw
from lokingual.gui.review_window import COL_SOURCE, ReviewWindow
from lokingual.gui.translate_dialog import TranslateDialog


@pytest.fixture(autouse=True)
def isolated_qsettings(tmp_path, monkeypatch):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))


@pytest.fixture
def no_boxes(monkeypatch):
    """Record instead of blocking on modal message boxes."""
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


def row_of(win, name):
    cols = win.model.columns()
    for r in range(win.proxy.rowCount()):
        if win.proxy.index(r, 0).data() == name:
            return {cols[c]: win.proxy.index(r, c).data() for c in range(len(cols))}
    raise AssertionError(name)


def select_package(win, name):
    for r in range(win.proxy.rowCount()):
        index = win.proxy.index(r, 0)
        if index.data() == name:
            win.table.selectionModel().select(
                index, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)
            return
    raise AssertionError(name)


def test_translate_review_build(qtbot, workspace, fake_llm, no_boxes):
    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    win.show()
    assert win.stack.currentWidget() is win.table_page
    assert row_of(win, "Alpha Mod")["Done"] == "0"

    # --- translate one package with the real dialog
    select_package(win, "Alpha Mod")
    assert win.selected_packages() == ["Alpha Mod"]
    win.open_translate()
    dialogs = [d for d in win._dialogs if isinstance(d, TranslateDialog)]
    assert len(dialogs) == 1
    dlg = dialogs[0]
    assert dlg.packages == ["Alpha Mod"]
    dlg.start()
    assert dlg.is_running()
    qtbot.waitUntil(lambda: not dlg.is_running(), timeout=10000)
    assert dlg.last_result is not None and dlg.last_result.stats.ok == 4
    with qtbot.waitSignal(dlg.finished, timeout=2000):
        dlg.close_btn.click()
    assert dlg not in win._dialogs
    assert row_of(win, "Alpha Mod")["Done"] == "4"
    assert row_of(win, "Alpha Mod")["To do"] == "0"
    assert row_of(win, "Beta Mod")["Done"] == "0"

    # --- review one string with the real window
    win.open_review()
    review = win._review
    assert isinstance(review, ReviewWindow) and review.isVisible()
    assert win.central_stack.currentWidget() is win.review_page
    assert win.build_action.isEnabled()                          # actions stay enabled on the review page
    for i in range(review.proxy.rowCount()):
        if "happy alpha" in review.proxy.index(i, COL_SOURCE).data(Qt.ItemDataRole.ToolTipRole):
            review.select_proxy_row(i)
            break
    else:
        raise AssertionError("row not found")
    review.translation_edit.setPlainText("fröhlich alpha")
    with qtbot.waitSignal(review.changed, timeout=2000):
        review.save_btn.click()
    win.packages_nav_btn.click()
    assert win.central_stack.currentWidget() is win.stack
    assert row_of(win, "Alpha Mod")["Reviewed"] == "1"
    assert win.build_action.isEnabled()

    # --- build via Job
    win.start_build()
    assert win.is_busy()
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    box = win._message_box
    assert box is not None and box.windowTitle() == "Deploy finished", box and box.text()
    output = [line for line in box.text().splitlines() if line.startswith("Output: ")]
    assert output and os.path.exists(output[0].removeprefix("Output: "))
    assert not no_boxes
