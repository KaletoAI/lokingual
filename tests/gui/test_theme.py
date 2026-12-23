"""Central GUI theme, WCAG contrast, Settings live preview/restore, tooltip and PlainText label tests."""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette, QTextDocument
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QPushButton

from lokingual.core.config import Config, DEFAULTS
from lokingual.core.memory import STATUSES
from lokingual.gui import theme
from lokingual.gui.export_dialog import COL_AUTHOR, ExportDialog
from lokingual.gui.review_window import COL_STATUS, ReviewWindow
from lokingual.gui.settings_dialog import ProbeResultDialog, SettingsDialog
from lokingual.gui.theme import (
    DARK, LIGHT, apply_theme, contrast_ratio, current_mode, current_scheme, current_tokens, set_role, status_colors,
)
from lokingual.gui.translate_dialog import PROVIDER_TOOLTIP, TranslateDialog
from tests.gui.conftest_extra import providers  # noqa: F401 (fixture)
from tests.gui.test_export_dialog import ws as export_ws  # noqa: F401 (fixture)
from tests.gui.test_reasoning_batches_gui import fake_result


@pytest.fixture(autouse=True)
def restore_default_theme(qapp):
    yield
    apply_theme(qapp, "system")


def test_config_default_theme():
    assert DEFAULTS["theme"] == "system"


def test_apply_light_and_dark_switches_palette_and_tokens(qapp):
    apply_theme(qapp, "light")
    assert current_mode() == "light" and current_scheme() == "light" and current_tokens() == LIGHT
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == LIGHT.window
    assert qapp.palette().color(QPalette.ColorRole.Base).name() == LIGHT.surface
    assert qapp.palette().color(QPalette.ColorRole.Highlight).name() == LIGHT.accent_fill
    assert qapp.palette().color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text).name() == LIGHT.muted

    apply_theme(qapp, "dark")
    assert current_mode() == "dark" and current_scheme() == "dark" and current_tokens() == DARK
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == DARK.window
    assert qapp.palette().color(QPalette.ColorRole.Base).name() == DARK.surface
    assert qapp.palette().color(QPalette.ColorRole.Highlight).name() == DARK.accent_fill
    assert qapp.palette().color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text).name() == DARK.muted


def test_set_role_updates_property(qtbot, qapp):
    apply_theme(qapp, "light")
    btn = QPushButton("Action")
    lbl = QLabel("Note")
    qtbot.addWidget(btn)
    qtbot.addWidget(lbl)
    set_role(btn, "primary")
    set_role(lbl, "banner-warning")
    assert btn.property("role") == "primary"
    assert lbl.property("role") == "banner-warning"
    set_role(lbl, None)
    assert lbl.property("role") is None


def test_system_mode_follows_scheme_change_and_explicit_modes_do_not(qapp, monkeypatch):
    scheme = ["light"]
    monkeypatch.setattr(theme, "effective_scheme",
                        lambda mode="system": scheme[0] if mode == "system" else mode)

    apply_theme(qapp, "system")
    assert current_scheme() == "light"
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == LIGHT.window

    scheme[0] = "dark"
    theme._on_system_scheme_changed()
    assert current_scheme() == "dark"
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == DARK.window

    scheme[0] = "light"
    theme._on_system_scheme_changed(Qt.ColorScheme.Light)
    assert current_scheme() == "light"
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == LIGHT.window

    # Explicit light mode ignores OS dark notifications
    apply_theme(qapp, "light")
    theme._on_system_scheme_changed(Qt.ColorScheme.Dark)
    assert current_mode() == "light" and current_scheme() == "light"
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == LIGHT.window


