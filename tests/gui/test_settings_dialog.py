import pytest
from PySide6.QtCore import Qt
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


def fill(tab, name, url, models, prices=None):
    """prices: {model: (in, out)} USD per 1M tokens, entered via the In/Out spin boxes."""
    tab.name_edit.setText(name)
    tab.url_edit.setText(url)
    tab.set_form_models([m.strip() for m in models.split(",") if m.strip()])
    for model, (p_in, p_out) in (prices or {}).items():
        tab.models_list.setCurrentRow(tab.form_models().index(model))
        tab.price_in_spin.setValue(p_in)
        tab.price_out_spin.setValue(p_out)


def reload(cfg):
    return Config(cfg.path)


def test_add_provider_persists_after_ok(dialog, cfg, warnings):
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "local", "http://localhost:11434/v1", "llama, qwen", {"qwen": (0.5, 1.25)})
    assert tab.apply_form()
    tab.default_combo.setCurrentText("local")
    dialog.accept()
    saved = reload(cfg)
    assert saved["providers"]["local"] == {"url": "http://localhost:11434/v1", "models": ["llama", "qwen"],
                                           "prices": {"qwen": {"in": 0.5, "out": 1.25}}}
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
    cfg["providers"]["fake"]["prices"] = {"fake-model": {"in": 0.0000012345678, "out": 1234.56789},
                                          "not-listed": {"in": 1, "out": 2}, "fake-fallback": "garbage"}
    cfg["providers"]["fake"]["context"] = {"fake-model": 8192}
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    assert not tab.form_dirty()
    tab.models_list.setCurrentRow(0)                # showing the price in the editors changes nothing
    assert not tab.form_dirty()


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
    assert tab.form_models() == ["fake-model", "fake-fallback"]                 # selection untouched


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
    assert not tab.is_loading_models() and "http" in warnings[-1]


def test_typing_filters_models_substring_case_insensitive(qtbot, dialog, server_models):
    tab = dialog.providers_tab
    load(qtbot, tab)
    completer = tab.model_picker.completer()
    assert completer.filterMode() == Qt.MatchFlag.MatchContains
    assert completer.caseSensitivity() == Qt.CaseSensitivity.CaseInsensitive
    qtbot.keyClicks(tab.model_picker.lineEdit(), "GPT")
    assert completer.completionPrefix() == "GPT"
    matches = [completer.completionModel().index(i, 0).data() for i in range(completer.completionCount())]
    assert matches == ["gpt-4o", "gpt-4o-mini", "Qwen3-GPT-oss"]


def test_enter_and_pick_add_models_without_closing(qtbot, dialog, cfg, server_models):
    tab = dialog.providers_tab
    load(qtbot, tab)
    qtbot.keyClicks(tab.model_picker.lineEdit(), "my-own-model")      # free text (not on the server)
    qtbot.keyClick(tab.model_picker, Qt.Key.Key_Return)
    assert tab.form_models()[-1] == "my-own-model" and tab.model_picker.currentText() == ""
    assert dialog.result() != SettingsDialog.DialogCode.Accepted       # Enter did not press OK
    tab.model_picker.completer().activated[str].emit("llama3:70b")     # picked from the search popup
    qtbot.waitUntil(lambda: "llama3:70b" in tab.form_models(), timeout=2000)
    tab.model_picker.entered.emit("llama3:70b")                        # duplicates are ignored
    assert tab.form_models() == ["fake-model", "fake-fallback", "my-own-model", "llama3:70b"]


def test_models_add_remove_reorder_persist(qtbot, dialog, cfg, server_models):
    tab = dialog.providers_tab
    load(qtbot, tab)
    tab.model_picker.setCurrentText("gpt-4o-mini")
    tab.add_model_btn.click()
    assert tab.models_list.currentItem().text() == "gpt-4o-mini"
    tab.model_up_btn.click()
    tab.model_up_btn.click()
    tab.model_up_btn.click()                                           # stays at the top
    tab.models_list.setCurrentRow(2)                                   # "fake-fallback"
    tab.remove_model_btn.click()
    assert tab.form_models() == ["gpt-4o-mini", "fake-model"]
    tab.models_list.setCurrentRow(0)
    tab.model_down_btn.click()
    assert tab.form_models() == ["fake-model", "gpt-4o-mini"]
    assert tab.form_dirty()
    dialog.accept()
    assert reload(cfg)["providers"]["fake"]["models"] == ["fake-model", "gpt-4o-mini"]


def test_removing_all_models_saves_without_models(dialog, cfg):
    tab = dialog.providers_tab
    for _ in range(2):
        tab.models_list.setCurrentRow(0)
        tab.remove_model_btn.click()
    dialog.accept()
    assert reload(cfg)["providers"]["fake"] == {"url": "http://fake.invalid/v1"}


