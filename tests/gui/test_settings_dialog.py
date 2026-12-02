import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QLineEdit, QMessageBox, QPushButton

from lokingual.core import secrets as keystore
from lokingual.core.config import Config
from lokingual.gui.settings_dialog import ProviderError, SettingsDialog, parse_provider, price_text, validate_url

_REAL_GET_KEY = keystore.get_key
_REAL_KEYRING_KEY = keystore._keyring_key


@pytest.fixture
def warnings(monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: shown.append(a[2]) or QMessageBox.StandardButton.Ok)
    return shown


@pytest.fixture
def new_cfg(cfg):
    """The fixture config in the current schema: fake = fake-model (one provider = one model)."""
    cfg["providers"] = {"fake": {"url": "http://fake.invalid/v1", "model": "fake-model"}}
    cfg["default_provider"] = "fake"
    cfg.save()
    return cfg


@pytest.fixture
def dialog(qtbot, new_cfg):
    dlg = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg)
    return dlg


def fill(tab, name, url, model="", price=None):
    """price: (in, out) as typed into the In/Out fields (USD per 1M tokens)."""
    tab.name_edit.setText(name)
    tab.url_edit.setText(url)
    tab.model_picker.setCurrentText(model)
    if price is not None:
        tab.set_price(*price)


def reload(cfg):
    return Config(cfg.path)


# ---------------------------------------------------------------- basics
def test_old_config_is_migrated_one_provider_per_model(qtbot, cfg, warnings):
    """conftest's provider still lists two models: the dialog shows one provider per model."""
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    assert sorted(tab.providers) == ["fake", "fake · fake-fallback"]
    assert tab.current == "fake" and tab.form_model() == "fake-model" and not tab.form_dirty()
    # the source key only lives in LOKINGUAL_KEY_FAKE: never persisted into the keyring, flagged instead
    assert keystore.get_key("fake · fake-fallback") == ""
    assert sorted(dlg.draft["providers"]) == ["fake", "fake · fake-fallback"]
    assert "fake · fake-fallback" not in cfg["providers"] and "keys_to_reenter" not in cfg
    dlg.accept()
    assert cfg["keys_to_reenter"] == ["fake · fake-fallback"]
    saved = reload(cfg)["providers"]
    assert saved["fake"] == {"url": "http://fake.invalid/v1", "model": "fake-model"}
    assert saved["fake · fake-fallback"] == {"url": "http://fake.invalid/v1", "model": "fake-fallback"}
    assert not warnings


def test_add_provider_persists_after_ok(dialog, new_cfg, warnings):
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "local", "http://localhost:11434/v1/", "qwen", ("0.5", "1.25"))
    assert tab.apply_form()
    tab.default_combo.setCurrentText("local")
    dialog.accept()
    saved = reload(new_cfg)
    assert saved["providers"]["local"] == {"url": "http://localhost:11434/v1", "model": "qwen",
                                           "price": {"in": 0.5, "out": 1.25}}
    assert saved["default_provider"] == "local"
    assert "fake" in saved["providers"] and not warnings


def test_edit_and_rename_provider(dialog, new_cfg, warnings):
    tab = dialog.providers_tab
    assert tab.current == "fake"
    fill(tab, "renamed", "https://other.invalid/v1", "m1")
    dialog.accept()                                 # OK applies pending form edits
    saved = reload(new_cfg)
    assert "fake" not in saved["providers"]
    assert saved["providers"]["renamed"] == {"url": "https://other.invalid/v1", "model": "m1"}
    assert saved["default_provider"] == "renamed"


def test_cancel_discards_all_changes(dialog, new_cfg, warnings):
    before = reload(new_cfg)
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "x", "https://x.invalid", "m")
    tab.apply_form()
    dialog.games_tab.path_edits["rimworld"].setText("/somewhere/else")
    dialog.general_tab.batch_spin.setValue(5000)
    dialog.reject()
    assert "x" not in new_cfg["providers"] and new_cfg["batch_tokens"] == before["batch_tokens"]
    assert dict(reload(new_cfg)) == dict(before)


@pytest.mark.parametrize("url, fragment", [
    ("ftp://nope", "http"), ("", "Enter the provider URL"), ("http://", "host"), ("https:///v1", "host"),
    ("http://ho st/v1", "spaces"), ("http://host:abc/v1", "port"), ("http://host:99999", "port"),
    ("localhost:8080", "http"), ("http//host", "http"),
])
def test_invalid_url_blocked(dialog, new_cfg, warnings, url, fragment):
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "bad", url, "m")
    assert not tab.apply_form()
    assert warnings and fragment in warnings[-1]
    dialog.accept()                                 # pending invalid form blocks OK
    assert dialog.result() != SettingsDialog.DialogCode.Accepted
    assert "bad" not in reload(new_cfg)["providers"]


