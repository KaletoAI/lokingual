"""GUI tests for per-provider temperature in Settings."""
import json

import pytest
from PySide6.QtWidgets import QMessageBox

from lokingual.core import llm
from lokingual.core.config import Config
from lokingual.core.llm import OpenAICompatible
from lokingual.gui.settings_dialog import ANTHROPIC_TEMP_HINT, CLAUDE_TEMP_NOTE, ProbeResultDialog, SettingsDialog


@pytest.fixture
def no_boxes(monkeypatch):
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


def test_settings_temperature_defaults_and_anthropic_auto_switch(qtbot, cfg, no_boxes):
    cfg["providers"] = {
        "claude": {"url": "https://api.anthropic.com/v1", "model": "claude-sonnet-4-7"},
        "local": {"url": "http://localhost:11434/v1", "model": "qwen3"},
    }
    cfg["default_provider"] = "local"
    cfg.save()

    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab

    # First in sorted order is "claude" (without stored key -> checked "Server default")
    assert tab.current == "claude"
    assert tab.temp_default_check.text() == "Server default"
    assert (tab.temp_spin.minimum(), tab.temp_spin.maximum(), tab.temp_spin.singleStep()) == (0.0, 2.0, 0.1)
    assert tab.temp_default_check.isChecked()
    assert not tab.temp_spin.isEnabled()
    assert not tab.form_dirty()

    # Switch to "local" (without stored key -> unchecked, 0.2)
    tab._set_list_row("local")
    tab._load("local")
    assert not tab.temp_default_check.isChecked()
    assert tab.temp_spin.isEnabled()
    assert tab.temp_spin.value() == pytest.approx(0.2)
    assert tab.temp_hint.isHidden()
    assert not tab.form_dirty()

    # New provider: an api.anthropic.com URL (API combo untouched) switches the type to Claude, which
    # does not use a temperature at all: the whole row is disabled with a muted note
    tab.new_provider()
    tab.name_edit.setText("ant-new")
    tab.model_picker.setCurrentText("claude-opus-4-7")
    assert not tab.temp_default_check.isChecked() and tab.temp_hint.isHidden()

    tab.url_edit.setText("https://api.anthropic.com/v1")
    assert tab.form_api() == "anthropic"
    assert not tab.temp_default_check.isEnabled()
    assert not tab.temp_spin.isEnabled()
    assert not tab.temp_hint.isHidden()
    assert tab.temp_hint.property("role") == "muted"
    assert tab.temp_hint.text() == CLAUDE_TEMP_NOTE

    assert tab.apply_form()
    dlg.accept()
    raw = json.loads(open(cfg.path, encoding="utf-8").read())["providers"]["ant-new"]
    assert raw["api"] == "anthropic" and "temperature" not in raw
    assert not no_boxes


def test_settings_temperature_openai_type_on_anthropic_host_auto_switches(qtbot, cfg, no_boxes):
    """The previous behaviour, now with the type chosen explicitly: OpenAI-compatible on
    api.anthropic.com still switches the untouched temperature to "Server default" + hint."""
    cfg["providers"] = {"p": {"url": "http://localhost:11434/v1", "model": "m"}}
    cfg["default_provider"] = "p"
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    tab.new_provider()
    tab.name_edit.setText("ant-compat")
    tab.model_picker.setCurrentText("claude-opus-4-7")
    tab.set_api("openai")
    tab.url_edit.setText("https://api.anthropic.com/v1")
    assert tab.form_api() == "openai"
    assert tab.temp_default_check.isChecked() and tab.temp_default_check.isEnabled()
    assert not tab.temp_spin.isEnabled()
    assert not tab.temp_hint.isHidden() and tab.temp_hint.property("role") == "muted"
    assert tab.temp_hint.text() == ANTHROPIC_TEMP_HINT
    assert tab.apply_form()
    dlg.accept()
    raw = json.loads(open(cfg.path, encoding="utf-8").read())["providers"]["ant-compat"]
    assert raw["api"] == "openai" and "temperature" in raw and raw["temperature"] is None
    assert not no_boxes