def test_model_edits_count_as_unapplied(dialog, monkeypatch):
    tab = dialog.providers_tab
    tab.providers["other"] = {"url": "https://o.invalid/v1"}
    tab._reload_list(select="fake")
    asked = []
    monkeypatch.setattr(tab, "ask_unsaved", lambda: asked.append(1) or "cancel")
    tab.add_model("extra")
    tab.list.setCurrentRow(1)
    assert asked and tab.current == "fake" and "extra" in tab.form_models()


def test_cancel_discards_model_changes(qtbot, dialog, cfg, server_models):
    tab = dialog.providers_tab
    load(qtbot, tab)
    tab.add_model("gpt-4o")
    assert tab.apply_form()
    dialog.reject()
    assert reload(cfg)["providers"]["fake"]["models"] == ["fake-model", "fake-fallback"]


# ---------------------------------------------------------------- new provider: API key
def test_new_provider_key_usable_for_load_models(qtbot, dialog, server_models, monkeypatch):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    tab = dialog.providers_tab
    tab.new_provider()
    assert tab.key_edit.isEnabled() and tab.save_key_btn.isEnabled()
    tab.url_edit.setText("https://hub.invalid/v1")
    tab.key_edit.setText("sk-new")
    load(qtbot, tab)
    assert server_models == [("https://hub.invalid/v1", "sk-new")]
    assert tab.current is None and keystore.get_key("hub") == ""        # loading neither applies nor saves


