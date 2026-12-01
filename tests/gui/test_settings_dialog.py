import pytest
from PySide6.QtWidgets import QFileDialog, QLineEdit, QMessageBox

from lokingual.core import secrets as keystore
from lokingual.core.config import Config
from lokingual.gui.settings_dialog import SettingsDialog


@pytest.fixture
def warnings(monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: shown.append(a[2]) or QMessageBox.StandardButton.Ok)
    return shown


@pytest.fixture
def dialog(qtbot, cfg):
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    return dlg


def fill(tab, name, url, models, price=""):
    tab.name_edit.setText(name)
    tab.url_edit.setText(url)
    tab.models_edit.setText(models)
    tab.price_edit.setText(price)


def reload(cfg):
    return Config(cfg.path)


def test_add_provider_persists_after_ok(dialog, cfg, warnings):
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "local", "http://localhost:11434/v1", "llama, qwen", "0.5")
    assert tab.apply_form()
    tab.default_combo.setCurrentText("local")
    dialog.accept()
    saved = reload(cfg)
    assert saved["providers"]["local"] == {"url": "http://localhost:11434/v1", "models": ["llama", "qwen"],
                                           "price_per_1k": 0.5}
    assert saved["default_provider"] == "local"
    assert "fake" in saved["providers"] and not warnings


def test_edit_and_rename_provider(dialog, cfg, warnings):
    tab = dialog.providers_tab
    assert tab.current == "fake"
    fill(tab, "renamed", "https://other.invalid/v1", "m1")
    dialog.accept()                                 # OK applies pending form edits
    saved = reload(cfg)
    assert "fake" not in saved["providers"]
    assert saved["providers"]["renamed"] == {"url": "https://other.invalid/v1", "models": ["m1"]}
    assert saved["default_provider"] == "renamed"


def test_cancel_discards_all_changes(dialog, cfg, warnings):
    before = reload(cfg)
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "x", "https://x.invalid", "m")
    tab.apply_form()
    dialog.games_tab.path_edits["rimworld"].setText("/somewhere/else")
    dialog.general_tab.batch_spin.setValue(5000)
    dialog.reject()
    assert "x" not in cfg["providers"] and cfg["batch_tokens"] == before["batch_tokens"]
    assert dict(reload(cfg)) == dict(before)


def test_invalid_url_blocked(dialog, cfg, warnings):
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "bad", "ftp://nope", "m")
    assert not tab.apply_form()
    assert warnings and "http" in warnings[-1]
    dialog.accept()                                 # pending invalid form blocks OK
    assert dialog.result() != SettingsDialog.DialogCode.Accepted
    assert "bad" not in reload(cfg)["providers"]


def test_duplicate_and_empty_names_blocked(dialog, warnings):
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "fake", "https://a.invalid", "m")
    assert not tab.apply_form()
    fill(tab, "  ", "https://a.invalid", "m")
    assert not tab.apply_form()
    assert len(warnings) == 2


def test_key_field_never_prefilled(dialog):
    tab = dialog.providers_tab
    assert tab.key_edit.echoMode() == QLineEdit.EchoMode.Password
    assert tab.key_edit.text() == ""
    assert tab.key_status.text() == "Key stored"    # fixture provides a key via env for "fake"


def test_key_save_and_remove_call_secrets(dialog, cfg, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    tab = dialog.providers_tab
    tab._update_key_state()
    assert tab.key_status.text() == "No key"
    tab.key_edit.setText("sk-123")
    tab.save_key_btn.click()
    assert keystore.get_key("fake") == "sk-123"
    assert tab.key_status.text() == "Key stored" and tab.key_edit.text() == ""
    tab.remove_key_btn.click()
    assert keystore.get_key("fake") == ""
    assert tab.key_status.text() == "No key"
    assert "sk-123" not in open(cfg.path).read()


def test_remove_provider_offers_key_deletion(dialog, cfg, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-1")
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes)
    dialog.providers_tab.remove_provider()
    assert asked and keystore.get_key("fake") == ""
    dialog.accept()
    saved = reload(cfg)
    assert saved["providers"] == {} and saved["default_provider"] == ""


def test_manual_game_path_saved(dialog, cfg, tmp_path, monkeypatch):
    folder = tmp_path / "MyGame"
    folder.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(folder))
    dialog.games_tab.browse("rimworld")
    assert dialog.games_tab.path_edits["rimworld"].text() == str(folder)
    dialog.accept()
    assert reload(cfg).game("rimworld")["game_path"] == str(folder)


