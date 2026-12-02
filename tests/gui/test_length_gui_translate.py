"""GUI tests for maximum translation length in Settings > General and TranslateDialog."""
from __future__ import annotations

import os

import pytest
from PySide6.QtWidgets import QFormLayout, QMessageBox

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from lokingual.core.config import Config
from lokingual.gui.settings_dialog import LENGTH_TOOLTIP, SettingsDialog
from lokingual.gui.translate_dialog import TranslateDialog

from .conftest_extra import URL, providers, set_providers  # noqa: F401  (fixture)


@pytest.fixture
def no_boxes(monkeypatch):
    """Fail loudly instead of blocking on a modal message box."""
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


@pytest.fixture
def new_cfg(cfg):
    set_providers(cfg, {"fake": {"url": URL, "model": "fake-model"}}, default="fake")
    cfg.save()
    return cfg


def make(qtbot, workspace, packages=None, texts=None, max_chars=None):
    dlg = TranslateDialog(workspace, packages, texts=texts, max_chars=max_chars)
    qtbot.addWidget(dlg)
    return dlg


def run(qtbot, dlg, timeout=10000):
    with qtbot.waitSignal(dlg.translated, timeout=timeout):
        dlg.start()
    assert not dlg.is_running()


def _form_labels(widget) -> list[str]:
    form = widget.layout()
    assert isinstance(form, QFormLayout)
    labels = []
    for r in range(form.rowCount()):
        item = form.itemAt(r, QFormLayout.ItemRole.LabelRole)
        if item is not None and item.widget() is not None:
            labels.append(item.widget().text())
    return labels


# ---------------------------------------------------------------- settings > general
def test_settings_general_max_length_write_back_and_cancel(qtbot, new_cfg, no_boxes):
    dlg = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg)
    gen = dlg.general_tab

    assert "Max length:" in _form_labels(gen)
    assert gen.length_check.text() == "Limit translations to the source length +"
    assert gen.length_check.isChecked() is True
    assert gen.length_spin.minimum() == 0 and gen.length_spin.maximum() == 500
    assert gen.length_spin.suffix() == " %"
    assert gen.length_spin.value() == 30 and gen.length_spin.isEnabled() is True
    assert gen.length_check.toolTip() == LENGTH_TOOLTIP
    assert gen.length_spin.toolTip() == LENGTH_TOOLTIP

    # Unchecking disables the spinbox; tab switch syncs draft (same places as batch_tokens)
    gen.length_spin.setValue(45)
    gen.length_check.setChecked(False)
    assert gen.length_spin.isEnabled() is False
    dlg.tabs.setCurrentWidget(gen)
    dlg.tabs.setCurrentWidget(dlg.providers_tab)
    assert dlg.draft["length_limit"] is False
    assert dlg.draft["length_percent"] == 45
    assert new_cfg["length_limit"] is True and new_cfg["length_percent"] == 30

    # Cancel discards draft changes
    dlg.reject()
    assert new_cfg["length_limit"] is True and new_cfg["length_percent"] == 30
    reloaded = Config(new_cfg.path)
    assert reloaded["length_limit"] is True and reloaded["length_percent"] == 30

    # OK writes both keys to cfg and disk
    dlg2 = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg2)
    dlg2.general_tab.length_spin.setValue(60)
    dlg2.general_tab.length_check.setChecked(False)
    assert dlg2.accept()
    assert new_cfg["length_limit"] is False and new_cfg["length_percent"] == 60
    saved = Config(new_cfg.path)
    assert saved["length_limit"] is False and saved["length_percent"] == 60

    # Reopening Settings prefills the disabled state and saved percentage
    dlg3 = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg3)
    assert dlg3.general_tab.length_check.isChecked() is False
    assert dlg3.general_tab.length_spin.isEnabled() is False
    assert dlg3.general_tab.length_spin.value() == 60
    assert not no_boxes