def test_url_validation_normalises():
    assert validate_url(" https://api.example.com/v1/ ") == "https://api.example.com/v1"
    assert validate_url("http://127.0.0.1:4000") == "http://127.0.0.1:4000"
    assert validate_url("HTTPS://Host.invalid/v1//") == "HTTPS://Host.invalid/v1"
    with pytest.raises(ProviderError):
        validate_url("mailto:x@y")


def test_duplicate_and_empty_names_blocked(dialog, warnings):
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "fake", "https://a.invalid", "m")
    assert not tab.apply_form()
    fill(tab, "  ", "https://a.invalid", "m")
    assert not tab.apply_form()
    assert len(warnings) == 2


# ---------------------------------------------------------------- prices
def test_one_price_side_is_never_invented(dialog, warnings):
    tab = dialog.providers_tab
    tab.set_price("2.5", "")                        # only In typed
    assert tab.price_out_edit.text() == ""          # Out stays empty (no 0 invented)
    assert tab.form_price() is None and "both" in tab.price_status.text()
    assert not tab.apply_form() and "both" in warnings[-1]
    tab.set_price("", "")
    assert tab.apply_form() and "price" not in tab.providers["fake"]
    tab.set_price("0", "3")
    assert tab.apply_form() and tab.providers["fake"]["price"] == {"in": 0.0, "out": 3.0}


def test_invalid_price_text(dialog, warnings):
    tab = dialog.providers_tab
    tab.set_price("abc", "1")
    assert not tab.apply_form() and "number" in warnings[-1]
    tab.set_price("-1", "1")
    assert not tab.apply_form()
    tab.set_price("$0,80", "1.6")                   # tolerant input
    assert tab.apply_form() and tab.providers["fake"]["price"] == {"in": 0.8, "out": 1.6}


def test_parse_provider_helpers():
    name, data = parse_provider(" n ", "http://h/v1/", " m ", "", "")
    assert name == "n" and data == {"url": "http://h/v1", "model": "m"}
    with pytest.raises(ProviderError):
        parse_provider("n", "http://h", "m", "1", None)
    assert price_text(1.2345678e-06) == "0.0000012345678" and price_text(1234.56789) == "1234.56789"
    assert price_text(None) == "" and price_text(0.3) == "0.30" and price_text(3) == "3.00"


def test_loaded_price_not_dirty(qtbot, new_cfg):
    new_cfg["providers"]["fake"]["price"] = {"in": 0.0000012345678, "out": 1234.56789}
    new_cfg["providers"]["fake"]["context"] = 8192
    new_cfg.save()
    dlg = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    assert tab.price_in_edit.text() == "0.0000012345678" and tab.context_label.text() == "8,192 tokens"
    assert not tab.form_dirty()


def test_price_edit_cancel_discards(qtbot, new_cfg):
    new_cfg["providers"]["fake"]["price"] = {"in": 1.0, "out": 2.0}
    new_cfg.save()
    dlg = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    tab.set_price("9", "2")
    assert tab.form_dirty() and tab.apply_form()
    dlg.reject()
    assert reload(new_cfg)["providers"]["fake"]["price"] == {"in": 1.0, "out": 2.0}


# ---------------------------------------------------------------- API key
def test_key_field_never_prefilled(dialog):
    tab = dialog.providers_tab
    assert tab.key_edit.echoMode() == QLineEdit.EchoMode.Password
    assert tab.key_edit.text() == ""
    assert tab.key_status.text() == "Key stored"    # fixture provides a key via env for "fake"


def test_key_save_and_remove_call_secrets(dialog, new_cfg, monkeypatch):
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
    assert "sk-123" not in open(new_cfg.path).read()


def test_enter_in_key_field_saves_key_and_keeps_dialog_open(qtbot, dialog, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    dialog.show()
    tab = dialog.providers_tab
    tab.key_edit.setFocus()
    qtbot.keyClicks(tab.key_edit, "sk-enter")
    qtbot.keyClick(tab.key_edit, Qt.Key.Key_Return)
    assert keystore.get_key("fake") == "sk-enter" and tab.key_edit.text() == ""
    assert dialog.isVisible() and dialog.result() != SettingsDialog.DialogCode.Accepted


def test_enter_new_provider_key_applies_and_saves(qtbot, dialog, monkeypatch, warnings):
    dialog.show()
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "hub", "https://hub.invalid/v1", "m1")
    tab.key_edit.setText("sk-hub")
    qtbot.keyClick(tab.key_edit, Qt.Key.Key_Enter)
    assert not warnings and tab.current == "hub" and keystore.get_key("hub") == "sk-hub"
    assert dialog.isVisible()


