"""GUI tests for tiered maximum translation length and source-length filter in Settings and TranslateDialog."""
from __future__ import annotations

import os
import threading

import pytest
from PySide6.QtWidgets import QFormLayout, QMessageBox, QSpinBox

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from lokingual.core.config import Config, DEFAULTS
from lokingual.core.length import DEFAULT_TIERS, describe_tiers
from lokingual.core.llm import OpenAICompatible
from lokingual.core.memory import OPEN, TRANSLATED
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


def _gate_llm(monkeypatch):
    gate, entered = threading.Event(), threading.Event()
    original = OpenAICompatible.chat

    def chat(self, *a):
        entered.set()
        gate.wait(10)
        return original(self, *a)

    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    return gate, entered


# ---------------------------------------------------------------- settings > general
def test_settings_general_max_length_tiers_add_remove_validation_and_write_back(qtbot, new_cfg, no_boxes):
    dlg = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg)
    gen = dlg.general_tab

    assert "Max length:" in _form_labels(gen)
    assert gen.length_check.text() == "Limit translation length"
    assert gen.length_check.isChecked() is True
    assert "Short texts are usually UI labels: give them their own tier." in LENGTH_TOOLTIP
    assert gen.length_check.toolTip() == LENGTH_TOOLTIP
    assert gen.tiers_table.toolTip() == LENGTH_TOOLTIP

    headers = [gen.tiers_table.horizontalHeaderItem(c).text() for c in range(gen.tiers_table.columnCount())]
    assert headers == ["Up to (chars)", "+ %", "Min + chars"]
    assert gen.tiers_table.rowCount() == 2
    assert gen.raw_tiers() == list(DEFAULT_TIERS)
    assert gen.tiers_table.item(1, 0).text() == "longer"
    assert gen.tiers_table.cellWidget(1, 0) is None
    assert gen.tiers_warning.isHidden()

    # The last row ("longer") is not removable
    gen.tiers_table.selectRow(1)
    assert gen.remove_tier_btn.isEnabled() is False
    gen.remove_tier()
    assert gen.tiers_table.rowCount() == 2

    # Add tier inserts before the open one with up_to = previous up_to + 20 (= 40)
    gen.add_tier_btn.click()
    assert gen.tiers_table.rowCount() == 3
    assert gen.raw_tiers() == [(20, 30, 3), (40, 30, 3), (None, 40, 3)]
    assert gen.tiers_table.item(2, 0).text() == "longer"

    # Duplicate "Up to" shows warning below table and blocks write-back / OK until fixed
    up_spin_1 = gen.tiers_table.cellWidget(1, 0)
    assert isinstance(up_spin_1, QSpinBox)
    up_spin_1.setValue(20)
    assert not gen.tiers_warning.isHidden()
    assert gen.tiers_warning.property("role") == "warning"
    assert "20" in gen.tiers_warning.text()
    assert gen.write_back() is False
    assert dlg.accept() is False
    assert new_cfg["length_tiers"] == DEFAULTS["length_tiers"]

    # Fixing duplicate hides warning; unsorted tiers (50 then 15) are sorted on write-back
    gen.tiers_table.cellWidget(0, 0).setValue(50)
    gen.tiers_table.cellWidget(0, 1).setValue(35)
    gen.tiers_table.cellWidget(0, 2).setValue(4)
    up_spin_1.setValue(15)
    gen.tiers_table.cellWidget(1, 1).setValue(25)
    gen.tiers_table.cellWidget(1, 2).setValue(2)
    assert gen.tiers_warning.isHidden()

    # Unchecking disables table and buttons; tab switch syncs draft; Cancel discards changes
    gen.length_check.setChecked(False)
    assert gen.tiers_table.isEnabled() is False
    assert gen.add_tier_btn.isEnabled() is False
    assert gen.remove_tier_btn.isEnabled() is False
    dlg.tabs.setCurrentWidget(gen)
    dlg.tabs.setCurrentWidget(dlg.providers_tab)
    expected_custom = [
        {"up_to": 15, "percent": 25, "min_extra": 2},
        {"up_to": 50, "percent": 35, "min_extra": 4},
        {"up_to": None, "percent": 40, "min_extra": 3},
    ]
    assert dlg.draft["length_limit"] is False
    assert dlg.draft["length_tiers"] == expected_custom
    assert new_cfg["length_limit"] is True and new_cfg["length_tiers"] == DEFAULTS["length_tiers"]

    dlg.reject()
    reloaded = Config(new_cfg.path)
    assert reloaded["length_limit"] is True and reloaded["length_tiers"] == DEFAULTS["length_tiers"]

    # OK writes sorted tiers and length_limit to cfg and disk; Remove tier works down to only "longer"
    dlg2 = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg2)
    gen2 = dlg2.general_tab
    gen2.tiers_table.selectRow(0)
    assert gen2.remove_tier_btn.isEnabled() is True
    gen2.remove_tier_btn.click()
    assert gen2.raw_tiers() == [(None, 40, 3)]
    assert gen2.remove_tier_btn.isEnabled() is False
    gen2.add_tier_btn.click()                        # no bounded tier yet -> up_to = 20
    assert gen2.raw_tiers() == [(20, 40, 3), (None, 40, 3)]
    gen2.tiers_table.cellWidget(0, 0).setValue(25)
    gen2.tiers_table.cellWidget(0, 1).setValue(35)
    gen2.tiers_table.cellWidget(0, 2).setValue(5)
    gen2.length_check.setChecked(False)
    assert dlg2.accept() is True

    saved_tiers = [
        {"up_to": 25, "percent": 35, "min_extra": 5},
        {"up_to": None, "percent": 40, "min_extra": 3},
    ]
    assert new_cfg["length_limit"] is False and new_cfg["length_tiers"] == saved_tiers
    saved = Config(new_cfg.path)
    assert saved["length_limit"] is False and saved["length_tiers"] == saved_tiers

    # Reopening Settings prefills the disabled state and saved tiers
    dlg3 = SettingsDialog(new_cfg)
    qtbot.addWidget(dlg3)
    assert dlg3.general_tab.length_check.isChecked() is False
    assert dlg3.general_tab.tiers_table.isEnabled() is False
    assert dlg3.general_tab.raw_tiers() == [(25, 35, 5), (None, 40, 3)]
    assert not no_boxes


