"""Tests for the GUI visual design review fixes."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QRect, QSettings, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QDoubleSpinBox,
    QSpinBox,
    QStyle,
    QStyleOptionComboBox,
    QToolBar,
)

import lokingual.gui.main_window as mw
from lokingual.core.workspace import PackageStatus
from lokingual.gui.backfill_dialog import BackfillDialog
from lokingual.gui.export_dialog import COL_DONE, ExportDialog
from lokingual.gui.font_dialog import FontDialog
from lokingual.gui.glossary_dialog import GlossaryDialog, TermTable
from lokingual.gui.main_window import WELCOME_STEPS, MainWindow, PackageModel
from lokingual.gui.new_game_dialog import NewGameDialog
from lokingual.gui.replace_dialog import ReplaceDialog
from lokingual.gui.review_window import (
    ATTENTION,
    COL_DST_CHARS,
    COL_SRC_CHARS,
    COL_STATUS,
    COLUMNS,
    ReviewWindow,
)
from lokingual.gui.settings_dialog import ProbeResultDialog, SettingsDialog
from lokingual.gui.theme import DARK, LIGHT, _build_qss, apply_theme, contrast_ratio, status_colors
from lokingual.gui.util import ElidedCombo
from lokingual.plugins import load_plugins
from tests.gui.conftest_extra import providers  # noqa: F401 (fixture)
from tests.gui.test_export_dialog import ws as export_ws  # noqa: F401 (fixture)
from tests.gui.test_font_dialog import FakeWs
from tests.gui.test_reasoning_batches_gui import fake_result


@pytest.fixture(autouse=True)
def _isolated_state_and_theme(tmp_path, monkeypatch, qapp):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))
    yield
    apply_theme(qapp, "system")


def _has_color_in_rect(img: QImage, rect: QRect, target: QColor, tol: int = 16) -> bool:
    x0 = max(0, rect.left())
    x1 = min(img.width(), rect.left() + rect.width())
    y0 = max(0, rect.top())
    y1 = min(img.height(), rect.top() + rect.height())
    for y in range(y0, y1):
        for x in range(x0, x1):
            c = img.pixelColor(x, y)
            if (
                abs(c.red() - target.red()) <= tol
                and abs(c.green() - target.green()) <= tol
                and abs(c.blue() - target.blue()) <= tol
            ):
                return True
    return False


# ------------------------------------------------------------------ 1. SpinBox / ComboBox chevrons
@pytest.mark.parametrize("mode, tokens", [("light", LIGHT), ("dark", DARK)])
def test_chevrons_rendered_in_spinbox_doublespinbox_combobox_and_table_cell(qtbot, qapp, cfg, mode, tokens):
    apply_theme(qapp, mode)
    chevron_c = QColor(tokens.muted)

    spin = QSpinBox()
    spin.setRange(0, 1000)
    spin.setValue(42)
    dspin = QDoubleSpinBox()
    dspin.setRange(0.0, 10.0)
    dspin.setValue(0.75)
    combo = QComboBox()
    combo.addItems(["First choice", "Second choice"])

    for w in (spin, dspin, combo):
        qtbot.addWidget(w)
        w.resize(140, 28)
        w.show()
        qtbot.waitExposed(w)

    for w in (spin, dspin):
        img = w.grab().toImage()
        mid_y = img.height() // 2
        up_rect = QRect(img.width() - 18, 1, 17, mid_y - 1)
        down_rect = QRect(img.width() - 18, mid_y, 17, img.height() - mid_y - 1)
        assert _has_color_in_rect(img, up_rect, chevron_c), f"{mode} {type(w).__name__} missing up chevron"
        assert _has_color_in_rect(img, down_rect, chevron_c), f"{mode} {type(w).__name__} missing down chevron"
        assert w.lineEdit().geometry().right() < w.width() - 18

    combo_img = combo.grab().toImage()
    drop_rect = QRect(combo_img.width() - 20, 1, 19, combo_img.height() - 2)
    assert _has_color_in_rect(combo_img, drop_rect, chevron_c), f"{mode} QComboBox missing down chevron"
    opt = QStyleOptionComboBox()
    combo.initStyleOption(opt)
    field = combo.style().subControlRect(
        QStyle.ComplexControl.CC_ComboBox, opt, QStyle.SubControl.SC_ComboBoxEditField, combo
    )
    assert field.right() <= combo.width() - 20

    # QSpinBox used as a cell widget in GeneralTab.tiers_table
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    dlg.tabs.setCurrentWidget(dlg.general_tab)
    dlg.show()
    qtbot.waitExposed(dlg)
    cell_spin = dlg.general_tab.tiers_table.cellWidget(0, 0)
    assert isinstance(cell_spin, QSpinBox)
    cell_img = cell_spin.grab().toImage()
    mid_cell = cell_img.height() // 2
    assert _has_color_in_rect(cell_img, QRect(cell_img.width() - 18, 1, 17, mid_cell - 1), chevron_c)
    assert _has_color_in_rect(
        cell_img, QRect(cell_img.width() - 18, mid_cell, 17, cell_img.height() - mid_cell - 1), chevron_c
    )


# ------------------------------------------------------------------ 2. Contrast & tokens
@pytest.mark.parametrize("mode, tokens", [("light", LIGHT), ("dark", DARK)])
def test_accent_and_accent_fill_wcag_contrast(mode, tokens):
    assert LIGHT.accent_fill == "#2563eb" and LIGHT.accent_fill_hover == "#1d4ed8"
    assert DARK.accent_fill == "#2563eb" and DARK.accent_fill_hover == "#1d4ed8"
    assert DARK.accent == "#60a5fa" and DARK.accent_hover == "#93c5fd"

    for fill in (tokens.accent_fill, tokens.accent_fill_hover):
        ratio = contrast_ratio(tokens.accent_fg, fill)
        assert ratio >= 4.5, f"{mode} accent_fg on {fill}: {ratio:.2f} < 4.5"

    for bg in (tokens.window, tokens.surface, tokens.surface_alt):
        ratio = contrast_ratio(tokens.accent, bg)
        assert ratio >= 4.5, f"{mode} accent on {bg}: {ratio:.2f} < 4.5"


# ------------------------------------------------------------------ 3 & 4. QSS chrome, sort indicator & header alignment
@pytest.mark.parametrize("mode, tokens", [("light", LIGHT), ("dark", DARK)])
def test_qss_chrome_sort_indicator_and_review_table_colours(qtbot, qapp, workspace, mode, tokens, monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    apply_theme(qapp, mode)
    qss = _build_qss(tokens)
    assert "QScrollBar" not in qss

    workspace.memory.set("happy alpha", "fröhlich", "translated", "m1", "fake")
    workspace.memory.save()

    rev = ReviewWindow(workspace, None)
    qtbot.addWidget(rev)
    rev.resize(900, 600)
    rev.show()
    qtbot.waitExposed(rev)

    # Sort indicator must render visibly in QHeaderView::section
    hdr = rev.table.horizontalHeader()
    hdr.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
    unsorted_img = hdr.grab().toImage()
    rev.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
    sorted_img = hdr.grab().toImage()
    sec_w = hdr.sectionSize(0)
    diff_pixels = sum(
        1
        for y in range(sorted_img.height())
        for x in range(min(sec_w, sorted_img.width()))
        if sorted_img.pixelColor(x, y) != unsorted_img.pixelColor(x, y)
    )
    assert diff_pixels > 0, f"{mode} sort indicator not visible on QHeaderView::section"

    # Unselected status cell keeps status background; selected row gets accent_fill highlight
    translated_proxy_row = next(
        i for i in range(rev.proxy.rowCount()) if rev.proxy.index(i, COL_STATUS).data() == "translated"
    )
    other_row = next(i for i in range(rev.proxy.rowCount()) if i != translated_proxy_row)
    rev.select_proxy_row(other_row)
    vp_img = rev.table.viewport().grab().toImage()
    status_rect = rev.table.visualRect(rev.proxy.index(translated_proxy_row, COL_STATUS))
    expected_status_bg, _ = status_colors("translated", scheme=mode)
    assert _has_color_in_rect(vp_img, status_rect, expected_status_bg, tol=10)

    rev.select_proxy_row(translated_proxy_row)
    vp_sel_img = rev.table.viewport().grab().toImage()
    src_rect = rev.table.visualRect(rev.proxy.index(translated_proxy_row, 1))
    assert _has_color_in_rect(vp_sel_img, src_rect, QColor(tokens.accent_fill), tol=12)


def test_header_alignments_across_tables(qtbot, workspace, export_ws, tmp_path):  # noqa: F811
    left_vc = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    right_vc = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    pkg_model = PackageModel()
    pkg_model.set_rows(
        [PackageStatus("a", "Alpha", 4, 2, 1, 1, 0, 0, 0, 100)],
        {"in": 1.0, "out": 2.0},
    )
    assert pkg_model.headerData(0, Qt.Orientation.Horizontal, Qt.ItemDataRole.TextAlignmentRole) == left_vc
    for c in range(1, pkg_model.columnCount()):
        assert pkg_model.headerData(c, Qt.Orientation.Horizontal, Qt.ItemDataRole.TextAlignmentRole) == right_vc

    rev = ReviewWindow(workspace, None)
    qtbot.addWidget(rev)
    for c in range(len(COLUMNS)):
        expected = right_vc if c in (COL_SRC_CHARS, COL_DST_CHARS) else left_vc
        assert rev.model.headerData(c, Qt.Orientation.Horizontal, Qt.ItemDataRole.TextAlignmentRole) == expected

    exp = ExportDialog(export_ws, ["alpha"])
    qtbot.addWidget(exp)
    for c in range(exp.table.columnCount()):
        expected = right_vc if c == COL_DONE else left_vc
        assert int(exp.table.horizontalHeaderItem(c).textAlignment()) == expected

    term_table = TermTable([])
    qtbot.addWidget(term_table)
    assert int(term_table.horizontalHeader().defaultAlignment()) == left_vc

    rep = ReplaceDialog([], [])
    qtbot.addWidget(rep)
    assert int(rep.preview.horizontalHeader().defaultAlignment()) == left_vc

    probe = ProbeResultDialog(fake_result())
    qtbot.addWidget(probe)
    assert int(probe.table.horizontalHeader().defaultAlignment()) == left_vc

    font_dlg = FontDialog(FakeWs(tmp_path))
    qtbot.addWidget(font_dlg)
    qtbot.waitUntil(lambda: font_dlg._job is None, timeout=5000)
    assert int(font_dlg.table.horizontalHeader().defaultAlignment()) == left_vc


# ------------------------------------------------------------------ 5. PackageModel ForegroundRole
def test_package_model_foreground_role_and_theme_switch(qapp):
    model = PackageModel()
    rows = [
        PackageStatus("z", "ZeroPkg", total=5, todo=0, done=0, reviewed=0, refused=0, failed=0, stale=0, tokens=0),
        PackageStatus("p", "PosPkg", total=10, todo=2, done=3, reviewed=1, refused=1, failed=2, stale=3, tokens=80),
    ]
    model.set_rows(rows, {"in": 1.0, "out": 2.0})
    cols = model.columns()

    for mode, tokens in (("light", LIGHT), ("dark", DARK)):
        apply_theme(qapp, mode)
        # Name column never has ForegroundRole or BackgroundRole
        for r in (0, 1):
            assert model.index(r, 0).data(Qt.ItemDataRole.ForegroundRole) is None
            for c in range(len(cols)):
                assert model.index(r, c).data(Qt.ItemDataRole.BackgroundRole) is None

        # Row 0: all numeric columns are 0 -> muted
        for c in range(1, len(cols)):
            brush = model.index(0, c).data(Qt.ItemDataRole.ForegroundRole)
            assert brush is not None and brush.color().name() == tokens.muted, (mode, cols[c])

        # Row 1: > 0 counts -> status foreground for Refused/Failed/Stale, None for others
        for c in range(1, len(cols)):
            name = cols[c]
            brush = model.index(1, c).data(Qt.ItemDataRole.ForegroundRole)
            if name in ("Refused", "Failed", "Stale"):
                expected_fg = status_colors(name.lower(), scheme=mode)[1].name()
                assert brush is not None and brush.color().name() == expected_fg, (mode, name)
            else:
                assert brush is None, (mode, name)


# ------------------------------------------------------------------ 6 & 7. Settings General layout & button widths
def test_settings_general_rows_at_top_and_max_widths(qtbot, qapp, cfg):
    apply_theme(qapp, "light")
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    dlg.resize(900, 600)
    dlg.tabs.setCurrentWidget(dlg.general_tab)
    dlg.show()
    qtbot.waitExposed(dlg)

    gen = dlg.general_tab
    for w in (gen.lang_combo, gen.batch_spin, gen.tiers_table, gen.theme_combo):
        assert w.maximumWidth() == 460
        assert w.width() <= 460

    # Rows are kept compactly at the top with stretch space below Appearance
    assert gen.theme_combo.geometry().bottom() < gen.height() * 0.75
    gap_lang_batch = gen.batch_spin.geometry().top() - gen.lang_combo.geometry().bottom()
    assert 0 <= gap_lang_batch <= 24


def test_settings_apply_provider_and_remove_game_natural_button_widths(qtbot, qapp, providers):  # noqa: F811
    apply_theme(qapp, "light")
    dlg = SettingsDialog(providers.cfg)
    qtbot.addWidget(dlg)
    dlg.resize(900, 600)
    dlg.show()
    qtbot.waitExposed(dlg)

    ptab = dlg.providers_tab
    assert ptab.apply_btn.width() == ptab.apply_btn.sizeHint().width()
    assert ptab.apply_btn.width() < ptab.name_edit.width() // 2
    assert ptab.apply_btn.geometry().left() == ptab.name_edit.geometry().left()

    dlg.tabs.setCurrentWidget(dlg.games_tab)
    qtbot.wait(20)
    gtab = dlg.games_tab
    rem = gtab.remove_buttons["rimworld"]
    box = gtab.boxes["rimworld"]
    assert rem.width() == rem.sizeHint().width()
    assert rem.width() < box.width() // 3
    path_left = gtab.path_edits["rimworld"].mapTo(box, gtab.path_edits["rimworld"].rect().topLeft()).x()
    assert abs(rem.geometry().left() - path_left) <= 2


# ------------------------------------------------------------------ 8. Review filter combos at 1280 px & 700 px
@pytest.mark.parametrize("mode", ["light", "dark"])
def test_review_filter_combos_full_text_at_1280_and_fit_700(qtbot, qapp, providers, fake_llm, monkeypatch, mode):  # noqa: F811
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    apply_theme(qapp, mode)
    long_model = "openrouter/organization/extremely-long-model-identifier-for-filter-cap-check"
    providers.cfg["providers"]["fake"]["model"] = long_model
    providers.translate("fake", log=lambda *_: None)

    w = ReviewWindow(providers, None)
    qtbot.addWidget(w)
    for combo in (w.status_combo, w.model_combo, w.package_combo):
        assert isinstance(combo, ElidedCombo)
        assert combo.maximumWidth() == 260

    w.status_combo.setCurrentIndex(w.status_combo.findData(ATTENTION))
    assert w.status_combo.currentText() == "Failed + refused"

    w.resize(1280, 750)
    w.show()
    qtbot.waitExposed(w)

    opt = QStyleOptionComboBox()
    w.status_combo.initStyleOption(opt)
    field = w.status_combo.style().subControlRect(
        QStyle.ComplexControl.CC_ComboBox, opt, QStyle.SubControl.SC_ComboBoxEditField, w.status_combo
    )
    shown_status = w.status_combo.fontMetrics().elidedText(
        w.status_combo.currentText(), Qt.TextElideMode.ElideMiddle, max(0, field.width() - 4)
    )
    assert shown_status == "Failed + refused"
    assert w.model_combo.width() == 260

    # Shrinks cleanly at 700 px and elides long model text with "…"
    w.resize(700, 500)
    qtbot.wait(20)
    assert w.minimumSizeHint().width() <= 700
    assert w.search_edit.width() >= 160
    w.model_combo.setCurrentIndex(1)
    opt_m = QStyleOptionComboBox()
    w.model_combo.initStyleOption(opt_m)
    field_m = w.model_combo.style().subControlRect(
        QStyle.ComplexControl.CC_ComboBox, opt_m, QStyle.SubControl.SC_ComboBoxEditField, w.model_combo
    )
    elided_model = w.model_combo.fontMetrics().elidedText(
        w.model_combo.currentText(), Qt.TextElideMode.ElideMiddle, max(0, field_m.width() - 4)
    )
    assert "…" in elided_model

    # Also shows full text when embedded in MainWindow at 1280 px
    win = MainWindow(providers.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    win.resize(1280, 760)
    win.show()
    qtbot.waitExposed(win)
    win.open_review()
    rev = win._review
    assert isinstance(rev, ReviewWindow)
    rev.status_combo.setCurrentIndex(rev.status_combo.findData(ATTENTION))
    qtbot.wait(20)
    opt_emb = QStyleOptionComboBox()
    rev.status_combo.initStyleOption(opt_emb)
    field_emb = rev.status_combo.style().subControlRect(
        QStyle.ComplexControl.CC_ComboBox, opt_emb, QStyle.SubControl.SC_ComboBoxEditField, rev.status_combo
    )
    shown_emb = rev.status_combo.fontMetrics().elidedText(
        rev.status_combo.currentText(), Qt.TextElideMode.ElideMiddle, max(0, field_emb.width() - 4)
    )
    assert shown_emb == "Failed + refused"


# ------------------------------------------------------------------ 9, 10, 11, 12. Toolbar, Export details, Primary roles, Welcome
def _first_ink_y(img: QImage, rect: QRect, bg: QColor) -> int:
    for y in range(max(0, rect.top()), min(img.height(), rect.top() + rect.height())):
        for x in range(max(0, rect.left()), min(img.width(), rect.left() + min(rect.width(), 80))):
            c = img.pixelColor(x, y)
            if abs(c.red() - bg.red()) + abs(c.green() - bg.green()) + abs(c.blue() - bg.blue()) > 40:
                return y
    return -1


def test_toolbar_checkbox_gap_and_export_details_alignment(qtbot, qapp, providers, export_ws):  # noqa: F811
    apply_theme(qapp, "light")
    win = MainWindow(providers.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    win.resize(1000, 600)
    win.show()
    qtbot.waitExposed(win)

    bar = win.findChild(QToolBar, "main_toolbar")
    translate_btn = bar.widgetForAction(win.translate_action)
    # Visual text end of checkbox (geometry minus 8 px right margin) has >= 8 px gap to Translate button
    text_right = win.only_active.geometry().right() - 8
    assert translate_btn.geometry().left() - text_right >= 8

    win.resize(700, 500)
    qtbot.waitUntil(lambda: bar.widgetForAction(win.settings_action).isVisible())

    exp = ExportDialog(export_ws, ["zoo"])
    qtbot.addWidget(exp)
    exp._hints["zoo"] = {
        "author": "Someone",
        "url": "https://example.com",
        "license_files": ["LICENSE"],
        "license_lines": [],
    }
    exp.show()
    qtbot.waitExposed(exp)
    exp.table.setCurrentCell(exp._row_of("zoo"), 0)
    exp._show_details()
    qtbot.wait(20)
    details_box = exp.split.widget(1)
    details_img = details_box.grab().toImage()
    bg_c = QColor(LIGHT.window)
    grid = details_box.layout()
    for row, val_w in ((0, exp.author_label), (1, exp.link_label), (2, exp.license_scroll)):
        lbl_w = grid.itemAtPosition(row, 0).widget()
        assert abs(lbl_w.geometry().top() - val_w.geometry().top()) <= 1, row
        lbl_y = _first_ink_y(details_img, lbl_w.geometry(), bg_c)
        val_y = _first_ink_y(details_img, val_w.geometry(), bg_c)
        assert lbl_y > 0 and val_y > 0, (row, lbl_y, val_y)
        assert abs(lbl_y - val_y) <= 1, (row, lbl_y, val_y)


def test_primary_roles_and_welcome_steps_text(qtbot, workspace):
    g_dlg = GlossaryDialog(workspace)
    qtbot.addWidget(g_dlg)
    save_btn = g_dlg.buttons.button(QDialogButtonBox.StandardButton.Save)
    assert save_btn.property("role") == "primary"

    r_dlg = ReplaceDialog([], [])
    qtbot.addWidget(r_dlg)
    assert r_dlg.apply_btn.property("role") == "primary"

    b_dlg = BackfillDialog(workspace, 3)
    qtbot.addWidget(b_dlg)
    assert b_dlg.assign_btn.property("role") == "primary"

    n_dlg = NewGameDialog(workspace.cfg, load_plugins())
    qtbot.addWidget(n_dlg)
    assert n_dlg.ok_button.property("role") == "primary"

    assert WELCOME_STEPS.startswith(
        "1. Add a game: Game → New … (installed games such as RimWorld are found automatically; "
        "for engines such as RPG Maker, Ren'Py, Unity or Godot choose the game folder)."
    )