def test_new_provider_key_sent_to_real_server(qtbot, dialog, monkeypatch):
    """End to end against a local HTTP server: the typed key of an unapplied provider is sent."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            ok = self.headers.get("Authorization") == "Bearer sk-typed-new"
            body = json.dumps({"data": [{"id": "m1", "pricing": {"prompt": "0.000001", "completion": "0.000002"}}]}
                              if ok else {"error": "invalid key"}).encode()
            self.send_response(200 if ok else 401)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        failures = []
        monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: failures.append(a[2]))
        tab = dialog.providers_tab
        tab.new_provider()
        tab.url_edit.setText(f"http://127.0.0.1:{srv.server_address[1]}/v1")
        tab.key_edit.setText("sk-typed-new")
        load(qtbot, tab)
        assert seen == [("/v1/models", "Bearer sk-typed-new")] and not failures
        assert tab.model_picker.entries() == ["m1  —  In $1.00 / Out $2.00 per 1M"]
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)


def test_save_key_for_new_provider_applies_first(dialog, cfg, monkeypatch, warnings):
    monkeypatch.delenv("LOKINGUAL_KEY_FAKE")
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "hub", "https://hub.invalid/v1", "m1")
    tab.key_edit.setText("sk-hub")
    tab.save_key_btn.click()
    assert not warnings and tab.current == "hub" and "hub" in tab.providers
    assert keystore.get_key("hub") == "sk-hub" and tab.key_status.text() == "Key stored"


def test_save_key_for_invalid_new_provider_stores_nothing(dialog, monkeypatch, warnings):
    tab = dialog.providers_tab
    tab.new_provider()
    fill(tab, "", "https://hub.invalid/v1", "m1")
    tab.key_edit.setText("sk-hub")
    tab.save_key_btn.click()
    assert warnings and tab.current is None and keystore.get_key("") == ""
    assert tab.key_edit.text() == "sk-hub"                             # kept for a retry


# ---------------------------------------------------------------- per-model prices
def _infos():
    from lokingual.core.llm import ModelInfo
    return [ModelInfo("aion-2.0", 0.8, 1.6, 131072), ModelInfo("MiniMax-M3", None, None, 524288),
            ModelInfo("fake-model", 0.1, 0.2), ModelInfo("tts-model", 1.0, 1.0, None, chat=False)]


@pytest.fixture
def server_infos(monkeypatch):
    from lokingual.core.llm import OpenAICompatible
    monkeypatch.setattr(OpenAICompatible, "list_model_infos", lambda self, timeout=20: _infos())


def test_picker_shows_chat_models_with_prices(qtbot, dialog, server_infos):
    tab = dialog.providers_tab
    load(qtbot, tab)
    assert tab.model_picker.items() == ["aion-2.0", "MiniMax-M3", "fake-model"]          # no tts model
    assert tab.model_picker.entries() == ["aion-2.0  —  In $0.80 / Out $1.60 per 1M",
                                          "MiniMax-M3  —  price unknown",
                                          "fake-model  —  In $0.10 / Out $0.20 per 1M"]
    assert "3 chat models" in tab.models_status.text()
    # loading fills in the price of an already chosen model, which counts as an unapplied change
    assert tab.form_prices() == {"fake-model": {"in": 0.1, "out": 0.2}} and tab.form_dirty()
    assert tab.model_entry(0) == "fake-model  —  In $0.10 / Out $0.20 per 1M"
    assert tab.model_entry(1) == "fake-fallback  —  price unknown"


def test_adding_model_stores_loaded_prices_and_persists(qtbot, dialog, cfg, server_infos):
    tab = dialog.providers_tab
    load(qtbot, tab)
    tab.add_model("aion-2.0")
    tab.add_model("MiniMax-M3")
    assert tab.model_entry(2) == "aion-2.0  —  In $0.80 / Out $1.60 per 1M"
    dialog.accept()
    saved = reload(cfg)["providers"]["fake"]
    assert saved["models"] == ["fake-model", "fake-fallback", "aion-2.0", "MiniMax-M3"]
    assert saved["prices"] == {"fake-model": {"in": 0.1, "out": 0.2}, "aion-2.0": {"in": 0.8, "out": 1.6}}
    assert saved["context"] == {"aion-2.0": 131072, "MiniMax-M3": 524288}


def test_manual_price_overrides_loaded_and_persists(qtbot, dialog, cfg, server_infos):
    tab = dialog.providers_tab
    load(qtbot, tab)
    tab.add_model("aion-2.0")
    assert tab.selected_model() == "aion-2.0"
    assert (tab.price_in_spin.value(), tab.price_out_spin.value()) == (0.8, 1.6)
    assert tab.price_in_spin.decimals() == 4 and tab.price_in_spin.maximum() == 1000
    tab.price_in_spin.setValue(1.2345)
    tab.price_out_spin.setValue(2.5)
    assert tab.model_entry(2) == "aion-2.0  —  In $1.2345 / Out $2.50 per 1M"
    tab.add_model("aion-2.0")                                           # re-adding keeps the manual price
    assert tab.form_prices()["aion-2.0"] == {"in": 1.2345, "out": 2.5}
    tab.models_list.setCurrentRow(1)                                    # fake-fallback: unknown -> enter one
    assert tab.price_in_spin.value() == 0 and "price unknown" in tab.price_status.text()
    tab.price_out_spin.setValue(3)
    dialog.accept()
    prices = reload(cfg)["providers"]["fake"]["prices"]
    assert prices["aion-2.0"] == {"in": 1.2345, "out": 2.5}
    assert prices["fake-fallback"] == {"in": 0.0, "out": 3.0}


def test_price_edit_cancel_discards(qtbot, dialog, cfg):
    cfg["providers"]["fake"]["prices"] = {"fake-model": {"in": 1.0, "out": 2.0}}
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    tab.models_list.setCurrentRow(0)
    tab.price_in_spin.setValue(9.0)
    assert tab.form_dirty() and tab.apply_form()
    dlg.reject()
    assert reload(cfg)["providers"]["fake"]["prices"] == {"fake-model": {"in": 1.0, "out": 2.0}}


def test_clear_price_and_removed_models_drop_prices(qtbot, dialog, cfg):
    tab = dialog.providers_tab
    tab.models_list.setCurrentRow(0)
    tab.set_price("fake-model", 1, 2)
    tab.set_price("fake-fallback", 3, 4)
    tab.price_clear_btn.click()                                         # fake-model -> unknown
    assert tab.model_entry(0) == "fake-model  —  price unknown"
    tab.models_list.setCurrentRow(1)
    tab.remove_model_btn.click()                                        # fake-fallback removed
    dialog.accept()
    assert "prices" not in reload(cfg)["providers"]["fake"]


def test_old_price_per_1k_config_ignored_and_dropped(qtbot, cfg):
    cfg["providers"]["fake"]["price_per_1k"] = 0.5
    cfg["providers"]["other"] = {"url": "https://o.invalid/v1", "price_per_1k": "garbage"}
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    assert not dlg.providers_tab.form_dirty()
    assert dlg.providers_tab.model_entry(0) == "fake-model  —  price unknown"
    dlg.accept()
    saved = reload(cfg)["providers"]
    assert saved["fake"] == {"url": "http://fake.invalid/v1", "models": ["fake-model", "fake-fallback"]}
    assert saved["other"] == {"url": "https://o.invalid/v1"}


def test_apply_drops_price_per_1k(dialog):
    tab = dialog.providers_tab
    tab.providers["fake"]["price_per_1k"] = 0.5
    tab.url_edit.setText("https://edited.invalid/v1")
    assert tab.apply_form()
    assert "price_per_1k" not in tab.providers["fake"]
