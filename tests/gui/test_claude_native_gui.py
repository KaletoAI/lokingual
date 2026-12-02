"""Settings > Providers: API type row (OpenAI-compatible / Claude), auto-switch, round trip, Load models."""
import json

import pytest
from PySide6.QtWidgets import QMessageBox

from lokingual.core import llm, reasoning
from lokingual.core.config import Config
from lokingual.core.llm import AnthropicMessages, ModelInfo, OpenAICompatible
from lokingual.gui.settings_dialog import ANTHROPIC_API_HINT, CLAUDE_TEMP_NOTE, SettingsDialog


@pytest.fixture
def no_boxes(monkeypatch):
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


def _saved(cfg):
    return json.loads(open(cfg.path, encoding="utf-8").read())["providers"]


def test_api_row_auto_switch_round_trip_and_duplicate(qtbot, cfg, no_boxes):
    cfg["providers"] = {"local": {"url": "http://localhost:11434/v1", "model": "qwen3"}}
    cfg["default_provider"] = "local"
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    combo = tab.api_combo
    assert [combo.itemText(i) for i in range(combo.count())] == ["OpenAI-compatible", "Claude (Anthropic Messages API)"]
    assert tab.form_api() == "openai" and not tab.form_dirty()
    assert tab.test_reasoning_btn.isEnabled()

    # new provider: an api.anthropic.com URL switches the untouched combo to Claude with a muted hint
    tab.new_provider()
    tab.name_edit.setText("claude")
    tab.model_picker.setCurrentText("claude-sonnet-5")
    assert tab.api_hint.isHidden()
    tab.url_edit.setText("https://api.anthropic.com")
    assert tab.form_api() == "anthropic"
    assert not tab.api_hint.isHidden() and tab.api_hint.property("role") == "muted"
    assert tab.api_hint.text() == ANTHROPIC_API_HINT
    assert not tab.temp_default_check.isEnabled() and not tab.temp_spin.isEnabled()
    assert tab.temp_hint.text() == CLAUDE_TEMP_NOTE and not tab.temp_hint.isHidden()
    # another host switches back (the user never touched the combo)
    tab.url_edit.setText("https://h.invalid/v1")
    assert tab.form_api() == "openai" and tab.api_hint.isHidden() and tab.temp_default_check.isEnabled()
    tab.url_edit.setText("https://api.anthropic.com")
    assert tab.form_api() == "anthropic"
    assert tab.apply_form()

    # stored Claude provider: reasoning test not needed, effort selectable without a test
    assert tab.current == "claude" and tab.form_api() == "anthropic" and not tab.form_dirty()
    assert not tab.test_reasoning_btn.isEnabled()
    assert tab.test_reasoning_btn.toolTip() == "Not needed for the Claude API – choose the effort directly"
    assert tab.set_reasoning_mode("high")
    assert reasoning.request_options(tab.providers["claude"])[0] == {"output_config": {"effort": "high"}}
    assert tab.set_reasoning_mode("off")
    assert "using effort low" in tab.reasoning_status.text()

    # duplicate copies the API type
    tab.duplicate_provider()
    assert tab.form_api() == "anthropic"
    tab.choose_model("claude-opus-5")
    assert tab.apply_form()
    dlg.accept()
    saved = _saved(cfg)
    assert saved["claude"]["api"] == "anthropic" and saved["claude"]["reasoning"] == {"mode": "off"}
    assert "temperature" not in saved["claude"]
    assert saved["claude · claude-opus-5"]["api"] == "anthropic"
    assert "api" not in saved["local"]

    # reopen: loads as Claude, clean
    dlg2 = SettingsDialog(Config(cfg.path))
    qtbot.addWidget(dlg2)
    tab2 = dlg2.providers_tab
    tab2._set_list_row("claude")
    tab2._load("claude")
    assert tab2.form_api() == "anthropic" and not tab2.form_dirty() and tab2.api_hint.isHidden()
    # switching the type by hand is an unapplied change and is stored
    tab2.set_api("openai")
    assert tab2.form_dirty()
    dlg2.accept()
    assert _saved(cfg)["claude"]["api"] == "openai"
    assert not no_boxes


def test_stored_provider_without_api_key_stays_openai(qtbot, cfg, no_boxes):
    cfg["providers"] = {"old": {"url": "https://api.anthropic.com/v1", "model": "claude-sonnet-4-6"}}
    cfg["default_provider"] = "old"
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    assert tab.current == "old" and tab.form_api() == "openai" and tab.api_hint.isHidden()
    assert not tab.form_dirty()
    dlg.accept()
    assert "api" not in _saved(cfg)["old"]


def test_load_models_for_claude_uses_messages_client_without_v1_resolution(qtbot, cfg, no_boxes, monkeypatch):
    cfg["providers"] = {"claude": {"url": "https://api.anthropic.com", "model": "", "api": "anthropic"}}
    cfg["default_provider"] = "claude"
    cfg.save()
    calls = []

    def list_infos(self, timeout=20):
        calls.append((type(self).__name__, self.base_url, self.api_key))
        return [ModelInfo("claude-sonnet-5", None, None, 1000000), ModelInfo("claude-haiku-5", None, None, 200000)]

    monkeypatch.setattr(AnthropicMessages, "list_model_infos", list_infos)
    monkeypatch.setattr(OpenAICompatible, "list_model_infos", lambda *a, **k: pytest.fail("wrong client"))
    monkeypatch.setattr(llm, "resolve_api_url", lambda *a, **k: pytest.fail("no /v1 resolution for Claude"))
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    tab.key_edit.setText("sk-ant-typed")
    tab.load_models_btn.click()
    qtbot.waitUntil(lambda: not tab.is_loading_models(), timeout=5000)
    assert calls == [("AnthropicMessages", "https://api.anthropic.com", "sk-ant-typed")]
    assert tab.url_edit.text() == "https://api.anthropic.com"
    assert tab.model_picker.items() == ["claude-sonnet-5", "claude-haiku-5"]
    tab.choose_model("claude-sonnet-5")
    assert tab.context_label.text() == "1,000,000 tokens"
    assert not no_boxes
