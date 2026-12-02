"""GUI for reasoning control, batch sizes, review suggestions/rule words, Export and the status bar.

Everything runs against the tmp fixtures; LLM calls are patched (no network, no real hub)."""
import pytest
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QMessageBox

from lokingual.core import reasoning
from lokingual.core.config import Config
from lokingual.core.llm import OpenAICompatible, Usage
from lokingual.gui import main_window as mw
from lokingual.gui.review_window import ReviewWindow, keyword_at
from lokingual.gui.settings_dialog import BATCH_HINT, RUN_TEST_FIRST, ProbeResultDialog, SettingsDialog
from lokingual.gui.translate_dialog import REASONING_WARNING, Progress, TranslateDialog

from .conftest_extra import URL, providers, set_providers  # noqa: F401  (fixture)

RULES = '''<Defs><RulePackDef><defName>R_story</defName><rulePack><rulesStrings>
  <li>r_logentry->I froze. [RECIPIENT_nameDef] was just [staring], having [saw] me.</li>
  <li>saw->seen</li><li>saw->spotted</li><li>staring->staring blankly</li>
</rulesStrings></rulePack></RulePackDef></Defs>'''
STORY = "I froze. [RECIPIENT_nameDef] was just [staring], having [saw] me."


@pytest.fixture
def no_boxes(monkeypatch):
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


@pytest.fixture
def hub_cfg(cfg):
    """One provider like the user's hub: a reasoning model with a manual request_extra."""
    cfg["providers"] = {
        "hub": {"url": URL, "model": "think-model", "price": {"in": 1.0, "out": 2.0},
                "request_extra": {"thinking": {"type": "disabled"}}},
        "plain": {"url": URL, "model": "plain-model"},
    }
    cfg["default_provider"] = "hub"
    cfg.save()
    return cfg


def settings(qtbot, cfg, provider="hub"):
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    tab._set_list_row(provider)
    tab._load(provider)
    return dlg, tab


def fake_result(model="think-model") -> reasoning.ProbeResult:
    base = reasoning.VariantResult("baseline", "baseline (no switch)", reasoning_tokens=300,
                                   completion_tokens=350, prompt_tokens=60, seconds=4.2,
                                   output="Der Kolonist winkte.", output_ok=True)
    ignored = reasoning.VariantResult("openrouter_enabled_false", "reasoning.enabled = false",
                                      reasoning_tokens=310, completion_tokens=360, prompt_tokens=60,
                                      seconds=4.0, output="Der Kolonist winkte.", output_ok=True)
    works = reasoning.VariantResult("thinking_disabled", "thinking.type = disabled", reasoning_tokens=0,
                                    completion_tokens=20, prompt_tokens=60, seconds=0.8,
                                    output="Der Kolonist winkte.", output_ok=True)
    bad = reasoning.VariantResult("enable_thinking_false", "chat_template_kwargs.enable_thinking = false",
                                  status="unsupported", error="400")
    off = next(v for v in reasoning.VARIANTS if v.name == "thinking_disabled")
    return reasoning.ProbeResult(model, base, [ignored, works, bad], [], off=off, tested="2026-12-01")


# ------------------------------------------------------------------ settings: reasoning
def test_reasoning_options_need_a_test_and_custom_extra_is_shown(qtbot, hub_cfg, no_boxes):
    dlg, tab = settings(qtbot, hub_cfg)
    combo = tab.reasoning_combo
    assert [combo.itemText(i) for i in range(combo.count())] == ["Model default", "Off", "Low", "Medium", "High"]
    items = [combo.model().item(i) for i in range(combo.count())]
    assert items[0].isEnabled() and not any(i.isEnabled() for i in items[1:])
    assert all(i.toolTip() == RUN_TEST_FIRST for i in items[1:])
    assert not tab.set_reasoning_mode("off") and tab.reasoning_mode() == "default"
    assert tab.custom_extra_label.text() == ('{"thinking": {"type": "disabled"}}\n'
                                             '(custom: {"thinking": {"type": "disabled"}})')
    assert "Not tested yet" in tab.reasoning_status.text()
    dlg.accept()
    assert Config(hub_cfg.path)["providers"]["hub"]["request_extra"] == {"thinking": {"type": "disabled"}}
    assert not no_boxes


