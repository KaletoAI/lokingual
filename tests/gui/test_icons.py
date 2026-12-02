"""Tests for offline SVG icons, shared widgets, EmptyState, shortcuts and log dock toggle."""
from __future__ import annotations

import sys

import pytest
from PySide6.QtCore import QSettings, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import QToolBar

import lokingual.gui.main_window as mw
import lokingual.gui.review_window as rw
from lokingual.core.memory import TranslationMemory
from lokingual.gui.export_dialog import ExportDialog
from lokingual.gui.icons import ICON_NAMES, icon
from lokingual.gui.review_window import ReviewWindow
from lokingual.gui.theme import (
    DARK,
    LIGHT,
    SPACE_LG,
    SPACE_MD,
    SPACE_SM,
    SPACE_XS,
    apply_theme,
)
from lokingual.gui.translate_dialog import TranslateDialog
from lokingual.gui.widgets import BannerLabel, CompactEdit, ElidedLabel, EmptyState, WaitDialog
from tests.gui.test_export_dialog import ws as export_ws  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def _isolated_state_and_theme(tmp_path, monkeypatch, qapp):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))
    yield
    apply_theme(qapp, "system")


def _opaque_pixel(pm) -> QColor:
    img = pm.toImage()
    best = QColor(0, 0, 0, 0)
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            if c.alpha() > best.alpha():
                best = c
                if best.alpha() == 255:
                    return best
    return best


def _rgb_close(c1: QColor, c2: QColor, tol: int = 3) -> bool:
    return (
        abs(c1.red() - c2.red()) <= tol
        and abs(c1.green() - c2.green()) <= tol
        and abs(c1.blue() - c2.blue()) <= tol
    )


def test_spacing_tokens_exported():
    assert (SPACE_XS, SPACE_SM, SPACE_MD, SPACE_LG) == (4, 8, 12, 16)


def test_required_icon_names_present():
    expected = {
        "scan", "translate", "review", "deploy", "export", "settings",
        "cancel", "stop", "log", "search", "warning", "error",
        "success", "info", "folder", "package", "empty",
    }
    assert expected.issubset(set(ICON_NAMES))


@pytest.mark.parametrize("name", ICON_NAMES)
@pytest.mark.parametrize("px", [16, 32])
@pytest.mark.parametrize("dpr", [1.0, 2.0])
def test_every_icon_renders_non_empty_pixmap(qapp, name, px, dpr):
    apply_theme(qapp, "light")
    ic = icon(name)
    assert not ic.isNull()
    pm = ic.pixmap(QSize(px, px), dpr)
    assert not pm.isNull()
    assert pm.width() == int(px * dpr) and pm.height() == int(px * dpr)
    assert pm.devicePixelRatio() == pytest.approx(dpr)
    sample = _opaque_pixel(pm)
    assert sample.alpha() > 0


def test_icon_colour_switches_with_theme_and_roles(qapp):
    # Create icons once before switching themes – engine resolves colours at paint time
    ic_normal = icon("scan")
    ic_primary = icon("translate", "primary")
    ic_warn = icon("warning", "warning")
    ic_err = icon("error", "error")
    ic_ok = icon("success", "success")
    cloned = QIcon(ic_normal)

    apply_theme(qapp, "light")
    c_light = _opaque_pixel(ic_normal.pixmap(QSize(32, 32), 1.0))
    assert c_light.alpha() > 200 and _rgb_close(c_light, QColor(LIGHT.text))
    assert _rgb_close(_opaque_pixel(cloned.pixmap(QSize(32, 32), 1.0)), QColor(LIGHT.text))
    assert _rgb_close(_opaque_pixel(ic_primary.pixmap(QSize(32, 32), 1.0)), QColor(LIGHT.accent_fg))
    assert _rgb_close(_opaque_pixel(ic_warn.pixmap(QSize(32, 32), 1.0)), QColor(LIGHT.warning))
    assert _rgb_close(_opaque_pixel(ic_err.pixmap(QSize(32, 32), 1.0)), QColor(LIGHT.error))
    assert _rgb_close(_opaque_pixel(ic_ok.pixmap(QSize(32, 32), 1.0)), QColor(LIGHT.success))

    apply_theme(qapp, "dark")
    c_dark = _opaque_pixel(ic_normal.pixmap(QSize(32, 32), 1.0))
    assert c_dark.alpha() > 200 and _rgb_close(c_dark, QColor(DARK.text))
    assert c_dark.rgb() != c_light.rgb()
    assert _rgb_close(_opaque_pixel(cloned.pixmap(QSize(32, 32), 1.0)), QColor(DARK.text))
    assert _rgb_close(_opaque_pixel(ic_warn.pixmap(QSize(32, 32), 1.0)), QColor(DARK.warning))
    assert _rgb_close(_opaque_pixel(ic_err.pixmap(QSize(32, 32), 1.0)), QColor(DARK.error))
    assert _rgb_close(_opaque_pixel(ic_ok.pixmap(QSize(32, 32), 1.0)), QColor(DARK.success))