def test_empty_game_path_means_auto(dialog, cfg):
    dialog.games_tab.path_edits["rimworld"].setText("")
    dialog.accept()
    saved = reload(cfg)
    assert "game_path" not in saved.game("rimworld")
    assert saved.game("rimworld")["config_path"]     # other plugin settings kept


def test_general_tab(dialog, cfg):
    gen = dialog.general_tab
    assert gen.lang_combo.currentData() == "de"
    assert gen.batch_spin.minimum() == 200 and gen.batch_spin.maximum() == 20000
    gen.lang_combo.setCurrentIndex(gen.lang_combo.findData("fr"))
    gen.batch_spin.setValue(4000)
    dialog.accept()
    saved = reload(cfg)
    assert saved["target_language"] == "fr" and saved["batch_tokens"] == 4000


# ---------------------------------------------------------------- unapplied edits (switch / New)
def test_switch_provider_cancel_keeps_edits(dialog, monkeypatch, warnings):
    tab = dialog.providers_tab
    tab.providers["other"] = {"url": "https://o.invalid/v1"}
    tab._reload_list(select="fake")
    asked = []
    monkeypatch.setattr(tab, "ask_unsaved", lambda: asked.append(1) or "cancel")
    tab.url_edit.setText("https://edited.invalid/v1")
    tab.list.setCurrentRow(1)                       # "other"
    assert asked and tab.current == "fake"
    assert tab.list.currentItem().text() == "fake"
    assert tab.url_edit.text() == "https://edited.invalid/v1"
    tab.new_btn.click()
    assert len(asked) == 2 and tab.current == "fake" and tab.url_edit.text() == "https://edited.invalid/v1"


def test_switch_provider_apply_saves_edits(dialog, cfg, monkeypatch, warnings):
    tab = dialog.providers_tab
    tab.providers["other"] = {"url": "https://o.invalid/v1"}
    tab._reload_list(select="fake")
    monkeypatch.setattr(tab, "ask_unsaved", lambda: "apply")
    tab.url_edit.setText("https://edited.invalid/v1")
    tab.list.setCurrentRow(1)
    assert tab.current == "other" and tab.url_edit.text() == "https://o.invalid/v1"
    assert tab.providers["fake"]["url"] == "https://edited.invalid/v1"


def test_switch_provider_apply_invalid_stays(dialog, monkeypatch, warnings):
    tab = dialog.providers_tab
    tab.providers["other"] = {"url": "https://o.invalid/v1"}
    tab._reload_list(select="fake")
    monkeypatch.setattr(tab, "ask_unsaved", lambda: "apply")
    tab.url_edit.setText("ftp://bad")
    tab.list.setCurrentRow(1)
    assert warnings and tab.current == "fake" and tab.url_edit.text() == "ftp://bad"
    assert tab.list.currentItem().text() == "fake"


def test_new_discard_drops_edits(dialog, monkeypatch):
    tab = dialog.providers_tab
    monkeypatch.setattr(tab, "ask_unsaved", lambda: "discard")
    tab.url_edit.setText("https://edited.invalid/v1")
    tab.new_btn.click()
    assert tab.current is None and tab.url_edit.text() == ""
    assert tab.providers["fake"]["url"] == "http://fake.invalid/v1"


def test_unsaved_new_provider_asked_before_switch(dialog, monkeypatch):
    tab = dialog.providers_tab
    asked = []
    monkeypatch.setattr(tab, "ask_unsaved", lambda: asked.append(1) or "cancel")
    tab.new_btn.click()                             # clean form: no question
    assert not asked
    fill(tab, "draft", "https://d.invalid", "")
    tab.list.setCurrentRow(0)
    assert asked and tab.current is None and tab.name_edit.text() == "draft"
    assert tab.list.currentRow() == -1