def test_enter_never_closes_dialog_ctrl_enter_does(qtbot, dialog, new_cfg):
    dialog.show()
    tab = dialog.providers_tab
    for w in (tab.name_edit, tab.url_edit, tab.price_in_edit, dialog):
        qtbot.keyClick(w, Qt.Key.Key_Return)
    qtbot.keyClick(tab.model_picker, Qt.Key.Key_Return)
    assert dialog.isVisible() and dialog.result() != SettingsDialog.DialogCode.Accepted
    assert all(not b.autoDefault() and not b.isDefault() for b in dialog.findChildren(QPushButton))
    tab.url_edit.setText("https://changed.invalid/v1")
    qtbot.keyClick(dialog, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert dialog.result() == SettingsDialog.DialogCode.Accepted
    assert reload(new_cfg)["providers"]["fake"]["url"] == "https://changed.invalid/v1"


@pytest.mark.parametrize("choice, stored, accepted", [("save", "sk-typed", True), ("discard", "", True),
                                                       ("cancel", "", False)])
def test_ok_with_typed_unsaved_key_asks(dialog, monkeypatch, choice, stored, accepted):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    asked = []
    monkeypatch.setattr(dialog, "ask_save_typed_key", lambda: asked.append(1) or choice)
    dialog.providers_tab.key_edit.setText("sk-typed")
    dialog.accept()
    assert asked and keystore.get_key("fake") == stored
    assert (dialog.result() == SettingsDialog.DialogCode.Accepted) is accepted


def test_ok_without_typed_key_does_not_ask(dialog, monkeypatch):
    monkeypatch.setattr(dialog, "ask_save_typed_key", lambda: pytest.fail("must not ask"))
    dialog.accept()
    assert dialog.result() == SettingsDialog.DialogCode.Accepted


def test_remove_provider_offers_key_deletion(dialog, new_cfg, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-1")
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes)
    dialog.providers_tab.remove_btn.click()
    assert asked and keystore.get_key("fake") == ""
    dialog.accept()
    saved = reload(new_cfg)
    assert saved["providers"] == {} and saved["default_provider"] == ""


def test_keys_to_reenter_shown_and_cleared(qtbot, new_cfg, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    new_cfg["keys_to_reenter"] = ["fake"]
    new_cfg.save()
    dlg = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    assert "enter it again" in tab.key_status.text()
    tab.key_edit.setText("sk-new")
    assert tab.save_key()
    dlg.accept()
    assert "keys_to_reenter" not in reload(new_cfg)


# ---------------------------------------------------------------- games / general
def test_manual_game_path_saved(dialog, new_cfg, tmp_path, monkeypatch):
    folder = tmp_path / "MyGame"
    folder.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(folder))
    dialog.games_tab.browse("rimworld")
    assert dialog.games_tab.path_edits["rimworld"].text() == str(folder)
    dialog.accept()
    assert reload(new_cfg).game("rimworld")["game_path"] == str(folder)


def test_empty_game_path_means_auto(dialog, new_cfg):
    dialog.games_tab.path_edits["rimworld"].setText("")
    dialog.accept()
    saved = reload(new_cfg)
    assert "game_path" not in saved.game("rimworld")
    assert saved.game("rimworld")["config_path"]     # other plugin settings kept


def test_general_tab(dialog, new_cfg):
    gen = dialog.general_tab
    assert gen.lang_combo.currentData() == "de"
    assert gen.batch_spin.minimum() == 200 and gen.batch_spin.maximum() == 20000
    gen.lang_combo.setCurrentIndex(gen.lang_combo.findData("fr"))
    gen.batch_spin.setValue(4000)
    dialog.accept()
    saved = reload(new_cfg)
    assert saved["target_language"] == "fr" and saved["batch_tokens"] == 4000


# ---------------------------------------------------------------- unapplied edits (switch / New)
def _with_other(tab):
    tab.providers["other"] = {"url": "https://o.invalid/v1", "model": "o"}
    tab._reload_list(select="fake")


def test_switch_provider_cancel_keeps_edits(dialog, monkeypatch, warnings):
    tab = dialog.providers_tab
    _with_other(tab)
    asked = []
    monkeypatch.setattr(tab, "ask_unsaved", lambda: asked.append(1) or "cancel")
    tab.url_edit.setText("https://edited.invalid/v1")
    tab.list.setCurrentRow(1)                       # "other"
    assert asked and tab.current == "fake"
    assert tab.list.currentItem().text() == "fake"
    assert tab.url_edit.text() == "https://edited.invalid/v1"
    tab.new_btn.click()
    assert len(asked) == 2 and tab.current == "fake" and tab.url_edit.text() == "https://edited.invalid/v1"


def test_switch_provider_apply_saves_edits(dialog, monkeypatch, warnings):
    tab = dialog.providers_tab
    _with_other(tab)
    monkeypatch.setattr(tab, "ask_unsaved", lambda: "apply")
    tab.url_edit.setText("https://edited.invalid/v1")
    tab.list.setCurrentRow(1)
    assert tab.current == "other" and tab.url_edit.text() == "https://o.invalid/v1" and tab.form_model() == "o"
    assert tab.providers["fake"]["url"] == "https://edited.invalid/v1"


def test_switch_provider_apply_invalid_stays(dialog, monkeypatch, warnings):
    tab = dialog.providers_tab
    _with_other(tab)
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
    assert tab.current is None and tab.url_edit.text() == "" and tab.form_model() == ""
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
    _with_other(tab)
    monkeypatch.setattr(tab, "ask_unsaved", lambda: pytest.fail("must not ask"))
    tab.list.setCurrentRow(1)
    assert tab.current == "other"


def test_model_change_counts_as_unapplied(dialog, monkeypatch):
    tab = dialog.providers_tab
    _with_other(tab)
    asked = []
    monkeypatch.setattr(tab, "ask_unsaved", lambda: asked.append(1) or "cancel")
    tab.choose_model("extra")
    tab.list.setCurrentRow(1)
    assert asked and tab.current == "fake" and tab.form_model() == "extra"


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
    assert not tab.save_key()
    assert warnings == ["Keyring unavailable."]
    assert tab.key_status.text() == "No key" and tab.key_edit.text() == "sk-1"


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


# ---------------------------------------------------------------- providers without a model
def test_provider_without_model_is_not_dirty_and_saves(qtbot, new_cfg, warnings):
    new_cfg["providers"] = {"cli": {"url": "https://cli.invalid/v1", "model": ""}}
    new_cfg["default_provider"] = "cli"
    new_cfg.save()
    dlg = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg)
    assert not dlg.providers_tab.form_dirty()
    dlg.accept()
    assert dlg.result() == SettingsDialog.DialogCode.Accepted and not warnings
    assert reload(new_cfg)["providers"]["cli"] == {"url": "https://cli.invalid/v1", "model": ""}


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


