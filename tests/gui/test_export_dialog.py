"""ExportDialog: package list, permission notes, content warning and an export run (isolated fixtures only)."""
import json
import os

import pytest
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog

from lokingual.core.memory import TRANSLATED
from lokingual.gui.export_dialog import ExportDialog


def add_mod(ws, folder, name, defs):
    m = os.path.join(ws.cfg.game("rimworld")["game_path"], "Mods", folder)
    os.makedirs(os.path.join(m, "About"))
    os.makedirs(os.path.join(m, "Defs"))
    with open(os.path.join(m, "About", "About.xml"), "w") as f:
        f.write(f"<ModMetaData><name>{name}</name><packageId>test.{folder}</packageId><author>Someone</author>"
                "<description>Do not reupload or translate without permission.</description></ModMetaData>")
    with open(os.path.join(m, "Defs", "d.xml"), "w") as f:
        f.write(defs)


def translate_all(ws):
    for us in ws.load_scan()[1].values():
        for u in us:
            if u.translatable:
                ws.memory.set(u.source, "DE " + u.source, TRANSLATED, "fake-model", "fake")


@pytest.fixture
def ws(workspace):
    add_mod(workspace, "zoo", "Bestiality Extras",
            "<Defs><ThoughtDef><defName>T_Z</defName><label>neutral label</label></ThoughtDef></Defs>")
    workspace.scan()
    translate_all(workspace)
    return workspace


def make(qtbot, ws, packages=None):
    dlg = ExportDialog(ws, packages)
    qtbot.addWidget(dlg)
    return dlg


def snapshot(root):
    return sorted(os.path.join(dp, f) for dp, _, fn in os.walk(root) for f in fn)


def test_lists_packages_and_preselects(qtbot, ws):
    dlg = make(qtbot, ws, ["alpha"])
    names = [dlg.table.item(r, 0).text() for r in range(dlg.table.rowCount())]
    assert names == ["Alpha Mod", "Bestiality Extras", "Beta Mod"]
    assert dlg.selected_packages() == ["alpha"]
    assert dlg.export_btn.isEnabled() is False                 # no destination yet
    assert dlg.warning_label.isHidden()


def test_permission_note_persisted(qtbot, ws):
    dlg = make(qtbot, ws, ["beta"])
    dlg.table.setCurrentCell(dlg._row_of("zoo"), 0)
    assert dlg.author_label.text() == "Someone"
    assert "translate without permission" in dlg.license_label.text()
    dlg.permission_combo.setCurrentIndex(dlg.permission_combo.findData("asked"))
    dlg.permission_note.setText("asked on Steam")
    dlg.permission_note.editingFinished.emit()
    with open(ws.cfg.path, encoding="utf-8") as f:
        saved = json.load(f)["games"]["rimworld"]["permissions"]
    assert saved == {"zoo": {"status": "asked", "note": "asked on Steam"}}
    assert dlg.table.item(dlg._row_of("zoo"), 3).text() == "Asked"
    # a new dialog shows the stored note
    dlg2 = make(qtbot, ws)
    dlg2.table.setCurrentCell(dlg2._row_of("zoo"), 0)
    assert dlg2.permission_combo.currentData() == "asked" and dlg2.permission_note.text() == "asked on Steam"


def test_warning_for_bestiality_mod_does_not_block(qtbot, ws, tmp_path):
    dlg = make(qtbot, ws, ["alpha"])
    assert dlg.warning_label.isHidden()
    dlg.set_checked("zoo", True)
    assert not dlg.warning_label.isHidden()
    assert "184a" in dlg.warning_label.text() and "Bestiality Extras" in dlg.warning_label.text()
    dest = tmp_path / "export"
    dest.mkdir()
    dlg.dest_edit.setText(str(dest))
    assert dlg.export_btn.isEnabled()                         # the user decides
    dlg.set_checked("zoo", False)
    assert dlg.warning_label.isHidden()


@pytest.mark.parametrize("fmt, zip_", [("standalone_mod", True), ("author_folder", False),
                                       ("lokingual_file", False)])