def test_clean_form_switches_without_question(dialog, monkeypatch):
    tab = dialog.providers_tab
    tab.providers["other"] = {"url": "https://o.invalid/v1"}
    tab._reload_list(select="fake")
    monkeypatch.setattr(tab, "ask_unsaved", lambda: pytest.fail("must not ask"))
    tab.list.setCurrentRow(1)
    assert tab.current == "other"


# ---------------------------------------------------------------- keyring unavailable
def _broken_keyring(monkeypatch):
    def fail(*a):
        raise keystore.SecretsError("Keyring unavailable.")
    monkeypatch.setattr(keystore, "set_key", fail)
    monkeypatch.setattr(keystore, "delete_key", fail)


def test_save_key_keyring_unavailable(dialog, monkeypatch, warnings):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    _broken_keyring(monkeypatch)
    tab = dialog.providers_tab
    tab._update_key_state()
    tab.key_edit.setText("sk-1")
    tab.save_key()
    assert warnings == ["Keyring unavailable."]
    assert tab.key_status.text() == "No key"


def test_remove_key_keyring_unavailable(dialog, monkeypatch, warnings):
    tab = dialog.providers_tab                      # key "fake" comes from the env fixture
    _broken_keyring(monkeypatch)
    tab.remove_key()
    assert warnings == ["Keyring unavailable."]
    assert tab.key_status.text() == "Key stored"


def test_save_key_unexpected_error(dialog, monkeypatch, warnings):
    monkeypatch.setattr(keystore, "set_key", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    tab = dialog.providers_tab
    tab.key_edit.setText("sk-1")
    tab.save_key()
    assert warnings and "boom" in warnings[0]


# ---------------------------------------------------------------- providers without models (CLI format)
def test_provider_without_models_is_not_dirty_and_saves(qtbot, cfg, warnings):
    cfg["providers"] = {"cli": {"url": "https://cli.invalid/v1"}}
    cfg["default_provider"] = "cli"
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    assert not dlg.providers_tab.form_dirty()
    dlg.accept()
    assert dlg.result() == SettingsDialog.DialogCode.Accepted and not warnings
    assert reload(cfg)["providers"]["cli"] == {"url": "https://cli.invalid/v1"}


def test_add_provider_without_models(dialog, cfg, warnings):
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "nomodels", "https://n.invalid/v1", "  ")
    assert tab.apply_form() and not warnings
    dialog.accept()
    assert reload(cfg)["providers"]["nomodels"] == {"url": "https://n.invalid/v1"}


def test_loaded_price_not_dirty(qtbot, cfg):
    cfg["providers"]["fake"]["price_per_1k"] = 0.0000012345678
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    assert not dlg.providers_tab.form_dirty()


def test_rename_offers_key_move(dialog, monkeypatch, warnings):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-old")
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes)
    tab = dialog.providers_tab
    tab.name_edit.setText("renamed")
    assert tab.apply_form()
    assert asked and keystore.get_key("renamed") == "sk-old" and keystore.get_key("fake") == ""
    assert tab.key_status.text() == "Key stored"


def test_rename_key_move_declined(dialog, monkeypatch, warnings):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-old")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    tab = dialog.providers_tab
    tab.name_edit.setText("renamed")
    assert tab.apply_form()
    assert keystore.get_key("fake") == "sk-old" and keystore.get_key("renamed") == ""


def test_rename_key_move_keyring_unavailable(dialog, monkeypatch, warnings):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-old")
    _broken_keyring(monkeypatch)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    tab = dialog.providers_tab
    tab.name_edit.setText("renamed")
    assert tab.apply_form()                         # rename itself still succeeds
    assert warnings == ["Keyring unavailable."] and "renamed" in tab.providers
    assert keystore.get_key("fake") == "sk-old"


def test_apply_keeps_unknown_provider_settings(dialog):
    tab = dialog.providers_tab
    tab.providers["fake"]["timeout"] = 30
    tab.url_edit.setText("https://edited.invalid/v1")
    assert tab.apply_form()
    assert tab.providers["fake"]["timeout"] == 30