def test_settings_appearance_previews_live_cancel_restores_and_ok_saves(qtbot, qapp, cfg):
    cfg["providers"] = {"fake": {"url": "http://fake.invalid/v1", "model": "fake-model"}}
    cfg["default_provider"] = "fake"
    cfg["theme"] = "light"
    cfg.save()
    apply_theme(qapp, "light")

    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    ok_btn = dlg.buttons.button(QDialogButtonBox.StandardButton.Ok)
    assert ok_btn.property("role") == "primary"

    combo = dlg.general_tab.theme_combo
    items = [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]
    assert items == [("Follow system", "system"), ("Light", "light"), ("Dark", "dark")]
    assert combo.currentData() == "light"

    combo.setCurrentIndex(combo.findData("dark"))
    assert dlg.draft["theme"] == "dark"
    assert current_scheme() == "dark"
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == DARK.window

    dlg.reject()
    assert current_mode() == "light" and current_scheme() == "light"
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == LIGHT.window
    assert Config(cfg.path)["theme"] == "light"

    dlg2 = SettingsDialog(cfg)
    qtbot.addWidget(dlg2)
    dlg2.general_tab.theme_combo.setCurrentIndex(dlg2.general_tab.theme_combo.findData("dark"))
    dlg2.accept()
    assert current_mode() == "dark" and current_scheme() == "dark"
    assert Config(cfg.path)["theme"] == "dark"


@pytest.mark.parametrize("scheme, tokens", [("light", LIGHT), ("dark", DARK)])
def test_wcag_contrast_for_statuses_and_semantic_foregrounds(scheme, tokens):
    for status in STATUSES:
        bg, fg = status_colors(status, scheme=scheme)
        ratio = contrast_ratio(bg, fg)
        assert ratio >= 4.5, f"{scheme} {status}: contrast {ratio:.2f} < 4.5"

    for role_name in ("text", "muted", "error", "warning", "success"):
        fg = getattr(tokens, role_name)
        ratio = contrast_ratio(fg, tokens.surface)
        assert ratio >= 4.5, f"{scheme} {role_name} on surface: contrast {ratio:.2f} < 4.5"

    for fg_attr, bg_attr in (("error", "error_bg"), ("warning", "warning_bg"), ("success", "success_bg")):
        ratio = contrast_ratio(getattr(tokens, fg_attr), getattr(tokens, bg_attr))
        assert ratio >= 4.5, f"{scheme} {fg_attr} on {bg_attr}: contrast {ratio:.2f} < 4.5"

    for fill_attr in ("accent_fill", "accent_fill_hover"):
        ratio = contrast_ratio(tokens.accent_fg, getattr(tokens, fill_attr))
        assert ratio >= 4.5, f"{scheme} accent_fg on {fill_attr}: contrast {ratio:.2f} < 4.5"

    for bg_attr in ("window", "surface", "surface_alt"):
        ratio = contrast_ratio(tokens.accent, getattr(tokens, bg_attr))
        assert ratio >= 4.5, f"{scheme} accent on {bg_attr}: contrast {ratio:.2f} < 4.5"