@pytest.mark.parametrize("scheme, tokens", [("light", LIGHT), ("dark", DARK)])
def test_disabled_mode_pixmap_uses_muted(qapp, scheme, tokens):
    apply_theme(qapp, scheme)
    for ic in (icon("scan"), icon("translate", "primary")):
        normal_c = _opaque_pixel(ic.pixmap(QSize(32, 32), 1.0, QIcon.Mode.Normal))
        disabled_c = _opaque_pixel(ic.pixmap(QSize(32, 32), 1.0, QIcon.Mode.Disabled))
        assert disabled_c.alpha() > 200
        assert _rgb_close(disabled_c, QColor(tokens.muted))
        assert disabled_c.rgb() != normal_c.rgb()


def test_unknown_icon_raises_and_missing_qtsvg_falls_back(monkeypatch):
    with pytest.raises(ValueError):
        icon("not-an-icon")

    monkeypatch.setitem(sys.modules, "PySide6.QtSvg", None)
    fallback = icon("scan")
    assert isinstance(fallback, QIcon) and fallback.isNull()
    with pytest.raises(ValueError):
        icon("still-unknown")


def test_shared_widgets_reexports_and_empty_state(qtbot, qapp):
    assert mw.WaitDialog is WaitDialog
    assert mw.ElidedLabel is ElidedLabel
    assert rw.CompactEdit is CompactEdit

    apply_theme(qapp, "light")
    clicked = []
    state = EmptyState("empty", "<b>No scan</b>", "<i>Hint text</i>", "Scan now", lambda: clicked.append(1))
    qtbot.addWidget(state)
    assert state.icon_widget.size() == QSize(40, 40)
    assert state.headline_label.textFormat() == Qt.TextFormat.PlainText
    assert state.headline_label.font().bold()
    assert state.headline_label.text() == "<b>No scan</b>"
    assert state.hint_label.textFormat() == Qt.TextFormat.PlainText
    assert state.hint_label.wordWrap()
    assert state.hint_label.property("role") == "muted"
    assert state.hint_label.text() == "<i>Hint text</i>"
    assert state.button is not None
    assert state.property("button") is state.button
    assert state.button.property("role") == "primary"
    state.button.click()
    assert clicked == [1]

    state.set_text("Updated headline", "")
    assert state.headline_label.text() == "Updated headline"
    assert state.hint_label.isHidden()

    loading = EmptyState("scan", headline="Reading the scan…")
    qtbot.addWidget(loading)
    assert loading.button is None and loading.property("button") is None
    assert loading.headline_label.text() == "Reading the scan…"

    banner = BannerLabel("Warning message", role="banner-warning")
    qtbot.addWidget(banner)
    banner.resize(300, 40)
    banner.grab()
    assert banner.property("role") == "banner-warning" and banner.text() == "Warning message"


