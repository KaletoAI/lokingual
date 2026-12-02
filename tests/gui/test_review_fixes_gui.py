"""GUI fixes from the M4 review (offscreen, isolated fixtures; no real config, keyring or hub)."""
import os

from PySide6.QtWidgets import QToolBar

from lokingual.core import reasoning
from lokingual.gui.export_dialog import ExportDialog
from lokingual.gui.review_window import context_text
from lokingual.gui.settings_dialog import ProbeResultDialog, request_text
from lokingual.gui.translate_dialog import REASONING_WARNING, Progress, TranslateDialog
from tests.gui.conftest_extra import providers  # noqa: F401 (fixture)
from tests.gui.test_export_dialog import ws  # noqa: F401 (fixture)
from tests.gui.test_reasoning_batches_gui import fake_result, make_window, no_boxes  # noqa: F401


# ------------------------------------------------------------------ export dialog
def test_export_dialog_layout_and_wording(qtbot, ws):                     # noqa: F811
    dlg = ExportDialog(ws, ["zoo"])
    qtbot.addWidget(dlg)
    dlg.show()
    qtbot.waitExposed(dlg)
    rows = dlg.table.rowCount()
    rh = dlg.table.rowHeight(0)
    assert dlg.table.viewport().height() >= rows * rh                     # every package row visible
    assert dlg.findChild(type(dlg.split.widget(1))).title() == "Package details"
    assert dlg.progress.isHidden() and dlg.result_view.isHidden()         # until an export runs
    assert not dlg.warning_label.isHidden() and "<ul>" not in dlg.warning_label.text()
    authors = [dlg.table.item(r, 2).text() for r in range(rows)]
    assert "" not in authors and "unknown" in authors                     # same word as the details panel
    # at the minimum size the table still shows its rows and does not overlap the buttons
    dlg.resize(dlg.minimumSize())
    qtbot.wait(20)
    assert dlg.table.height() >= dlg.table.minimumHeight()
    assert dlg.table.geometry().bottom() < dlg.all_btn.mapTo(dlg.table.parentWidget(), dlg.all_btn.rect().topLeft()).y()


def test_export_dialog_refuses_a_mod_folder_as_destination(qtbot, ws):   # noqa: F811
    dlg = ExportDialog(ws, ["alpha"])
    qtbot.addWidget(dlg)
    mod_dir = dlg.mods["alpha"].path
    dlg.dest_edit.setText(os.path.join(mod_dir, "out"))
    assert not dlg.export_btn.isEnabled() and "inside the folder of the package" in dlg.dest_label.text()
    dlg.dest_edit.setText(os.path.dirname(mod_dir))                       # the game's Mods folder: warning only
    assert dlg.export_btn.isEnabled() and "game folder" in dlg.dest_label.text()
    dlg.dest_edit.setText(os.path.join(os.path.dirname(ws.install.path), "exports"))
    assert dlg.export_btn.isEnabled() and dlg.dest_label.isHidden()


# ------------------------------------------------------------------ probe result
def test_probe_result_dialog_rows(qtbot):
    r = fake_result()
    dlg = ProbeResultDialog(r)
    qtbot.addWidget(dlg)
    rows = ProbeResultDialog.rows(r)
    unsupported = next(x for x in rows if x[1] == "not supported")
    assert unsupported[2:] == ("–", "–", "–")
    chosen = next(i for i, x in enumerate(rows) if "chosen" in x[1])
    assert dlg.table.item(chosen, 0).font().bold() and not dlg.table.item(0, 0).font().bold()
    assert dlg.table.currentItem() is None
    assert dlg.height() < 400 and dlg.table.maximumHeight() < 300        # sized to its 4 rows


# ------------------------------------------------------------------ settings: request row
def test_request_text_shows_switch_and_custom():
    pcfg = {"model": "m", "request_extra": {"chat_template_kwargs": {"enable_thinking": False}},
            "reasoning": fake_result("m").to_config()}
    text = request_text(pcfg)
    assert text.splitlines()[0] == ('{"chat_template_kwargs": {"enable_thinking": false}, '
                                    '"thinking": {"type": "disabled"}}')
    assert "reasoning off: thinking.type = disabled" in text and "custom:" in text
    assert request_text({"model": "m"}) == ""
    assert reasoning.request_options(pcfg)[3] == "off"


# ------------------------------------------------------------------ translate dialog
def test_translate_dialog_no_needless_scrollbar_and_counters(qtbot, providers, no_boxes):   # noqa: F811
    dlg = TranslateDialog(providers, None)
    qtbot.addWidget(dlg)
    dlg.show()
    qtbot.waitExposed(dlg)
    qtbot.wait(20)
    assert not dlg.body_scroll.verticalScrollBar().isVisible()
    dlg.resize(560, 420)                                                 # too small: now it scrolls
    qtbot.waitUntil(lambda: dlg.body_scroll.verticalScrollBar().isVisible())
    dlg._show_counters(Progress(3, 0, 0, 20, 24, 2, 5, "m", reasoning_tokens=16))
    first, second = dlg.counters.text().split("\n")
    assert first.startswith("Translated: 3") and second.startswith("Tokens used: 44")
    assert "of which reasoning: 16" in second
    assert REASONING_WARNING.startswith("This model spends most output tokens on reasoning. Turn reasoning off:")
    assert REASONING_WARNING.count("Settings") == 1


# ------------------------------------------------------------------ main window
def test_settings_stays_in_toolbar_at_700px(qtbot, providers):           # noqa: F811
    win = make_window(qtbot, providers.cfg)
    win.resize(700, 500)
    win.show()
    qtbot.waitExposed(win)
    bar = win.findChild(QToolBar, "main_toolbar")
    qtbot.waitUntil(lambda: bar.widgetForAction(win.settings_action).isVisible())
    assert win.game_combo.toolTip() == win.game_combo.currentText()
    assert win.status_label.contentsMargins().left() > 0
    win.resize(1000, 600)
    qtbot.waitUntil(lambda: win.game_combo.width() >= win.game_combo.fontMetrics().horizontalAdvance(
        win.game_combo.currentText()))


# ------------------------------------------------------------------ review window
def test_rule_context_text():
    assert context_text({"context": "rule", "rule_keyword": "saw", "def": "RulePackDef R1"}) == \
        "grammar rule line – defines [saw] (RulePackDef R1)"
    assert context_text({"context": "label"}) == "label" and context_text({}) == "–"


def test_list_context_text():
    assert context_text({"context": "list", "def": "OpinionDef Opinion_Test"}) == \
        "list item – one text of a list (e.g. opinions, tips) (OpinionDef Opinion_Test)"
    assert context_text({"context": "list"}).startswith("list item")