# ---------------------------------------------------------------- translate dialog: prefill & controls
def test_translate_dialog_prefill_from_config_and_hint(qtbot, providers, no_boxes):
    dlg = make(qtbot, providers, ["Alpha Mod"])
    assert dlg.max_chars is None
    assert dlg.length_check.text() == "Limit translations to the source length +"
    assert dlg.length_check.isChecked() is True
    assert dlg.length_spin.isEnabled() is True
    assert dlg.length_spin.minimum() == 0 and dlg.length_spin.maximum() == 500
    assert dlg.length_spin.suffix() == " %"
    assert dlg.length_spin.value() == 30
    assert dlg.length_hint.property("role") == "muted"
    assert dlg.length_hint.text() == "e.g. 100 → 130 characters"
    assert "(default in Settings > General)" in dlg.length_check.toolTip()
    assert "(default in Settings > General)" in dlg.length_spin.toolTip()

    dlg.length_spin.setValue(50)
    assert dlg.length_hint.text() == "e.g. 100 → 150 characters"
    assert providers.cfg["length_percent"] == 30

    providers.cfg["length_limit"] = False
    providers.cfg["length_percent"] = 85
    dlg_off = make(qtbot, providers, ["Alpha Mod"])
    assert dlg_off.length_check.isChecked() is False
    assert dlg_off.length_spin.isEnabled() is False
    assert dlg_off.length_spin.value() == 85
    assert dlg_off.length_percent() is None


