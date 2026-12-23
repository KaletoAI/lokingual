"""First-run GUI tests: welcome panel, NewGameDialog for single-instance plugins,
Settings → Providers empty hint, and Settings → Games empty hint & removal."""
from __future__ import annotations

import os

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QDialog, QMessageBox

import lokingual.gui.main_window as mw
import lokingual.gui.new_game_dialog as ngd
import lokingual.gui.settings_dialog as sd
from lokingual.core.config import Config, game_data_dir
from lokingual.gui.translate_dialog import TranslateDialog
from lokingual.plugins import load_plugins
from lokingual.plugins.base import GameInstall
from lokingual.plugins.rimworld import RimWorldPlugin

from .conftest import _make_game


@pytest.fixture(autouse=True)
def isolated_qsettings(tmp_path, monkeypatch):
    path = str(tmp_path / "qsettings.ini")
    monkeypatch.setattr(mw, "qsettings", lambda: QSettings(path, QSettings.Format.IniFormat))
    return path


@pytest.fixture
def empty_cfg(isolated):
    return Config(str(isolated / "config" / "lokingual" / "config.json"))


def make_window(qtbot, cfg):
    win = mw.MainWindow(cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    return win


# ------------------------------------------------------------------ empty main window & welcome panel
def test_empty_config_shows_welcome_panel_disables_actions_and_creates_no_workspace(
    qtbot, empty_cfg, monkeypatch
):
    monkeypatch.setattr(mw, "Workspace", lambda *a, **k: pytest.fail("Workspace must not be created"))
    win = make_window(qtbot, empty_cfg)
    win.show()
    qtbot.waitExposed(win)

    assert win.workspace is None
    assert win.current_game() == ""
    combo = win.game_combo
    assert [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())] == [("New …", mw.NEW_GAME)]
    assert combo.currentIndex() == -1

    assert win.stack.currentWidget() is win.welcome_page
    assert win.welcome_page.isVisible()
    assert win.welcome_title.text() == "Welcome to Lokingual"
    steps = win.welcome_label.text()
    assert (
        "1. Add a game: Game → New … (installed games such as RimWorld are found automatically; "
        "for engines such as RPG Maker, Ren'Py, Unity or Godot choose the game folder)."
    ) in steps
    assert ("2. Add an LLM provider: Settings → Providers → New – e.g. Claude, OpenAI, OpenRouter "
            "or a local server (Ollama, LM Studio) – and enter its API key.") in steps
    assert "3. Scan the game, then Translate, Review and Deploy." in steps

    assert win.welcome_add_game_btn.isVisible() and win.welcome_add_game_btn.isEnabled()
    assert win.welcome_add_game_btn.text() == "Add game…"
    assert win.welcome_settings_btn.isVisible() and win.welcome_settings_btn.isEnabled()
    assert win.welcome_settings_btn.text() == "Open Settings…"

    for action in (
        win.scan_action,
        win.only_active,
        win.translate_action,
        win.review_action,
        win.build_action,
        win.export_action,
        win.backfill_action,
        win.review_nav_btn,
    ):
        assert not action.isEnabled(), action
    assert win.settings_action.isEnabled() and win.game_combo.isEnabled()

    win.welcome_settings_btn.click()
    assert any(isinstance(d, sd.SettingsDialog) for d in win._dialogs)
    for d in list(win._dialogs):
        d.reject()