def test_main_window_pages_icons_shortcuts_and_log_toggle(qtbot, workspace, export_ws):  # noqa: F811
    win = mw.MainWindow(workspace.cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    win.show()
    qtbot.waitExposed(win)

    assert isinstance(win.error_page, EmptyState) and win.error_page.button.text() == "Open Settings…"
    assert isinstance(win.empty_page, EmptyState) and win.empty_page.button.text() == "Scan now"
    assert isinstance(win.loading_page, EmptyState) and win.loading_page.button is None
    assert win.loading_page.headline_label.text() == "Reading the scan…"

    bar = win.findChild(QToolBar, "main_toolbar")
    assert bar.iconSize() == QSize(16, 16)
    assert bar.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonTextBesideIcon
    win.resize(1000, 600)
    qtbot.wait(20)
    win.resize(700, 500)
    qtbot.waitUntil(lambda: bar.widgetForAction(win.settings_action).isVisible())

    pref_std = QKeySequence(QKeySequence.StandardKey.Preferences)
    expected_settings_seq = pref_std if not pref_std.isEmpty() else QKeySequence("Ctrl+,")

    expected = [
        (win.scan_action, QKeySequence("F5")),
        (win.translate_action, QKeySequence("Ctrl+T")),
        (win.review_action, QKeySequence("Ctrl+R")),
        (win.build_action, QKeySequence("Ctrl+D")),
        (win.export_action, QKeySequence("Ctrl+E")),
        (win.settings_action, expected_settings_seq),
        (win.log_action, QKeySequence("Ctrl+L")),
    ]
    for action, seq in expected:
        assert action.shortcut() == seq, (action.text(), action.shortcut().toString(), seq.toString())
        label = seq.toString(QKeySequence.SequenceFormat.NativeText) or seq.toString()
        assert label in action.toolTip()

    for action in (win.scan_action, win.translate_action, win.review_action,
                   win.build_action, win.export_action, win.settings_action):
        assert not action.icon().isNull()
    assert not win.cancel_button.icon().isNull()

    tdlg = TranslateDialog(workspace, None)
    qtbot.addWidget(tdlg)
    assert not tdlg.start_btn.icon().isNull() and not tdlg.stop_btn.icon().isNull()

    edlg = ExportDialog(export_ws, ["alpha"])
    qtbot.addWidget(edlg)
    assert not edlg.export_btn.icon().isNull() and not edlg.cancel_btn.icon().isNull()

    # View > Show log toggle shows and hides the log dock
    assert win.log_action in win.view_menu.actions()
    assert win.log_action.isCheckable() and win.log_action.text() == "Show log"
    assert win.log_dock.isHidden() and not win.log_action.isChecked()
    win.log_action.trigger()
    assert not win.log_dock.isHidden() and win.log_action.isChecked()
    win.log_action.trigger()
    assert win.log_dock.isHidden() and not win.log_action.isChecked()


def test_review_window_shortcuts_save_navigation_search_and_suggestion(qtbot, workspace, monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    monkeypatch.setattr(ReviewWindow, "_confirm_placeholders", lambda self, *_a: True)
    workspace.memory.set("happy alpha", "kaputt", "failed", "m1", "fake")
    workspace.memory.save()

    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    w.status_combo.setCurrentIndex(0)  # All
    w.show()
    qtbot.waitExposed(w)

    assert not w.save_btn.icon().isNull()
    assert w.focus_search_action.shortcut() == QKeySequence("Ctrl+F")
    assert w.save_action.shortcut() == QKeySequence("Ctrl+S")
    assert w.next_action.shortcut() == QKeySequence("Alt+Down")
    assert w.prev_action.shortcut() == QKeySequence("Alt+Up")
    assert w.use_suggestion_action.shortcut() == QKeySequence("Ctrl+U")
    assert "Ctrl+F" in w.search_edit.toolTip()
    assert "Ctrl+S" in w.save_btn.toolTip()
    assert "Alt+Down" in w.next_btn.toolTip() and "Alt+Up" in w.next_btn.toolTip()
    assert "Ctrl+U" in w.use_suggestion_btn.toolTip()

    # Check no duplicate shortcuts exist across actions and QShortcuts
    seen = [a.shortcut().toString() for a in w.actions() if not a.shortcut().isEmpty()]
    seen.extend(s.key().toString() for s in w.findChildren(QShortcut) if not s.key().isEmpty())
    assert len(seen) == len(set(seen))

    # Ctrl+F focuses search
    w.translation_edit.setFocus()
    assert w.focusWidget() is w.translation_edit
    qtbot.keyClick(w.translation_edit, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert w.focusWidget() is w.search_edit

    # Alt+Down / Alt+Up navigate rows
    w.select_proxy_row(0)
    first_source = w.current_row()["source"]
    qtbot.keyClick(w.translation_edit, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
    assert w.table.currentIndex().row() == 1 and w.current_row()["source"] != first_source
    qtbot.keyClick(w.translation_edit, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
    assert w.table.currentIndex().row() == 0 and w.current_row()["source"] == first_source

    # Ctrl+U uses suggestion only when enabled
    failed_idx = next(
        i for i in range(w.proxy.rowCount())
        if w.model.row_dict(w.proxy.mapToSource(w.proxy.index(i, 0)).row())["source"] == "happy alpha"
    )
    w.select_proxy_row(failed_idx)
    assert w.use_suggestion_btn.isEnabled()
    qtbot.keyClick(w.translation_edit, Qt.Key.Key_U, Qt.KeyboardModifier.ControlModifier)
    assert w.translation_edit.toPlainText() == "kaputt"

    open_idx = next(
        i for i in range(w.proxy.rowCount())
        if w.model.row_dict(w.proxy.mapToSource(w.proxy.index(i, 0)).row())["source"] != "happy alpha"
    )
    w.select_proxy_row(open_idx)
    assert not w.use_suggestion_btn.isEnabled()
    w.translation_edit.setPlainText("keep me")
    qtbot.keyClick(w.translation_edit, Qt.Key.Key_U, Qt.KeyboardModifier.ControlModifier)
    assert w.translation_edit.toPlainText() == "keep me"

    # Ctrl+S saves as reviewed (and stays on the current row)
    target_source = w.current_row()["source"]
    w.translation_edit.setPlainText("gespeichert per Ctrl+S")
    w.translation_edit.setFocus()
    qtbot.keyClick(w.translation_edit, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    reloaded = TranslationMemory(workspace.memory.path, workspace.lang).get(target_source)
    assert reloaded is not None
    assert reloaded["status"] == "reviewed" and reloaded["dst"] == "gespeichert per Ctrl+S"
    assert w.current_row()["source"] == target_source

    # Disabled guard: empty filter disables actions, shortcuts do nothing
    w.search_edit.setText("__no_such_row_anywhere__")
    assert w.current_row() is None and not w.save_btn.isEnabled() and not w.next_btn.isEnabled()
    qtbot.keyClick(w, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    qtbot.keyClick(w, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
    qtbot.keyClick(w, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