def test_export_flow_writes_only_into_destination(qtbot, ws, tmp_path, monkeypatch, fmt, zip_):
    game = ws.cfg.game("rimworld")["game_path"]
    before_game, before_data = snapshot(game), snapshot(ws.dir)
    dlg = make(qtbot, ws, ["alpha", "Beta Mod"])
    dest = tmp_path / "chosen"
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(dest))
    dest.mkdir()
    dlg.browse_btn.click()
    assert dlg.dest_edit.text() == str(dest)
    dlg.format_combo.setCurrentIndex(dlg.format_combo.findData(fmt))
    dlg.zip_check.setChecked(zip_)
    with qtbot.waitSignal(dlg.exported, timeout=10000) as sig:
        dlg.export_btn.click()
    qtbot.waitUntil(lambda: not dlg.is_running(), timeout=10000)
    paths = sig.args[0]
    assert len(paths) == 2 and all(p.startswith(str(dest) + os.sep) for p in paths)
    assert all(os.path.exists(p) for p in paths)
    if zip_:
        assert all(p.endswith(".zip") for p in paths)
    assert all(p in dlg.result_view.toPlainText() for p in paths)
    assert dlg.progress.value() == 2
    # nothing outside the chosen folder changed (game folder, data dir)
    assert snapshot(game) == before_game and snapshot(ws.dir) == before_data
    assert sorted(os.listdir(dest)) == sorted(os.path.basename(p) for p in paths)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True)
    assert dlg.open_btn.isEnabled()
    dlg.open_btn.click()
    assert [os.path.normpath(p) for p in opened] == [str(dest)]
    assert ws.cfg.game("rimworld")["export_dir"] == str(dest)


def test_zip_disabled_for_lokingual_file(qtbot, ws):
    dlg = make(qtbot, ws, ["alpha"])
    dlg.format_combo.setCurrentIndex(dlg.format_combo.findData("lokingual_file"))
    assert not dlg.zip_check.isEnabled()
    dlg.format_combo.setCurrentIndex(dlg.format_combo.findData("standalone_mod"))
    assert dlg.zip_check.isEnabled()


def test_close_during_export_waits_and_cancel_button_works(qtbot, ws, tmp_path, monkeypatch):
    import threading
    entered, release = threading.Event(), threading.Event()
    original = ws.plugin.export

    def blocking_export(*a, **kw):
        entered.set()
        release.wait(10)
        return original(*a, **kw)

    monkeypatch.setattr(ws.plugin, "export", blocking_export)
    dest = tmp_path / "out"
    dest.mkdir()
    dlg = make(qtbot, ws, ["alpha", "beta"])
    dlg.dest_edit.setText(str(dest))
    dlg.show()
    qtbot.waitExposed(dlg)
    assert not dlg.cancel_btn.isVisible() and dlg.close_btn.isVisible()
    dlg.start_export()
    try:
        assert entered.wait(5)
        assert dlg.is_running() and len(dlg.active_jobs()) == 1
        assert dlg.cancel_btn.isVisible() and not dlg.close_btn.isVisible()
        assert not dlg.permission_combo.isEnabled() and not dlg.permission_note.isEnabled()
        # Cancel button cancels after current package without closing the dialog
        dlg.cancel_btn.click()
        assert not dlg.cancel_btn.isEnabled()
        assert dlg.cancel_label.isVisible()
        assert dlg.cancel_label.text() == "Cancelling after the current package…"
        assert dlg.cancel_label.property("role") == "muted"
        assert dlg.isVisible()
        # Closing while still running does not close; closes once finished arrives
        assert dlg.close() is False
        assert dlg.isVisible() and dlg.is_running()
        dlg.reject()
        assert dlg.isVisible() and dlg.is_running()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not dlg.is_running(), timeout=10000)
    assert not dlg.isVisible()
    assert dlg.permission_combo.isEnabled() and dlg.permission_note.isEnabled()
    assert dlg.close() is True


def test_select_all_updates_warning_once_and_table_uses_mod_author(qtbot, ws, monkeypatch):
    hint_calls = []
    orig_hints = ws.plugin.export_hints
    monkeypatch.setattr(ws.plugin, "export_hints", lambda mod: hint_calls.append(mod.mod_id) or orig_hints(mod))
    dlg = make(qtbot, ws)
    # _fill uses ModInfo.author from the scan; export_hints was only called for the selected row's details pane
    assert len(hint_calls) == 1
    assert dlg.table.item(dlg._row_of("zoo"), 2).text() == "Someone"
    assert dlg.table.item(dlg._row_of("alpha"), 2).text() == "unknown"
    warn_calls, state_calls = [], []
    orig_warn, orig_state = dlg._update_warning, dlg._update_state
    monkeypatch.setattr(dlg, "_update_warning", lambda: warn_calls.append(1) or orig_warn())
    monkeypatch.setattr(dlg, "_update_state", lambda: state_calls.append(1) or orig_state())
    dlg._check_all(True)
    assert len(warn_calls) == 1 and len(state_calls) == 1
    assert len(dlg.selected_packages()) == 3
    dlg._check_all(False)
    assert len(warn_calls) == 2 and len(state_calls) == 2
    assert dlg.selected_packages() == []