# ------------------------------------------------------------------ adding RimWorld via NewGameDialog
def test_adding_rimworld_via_new_game_dialog_selects_and_opens_it(qtbot, empty_cfg, isolated, monkeypatch):
    game_dir = _make_game(isolated)
    monkeypatch.setattr(
        RimWorldPlugin,
        "detect",
        lambda self, settings: [GameInstall("rimworld", str(game_dir), "1.6.4871 rev600")],
    )

    win = make_window(qtbot, empty_cfg)
    assert win.stack.currentWidget() is win.welcome_page

    seen_detected = []
    seen_plugins = []

    def accept_auto(self):
        seen_plugins.extend(self.plugin_combo.itemData(i) for i in range(self.plugin_combo.count()))
        self.plugin_combo.setCurrentIndex(self.plugin_combo.findData("rimworld"))
        assert self.plugin_combo.currentData() == "rimworld"
        seen_detected.append(self.detected_label.text())
        assert self.folder_edit.text() == ""
        assert self.add()
        return self.result()

    monkeypatch.setattr(ngd.NewGameDialog, "exec", accept_auto)
    win.welcome_add_game_btn.click()
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)

    assert {"rimworld", "rpgmaker", "renpy"} <= set(seen_plugins)
    assert seen_detected == [f"Found: {game_dir} (1.6.4871 rev600)"]
    assert empty_cfg["games"]["rimworld"] == {"added": True}
    assert Config(empty_cfg.path)["games"]["rimworld"] == {"added": True}
    assert win.current_game() == "rimworld"
    assert win.workspace is not None and win.workspace.game_id == "rimworld"
    assert win.stack.currentWidget() is win.empty_page
    assert win.scan_action.isEnabled()


def test_new_game_dialog_browse_folder_and_already_added_message(qtbot, empty_cfg, isolated, monkeypatch):
    auto_dir = _make_game(isolated / "auto")
    custom_dir = _make_game(isolated / "custom")
    wrong_dir = isolated / "wrong"
    wrong_dir.mkdir()

    def fake_detect(self, settings):
        out = []
        p = settings.get("game_path")
        if p and os.path.isfile(os.path.join(p, "Version.txt")):
            out.append(GameInstall("rimworld", os.path.realpath(p), "1.6.4871 rev600"))
        out.append(GameInstall("rimworld", os.path.realpath(str(auto_dir)), "1.6.4871 rev600"))
        return out

    monkeypatch.setattr(RimWorldPlugin, "detect", fake_detect)
    empty_cfg["games"]["rimworld"] = {"added": False, "export_dir": "/kept"}

    plugins = load_plugins()
    dlg = ngd.NewGameDialog(empty_cfg, plugins)
    qtbot.addWidget(dlg)
    dlg.plugin_combo.setCurrentIndex(dlg.plugin_combo.findData("rimworld"))
    assert dlg.plugin_combo.currentData() == "rimworld"
    assert dlg.detected_label.text() == f"Found: {os.path.realpath(str(auto_dir))} (1.6.4871 rev600)"

    # Picking a non-game folder must not fall back to the auto-detected install
    monkeypatch.setattr(ngd.QFileDialog, "getExistingDirectory", lambda *a, **k: str(wrong_dir))
    dlg.browse()
    assert not dlg.add() and "No RimWorld game found" in dlg.message_label.text()

    monkeypatch.setattr(ngd.QFileDialog, "getExistingDirectory", lambda *a, **k: str(custom_dir))
    dlg.browse()
    assert dlg.folder_edit.text() == str(custom_dir)
    assert dlg.add() and dlg.added == ["rimworld"]
    assert empty_cfg["games"]["rimworld"] == {
        "export_dir": "/kept",
        "added": True,
        "game_path": os.path.realpath(str(custom_dir)),
    }

    # Second attempt: already added -> message, nothing added
    dlg2 = ngd.NewGameDialog(empty_cfg, {"rimworld": RimWorldPlugin()})
    qtbot.addWidget(dlg2)
    assert not dlg2.ok_button.isEnabled()
    assert "already added" in dlg2.message_label.text()
    assert not dlg2.add() and dlg2.added == []


