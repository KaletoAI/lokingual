"""Model tracking in the GUI: review model filter, "Re-translate selected…", Tools menu (backfill,
Re-translate), Deploy wording and the model picker popup. Uses only the isolated fixtures."""
import pytest
from PySide6.QtCore import QItemSelectionModel, QSettings, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMessageBox

import lokingual.gui.main_window as mw
from lokingual.core.llm import ModelInfo
from lokingual.gui.model_picker import INFO_ROLE, SearchableCombo
from lokingual.gui.review_window import COL_MODEL, ReviewWindow
from lokingual.gui.translate_dialog import TranslateDialog

from .conftest_extra import providers  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def isolated_qsettings(tmp_path, monkeypatch):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))


@pytest.fixture
def no_boxes(monkeypatch):
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


def make_window(qtbot, cfg):
    win = mw.MainWindow(cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    return win


def review(qtbot, ws, monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    w = ReviewWindow(ws, None)
    qtbot.addWidget(w)
    return w


def translated(ws):
    """Alpha Mod by fake (fake-model), Beta Mod by other (other-model), one legacy entry."""
    ws.translate("fake", packages=["Alpha Mod"], log=lambda *_: None)
    ws.translate("other", packages=["Beta Mod"], log=lambda *_: None)
    e = ws.memory.get("happy beta")
    e["model"], e["provider"] = "legacy", ""
    ws.memory.save()


# ---------------------------------------------------------------- review window
def test_review_model_filter_with_counts(qtbot, providers, fake_llm, monkeypatch):
    translated(providers)
    w = review(qtbot, providers, monkeypatch)
    items = [(w.model_combo.itemText(i), w.model_combo.itemData(i)) for i in range(w.model_combo.count())]
    assert items == [("All models", None), ("fake-model (4)", "fake-model"), ("other-model (3)", "other-model"),
                     ("(no model recorded) (1)", "")]
    assert w.set_model_filter("other-model") and w.proxy.rowCount() == 3
    assert w.set_model_filter("") and w.proxy.rowCount() == 1
    assert w.current_row()["source"] == "happy beta"
    w.set_model_filter(None)
    assert w.proxy.rowCount() == 8


def test_review_shows_model_provider_and_previous(qtbot, providers, fake_llm, monkeypatch):
    providers.translate("fake", packages=["Alpha Mod"], log=lambda *_: None)
    providers.memory.review("happy alpha", "fröhlich")
    w = review(qtbot, providers, monkeypatch)
    w.set_model_filter("fake-model")
    w.select_proxy_row(0)
    assert "fake-model" in w.model_info_label.text() and "provider: fake" in w.model_info_label.text()
    w.set_model_filter("human")
    assert w.current_row()["source"] == "happy alpha"
    assert "fröhlich" not in w.previous_label.text() and "DE happy alpha" in w.previous_label.text()
    assert w.model.index(w._current, COL_MODEL).data() == "human"


def test_backfilled_rows_are_marked(qtbot, providers, fake_llm, monkeypatch):
    providers.memory.import_pairs({"happy alpha": "alt"})
    providers.cfg["providers"]["fake"]["model"] = "vendor/fake-model"
    assert providers.backfill_count() == 1 and providers.backfill_model() == 1
    w = review(qtbot, providers, monkeypatch)
    w.set_model_filter("vendor/fake-model")
    assert w.proxy.rowCount() == 1
    idx = w.proxy.index(0, COL_MODEL)
    assert idx.data() == "fake-model *"                              # short id, marked as assigned afterwards
    assert "assigned afterwards" in idx.data(Qt.ItemDataRole.ToolTipRole)


def test_retranslate_selected_emits_sources(qtbot, providers, fake_llm, monkeypatch):
    w = review(qtbot, providers, monkeypatch)
    got = []
    w.retranslate_requested.connect(got.append)
    sel = w.table.selectionModel()
    for row in (1, 3):
        sel.select(w.proxy.index(row, 0), QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
    expected = sorted(w.model.row_dict(w.proxy.mapToSource(w.proxy.index(r, 0)).row())["source"] for r in (0, 1, 3))
    assert sorted(w.selected_sources()) == expected                   # row 0 was current/selected already
    w.retranslate_btn.click()
    assert [sorted(x) for x in got] == [expected]
    w.retranslate_shown()
    assert len(got[-1]) == 8


def test_retranslate_asks_about_unsaved_edits(qtbot, providers, monkeypatch):
    w = review(qtbot, providers, monkeypatch)
    w._ask_unsaved = lambda: "cancel"
    got = []
    w.retranslate_requested.connect(got.append)
    w.translation_edit.setPlainText("unsaved")
    w.retranslate_selected()
    assert got == []


def test_review_refused_row_has_no_translation_model(qtbot, providers, fake_llm, monkeypatch):
    """The Model column/filter mean the maker of the current translation; a refusal is a 'Last attempt'."""
    providers.translate("strict", packages=["Beta Mod"], log=lambda *_: None)
    w = review(qtbot, providers, monkeypatch)
    w.show()
    w.status_combo.setCurrentText("Refused")
    assert w.proxy.rowCount() == 4
    w.select_proxy_row(0)
    row = w.current_row()
    assert row["model"] == "" and row["attempt_model"] == "refuser"
    assert w.model.index(w._current, COL_MODEL).data() == ""
    assert w.model_info_label.text() == "–"
    assert w.attempt_label.text() == "refuser · provider: strict (refused)" and w.attempt_label.isVisible()
    assert [w.model_combo.itemText(i) for i in range(w.model_combo.count())] == ["All models"]
    w.status_combo.setCurrentText("All")
    assert [w.status_combo.itemText(i) for i in range(w.status_combo.count())][:5] == [
        "All", "Failed + refused", "Too long", "Glossary", "Open",
    ]


def test_review_window_small_size_keeps_search_usable(qtbot, providers, fake_llm, monkeypatch):
    providers.translate("fake", log=lambda *_: None)
    w = review(qtbot, providers, monkeypatch)
    w.resize(700, 500)
    w.show()
    qtbot.waitExposed(w)
    assert w.search_edit.width() >= 160
    assert w.minimumSizeHint().width() <= 700


# ---------------------------------------------------------------- main window
def test_deploy_wording_everywhere(qtbot, providers):
    win = make_window(qtbot, providers.cfg)
    assert win.build_action.text() == "Deploy" and win.deploy_action is win.build_action
    assert "Build" not in win.build_action.toolTip()
    texts = [a.text() for a in win.findChildren(QAction)]
    assert "Build" not in texts and "Deploy" in texts
    menu = [a.text() for a in win.translation_menu.actions() if not a.isSeparator()]
    assert menu == ["Scan", "Translate…", "Review…", "Deploy", "Export…", "Glossary…"]
    assert [a.text() for a in win.tools_menu.actions()] == ["Assign model to translations without model…",
                                                            "Check fonts…"]
    assert [a.text() for a in win.menuBar().actions()] == ["&File", "&View", "&Translation", "&Tools", "&Help"]
    assert win.settings_action in win.file_menu.actions()
    # one dialog, one name: the menu entry is the toolbar's Translate… action
    assert win.retranslate_action is win.translate_action and win.deploy_menu_action is win.build_action


def test_target_language_visible_in_narrow_window(qtbot, providers):
    win = make_window(qtbot, providers.cfg)
    win.resize(700, 500)
    win.show()
    qtbot.waitExposed(win)
    assert win.language_label.text().startswith("Target:") and win.language_label.isVisible()
    assert win.language_label.parent() is win.statusBar()


def test_deploy_from_tools_menu(qtbot, providers, fake_llm):
    win = make_window(qtbot, providers.cfg)
    providers.translate("fake", log=lambda *_: None)
    win.deploy_menu_action.trigger()
    qtbot.waitUntil(lambda: not win.is_busy() and win._message_box is not None, timeout=10000)
    assert win._message_box.windowTitle() == "Deploy finished"
    assert "Deploy finished" in win.log_view.toPlainText()


def test_retranslate_menu_opens_translate_dialog(qtbot, providers, no_boxes):
    win = make_window(qtbot, providers.cfg)
    win.retranslate_action.trigger()
    dialogs = [d for d in win._dialogs if isinstance(d, TranslateDialog)]
    assert len(dialogs) == 1 and dialogs[0].texts is None
    dialogs[0].close()


def test_backfill_flow(qtbot, providers, no_boxes):
    providers.memory.import_pairs({"happy alpha": "alt", "happy beta": "alt b"})
    providers.memory.review("I feel good about alpha.", "human")
    providers.memory.save()
    win = make_window(qtbot, providers.cfg)
    mem = win.workspace.memory
    assert win.backfill_action.isEnabled()
    win.backfill_action.trigger()
    from lokingual.gui.backfill_dialog import BackfillDialog
    dlg = next(d for d in win._dialogs if isinstance(d, BackfillDialog))
    assert dlg.count == 2 and dlg.assign_btn.text() == "Assign to 2 translations"
    assert dlg.provider() == "fake"                                   # default provider preselected
    dlg.provider_combo.setCurrentIndex(dlg.provider_combo.findData("other"))
    assert mem.get("happy alpha")["model"] == "legacy"   # nothing before the click
    dlg.assign_btn.click()
    e = mem.get("happy alpha")
    assert (e["model"], e["provider"], e["backfilled"]) == ("other-model", "other", True)
    assert mem.get("I feel good about alpha.")["model"] == "human"
    assert "2 translation(s)" in win.log_view.toPlainText()
    from lokingual.core.memory import TranslationMemory
    assert TranslationMemory(providers.memory.path, "de").get("happy beta")["model"] == "other-model"  # saved


def test_backfill_nothing_to_do(qtbot, providers):
    win = make_window(qtbot, providers.cfg)
    win.open_backfill()
    assert win._message_box is not None and "already have" in win._message_box.text()


def test_backfill_cancel_changes_nothing(qtbot, providers, no_boxes):
    providers.memory.import_pairs({"happy alpha": "alt"})
    providers.memory.save()
    win = make_window(qtbot, providers.cfg)
    win.open_backfill()
    from lokingual.gui.backfill_dialog import BackfillDialog
    dlg = next(d for d in win._dialogs if isinstance(d, BackfillDialog))
    dlg.reject()
    assert win.workspace.memory.get("happy alpha")["model"] == "legacy"


def test_review_retranslate_opens_limited_modal_dialog(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    providers.translate("fake", log=lambda *_: None)
    win = make_window(qtbot, providers.cfg)
    win.open_review()
    rv = win._review
    monkeypatch.setattr(rv, "_ask_unsaved", lambda: "discard")
    rv.retranslate_selected()
    dlg = next(d for d in win._dialogs if isinstance(d, TranslateDialog))
    source = rv.current_row()["source"]
    assert dlg.texts == {source} and dlg.windowModality() == Qt.WindowModality.ApplicationModal
    assert "1 string," in dlg.header.text()
    dlg.set_provider("other")
    with qtbot.waitSignal(dlg.translated, timeout=10000):
        dlg.start()
    assert win.workspace.memory.get(source)["model"] == "other-model"
    assert "other-model" in rv.model_info_label.text()               # review rows refreshed after the run
    assert any(rv.model_combo.itemData(i) == "other-model" for i in range(rv.model_combo.count()))
    dlg.close()
    win.show_packages()


# ---------------------------------------------------------------- model picker popup
def _long_infos(n=40):
    infos = [ModelInfo(f"vendor/family-{i}/model-name-{i:03d}", 0.1 * i, 0.2 * i, 1000 * (i + 1)) for i in range(n)]
    infos.append(ModelInfo("openrouter/some-very-long-provider-prefix/a-model-with-an-extremely-long-identifier:free",
                           0.0, 0.0, 32768))
    return infos


def test_picker_popup_is_wide_enough_and_has_tooltips(qtbot):
    combo = SearchableCombo()
    qtbot.addWidget(combo)
    combo.resize(200, 30)
    combo.show()
    combo.set_model_infos(_long_infos())
    fm = combo.view().fontMetrics()
    longest = "openrouter/some-very-long-provider-prefix/a-model-with-an-extremely-long-identifier:free"
    assert combo.content_width() > fm.horizontalAdvance(longest)
    screen_w = combo.screen().availableGeometry().width()
    assert combo.popup_width() == min(combo.content_width(), screen_w - 32) and combo.popup_width() >= combo.width()
    for view in (combo.view(), combo.completer().popup()):
        assert view.hasMouseTracking() and view.textElideMode() == Qt.TextElideMode.ElideMiddle
    last = combo.count() - 1
    tip = combo.itemData(last, Qt.ItemDataRole.ToolTipRole)
    assert longest in tip and "Input: $0.00" in tip and "32,768" in tip
    assert combo.itemData(1, INFO_ROLE) == "In $0.10 / Out $0.20"
    combo.lineEdit().setText("model-name")
    c = combo.completer()
    c.setCompletionPrefix("model-name")
    c.complete()
    qtbot.waitUntil(lambda: c.popup().isVisible(), timeout=2000)
    assert c.popup().width() >= combo.popup_width() - 1
    proxy_tip = c.completionModel().index(0, 0).data(Qt.ItemDataRole.ToolTipRole)
    assert proxy_tip.startswith("vendor/family-0/model-name-000")       # tooltips reach the search popup
    c.popup().hide()
    combo.showPopup()
    qtbot.waitUntil(lambda: combo.view().isVisible(), timeout=2000)
    assert combo.view().width() >= combo.popup_width() - 4
    combo.hidePopup()


def test_picker_width_capped_by_screen(qtbot):
    combo = SearchableCombo()
    qtbot.addWidget(combo)
    combo.set_models(["x" * 2000])
    screen_w = combo.screen().availableGeometry().width()
    assert combo.popup_width() <= screen_w


def test_startup_notes_for_migration_and_missing_keys(qtbot, providers, monkeypatch):
    providers.cfg.migrated = ["fake · m2"]
    providers.cfg["keys_to_reenter"] = ["other", "strict"]
    from lokingual.core import secrets
    secrets.delete_key("other")
    win = make_window(qtbot, providers.cfg)
    log = win.log_view.toPlainText()
    assert "one model each" in log and "fake · m2" in log
    assert "API key missing for: other –" in log and "strict" not in log.split("API key missing for:")[1]