# ---------------------------------------------------------------- translate dialog: prefill & controls
def test_translate_dialog_prefill_from_config_and_hint(qtbot, providers, no_boxes):
    dlg = make(qtbot, providers, ["Alpha Mod"])
    assert dlg.max_chars is None
    assert not hasattr(dlg, "length_spin")
    assert dlg.length_check.text() == "Limit length"
    assert dlg.length_check.isChecked() is True
    assert dlg.length_rule() == DEFAULT_TIERS
    assert dlg.length_hint.property("role") == "muted"
    assert dlg.length_hint.text() == f"{describe_tiers(DEFAULT_TIERS)} (Settings > General)"
    assert "(default in Settings > General)" in dlg.length_check.toolTip()

    custom = [{"up_to": 15, "percent": 25, "min_extra": 2}, {"up_to": None, "percent": 50, "min_extra": 4}]
    providers.cfg["length_limit"] = False
    providers.cfg["length_tiers"] = custom
    dlg_off = make(qtbot, providers, ["Alpha Mod"])
    assert dlg_off.length_check.isChecked() is False
    assert dlg_off.length_rule() is None
    assert dlg_off.length_hint.text() == "≤ 15 chars: +25 % (min +2); longer: +50 % (min +4) (Settings > General)"
    dlg_off.length_check.setChecked(True)
    assert dlg_off.length_rule() == ((15, 25, 2), (None, 50, 4))
    assert providers.cfg["length_limit"] is False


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
    assert plan_calls[-1]["length_rule"] == DEFAULT_TIERS and plan_calls[-1]["max_chars"] is None

    plan_calls.clear()
    dlg.length_check.setChecked(False)
    assert plan_calls and plan_calls[-1]["length_rule"] is None and plan_calls[-1]["max_chars"] is None
    assert dlg.plan()[1] < batches_with_limit

    run(qtbot, dlg)
    assert len(translate_calls) == 1
    assert translate_calls[0]["length_rule"] is None
    assert translate_calls[0]["max_chars"] is None
    assert providers.cfg["length_limit"] is True