# ------------------------------------------------------------------ Settings -> Providers empty state
def test_providers_tab_empty_hint_new_and_remove_last(qtbot, empty_cfg, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    dlg = sd.SettingsDialog(empty_cfg)
    qtbot.addWidget(dlg)
    dlg.show()
    qtbot.waitExposed(dlg)
    tab = dlg.providers_tab

    expected = (
        "No provider yet. Press New to add one – for example Claude (https://api.anthropic.com), "
        "OpenAI, OpenRouter or a local server such as Ollama or LM Studio."
    )
    assert not tab.empty_hint.isHidden() and tab.empty_hint.isVisible()
    assert tab.empty_hint.text() == expected
    assert tab.form_scroll.isHidden()
    assert not tab.duplicate_btn.isEnabled() and not tab.remove_btn.isEnabled()
    assert not tab.form_dirty()

    # Pressing New hides the hint and shows the form
    tab.new_btn.click()
    assert tab.empty_hint.isHidden()
    assert not tab.form_scroll.isHidden() and tab.form_scroll.isVisible()

    # Add one provider, then remove it -> hint returns and form hides again
    tab.name_edit.setText("local")
    tab.url_edit.setText("http://localhost:11434/v1")
    tab.model_picker.setCurrentText("qwen")
    assert tab.apply_form()
    assert tab.empty_hint.isHidden() and not tab.form_scroll.isHidden()

    tab.remove_btn.click()
    assert not tab.empty_hint.isHidden() and tab.empty_hint.isVisible()
    assert tab.form_scroll.isHidden()
    assert dlg.accept()
    assert Config(empty_cfg.path)["providers"] == {}


# ------------------------------------------------------------------ Settings -> Games empty state & remove
def test_games_tab_empty_hint_and_remove_single_instance_keeps_data(qtbot, empty_cfg, isolated, monkeypatch):
    dlg_empty = sd.SettingsDialog(empty_cfg)
    qtbot.addWidget(dlg_empty)
    dlg_empty.tabs.setCurrentWidget(dlg_empty.games_tab)
    dlg_empty.show()
    qtbot.waitExposed(dlg_empty)
    gtab = dlg_empty.games_tab
    assert not gtab.empty_hint.isHidden() and gtab.empty_hint.isVisible()
    assert gtab.empty_hint.text() == "No game added yet."
    assert gtab.add_button.isVisible() and gtab.add_button.isEnabled()
    assert gtab.add_button.text() == "Add game…"
    assert gtab.scroll.isHidden()
    dlg_empty.reject()

    # Configure RimWorld with settings + data folder, then remove via Settings -> Games
    game_dir = _make_game(isolated)
    empty_cfg.game("rimworld").update({
        "added": True,
        "game_path": str(game_dir),
        "config_path": str(isolated / "rwconfig"),
        "export_dir": "/tmp/exports",
    })
    empty_cfg.save()
    folder = game_data_dir("rimworld")
    os.makedirs(folder, exist_ok=True)
    scan_path = os.path.join(folder, "scan.json")
    with open(scan_path, "w", encoding="utf-8") as f:
        f.write("{}")

    win = make_window(qtbot, empty_cfg)
    assert win.current_game() == "rimworld" and win.workspace is not None

    dlg = sd.SettingsDialog(empty_cfg, win)
    qtbot.addWidget(dlg)
    dlg.tabs.setCurrentWidget(dlg.games_tab)
    dlg.show()
    qtbot.waitExposed(dlg)
    assert dlg.games_tab.empty_hint.isHidden() and "rimworld" in dlg.games_tab.remove_buttons

    asked = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes,
    )
    dlg.games_tab.remove_buttons["rimworld"].click()
    assert asked == [
        f"Remove 'RimWorld' from Lokingual? Its translation memory and scan stay on disk in "
        f"{folder}; the game folder is not touched."
    ]
    assert not dlg.games_tab.empty_hint.isHidden()
    assert dlg.accept()

    saved = Config(empty_cfg.path)["games"]["rimworld"]
    assert saved["added"] is False
    assert saved["export_dir"] == "/tmp/exports"
    assert saved["config_path"] == str(isolated / "rwconfig")
    assert os.path.isfile(scan_path)

    win._settings_accepted()
    assert win.workspace is None and win.current_game() == ""
    assert win.stack.currentWidget() is win.welcome_page


def test_translate_without_provider_points_to_settings_providers(qtbot, workspace):
    workspace.cfg["providers"].clear()
    workspace.cfg["default_provider"] = ""
    win = make_window(qtbot, workspace.cfg)
    dlg = win.open_translate()
    assert isinstance(dlg, TranslateDialog)
    assert not dlg.notice.isHidden()
    assert "Settings → Providers" in dlg.notice.text()
    assert not dlg.start_btn.isEnabled()
    dlg.close()