def test_test_reasoning_confirms_runs_and_stores(qtbot, hub_cfg, no_boxes, monkeypatch):
    dlg, tab = settings(qtbot, hub_cfg)
    asked, sent, shown = [], [], []
    monkeypatch.setattr(tab, "confirm_probe", lambda model, est: asked.append((model, est)) or True)
    monkeypatch.setattr(tab, "show_probe_result", lambda r: shown.append(ProbeResultDialog(r, tab)))

    def probe(client, model, **kw):
        sent.append((client.base_url, client.api_key, dict(client.extra_body), client.prompt_suffix, model,
                     kw["language"]))
        return fake_result(model)
    monkeypatch.setattr(reasoning, "probe", probe)
    assert tab.test_reasoning()
    assert tab.test_reasoning_btn.text() == "Stop test" and not tab.reasoning_combo.isEnabled()
    qtbot.waitUntil(lambda: not tab.is_testing(), timeout=5000)
    model, est = asked[0]
    assert model == "think-model" and est.requests == reasoning.probe_requests() and est.usd is not None
    # tested without the provider's own switches (request_extra), in the target language
    assert sent == [(URL, "", {}, "", "think-model", "German")]
    entry = tab.providers["hub"]["reasoning"]
    assert entry["mode"] == "off" and entry["off"] == {"thinking": {"type": "disabled"}}
    assert tab.reasoning_mode() == "off" and tab.reasoning_combo.isEnabled()
    assert tab.reasoning_combo.model().item(1).isEnabled()                 # Off
    assert not tab.reasoning_combo.model().item(2).isEnabled()             # Low: no effort switch found
    assert "off via thinking.type = disabled" in tab.reasoning_status.text()
    # result table: variant, works?, reasoning tokens, output tokens, seconds
    table = shown[0].table
    assert [table.horizontalHeaderItem(c).text() for c in range(5)] == \
        ["Variant", "Works?", "Reasoning tokens", "Output tokens", "Seconds"]
    rows = {table.item(r, 0).text(): [table.item(r, c).text() for c in range(1, 5)]
            for r in range(table.rowCount())}
    assert rows["thinking.type = disabled"] == ["yes (chosen)", "0", "20", "0.8"]
    assert rows["reasoning.enabled = false"][0] == "no (ignored)"
    assert rows["chat_template_kwargs.enable_thinking = false"][0] == "not supported"
    assert rows["Baseline (no switch)"][1:3] == ["300", "350"]
    tab.set_reasoning_mode("default")
    assert tab.providers["hub"]["reasoning"]["mode"] == "default"
    tab.set_reasoning_mode("off")
    dlg.accept()
    saved = Config(hub_cfg.path)["providers"]["hub"]
    assert saved["reasoning"]["mode"] == "off" and saved["request_extra"] == {"thinking": {"type": "disabled"}}
    assert reasoning.request_options(saved)[3] == "off"
    assert not no_boxes


def test_test_reasoning_declined_sends_nothing(qtbot, hub_cfg, no_boxes, monkeypatch):
    dlg, tab = settings(qtbot, hub_cfg)
    monkeypatch.setattr(tab, "confirm_probe", lambda model, est: False)
    monkeypatch.setattr(reasoning, "probe", lambda *a, **k: pytest.fail("probe must not run"))
    assert not tab.test_reasoning() and not tab.is_testing()
    assert "reasoning" not in tab.providers["hub"]


def test_changed_model_makes_the_test_stale_and_duplicate_drops_it(qtbot, hub_cfg, no_boxes, monkeypatch):
    hub_cfg["providers"]["hub"]["reasoning"] = fake_result().to_config()
    hub_cfg.save()
    dlg, tab = settings(qtbot, hub_cfg)
    assert tab.reasoning_mode() == "off" and tab.reasoning_combo.model().item(1).isEnabled()
    # Duplicate with another model: the test is not copied, the manual request fields are
    monkeypatch.setattr(tab, "load_models", lambda: None)
    tab.duplicate_provider()
    tab.choose_model("other-model")
    assert tab.apply_form()
    copy = tab.providers[tab.current]
    assert "reasoning" not in copy and copy["request_extra"] == {"thinking": {"type": "disabled"}}
    assert tab.reasoning_mode() == "default" and not tab.reasoning_combo.model().item(1).isEnabled()
    # the original with another model: stale, only "Model default" is offered
    tab._set_list_row("hub")
    tab._load("hub")
    tab.choose_model("new-model")
    assert tab.apply_form()
    st = tab.reasoning_state()
    assert st.stale and "think-model" in tab.reasoning_status.text()
    assert not tab.reasoning_combo.model().item(1).isEnabled()
    assert tab.reasoning_combo.model().item(1).toolTip() == RUN_TEST_FIRST