# ---------------------------------------------------------------- source-length filter in TranslateDialog
def test_translate_dialog_source_length_filter_estimate_plan_running_and_selected_mode(
    qtbot, providers, fake_llm, no_boxes, monkeypatch
):
    dlg = make(qtbot, providers, ["Alpha Mod"])
    assert not dlg.src_length_row.isHidden()
    for spin in (dlg.src_min_spin, dlg.src_max_spin):
        assert spin.minimum() == 0
        assert spin.specialValueText() == "any"
        assert spin.suffix() == " chars"
        assert spin.value() == 0
    assert dlg.selection().src_min is None and dlg.selection().src_max is None
    assert "4 strings" in dlg.header.text()

    # Upper bound <= 15 chars -> only "happy alpha" (11 chars)
    dlg.src_max_spin.setValue(15)
    assert dlg.selection().src_min is None and dlg.selection().src_max == 15
    assert "1 string," in dlg.header.text()
    assert dlg.plan()[0] == 1

    # Range 20..24 chars -> "Hello {0} from alpha" (20) and "I feel good about alpha." (24)
    dlg.src_min_spin.setValue(20)
    dlg.src_max_spin.setValue(24)
    assert (dlg.selection().src_min, dlg.selection().src_max) == (20, 24)
    assert "2 strings" in dlg.header.text()
    assert dlg.plan()[0] == 2

    # Both spinboxes disabled while running, re-enabled afterwards; only matching strings translated
    gate, entered = _gate_llm(monkeypatch)
    with qtbot.waitSignal(dlg.translated, timeout=10000):
        dlg.start()
        assert entered.wait(5)
        assert not dlg.src_min_spin.isEnabled() and not dlg.src_max_spin.isEnabled()
        gate.set()
    assert dlg.src_min_spin.isEnabled() and dlg.src_max_spin.isEnabled()
    assert providers.memory.status("happy alpha") == OPEN
    assert providers.memory.status("Hello {0} from alpha") == TRANSLATED
    assert providers.memory.status("I feel good about alpha.") == TRANSLATED
    assert providers.memory.status("[INITIATOR_nameDef] waved at alpha.") == OPEN

    # Selected-strings mode hides the source-length row and leaves src_min / src_max None
    dlg_sel = make(qtbot, providers, ["Alpha Mod"], texts=["happy alpha"])
    assert dlg_sel.src_length_row.isHidden()
    assert dlg_sel.src_min_spin.isHidden() and dlg_sel.src_max_spin.isHidden()
    assert dlg_sel.selection().src_min is None and dlg_sel.selection().src_max is None


# ---------------------------------------------------------------- manual max_chars constructor
def test_max_chars_constructor_hides_limit_check_and_passes_through(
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
    assert dlg.length_check.isHidden()
    assert not dlg.length_hint.isHidden() and dlg.length_hint.property("role") == "muted"
    assert dlg.length_hint.text() == "Manual limit: 18 characters"
    assert plan_calls[-1]["max_chars"] == {"happy alpha": 18}
    assert plan_calls[-1]["length_rule"] == DEFAULT_TIERS

    run(qtbot, dlg)
    assert translate_calls[-1]["max_chars"] == {"happy alpha": 18}
    assert translate_calls[-1]["length_rule"] == DEFAULT_TIERS
    assert providers.memory.get("happy alpha")["max_chars"] == 18

    # Multiple manual limits + disabled global length_limit -> length_rule=None
    providers.cfg["length_limit"] = False
    manual_many = {"happy beta": 15, "I feel good about beta.": 30}
    dlg_many = make(qtbot, providers, ["Beta Mod"], texts=list(manual_many), max_chars=manual_many)
    assert dlg_many.max_chars == manual_many
    assert dlg_many.length_check.isHidden()
    assert dlg_many.length_hint.text() == "Manual limits for 2 strings"

    run(qtbot, dlg_many)
    assert translate_calls[-1]["max_chars"] == manual_many
    assert translate_calls[-1]["length_rule"] is None

    # Singular character count ("1 character")
    dlg_one = make(qtbot, providers, ["Alpha Mod"], texts=["happy alpha"], max_chars={"happy alpha": 1})
    assert dlg_one.length_hint.text() == "Manual limit: 1 character"


# ---------------------------------------------------------------- summary text with too_long
def test_summary_reports_too_long_singular_plural_and_zero(qtbot, providers, fake_llm, no_boxes):
    # Default tiers on "I feel good about alpha." (24 chars -> limit 34; "DE ..." is 27 chars): 0 too long
    dlg_ok = make(qtbot, providers, ["Alpha Mod"], texts=["I feel good about alpha."])
    run(qtbot, dlg_ok)
    assert dlg_ok.last_result.stats.too_long == 0
    assert "too long" not in dlg_ok.summary.text()

    # +0 % (min +0) in config on 1 string ("DE happy alpha" = 14 chars > 11 chars): singular message
    providers.cfg["length_tiers"] = [{"up_to": None, "percent": 0, "min_extra": 0}]
    dlg_one = make(qtbot, providers, ["Alpha Mod"], texts=["happy alpha"])
    run(qtbot, dlg_one)
    assert dlg_one.last_result.stats.too_long == 1
    assert ("1 translation is longer than its limit – it is marked as too long in the review."
            in dlg_one.summary.text())

    # +0 % (min +0) on Beta Mod (4 strings, each "DE ..." is 3 chars over source): plural message
    dlg_many = make(qtbot, providers, ["Beta Mod"])
    run(qtbot, dlg_many)
    assert dlg_many.last_result.stats.too_long == 4
    assert ("4 translations are longer than their limit – they are marked as too long in the review."
            in dlg_many.summary.text())
