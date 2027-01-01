"""GUI of game instances: "New …" in the game combo, Settings → Games boxes per game."""
from __future__ import annotations

import os

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QDialog, QMessageBox

import lokingual.core.workspace as ws_mod
import lokingual.gui.main_window as mw
import lokingual.gui.new_game_dialog as ngd
import lokingual.gui.settings_dialog as sd
from lokingual.core.config import Config, game_data_dir
from lokingual.core.units import ModInfo, TextUnit
from lokingual.plugins.base import BuildResult, GameInstall, GamePlugin
from lokingual.plugins.rimworld import RimWorldPlugin


def _read_game(path):
    with open(os.path.join(path, "game.txt"), encoding="utf-8") as f:
        return f.read().splitlines()


class FakeMulti(GamePlugin):
    """A game = a folder with game.txt (title, then strings). Titles starting with "Lang" offer
    two source languages."""
    id = "fakemulti"
    name = "Fake Multi"
    multi_instance = True

    def detect(self, settings):
        inst = self.probe(settings.get("game_path") or "")
        return [inst] if inst else []

    def probe(self, path):
        if not path or not os.path.isfile(os.path.join(path, "game.txt")):
            return None
        return GameInstall(self.id, os.path.realpath(path), "1.0", {"title": _read_game(path)[0]})

    def find_installs(self, folder, max_depth=3):
        found = []
        for dirpath, dirs, files in os.walk(folder):
            if "game.txt" in files:
                found.append(self.probe(dirpath))
                dirs[:] = []
        return sorted(found, key=lambda i: i.extra["title"])

    def source_languages(self, install):
        return ["Russian", "English"] if install.extra["title"].startswith("Lang") else ["Russian"]

    def list_mods(self, install, settings):
        return [ModInfo("main", f"{install.extra['title']} – Main", install.path)]

    def extract(self, install, mod):
        return [TextUnit("main", "line", str(i), s) for i, s in enumerate(_read_game(install.path)[1:])]

    def build(self, install, units, mods, memory, lang, settings, backup_dir):
        return BuildResult("", 0, [])


def fake_plugins():
    return {"rimworld": RimWorldPlugin(), "fakemulti": FakeMulti()}


@pytest.fixture(autouse=True)
def isolated_qsettings(tmp_path, monkeypatch):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))
    return path


@pytest.fixture
def multi(cfg, monkeypatch):
    for mod in (mw, sd, ws_mod):
        monkeypatch.setattr(mod, "load_plugins", fake_plugins)
    return cfg


@pytest.fixture
def warnings(monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: shown.append(a[2]) or QMessageBox.StandardButton.Ok)
    return shown


def make_game(folder, title, lines=("Hello", "Goodbye")):
    folder.mkdir(parents=True)
    (folder / "game.txt").write_text("\n".join([title, *lines]), encoding="utf-8")
    return folder


def add(cfg, folder):
    plugin = FakeMulti()
    return cfg.add_game_instance(plugin, plugin.probe(str(folder)))