def test_provider_batch_size(qtbot, hub_cfg, no_boxes):
    hub_cfg["batch_tokens"] = 3000
    dlg, tab = settings(qtbot, hub_cfg)
    assert tab.batch_spin.value() == 0 and tab.batch_spin.text() == "default (3,000 tokens)"
    assert tab.batch_hint.text().startswith(BATCH_HINT)
    assert not tab.form_dirty()
    tab.batch_spin.setValue(1200)
    assert tab.form_dirty() and tab.apply_form()
    assert tab.providers["hub"]["batch_tokens"] == 1200 and tab.providers["hub"]["request_extra"]
    # General changes the default text
    dlg.general_tab.batch_spin.setValue(5000)
    dlg.tabs.setCurrentWidget(dlg.general_tab)
    dlg.tabs.setCurrentWidget(tab)
    tab.batch_spin.setValue(0)
    assert tab.batch_spin.text() == "default (5,000 tokens)"
    assert tab.apply_form() and "batch_tokens" not in tab.providers["hub"]
    tab.batch_spin.setValue(800)
    dlg.accept()
    saved = Config(hub_cfg.path)
    assert saved["providers"]["hub"]["batch_tokens"] == 800 and saved["batch_tokens"] == 5000


# ------------------------------------------------------------------ translate dialog
@pytest.fixture
def thinking_llm(monkeypatch):
    """Answers like fake_llm, but reports 8 of 12 output tokens as reasoning."""
    calls = []

    def chat(self, model, system, user):
        calls.append(user)
        lines = [line.split("\t") for line in user.splitlines() if "\t" in line]
        return "\n".join(f"{i}\tDE {t}" for i, *_, t in lines), Usage(10, 12, 8)
    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    return calls


def test_translate_dialog_batch_size_plan_and_reasoning(qtbot, providers, thinking_llm, no_boxes):
    providers.cfg["providers"]["fake"]["batch_tokens"] = 20
    dlg = TranslateDialog(providers, None)
    qtbot.addWidget(dlg)
    assert dlg.batch_spin.value() == 20                     # prefilled from the provider
    texts, batches, per_batch, tokens = dlg.plan()
    assert batches > 2
    assert dlg.plan_label.text().startswith(f"{texts} texts → ~{batches} batches of ~")
    assert f"tokens each)" in dlg.plan_label.text()
    assert dlg.max_batches_of.text() == f"of {batches}"
    dlg.set_provider("other")                               # no own size: the general one
    assert dlg.batch_spin.value() == providers.cfg["batch_tokens"]
    dlg.set_provider("fake")
    dlg.max_batches.setValue(2)
    seen = []
    set_format = dlg.progress.setFormat
    dlg.progress.setFormat = lambda text: (seen.append(text), set_format(text))
    with qtbot.waitSignal(dlg.translated, timeout=10000):
        dlg.start()
    assert len(thinking_llm) == 2
    assert seen[-2:] == [f"fake-model: Batch 2 / {batches} (limit 2)", "done"]
    assert dlg.progress.maximum() == 2                      # the bar reaches 100 % of this run
    assert "of which reasoning: 16" in dlg.counters.text()
    assert dlg.reasoning_warning.isVisibleTo(dlg) and dlg.reasoning_warning.text() == REASONING_WARNING


def test_progress_text_and_warning_threshold(qtbot, providers, no_boxes):
    dlg = TranslateDialog(providers, None)
    qtbot.addWidget(dlg)
    p = Progress(1, 0, 0, 100, 100, 3, 10, "m", {}, 30, 12, 0)
    assert dlg.progress_text(p) == "m: Batch 3 / 12"
    assert dlg.progress_text(Progress(1, 0, 0, 1, 1, 3, 4, "m", {}, 0, 12, 4)) == "m: Batch 3 / 12 (limit 4)"
    dlg._show_counters(p)
    assert "of which reasoning: 30" in dlg.counters.text() and not dlg.reasoning_warning.isVisibleTo(dlg)
    dlg._show_counters(Progress(1, 0, 0, 100, 100, 3, 10, "m", {}, 31, 12, 0))
    assert dlg.reasoning_warning.isVisibleTo(dlg)


# ------------------------------------------------------------------ review window
def review(qtbot, ws, monkeypatch):
    monkeypatch.setattr(ReviewWindow, "_ask_unsaved", lambda self: "discard")
    w = ReviewWindow(ws, None)
    qtbot.addWidget(w)
    return w


def select(w, source):
    for i in range(w.model.rowCount()):
        if w.model.row_dict(i)["source"] == source:
            assert w.select_source_row(i)
            return
    raise AssertionError(source)