def test_dynamic_table_colours_follow_theme_switch(qtbot, qapp, workspace, export_ws, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    apply_theme(qapp, "light")

    rev = ReviewWindow(workspace, None)
    qtbot.addWidget(rev)
    assert rev.save_btn.property("role") == "primary"
    idx = rev.model.index(0, COL_STATUS)
    light_bg = idx.data(Qt.ItemDataRole.BackgroundRole).color().name()
    light_fg = idx.data(Qt.ItemDataRole.ForegroundRole).color().name()

    probe_dlg = ProbeResultDialog(fake_result())
    qtbot.addWidget(probe_dlg)
    chosen_row = next(i for i, r in enumerate(ProbeResultDialog.rows(fake_result())) if "chosen" in r[1])
    assert probe_dlg.table.item(chosen_row, 0).data(Qt.ItemDataRole.BackgroundRole).color().name() == LIGHT.success_bg

    exp_dlg = ExportDialog(export_ws, ["alpha"])
    qtbot.addWidget(exp_dlg)
    assert exp_dlg.export_btn.property("role") == "primary"
    unknown_row = exp_dlg._row_of("alpha")
    assert exp_dlg.table.item(unknown_row, COL_AUTHOR).data(Qt.ItemDataRole.ForegroundRole).color().name() == LIGHT.muted

    apply_theme(qapp, "dark")
    assert idx.data(Qt.ItemDataRole.BackgroundRole).color().name() != light_bg
    assert idx.data(Qt.ItemDataRole.ForegroundRole).color().name() != light_fg
    assert probe_dlg.table.item(chosen_row, 0).data(Qt.ItemDataRole.BackgroundRole).color().name() == DARK.success_bg
    assert exp_dlg.table.item(unknown_row, COL_AUTHOR).data(Qt.ItemDataRole.ForegroundRole).color().name() == DARK.muted


def test_review_last_output_displays_untrusted_html_literally(qtbot, workspace, monkeypatch):
    from lokingual.gui.widgets import CompactEdit

    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    payload = '<b>x</b><img src="/etc/passwd">'
    workspace.memory.set("happy alpha", payload, "failed", "bad-model", "fake")
    workspace.memory.save()

    w = ReviewWindow(workspace, None)
    qtbot.addWidget(w)
    for i in range(w.model.rowCount()):
        if w.model.row_dict(i)["source"] == "happy alpha":
            w.select_source_row(i)
            break

    assert isinstance(w.last_output_edit, CompactEdit)
    assert w.last_output_edit.isReadOnly()
    assert w.last_output_edit.toPlainText() == payload
    assert w.last_output_edit.document().characterCount() - 1 == len(payload)
    assert not w.last_output_edit.isHidden()


def test_export_link_label_richtext_and_plain_labels(qtbot, export_ws):  # noqa: F811
    dlg = ExportDialog(export_ws, ["alpha"])
    qtbot.addWidget(dlg)
    assert dlg.author_label.textFormat() == Qt.TextFormat.PlainText
    assert dlg.license_label.textFormat() == Qt.TextFormat.PlainText
    assert dlg.dest_label.textFormat() == Qt.TextFormat.PlainText
    assert dlg.link_label.textFormat() == Qt.TextFormat.RichText

    dlg._hints["alpha"] = {"author": "<b>Author</b>", "url": "steam://url/Page?a=1&b=2",
                           "license_files": [], "license_lines": ["<script>alert(1)</script>"]}
    dlg.table.setCurrentCell(dlg._row_of("alpha"), 0)
    dlg._show_details()
    doc = QTextDocument()
    doc.setHtml(dlg.link_label.text())
    assert doc.toPlainText() == "steam://url/Page?a=1&b=2"
    assert dlg.author_label.text() == "<b>Author</b>"


def test_translate_provider_tooltip_combines_current_text_and_explanation(qtbot, providers):  # noqa: F811
    dlg = TranslateDialog(providers, ["Alpha Mod"])
    qtbot.addWidget(dlg)
    assert dlg.start_btn.property("role") == "primary"
    for lbl in (dlg.notice, dlg.summary, dlg.refused_label, dlg.retry_estimate):
        assert lbl.textFormat() == Qt.TextFormat.PlainText

    first_text = dlg.provider_combo.currentText()
    assert dlg.provider_combo.toolTip() == f"{first_text}\n{PROVIDER_TOOLTIP}"

    dlg.set_provider("other")
    second_text = dlg.provider_combo.currentText()
    assert second_text != first_text
    assert dlg.provider_combo.toolTip() == f"{second_text}\n{PROVIDER_TOOLTIP}"


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_size_sensitive_layouts_hold_with_theme_applied(qtbot, qapp, providers, mode):  # noqa: F811
    from PySide6.QtWidgets import QToolBar
    from tests.gui.test_reasoning_batches_gui import make_window

    apply_theme(qapp, mode)

    tdlg = TranslateDialog(providers, None)
    qtbot.addWidget(tdlg)
    hint = tdlg.minimumSizeHint()
    assert hint.width() <= 700 and hint.height() <= 500, hint
    tdlg.show()
    qtbot.waitExposed(tdlg)
    qtbot.wait(20)
    assert not tdlg.body_scroll.verticalScrollBar().isVisible()

    pdlg = ProbeResultDialog(fake_result())
    qtbot.addWidget(pdlg)
    assert pdlg.height() < 400 and pdlg.table.maximumHeight() < 300

    sdlg = SettingsDialog(providers.cfg)
    qtbot.addWidget(sdlg)
    sdlg.show()
    qtbot.waitExposed(sdlg)
    tab = sdlg.providers_tab
    for b in (tab.new_btn, tab.duplicate_btn, tab.remove_btn, tab.load_models_btn, tab.apply_btn,
              tab.save_key_btn, tab.remove_key_btn):
        assert b.width() >= b.sizeHint().width(), b.text()

    win = make_window(qtbot, providers.cfg)
    win.resize(700, 500)
    win.show()
    qtbot.waitExposed(win)
    bar = win.findChild(QToolBar, "main_toolbar")
    qtbot.waitUntil(lambda: bar.widgetForAction(win.settings_action).isVisible())


@pytest.mark.parametrize("mode, tokens", [("light", LIGHT), ("dark", DARK)])
def test_checkbox_and_radio_indicator_contrast_and_checked_checkmark(qtbot, qapp, mode, tokens):
    from PySide6.QtWidgets import QCheckBox, QRadioButton
    from lokingual.gui.theme import indicator_border

    apply_theme(qapp, mode)
    border_hex = indicator_border(tokens)
    for bg in (tokens.window, tokens.surface, tokens.surface_alt):
        ratio = contrast_ratio(border_hex, bg)
        assert ratio >= 3.0, f"{mode} indicator border {border_hex} vs {bg}: {ratio:.2f} < 3.0"

    # Render unchecked and checked QCheckBox and QRadioButton and verify pixel colours
    cb = QCheckBox("Active mods only")
    rb = QRadioButton("Option")
    for w in (cb, rb):
        qtbot.addWidget(w)
        w.resize(180, 28)
        w.show()

    unchecked_img = cb.grab().toImage()
    target_border = QColor(border_hex)
    has_border_pixel = any(
        abs(unchecked_img.pixelColor(x, y).red() - target_border.red()) <= 8
        and abs(unchecked_img.pixelColor(x, y).green() - target_border.green()) <= 8
        and abs(unchecked_img.pixelColor(x, y).blue() - target_border.blue()) <= 8
        for y in range(unchecked_img.height())
        for x in range(24)
    )
    assert has_border_pixel, f"{mode} unchecked indicator border pixel not rendered"

    cb.setChecked(True)
    rb.setChecked(True)
    checked_img = cb.grab().toImage()
    accent_c = QColor(tokens.accent_fill)
    has_accent = False
    has_white_mark = False
    for y in range(checked_img.height()):
        for x in range(24):
            c = checked_img.pixelColor(x, y)
            if (
                abs(c.red() - accent_c.red()) <= 10
                and abs(c.green() - accent_c.green()) <= 10
                and abs(c.blue() - accent_c.blue()) <= 10
            ):
                has_accent = True
            if c.red() >= 235 and c.green() >= 235 and c.blue() >= 235:
                has_white_mark = True
    assert has_accent, f"{mode} checked checkbox missing accent fill"
    assert has_white_mark, f"{mode} checked checkbox missing white check mark"

    rb_img = rb.grab().toImage()
    assert any(
        rb_img.pixelColor(x, y).red() >= 235
        and rb_img.pixelColor(x, y).green() >= 235
        and rb_img.pixelColor(x, y).blue() >= 235
        for y in range(rb_img.height())
        for x in range(24)
    ), f"{mode} checked radio missing white centre dot"


@pytest.mark.parametrize("mode, tokens", [("light", LIGHT), ("dark", DARK)])
def test_nav_rail_qss_styles_for_light_and_dark(qtbot, qapp, providers, mode, tokens):  # noqa: F811
    from tests.gui.test_reasoning_batches_gui import make_window

    apply_theme(qapp, mode)
    win = make_window(qtbot, providers.cfg)
    win.show()
    qtbot.waitExposed(win)

    qss = qapp.styleSheet()
    assert "QFrame#nav_rail" in qss
    assert tokens.surface_alt in qss
    rail_img = win.nav_rail.grab().toImage()
    surf_alt = QColor(tokens.surface_alt)
    # Sample bottom-middle stretch area of the rail where background is pure surface_alt
    sample = rail_img.pixelColor(win.nav_rail.width() // 2, win.nav_rail.height() // 2)
    assert (
        abs(sample.red() - surf_alt.red()) <= 5
        and abs(sample.green() - surf_alt.green()) <= 5
        and abs(sample.blue() - surf_alt.blue()) <= 5
    )