def make_window(qtbot, cfg):
    win = mw.MainWindow(cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    return win


def drive_dialog(monkeypatch, folder, presses=1, seen=None):
    """NewGameDialog.exec stand-in: Browse (QFileDialog returns ``folder``), press Add ``presses``
    times; rejects when the dialog is still open afterwards."""
    monkeypatch.setattr(ngd.QFileDialog, "getExistingDirectory", lambda *a, **k: str(folder))

    def fake_exec(self):
        self.browse()
        for _ in range(presses):
            if self.add():
                break
        if seen is not None:
            seen.append(self.message_label.text())
        if self.result() != QDialog.DialogCode.Accepted:
            self.reject()
        return self.result()
    monkeypatch.setattr(ngd.NewGameDialog, "exec", fake_exec)


def choose_new(win):
    combo = win.game_combo
    assert combo.itemData(combo.count() - 1) == mw.NEW_GAME and combo.itemText(combo.count() - 1) == "New …"
    combo.setCurrentIndex(combo.count() - 1)


# ------------------------------------------------------------------ main window
def test_combo_lists_instances_with_status(qtbot, multi, tmp_path):
    add(multi, make_game(tmp_path / "Dilmur", "Dilmur"))
    multi["games"]["fakemulti:gone"] = {"plugin": "fakemulti", "title": "Gone", "game_path": str(tmp_path / "x")}
    win = make_window(qtbot, multi)
    combo = win.game_combo
    items = [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]
    assert items == [("Fake Multi – Dilmur (1.0)", "fakemulti:dilmur"),
                     ("Fake Multi – Gone (not found)", "fakemulti:gone"),
                     ("RimWorld (1.6.4871 rev600)", "rimworld"), ("New …", mw.NEW_GAME)]


def test_new_game_flow_adds_and_opens(qtbot, multi, tmp_path, monkeypatch, isolated_qsettings):
    win = make_window(qtbot, multi)
    assert win.current_game() == "rimworld"
    game = make_game(tmp_path / "DilmurGame", "Dilmur")
    drive_dialog(monkeypatch, game)
    choose_new(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    assert win.current_game() == "fakemulti:dilmur"
    assert win.workspace is not None and win.workspace.game_id == "fakemulti:dilmur"
    assert win.workspace.dir == game_data_dir("fakemulti:dilmur")
    saved = Config(multi.path)["games"]["fakemulti:dilmur"]
    assert saved == {"plugin": "fakemulti", "title": "Dilmur", "game_path": os.path.realpath(str(game))}
    assert "Game added: Fake Multi – Dilmur" in win.log_view.toPlainText()
    assert QSettings(isolated_qsettings, QSettings.Format.IniFormat).value("last_game") == "fakemulti:dilmur"
    win.close()
    again = make_window(qtbot, Config(multi.path))
    assert again.current_game() == "fakemulti:dilmur"


def test_new_game_with_several_games_adds_checked(qtbot, multi, tmp_path, monkeypatch):
    make_game(tmp_path / "lib" / "b", "Beta")
    make_game(tmp_path / "lib" / "a", "Alpha")
    win = make_window(qtbot, multi)
    seen = []
    drive_dialog(monkeypatch, tmp_path / "lib", presses=2, seen=seen)
    choose_new(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    assert {"fakemulti:alpha", "fakemulti:beta"} <= set(multi["games"])
    assert win.current_game() == "fakemulti:alpha"


def test_found_list_has_checkboxes_and_skips_known(qtbot, multi, tmp_path, monkeypatch):
    make_game(tmp_path / "lib" / "a", "Alpha")
    known = make_game(tmp_path / "lib" / "b", "Beta")
    add(multi, known)
    dlg = ngd.NewGameDialog(multi, fake_plugins())
    qtbot.addWidget(dlg)
    dlg.folder_edit.setText(str(tmp_path / "lib"))
    assert not dlg.add()
    assert dlg.found_list.count() == 2 and not dlg.found_list.isHidden()
    texts = [dlg.found_list.item(i).text() for i in range(2)]
    assert "Alpha – " in texts[0] and "already added as fakemulti:beta" in texts[1]
    dlg.found_list.item(0).setCheckState(Qt.CheckState.Unchecked)
    assert not dlg.add() and "Nothing checked" in dlg.message_label.text()
    dlg.found_list.item(0).setCheckState(Qt.CheckState.Checked)
    assert dlg.add() and dlg.added == ["fakemulti:alpha"]


def test_nothing_found_keeps_dialog_open_and_cancel_restores(qtbot, multi, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    win = make_window(qtbot, multi)
    seen = []
    drive_dialog(monkeypatch, empty, seen=seen)
    choose_new(win)
    assert "No supported game found" in seen[0]
    assert win.current_game() == "rimworld" and win.game_combo.currentData() == "rimworld"
    assert win.workspace is not None and win.workspace.game_id == "rimworld"
    assert not any(":" in g for g in multi["games"])


def test_cancel_restores_previous_instance(qtbot, multi, tmp_path, monkeypatch):
    gid = add(multi, make_game(tmp_path / "g", "Dilmur"))
    win = make_window(qtbot, multi)
    win.game_combo.setCurrentIndex(win.game_combo.findData(gid))
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    ws = win.workspace
    monkeypatch.setattr(ngd.NewGameDialog, "exec", lambda self: QDialog.DialogCode.Rejected)
    choose_new(win)
    assert win.current_game() == gid and win.workspace is ws


def test_already_configured_folder_not_added_twice(qtbot, multi, tmp_path):
    game = make_game(tmp_path / "g", "Dilmur")
    add(multi, game)
    dlg = ngd.NewGameDialog(multi, fake_plugins())
    qtbot.addWidget(dlg)
    dlg.folder_edit.setText(str(game) + os.sep)
    assert not dlg.add()
    assert "already added as 'fakemulti:dilmur'" in dlg.message_label.text()
    assert [g for g in multi["games"] if ":" in g] == ["fakemulti:dilmur"]


def test_dialog_without_multi_plugins_explains(qtbot, cfg):
    dlg = ngd.NewGameDialog(cfg, {"rimworld": RimWorldPlugin()})
    qtbot.addWidget(dlg)
    assert not dlg.ok_button.isEnabled()
    assert "already added" in dlg.message_label.text()


def test_plugin_is_detected_after_browse(qtbot, multi, tmp_path, monkeypatch):
    game = make_game(tmp_path / "g", "Dilmur")
    dlg = ngd.NewGameDialog(multi, fake_plugins())
    qtbot.addWidget(dlg)
    assert dlg.plugin() is None and dlg.ok_button.isEnabled() and not dlg.add()
    assert "Choose a folder" in dlg.message_label.text()
    monkeypatch.setattr(ngd.QFileDialog, "getExistingDirectory", lambda *a, **k: str(game))
    dlg.browse()
    assert dlg.detected_label.text() == "Found: Dilmur – Fake Multi" and not dlg.detected_label.isHidden()
    dlg.folder_edit.setText(str(tmp_path / "missing"))
    assert dlg.detected_label.isHidden() and not dlg.add() and "is not a folder" in dlg.message_label.text()
    dlg.folder_edit.setText(str(game / "game.txt"))                        # a file of the game will do
    assert dlg.add() and dlg.added == ["fakemulti:dilmur"]


def test_two_plugins_for_one_game_let_the_user_choose(qtbot, multi, tmp_path):
    class Second(FakeMulti):
        id, name = "second", "Second"
    game = make_game(tmp_path / "g", "Dilmur")
    dlg = ngd.NewGameDialog(multi, {**fake_plugins(), "second": Second()})
    qtbot.addWidget(dlg)
    dlg.folder_edit.setText(str(game))
    assert not dlg.add() and dlg.found_list.count() == 2 and "Several plugins" in dlg.message_label.text()
    assert [p.id for p, _i in dlg.checked_games()] == ["fakemulti"]
    dlg.found_list.item(0).setCheckState(Qt.CheckState.Unchecked)
    dlg.found_list.item(1).setCheckState(Qt.CheckState.Checked)
    assert dlg.add() and len(dlg.added) == 1 and dlg.added[0].startswith("second:")


def test_startup_notes_from_migration_are_logged(qtbot, multi):
    multi.game_notes = ["Fake Multi: your game /x is now the game 'Fake Multi – X'."]
    win = make_window(qtbot, multi)
    assert "is now the game" in win.log_view.toPlainText()


# ------------------------------------------------------------------ settings
def test_settings_games_tab_scrolls_with_many_games(qtbot, multi, tmp_path, warnings):
    for i in range(25):
        add(multi, make_game(tmp_path / f"g{i}", f"Game {i:02}"))
    dlg = sd.SettingsDialog(multi)
    qtbot.addWidget(dlg)
    dlg.resize(900, 600)
    dlg.tabs.setCurrentWidget(dlg.games_tab)
    dlg.show()
    qtbot.waitExposed(dlg)
    tab = dlg.games_tab
    assert len(tab.boxes) == 26 and len(tab.remove_buttons) == 26 and "rimworld" in tab.remove_buttons
    assert tab.boxes["fakemulti:game-07"].title() == "Fake Multi – Game 07"
    bar = tab.scroll.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum())
    assert bar.value() == bar.maximum()


def test_settings_remove_keeps_folder(qtbot, multi, tmp_path, warnings, monkeypatch):
    gid = add(multi, make_game(tmp_path / "g", "Dilmur"))
    folder = game_data_dir(gid)
    os.makedirs(folder)
    (open(os.path.join(folder, "scan.json"), "w")).close()
    multi.save()
    dlg = sd.SettingsDialog(multi)
    qtbot.addWidget(dlg)
    asked = []
    monkeypatch.setattr(dlg.games_tab, "confirm_remove", lambda name, f: asked.append((name, f)) or True)
    dlg.games_tab.remove_buttons[gid].click()
    assert asked == [("Fake Multi – Dilmur", folder)]
    assert gid not in dlg.games_tab.boxes and gid in multi["games"]        # applied on OK only
    assert dlg.accept()
    assert gid not in Config(multi.path)["games"]
    assert os.path.isfile(os.path.join(folder, "scan.json"))


def test_remove_confirmation_text(qtbot, multi, tmp_path, monkeypatch):
    gid = add(multi, make_game(tmp_path / "g", "Dilmur"))
    dlg = sd.SettingsDialog(multi)
    qtbot.addWidget(dlg)
    texts = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: texts.append(a[2]) or QMessageBox.StandardButton.No)
    assert not dlg.games_tab.remove_game(gid)
    assert texts == [f"Remove 'Fake Multi – Dilmur' from Lokingual? Its translation memory and scan stay on "
                     f"disk in {game_data_dir(gid)}; the game folder is not touched."]
    assert gid in dlg.games_tab.boxes


def test_source_language_per_instance(qtbot, multi, tmp_path, warnings):
    lang = add(multi, make_game(tmp_path / "a", "Lang Game"))
    plain = add(multi, make_game(tmp_path / "b", "Plain"))
    multi.save()
    dlg = sd.SettingsDialog(multi)
    qtbot.addWidget(dlg)
    tab = dlg.games_tab
    assert set(tab.source_combos) == {lang}
    combo = tab.source_combos[lang]
    assert [combo.itemText(i) for i in range(combo.count())] == ["Russian", "English"]
    combo.setCurrentIndex(1)
    assert dlg.accept()
    saved = Config(multi.path)["games"]
    assert saved[lang]["source_language"] == "English"
    assert "source_language" not in saved[plain]
    dlg2 = sd.SettingsDialog(Config(multi.path))
    qtbot.addWidget(dlg2)
    assert dlg2.games_tab.source_combos[lang].currentText() == "English"


def test_settings_add_game_button(qtbot, multi, tmp_path, monkeypatch, warnings):
    game = make_game(tmp_path / "Dilmur", "Dilmur")
    dlg = sd.SettingsDialog(multi)
    qtbot.addWidget(dlg)
    drive_dialog(monkeypatch, game)
    dlg.games_tab.add_button.click()
    assert "fakemulti:dilmur" in dlg.games_tab.boxes
    assert "fakemulti:dilmur" not in multi["games"]                        # applied on OK only
    assert dlg.accept()
    assert Config(multi.path)["games"]["fakemulti:dilmur"]["title"] == "Dilmur"


def test_instance_folder_required(qtbot, multi, tmp_path, warnings):
    gid = add(multi, make_game(tmp_path / "g", "Dilmur"))
    dlg = sd.SettingsDialog(multi)
    qtbot.addWidget(dlg)
    dlg.games_tab.path_edits[gid].setText("")
    assert not dlg.accept()
    assert warnings and "Fake Multi – Dilmur" in warnings[0]