def test_use_suggestion_offers_the_best_source(qtbot, workspace, monkeypatch):
    mem = workspace.memory
    src = sorted(r["source"] for r in workspace.strings())
    failed, replaced, reset = src[0], src[1], src[2]
    mem.set(failed, "kaputt {0", "failed", "m1", "p")
    mem.set(replaced, "alt", "translated", "m1", "p")
    mem.set(replaced, "neu", "translated", "m2", "p")
    mem.set(reset, "vorher", "translated", "m1", "p")
    mem.reset(reset)
    w = review(qtbot, workspace, monkeypatch)
    select(w, failed)
    assert w.use_suggestion_btn.text() == "Use last model output" and w.use_suggestion_btn.isEnabled()
    assert "kaputt {0" in w.use_suggestion_btn.toolTip()
    w.use_suggestion_btn.click()
    assert w.translation_edit.toPlainText() == "kaputt {0"
    select(w, replaced)
    assert w.use_suggestion_btn.text() == "Use previous translation"
    w.use_suggestion()
    assert w.translation_edit.toPlainText() == "alt"
    select(w, reset)
    assert w.use_suggestion_btn.text() == "Use previous translation"
    w.use_suggestion()
    assert w.translation_edit.toPlainText() == "vorher"
    # after a save the refreshed rows carry the suggestion fields too
    w.save_current()
    row = w.current_row()
    assert row["suggestion_source"] == "" and "revalidated" in row
    plain = next(s for s in src[3:] if not mem.get(s))
    select(w, plain)
    assert w.use_suggestion_btn.text() == "Use suggestion" and not w.use_suggestion_btn.isEnabled()


@pytest.fixture
def rules_ws(workspace):
    from pathlib import Path
    game = Path(workspace.install.path)
    (game / "Mods" / "alpha" / "Defs" / "r.xml").write_text(RULES)
    workspace.scan()
    workspace.memory.set("seen", "gesehen", "translated", "m", "p")
    return workspace


def test_rule_words_tooltip_and_info(qtbot, rules_ws, monkeypatch):
    w = review(qtbot, rules_ws, monkeypatch)
    select(w, STORY)
    assert w.rule_values() == {"staring": [("staring blankly", None)], "saw": [("seen", "gesehen"),
                                                                             ("spotted", None)]}
    tip = w.rule_tooltip("saw")
    assert tip.startswith("<b>[saw]</b>") and "seen → gesehen" in tip and "spotted → <i>not translated yet</i>" in tip
    assert w.rule_tooltip("RECIPIENT_nameDef") == ""        # a pawn symbol, no rule word
    info = w.rule_words_label.text()
    assert "[staring]: staring blankly → not translated yet" in info and "[saw]: seen → gesehen" in info
    assert w._editor_form.isRowVisible(w.rule_words_label)
    # hovering: the [keyword] under the mouse in the source editor
    w.resize(1100, 750)
    w.show()
    qtbot.waitExposed(w)
    edit = w.source_edit
    col = STORY.index("[saw]") + 2
    cur = edit.textCursor()
    cur.setPosition(col)
    pos = edit.cursorRect(cur).center()
    assert w.rule_tooltip_at(edit, pos) == tip
    assert w.rule_tooltip_at(edit, QPoint(pos.x(), pos.y() + 300)) == ""
    assert keyword_at(STORY, STORY.index("[staring]")) == "staring" and keyword_at("plain text", 3) is None
    # a string without rule words hides the row
    select(w, next(r["source"] for r in rules_ws.strings() if "[" not in r["source"]))
    assert not w._editor_form.isRowVisible(w.rule_words_label)


# ------------------------------------------------------------------ main window
def make_window(qtbot, cfg):
    win = mw.MainWindow(cfg)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.is_busy(), timeout=10000)
    return win


def test_export_action_opens_dialog_with_selection(qtbot, providers, monkeypatch):
    from lokingual.gui.export_dialog import ExportDialog
    win = make_window(qtbot, providers.cfg)
    assert win.export_action in win.translation_menu.actions()
    assert win.export_action.isEnabled()
    toolbar = win.findChild(mw.QToolBar, "main_toolbar")
    assert win.export_action in toolbar.actions()
    win.table.selectRow(0)
    selected = win.selected_packages()
    opened = []
    monkeypatch.setattr(ExportDialog, "open", lambda self: opened.append(self))
    win.export_action.trigger()
    dlg = opened[0]
    assert isinstance(dlg, ExportDialog) and dlg.parent() is win
    names = [dlg.mods[m].name for m in dlg.selected_packages()]
    assert names == selected
    dlg.close()
    win._job = object()                                    # busy: no export
    win._update_actions()
    assert not win.export_action.isEnabled() and win.open_export() is None
    win._job = None
    win._update_actions()


def test_status_bar_does_not_overlap_in_narrow_window(qtbot, providers):
    win = make_window(qtbot, providers.cfg)
    win.resize(900, 600)
    win.show()
    qtbot.waitExposed(win)
    label, target = win.status_label, win.language_label
    path, mem = providers.install.path, providers.memory.path
    assert path in label.text() and mem in label.text() and "strings in memory" in label.text()
    assert path in label.toolTip() and mem in label.toolTip()
    qtbot.waitUntil(lambda: label.fontMetrics().horizontalAdvance(label.shown_text()) <= label.width())
    assert label.geometry().right() < target.geometry().left()
    assert target.isVisible() and target.text().startswith("Target:")
    shown = label.shown_text()
    if shown != label.text():                               # elided in the middle, the count stays readable
        assert "…" in shown and shown.endswith("strings in memory")