# ---------------------------------------------------------------- model picker / load from server
SERVER_MODELS = ["claude-sonnet-4", "gpt-4o", "gpt-4o-mini", "llama3:70b", "Qwen3-GPT-oss"]


@pytest.fixture
def server_models(monkeypatch):
    """Replace OpenAICompatible.list_model_infos; records (url, key) of each call."""
    from lokingual.core.llm import ModelInfo, OpenAICompatible
    calls = []

    def list_model_infos(self, timeout=20):
        calls.append((self.base_url, self.api_key))
        return [ModelInfo(m) for m in SERVER_MODELS]
    monkeypatch.setattr(OpenAICompatible, "list_model_infos", list_model_infos)
    return calls


def load(qtbot, tab):
    tab.load_models_btn.click()
    qtbot.waitUntil(lambda: not tab.is_loading_models(), timeout=5000)


def test_load_models_fills_picker(qtbot, dialog, server_models):
    tab = dialog.providers_tab
    tab.url_edit.setText("http://proxy.invalid:4000/v1/")
    tab.load_models_btn.click()
    assert tab.is_loading_models() and not tab.load_models_btn.isEnabled()      # busy state
    qtbot.waitUntil(lambda: not tab.is_loading_models(), timeout=5000)
    assert server_models == [("http://proxy.invalid:4000/v1", "test-key")]       # stored key (env fixture)
    assert tab.model_picker.items() == SERVER_MODELS
    assert tab.load_models_btn.isEnabled() and "5 chat models" in tab.models_status.text()
    assert tab.form_model() == "fake-model"                                     # choice untouched


def test_load_models_prefers_typed_key(qtbot, dialog, server_models):
    tab = dialog.providers_tab
    tab.key_edit.setText("sk-typed")
    load(qtbot, tab)
    assert server_models == [("http://fake.invalid/v1", "sk-typed")]
    assert tab.key_edit.text() == "sk-typed"            # typing a key for loading does not save it
    assert keystore.get_key("fake") == "test-key"