def test_settings_temperature_not_overwritten_when_user_touched_first(qtbot, cfg, no_boxes):
    cfg["providers"] = {"p": {"url": "http://localhost:11434/v1", "model": "m"}}
    cfg["default_provider"] = "p"
    cfg.save()

    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    tab.new_provider()
    tab.name_edit.setText("ant-manual")
    tab.model_picker.setCurrentText("claude-sonnet-4-7")
    tab.set_api("openai")                       # OpenAI-compatible endpoint: the temperature is used
    tab.temp_spin.setValue(1.0)
    tab.url_edit.setText("https://api.anthropic.com/v1")

    assert not tab.temp_default_check.isChecked()
    assert tab.temp_spin.isEnabled() and tab.temp_spin.value() == pytest.approx(1.0)
    assert tab.temp_hint.isHidden()
    assert tab.apply_form()
    dlg.accept()

    raw = json.loads(open(cfg.path, encoding="utf-8").read())["providers"]["ant-manual"]
    assert raw["temperature"] == 1.0


def test_settings_temperature_round_trip_and_duplicate(qtbot, cfg, no_boxes):
    cfg["providers"] = {"hub": {"url": "https://hub.invalid/v1", "model": "m1"}}
    cfg["default_provider"] = "hub"
    cfg.save()

    # Round trip of numeric temperature
    dlg1 = SettingsDialog(cfg)
    qtbot.addWidget(dlg1)
    tab1 = dlg1.providers_tab
    tab1.temp_spin.setValue(0.7)
    assert tab1.form_dirty()
    dlg1.accept()

    raw1 = json.loads(open(cfg.path, encoding="utf-8").read())["providers"]["hub"]
    assert raw1["temperature"] == 0.7

    # Re-open, verify loaded value, duplicate copies it, and switch original to Server default (null)
    dlg2 = SettingsDialog(Config(cfg.path))
    qtbot.addWidget(dlg2)
    tab2 = dlg2.providers_tab
    assert not tab2.temp_default_check.isChecked()
    assert tab2.temp_spin.value() == pytest.approx(0.7)
    assert not tab2.form_dirty()

    tab2.duplicate_provider()
    assert not tab2.temp_default_check.isChecked() and tab2.temp_spin.value() == pytest.approx(0.7)
    tab2.choose_model("m2")
    assert tab2.apply_form()

    tab2._set_list_row("hub")
    tab2._load("hub")
    tab2.temp_default_check.setChecked(True)
    assert not tab2.temp_spin.isEnabled() and tab2.form_dirty()
    dlg2.accept()

    raw2 = json.loads(open(cfg.path, encoding="utf-8").read())["providers"]
    assert "temperature" in raw2["hub"] and raw2["hub"]["temperature"] is None
    assert raw2["hub · m2"]["temperature"] == 0.7

    # Re-open once more: "hub" loads checked and clean
    dlg3 = SettingsDialog(Config(cfg.path))
    qtbot.addWidget(dlg3)
    tab3 = dlg3.providers_tab
    assert tab3.current == "hub"
    assert tab3.temp_default_check.isChecked() and not tab3.temp_spin.isEnabled()
    assert not tab3.form_dirty()


def test_settings_load_models_and_test_reasoning_use_make_client(qtbot, cfg, no_boxes, monkeypatch):
    cfg["providers"] = {"claude": {"url": "https://api.anthropic.com/v1", "model": "claude-sonnet-4-7"}}
    cfg["default_provider"] = "claude"
    cfg.save()

    made = []
    real_make_client = llm.make_client

    def spy_make_client(provider_cfg, api_key="", **kw):
        made.append(dict(provider_cfg))
        return real_make_client(provider_cfg, api_key, **kw)

    sent_bodies = []

    def fake_request(self, path, body, timeout):
        if path == "/models":
            return {"data": [{"id": "claude-sonnet-4-7"}]}
        sent_bodies.append(dict(body))
        return {
            "choices": [{"message": {"content": "0\tDer Kolonist winkte dem Händler zu und lächelte."}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        }

    monkeypatch.setattr(llm, "make_client", spy_make_client)
    monkeypatch.setattr(OpenAICompatible, "_request", fake_request)

    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    monkeypatch.setattr(tab, "confirm_probe", lambda model, est: True)
    monkeypatch.setattr(tab, "show_probe_result", lambda r: ProbeResultDialog(r, tab))

    tab.load_models_btn.click()
    qtbot.waitUntil(lambda: not tab.is_loading_models(), timeout=5000)
    assert made and made[-1]["url"] == "https://api.anthropic.com/v1"
    assert [m.id for m in tab._loaded_models["https://api.anthropic.com/v1"]] == ["claude-sonnet-4-7"]

    made.clear()
    assert tab.test_reasoning()
    qtbot.waitUntil(lambda: not tab.is_testing(), timeout=10000)
    assert len(made) == 1 and made[0]["url"] == "https://api.anthropic.com/v1"
    assert sent_bodies and all("temperature" not in b for b in sent_bodies)