def test_unchecking_passes_none_to_plan_and_translate(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    plan_calls = []
    translate_calls = []
    real_plan = providers.batch_plan
    real_translate = providers.translate

    def spy_plan(*a, **kw):
        plan_calls.append(kw)
        return real_plan(*a, **kw)

    def spy_translate(*a, **kw):
        translate_calls.append(kw)
        return real_translate(*a, **kw)

    monkeypatch.setattr(providers, "batch_plan", spy_plan)
    monkeypatch.setattr(providers, "translate", spy_translate)

    # Budget chosen so the +2 token overhead per limited text changes the planned batch count
    providers.cfg["batch_tokens"] = 18
    dlg = make(qtbot, providers, ["Alpha Mod"], texts=["happy alpha", "Hello {0} from alpha"])
    batches_with_limit = dlg.plan()[1]
    assert plan_calls[-1]["length_percent"] == 30 and plan_calls[-1]["max_chars"] is None

    plan_calls.clear()
    dlg.length_check.setChecked(False)
    assert dlg.length_spin.isEnabled() is False
    assert plan_calls and plan_calls[-1]["length_percent"] is None and plan_calls[-1]["max_chars"] is None
    assert dlg.plan()[1] < batches_with_limit

    run(qtbot, dlg)
    assert len(translate_calls) == 1
    assert translate_calls[0]["length_percent"] is None
    assert translate_calls[0]["max_chars"] is None
    assert dlg.length_spin.isEnabled() is False
    assert providers.cfg["length_limit"] is True


def test_spinbox_value_passed_to_plan_and_translate(qtbot, providers, fake_llm, no_boxes, monkeypatch):
    plan_calls = []
    translate_calls = []
    real_plan = providers.batch_plan
    real_translate = providers.translate

    monkeypatch.setattr(providers, "batch_plan", lambda *a, **kw: (plan_calls.append(kw), real_plan(*a, **kw))[1])
    monkeypatch.setattr(providers, "translate",
                        lambda *a, **kw: (translate_calls.append(kw), real_translate(*a, **kw))[1])

    dlg = make(qtbot, providers, ["Alpha Mod"])
    plan_calls.clear()
    dlg.length_spin.setValue(75)
    assert dlg.length_hint.text() == "e.g. 100 → 175 characters"
    assert plan_calls and plan_calls[-1]["length_percent"] == 75

    run(qtbot, dlg)
    assert len(translate_calls) == 1
    assert translate_calls[0]["length_percent"] == 75
    assert translate_calls[0]["max_chars"] is None
    assert providers.cfg["length_percent"] == 30


# ---------------------------------------------------------------- manual max_chars constructor
def test_max_chars_constructor_hides_percent_controls_and_passes_through(
    qtbot, providers, fake_llm, no_boxes, monkeypatch
):
    plan_calls = []
    translate_calls = []
    real_plan = providers.batch_plan
    real_translate = providers.translate

    monkeypatch.setattr(providers, "batch_plan", lambda *a, **kw: (plan_calls.append(kw), real_plan(*a, **kw))[1])
    monkeypatch.setattr(providers, "translate",
                        lambda *a, **kw: (translate_calls.append(kw), real_translate(*a, **kw))[1])

    # Single string manual limit
    dlg = make(qtbot, providers, ["Alpha Mod"], texts=["happy alpha"], max_chars={"happy alpha": 18})
    assert dlg.max_chars == {"happy alpha": 18}
    assert dlg.length_check.isHidden() and dlg.length_spin.isHidden()
    assert not dlg.length_hint.isHidden() and dlg.length_hint.property("role") == "muted"
    assert dlg.length_hint.text() == "Manual limit: 18 characters"
    assert plan_calls[-1]["max_chars"] == {"happy alpha": 18}
    assert plan_calls[-1]["length_percent"] == 30

    run(qtbot, dlg)
    assert translate_calls[-1]["max_chars"] == {"happy alpha": 18}
    assert translate_calls[-1]["length_percent"] == 30
    assert providers.memory.get("happy alpha")["max_chars"] == 18

    # Multiple manual limits + disabled global length_limit -> length_percent=None
    providers.cfg["length_limit"] = False
    manual_many = {"happy beta": 15, "I feel good about beta.": 30}
    dlg_many = make(qtbot, providers, ["Beta Mod"], texts=list(manual_many), max_chars=manual_many)
    assert dlg_many.max_chars == manual_many
    assert dlg_many.length_check.isHidden() and dlg_many.length_spin.isHidden()
    assert dlg_many.length_hint.text() == "Manual limits for 2 strings"

    run(qtbot, dlg_many)
    assert translate_calls[-1]["max_chars"] == manual_many
    assert translate_calls[-1]["length_percent"] is None

    # Singular character count ("1 character")
    dlg_one = make(qtbot, providers, ["Alpha Mod"], texts=["happy alpha"], max_chars={"happy alpha": 1})
    assert dlg_one.length_hint.text() == "Manual limit: 1 character"


# ---------------------------------------------------------------- summary text with too_long
def test_summary_reports_too_long_singular_plural_and_zero(qtbot, providers, fake_llm, no_boxes):
    # Default +30 % on "I feel good about alpha." (24 chars -> limit 32; "DE ..." is 27 chars): 0 too long
    dlg_ok = make(qtbot, providers, ["Alpha Mod"], texts=["I feel good about alpha."])
    run(qtbot, dlg_ok)
    assert dlg_ok.last_result.stats.too_long == 0
    assert "too long" not in dlg_ok.summary.text()

    # +0 % on 1 string ("DE happy alpha" = 14 chars > 11 chars): singular message
    dlg_one = make(qtbot, providers, ["Alpha Mod"], texts=["happy alpha"])
    dlg_one.length_spin.setValue(0)
    run(qtbot, dlg_one)
    assert dlg_one.last_result.stats.too_long == 1
    assert ("1 translation is longer than its limit – it is marked as too long in the review."
            in dlg_one.summary.text())

    # +0 % on Beta Mod (4 strings, each "DE ..." is 3 chars over source): plural message
    dlg_many = make(qtbot, providers, ["Beta Mod"])
    dlg_many.length_spin.setValue(0)
    run(qtbot, dlg_many)
    assert dlg_many.last_result.stats.too_long == 4
    assert ("4 translations are longer than their limit – they are marked as too long in the review."
            in dlg_many.summary.text())