def test_load_models_for_unapplied_new_provider(qtbot, dialog, server_models, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    tab = dialog.providers_tab
    tab.new_provider()
    tab.url_edit.setText("http://localhost:11434/v1")
    load(qtbot, tab)
    assert server_models == [("http://localhost:11434/v1", "")]
    assert tab.model_picker.items() == SERVER_MODELS


def test_load_models_errors_shown(qtbot, dialog, monkeypatch, warnings):
    from lokingual.core.llm import AuthError, OpenAICompatible

    def deny(self, timeout=20):
        raise AuthError("access denied (401): invalid key")
    monkeypatch.setattr(OpenAICompatible, "list_model_infos", deny)
    tab = dialog.providers_tab
    load(qtbot, tab)
    qtbot.waitUntil(lambda: bool(warnings), timeout=5000)
    assert "API key" in warnings[-1] and "401" in warnings[-1]
    assert tab.load_models_btn.isEnabled() and tab.load_models_btn.text() == "Load models"
    tab.url_edit.setText("not a url")
    tab.load_models_btn.click()
    assert not tab.is_loading_models() and "valid provider URL" in warnings[-1]


def test_typing_filters_models_substring_case_insensitive(qtbot, dialog, server_models):
    tab = dialog.providers_tab
    load(qtbot, tab)
    completer = tab.model_picker.completer()
    assert completer.filterMode() == Qt.MatchFlag.MatchContains
    assert completer.caseSensitivity() == Qt.CaseSensitivity.CaseInsensitive
    tab.model_picker.lineEdit().clear()
    qtbot.keyClicks(tab.model_picker.lineEdit(), "GPT")
    assert completer.completionPrefix() == "GPT"
    matches = [completer.completionModel().index(i, 0).data() for i in range(completer.completionCount())]
    assert matches == ["gpt-4o", "gpt-4o-mini", "Qwen3-GPT-oss"]


def test_enter_and_pick_choose_model_without_closing(qtbot, dialog, server_models):
    tab = dialog.providers_tab
    load(qtbot, tab)
    tab.model_picker.lineEdit().clear()
    qtbot.keyClicks(tab.model_picker.lineEdit(), "my-own-model")      # free text (not on the server)
    qtbot.keyClick(tab.model_picker, Qt.Key.Key_Return)
    assert tab.form_model() == "my-own-model"
    assert dialog.result() != SettingsDialog.DialogCode.Accepted       # Enter did not press OK
    tab.model_picker.completer().activated[str].emit("llama3:70b")     # picked from the search popup
    qtbot.waitUntil(lambda: tab.form_model() == "llama3:70b", timeout=2000)


# ---------------------------------------------------------------- prices / context from the server
def _infos():
    from lokingual.core.llm import ModelInfo
    return [ModelInfo("aion-2.0", 0.8, 1.6, 131072), ModelInfo("MiniMax-M3", None, None, 524288),
            ModelInfo("fake-model", 0.1, 0.2), ModelInfo("tts-model", 1.0, 1.0, None, chat=False)]


@pytest.fixture
def server_infos(monkeypatch):
    from lokingual.core.llm import OpenAICompatible
    monkeypatch.setattr(OpenAICompatible, "list_model_infos", lambda self, timeout=20: _infos())


def test_picker_shows_chat_models_with_prices_and_tooltips(qtbot, dialog, server_infos):
    tab = dialog.providers_tab
    load(qtbot, tab)
    picker = tab.model_picker
    assert picker.items() == ["aion-2.0", "MiniMax-M3", "fake-model"]          # no tts model
    assert picker.entries() == ["aion-2.0  —  In $0.80 / Out $1.60", "MiniMax-M3  —  price unknown",
                                "fake-model  —  In $0.10 / Out $0.20"]
    tip = picker.itemData(0, Qt.ItemDataRole.ToolTipRole)
    assert "aion-2.0" in tip and "$0.80" in tip and "$1.60" in tip and "131,072" in tip
    assert "Context: unknown" in picker.itemData(2, Qt.ItemDataRole.ToolTipRole)
    assert "3 chat models" in tab.models_status.text()
    # loading fills in the price of the chosen model (none set yet): an unapplied change
    assert tab.form_price() == {"in": 0.1, "out": 0.2} and tab.form_dirty()


def test_choosing_model_fills_price_and_context_and_persists(qtbot, dialog, new_cfg, server_infos):
    tab = dialog.providers_tab
    load(qtbot, tab)
    tab.model_picker.completer().activated[str].emit("aion-2.0")
    qtbot.waitUntil(lambda: tab.context_label.text() == "131,072 tokens", timeout=2000)
    assert tab.form_model() == "aion-2.0"
    assert (tab.price_in_edit.text(), tab.price_out_edit.text()) == ("0.80", "1.60")
    assert tab.context_label.text() == "131,072 tokens"
    tab.choose_model("MiniMax-M3")                                     # no price on the server: unknown
    assert tab.form_price() is None and tab.price_in_edit.text() == "" and tab.context_label.text() == "524,288 tokens"
    tab.choose_model("aion-2.0")
    dialog.accept()
    saved = reload(new_cfg)["providers"]["fake"]
    assert saved == {"url": "http://fake.invalid/v1", "model": "aion-2.0", "price": {"in": 0.8, "out": 1.6},
                     "context": 131072}


def test_manual_price_wins_over_server_price(qtbot, dialog, new_cfg, server_infos):
    tab = dialog.providers_tab
    load(qtbot, tab)
    tab.price_in_edit.clear()
    qtbot.keyClicks(tab.price_in_edit, "1.2345")                      # typed by hand: Out stays as it is
    assert tab.price_out_edit.text() == "0.20"
    tab.choose_model("aion-2.0")
    assert (tab.price_in_edit.text(), tab.price_out_edit.text()) == ("1.2345", "0.20")
    dialog.accept()
    assert reload(new_cfg)["providers"]["fake"]["price"] == {"in": 1.2345, "out": 0.2}


# ---------------------------------------------------------------- duplicate
def test_duplicate_copies_url_and_key_on_ok(qtbot, dialog, new_cfg, server_infos, monkeypatch, warnings):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-fake")
    dialog.show()
    tab = dialog.providers_tab
    tab.duplicate_btn.click()
    qtbot.waitUntil(lambda: not tab.is_loading_models(), timeout=5000)   # model list loaded for picking
    assert tab.current is None and tab.url_edit.text() == "http://fake.invalid/v1"
    assert tab.name_edit.text() == "fake (copy)" and "copied" in tab.key_status.text()
    assert tab.model_picker.items() == ["aion-2.0", "MiniMax-M3", "fake-model"]
    tab.model_picker.completer().activated[str].emit("aion-2.0")
    qtbot.waitUntil(lambda: tab.name_edit.text() == "fake · aion-2.0", timeout=2000)   # follows the model
    assert tab.form_price() == {"in": 0.8, "out": 1.6}
    assert tab.apply_form() and tab.current == "fake · aion-2.0"
    assert keystore.get_key("fake · aion-2.0") == ""                   # copied on OK, not before
    assert "copied when you press OK" in tab.key_status.text()
    dialog.accept()
    assert keystore.get_key("fake · aion-2.0") == "sk-fake" and not warnings
    saved = reload(new_cfg)["providers"]
    assert saved["fake · aion-2.0"] == {"url": "http://fake.invalid/v1", "model": "aion-2.0",
                                        "price": {"in": 0.8, "out": 1.6}, "context": 131072}
    assert saved["fake"]["model"] == "fake-model"


def test_duplicate_name_is_editable_and_cancel_copies_nothing(qtbot, dialog, new_cfg, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-fake")
    tab = dialog.providers_tab
    tab.duplicate_provider()
    assert tab.form_dirty()
    tab.name_edit.clear()
    from PySide6.QtTest import QTest
    QTest.keyClicks(tab.name_edit, "my copy")                         # edited by hand: kept
    tab.choose_model("other/model-x")
    assert tab.name_edit.text() == "my copy"
    assert tab.apply_form()
    dialog.reject()
    assert keystore.get_key("my copy") == "" and "my copy" not in reload(new_cfg)["providers"]


def test_duplicate_key_copy_failure_marks_reenter(qtbot, dialog, new_cfg, monkeypatch, warnings):
    keystore.set_key("fake", "sk-fake")
    tab = dialog.providers_tab
    tab.duplicate_provider()
    tab.choose_model("m2")
    assert tab.apply_form()

    def fail(*a):
        raise keystore.SecretsError("Keyring unavailable.")
    monkeypatch.setattr(keystore, "set_key", fail)
    dialog.accept()
    assert warnings and "fake · m2" in warnings[-1]
    assert reload(new_cfg)["keys_to_reenter"] == ["fake · m2"]


def test_duplicate_own_key_replaces_copy(qtbot, dialog, monkeypatch):
    tab = dialog.providers_tab
    tab.duplicate_provider()
    tab.choose_model("m2")
    tab.key_edit.setText("sk-own")
    assert tab.save_key()
    dialog.accept()
    assert keystore.get_key("fake · m2") == "sk-own"


# ---------------------------------------------------------------- layout
def test_buttons_not_clipped_at_default_size(qtbot, dialog):
    dialog.show()
    qtbot.waitExposed(dialog)
    tab = dialog.providers_tab
    for b in (tab.new_btn, tab.duplicate_btn, tab.remove_btn, tab.load_models_btn, tab.apply_btn,
              tab.save_key_btn, tab.remove_key_btn):
        assert b.width() >= b.sizeHint().width(), b.text()
    assert not hasattr(tab, "model_up_btn") and not hasattr(tab, "models_list")


def test_duplicate_of_unsaved_duplicate_gets_original_key(dialog, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-fake")
    tab = dialog.providers_tab
    tab.duplicate_provider()
    tab.choose_model("m2")
    assert tab.apply_form() and tab.current == "fake · m2"
    tab.duplicate_provider()
    tab.choose_model("m3")
    assert tab.name_edit.text() == "fake · m2 · m3" and tab._fetch_key() == "sk-fake"
    assert tab.apply_form()
    dialog.accept()
    assert keystore.get_key("fake · m2") == "sk-fake" and keystore.get_key("fake · m2 · m3") == "sk-fake"


def test_duplicate_then_rename_source_with_key_move_keeps_copy_key(dialog, monkeypatch, warnings):
    """Duplicate 'fake', then rename 'fake' and move its key: the copy still gets the key on OK."""
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-fake")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    tab = dialog.providers_tab
    tab.duplicate_provider()
    tab.choose_model("m2")
    assert tab.apply_form() and tab.current == "fake · m2"
    tab.list.setCurrentRow(list(tab.providers).index("fake"))
    tab.name_edit.setText("fake2")
    assert tab.apply_form()
    assert keystore.get_key("fake2") == "sk-fake" and keystore.get_key("fake") == ""
    dialog.accept()
    assert keystore.get_key("fake · m2") == "sk-fake" and not warnings
    assert "keys_to_reenter" not in reload(dialog.cfg)


def test_duplicate_of_env_only_key_is_flagged_not_persisted(dialog, warnings):
    """The source key only lives in LOKINGUAL_KEY_FAKE: it is not written to the keyring."""
    tab = dialog.providers_tab
    tab.duplicate_provider()
    tab.choose_model("m2")
    assert tab.apply_form()
    dialog.accept()
    assert keystore.get_key("fake · m2") == ""
    assert warnings and "fake · m2" in warnings[-1]
    assert reload(dialog.cfg)["keys_to_reenter"] == ["fake · m2"]


def test_provider_list_never_scrolls_sideways_and_shows_model(qtbot, dialog):
    tab = dialog.providers_tab
    long = "hub · dolphin-mistral-24b-venice-edition"
    tab.providers[long] = {"url": "http://fake.invalid/v1",
                           "model": "openrouter/cognitivecomputations/dolphin-mistral-24b-venice-edition"}
    tab._reload_list("fake")
    dialog.show()
    qtbot.waitExposed(dialog)
    L = tab.list
    assert L.horizontalScrollBar().maximum() == 0
    for i in range(L.count()):
        assert L.visualItemRect(L.item(i)).right() <= L.viewport().width()


def test_small_settings_dialog_scrolls_instead_of_squashing(qtbot, dialog):
    dialog.resize(700, 500)
    dialog.show()
    qtbot.waitExposed(dialog)
    tab = dialog.providers_tab
    for w in (tab.model_picker, tab.load_models_btn, tab.price_in_edit, tab.price_out_edit):
        assert w.height() >= w.minimumSizeHint().height(), w
    assert dialog.height() <= 520


def test_old_config_cancel_leaves_cfg_and_keyring_unchanged(qtbot, cfg, monkeypatch, warnings):
    import copy
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    keystore.set_key("fake", "sk-stored")
    before = copy.deepcopy(dict(cfg))
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    assert sorted(dlg.draft["providers"]) == ["fake", "fake · fake-fallback"]
    assert keystore.get_key("fake · fake-fallback") == ""
    dlg.reject()
    assert dict(cfg) == before
    assert keystore.get_key("fake · fake-fallback") == ""
    # Accepting copies the deferred keyring key
    dlg2 = SettingsDialog(cfg)
    qtbot.addWidget(dlg2)
    dlg2.accept()
    assert keystore.get_key("fake · fake-fallback") == "sk-stored"
    assert sorted(cfg["providers"]) == ["fake", "fake · fake-fallback"]
    assert not warnings


def test_old_config_with_locked_keyring_marks_reenter_in_draft(qtbot, cfg, monkeypatch):
    import copy
    cfg["providers"]["fake"]["models"] = ["fake-model", "fake-fallback", "third-model"]
    before = copy.deepcopy(dict(cfg))
    monkeypatch.setattr(keystore, "get_key", lambda _p: (_ for _ in ()).throw(keystore.SecretsError("locked")))
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    assert sorted(dlg.draft["providers"]) == ["fake", "fake · fake-fallback", "fake · third-model"]
    assert dlg.draft["keys_to_reenter"] == ["fake · fake-fallback", "fake · third-model"]
    assert dict(cfg) == before


def test_old_config_with_keyring_get_password_raising_marks_reenter_in_draft(qtbot, cfg, monkeypatch):
    import copy
    import keyring

    cfg["providers"]["fake"]["models"] = ["fake-model", "fake-fallback", "third-model"]
    before = copy.deepcopy(dict(cfg))
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE", raising=False)
    monkeypatch.setattr(keystore, "get_key", _REAL_GET_KEY)
    monkeypatch.setattr(keystore, "_keyring_key", _REAL_KEYRING_KEY)
    monkeypatch.setattr(keyring, "get_password",
                        lambda *_a: (_ for _ in ()).throw(RuntimeError("keyring daemon locked")))
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    assert keystore.last_error and "keyring daemon locked" in keystore.last_error
    assert sorted(dlg.draft["providers"]) == ["fake", "fake · fake-fallback", "fake · third-model"]
    assert dlg.draft["keys_to_reenter"] == ["fake · fake-fallback", "fake · third-model"]
    assert dict(cfg) == before


def test_settings_save_error_restores_cfg_and_keeps_dialog_open(dialog, new_cfg, monkeypatch):
    import copy
    before = copy.deepcopy(dict(new_cfg))
    errors = []
    monkeypatch.setattr(QMessageBox, "critical",
                        lambda _parent, title, text: errors.append((title, text)) or QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(new_cfg, "save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    dialog.show()
    dialog.general_tab.batch_spin.setValue(4500)
    assert dialog.accept() is False
    assert errors and errors[0][0] == "Could not save"
    assert "disk full" in errors[0][1] and "Your change is kept in this window; try again." in errors[0][1]
    assert dict(new_cfg) == before
    assert dialog.isVisible() and dialog.result() != SettingsDialog.DialogCode.Accepted


def test_url_rejects_credentials_query_and_fragment():
    for bad in ("https://user:pass@api.example.com/v1", "https://sk-key@api.example.com/v1",
                "http://:secret@api.example.com/v1"):
        with pytest.raises(ProviderError) as exc:
            validate_url(bad)
        assert str(exc.value) == "Do not put credentials in the URL – use the API key field."
    for bad in ("https://api.example.com/v1?api_key=1", "https://api.example.com/v1?",
                "https://api.example.com/v1#frag", "https://api.example.com/v1#"):
        with pytest.raises(ProviderError):
            validate_url(bad)


def test_url_inline_cleartext_warning(dialog):
    tab = dialog.providers_tab
    assert tab.url_warning.property("role") == "warning"
    for remote in ("http://api.example.com/v1", "http://8.8.8.8:8000/v1", "http://[2001:4860:4860::8888]/v1"):
        tab.url_edit.setText(remote)
        assert not tab.url_warning.isHidden(), remote
        assert tab.url_warning.text() == "Unencrypted connection: the API key is sent in clear text."
    for safe in ("https://api.example.com/v1", "http://localhost:11434/v1", "http://ollama:11434/v1",
                 "http://127.0.0.1:8080/v1", "http://[::1]:8080/v1", "http://192.168.1.5:8080/v1",
                 "http://10.0.0.2/v1", ""):
        tab.url_edit.setText(safe)
        assert tab.url_warning.isHidden(), safe


def test_parse_price_thousands_and_decimal_separators():
    from lokingual.gui.settings_dialog import parse_price
    assert parse_price("$0,80") == pytest.approx(0.8)
    assert parse_price("0,80") == pytest.approx(0.8)
    assert parse_price("1,5") == pytest.approx(1.5)
    assert parse_price("0,125") == pytest.approx(0.125)
    assert parse_price("1,000") == pytest.approx(1000.0)
    assert parse_price("12,500") == pytest.approx(12500.0)
    assert parse_price("1,000,000") == pytest.approx(1_000_000.0)
    assert parse_price("1,234.50") == pytest.approx(1234.5)
    assert parse_price("1.234,50") == pytest.approx(1234.5)
    for invalid in ("1,2,3", "12,34.50", "1.23,45", "1234,567.89"):
        with pytest.raises(ProviderError):
            parse_price(invalid, "input")


def test_load_models_after_dialog_closed_shows_no_message_boxes(qtbot, new_cfg, monkeypatch):
    import threading
    from lokingual.core.llm import AuthError, OpenAICompatible
    from lokingual.gui import model_picker
    boxes = []
    for kind in ("warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, kind,
                            lambda *a, _k=kind, **kw: boxes.append((_k, a)) or QMessageBox.StandardButton.Ok)
    entered, release = threading.Event(), threading.Event()

    def slow_fail(self, timeout=20):
        entered.set()
        release.wait(5)
        raise AuthError("401 unauthorized")

    monkeypatch.setattr(OpenAICompatible, "list_model_infos", slow_fail)
    dlg = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.providers_tab.load_models()
    assert entered.wait(5)
    assert dlg.active_jobs() and model_picker.active_jobs()
    dlg.reject()
    release.set()
    qtbot.waitUntil(lambda: not model_picker.active_jobs(), timeout=5000)
    assert boxes == []


def test_probe_result_dialog_row_specs_uses_result_data(qtbot):
    from lokingual.core import reasoning
    from lokingual.gui.settings_dialog import ProbeResultDialog
    base = reasoning.VariantResult("baseline", "baseline", reasoning_tokens=200, completion_tokens=220,
                                   prompt_tokens=40, seconds=1.0, output="ok", output_ok=True)
    decoy = reasoning.VariantResult("decoy", "variant chosen decoy", reasoning_tokens=0, completion_tokens=20,
                                    prompt_tokens=40, seconds=0.5, output="ok", output_ok=True)
    real_off = next(v for v in reasoning.VARIANTS if v.name == "thinking_disabled")
    chosen_res = reasoning.VariantResult("thinking_disabled", real_off.label, reasoning_tokens=0,
                                         completion_tokens=20, prompt_tokens=40, seconds=0.5,
                                         output="ok", output_ok=True)
    eff = reasoning.VariantResult("reasoning_effort", "reasoning_effort", level="low", reasoning_tokens=10,
                                  completion_tokens=30, prompt_tokens=40, seconds=0.6, output="ok", output_ok=True)
    result = reasoning.ProbeResult("m", base, [decoy, chosen_res], [eff], off=real_off,
                                   effort={"low": {"reasoning_effort": "low"}}, effort_variant="reasoning_effort")
    specs = ProbeResultDialog._row_specs(result)
    rows = ProbeResultDialog.rows(result)
    assert rows == [cells for cells, _ in specs]
    assert [flag for _, flag in specs] == [False, False, True, True]
    dlg = ProbeResultDialog(result)
    qtbot.addWidget(dlg)
    assert not dlg.table.item(1, 0).font().bold()
    assert dlg.table.item(2, 0).font().bold()
    assert dlg.table.item(3, 0).font().bold()
