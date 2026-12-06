"""Parallel batch translation: sliding window concurrency, level barriers, stop/budget draining,
AuthError/BadRequest/ContentBlocked/429 handling, and Config/Workspace/Settings/CLI round trips."""
from __future__ import annotations

import json
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QFormLayout, QGroupBox, QMessageBox, QSpinBox

from lokingual import cli
from lokingual.core import secrets, translator as translator_mod
from lokingual.core.config import PARALLEL_MAX, PARALLEL_MIN, PROVIDER_KEYS, Config, clean_parallel, make_provider
from lokingual.core.llm import AuthError, BadRequest, ContentBlocked, OpenAICompatible, ProviderError, Usage
from lokingual.core.memory import REFUSED, TRANSLATED, TranslationMemory
from lokingual.core.rules import RuleIndex
from lokingual.core.translator import RATE_LIMIT_HINT, plan_batches, translate
from lokingual.core.units import TextUnit
from lokingual.core.workspace import Workspace
from lokingual.gui.settings_dialog import PARALLEL_TOOLTIP, SettingsDialog


def _units(*texts: str) -> list[TextUnit]:
    return [TextUnit("mod", "keyed", f"K{i}", t) for i, t in enumerate(texts)]


def _rule(defname: str, prefix: str, text: str, translatable: bool = True) -> TextUnit:
    return TextUnit("mod", "def", f"{defname}.rulesStrings.{prefix}", text, prefix, "rule",
                    {"type": "RulePackDef", "defName": defname}, translatable)


class ConcurrentProvider:
    """Thread-safe fake LLM provider recording active and peak concurrent ``chat`` calls."""

    def __init__(self, delay: float = 0.05, translate_fn=None, per_call_delay=None):
        self.delay = delay
        self.translate_fn = translate_fn or (lambda s: f"DE {s}")
        self.per_call_delay = per_call_delay
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.calls = 0
        self.payloads: list[str] = []
        self.events: list[tuple] = []

    def chat(self, model: str, system: str, user: str) -> tuple[str, Usage]:
        with self.lock:
            call_no = self.calls
            self.calls += 1
            self.active += 1
            if self.active > self.max_active:
                self.max_active = self.active
            self.payloads.append(user)
            self.events.append(("start", call_no, user))
        try:
            wait_s = self.per_call_delay(call_no, user) if self.per_call_delay else self.delay
            if wait_s > 0:
                time.sleep(wait_s)
            out: list[str] = []
            char_sum = 0
            for line in user.splitlines():
                if line.startswith("#") or "\t" not in line:
                    continue
                parts = line.split("\t")
                item_id, text = parts[0], parts[-1]
                char_sum += len(text)
                out.append(f"{item_id}\t{self.translate_fn(text)}")
            usage = Usage(
                prompt_tokens=20 + char_sum,
                completion_tokens=10 + char_sum,
                reasoning_tokens=2,
                cache_read_tokens=4,
                cache_write_tokens=1,
            )
            return "\n".join(out), usage
        finally:
            with self.lock:
                self.events.append(("end", call_no, user))
                self.active -= 1


# ------------------------------------------------------------------ concurrency & equivalence
def test_parallel_4_concurrency_speed_and_equivalence_with_sequential(tmp_path):
    texts = [f"Text item number {i:02d}" for i in range(12)]
    units = _units(*texts)

    mem_seq = TranslationMemory(str(tmp_path / "seq.sqlite"), "de")
    prov_seq = ConcurrentProvider(delay=0.05)
    logs_seq: list[str] = []
    t0 = time.perf_counter()
    st_seq = translate(units, mem_seq, prov_seq, ["m"], language="German", token_budget=10,
                       log=logs_seq.append, parallel=1)
    elapsed_seq = time.perf_counter() - t0

    mem_par = TranslationMemory(str(tmp_path / "par.sqlite"), "de")
    prov_par = ConcurrentProvider(delay=0.05)
    logs_par: list[str] = []
    progress_par: list[tuple[int, int]] = []
    t1 = time.perf_counter()
    st_par = translate(units, mem_par, prov_par, ["m"], language="German", token_budget=10,
                       log=logs_par.append, on_batch=lambda _s, n, total, _m: progress_par.append((n, total)),
                       parallel=4)
    elapsed_par = time.perf_counter() - t1

    assert prov_seq.calls == 12 and prov_seq.max_active == 1
    assert prov_par.calls == 12 and prov_par.max_active == 4
    assert elapsed_par < elapsed_seq * 0.65

    assert logs_seq[0] == "[m] 12 texts (English -> German) in 12 batches"
    assert logs_par[0] == "[m] 12 texts (English -> German) in 12 batches, 4 parallel"

    assert (st_par.ok, st_par.refused, st_par.failed, st_par.batches) == (12, 0, 0, 12)
    assert st_par.usage == st_seq.usage
    assert st_par.by_model == st_seq.by_model
    assert progress_par == [(i, 12) for i in range(1, 13)]

    reloaded = TranslationMemory(str(tmp_path / "par.sqlite"), "de")
    for t in texts:
        assert mem_par.translation(t) == mem_seq.translation(t) == f"DE {t}"
        assert reloaded.translation(t) == f"DE {t}"

    # Every batch keeps its own 1-based batch number in the log even when completed out of order
    seen_tags = {ln.strip().split(":", 1)[0] for ln in logs_par[1:]}
    assert seen_tags == {f"batch {i}/12" for i in range(1, 13)}


def test_completion_order_logs_keep_own_batch_number_and_parallel_1_matches_default(tmp_path):
    texts = [f"Sentence number {i}" for i in range(4)]
    units = _units(*texts)

    # Batch 1 is slower than batch 2, so batch 2 finishes first and logs "batch 2/4" before "batch 1/4"
    delays = {0: 0.06, 1: 0.01, 2: 0.03, 3: 0.02}
    prov = ConcurrentProvider(per_call_delay=lambda idx, _u: delays[idx])
    logs: list[str] = []
    seen_progress: list[tuple[int, int]] = []
    translate(units, TranslationMemory(str(tmp_path / "oo.sqlite"), "de"), prov, ["m"],
              language="German", token_budget=10, log=logs.append,
              on_batch=lambda _s, n, t, _m: seen_progress.append((n, t)), parallel=2)
    batch_order = [ln.strip().split(":", 1)[0] for ln in logs[1:]]
    assert batch_order.index("batch 2/4") < batch_order.index("batch 1/4")
    assert sorted(batch_order) == [f"batch {i}/4" for i in range(1, 5)]
    assert seen_progress == [(1, 4), (2, 4), (3, 4), (4, 4)]

    # parallel=1 produces identical logs, progress and stats as omitting parallel
    logs_def: list[str] = []
    logs_one: list[str] = []
    st_def = translate(units, TranslationMemory(str(tmp_path / "d.sqlite"), "de"),
                       ConcurrentProvider(delay=0.0), ["m"], language="German", token_budget=10,
                       log=logs_def.append)
    st_one = translate(units, TranslationMemory(str(tmp_path / "o.sqlite"), "de"),
                       ConcurrentProvider(delay=0.0), ["m"], language="German", token_budget=10,
                       log=logs_one.append, parallel=1)
    assert logs_def == logs_one
    assert st_def == st_one


# ------------------------------------------------------------------ level boundaries
def test_level_boundaries_wait_for_building_blocks_before_building_next_level_payloads(tmp_path):
    units = [
        _rule("R1", "saw->", "seen"),
        _rule("R1", "staring->", "staring blankly"),
        _rule("R1", "hug->", "hugged"),
        _rule("R1", "wave->", "waved"),
        _rule("R1", "r1->", "Someone [saw] me [staring]."),
        _rule("R1", "r2->", "Someone [hug] me and [wave]."),
    ]
    rules = RuleIndex(units)
    mem_check = TranslationMemory(str(tmp_path / "check.sqlite"), "de")
    planned = plan_batches([u.source for u in units], token_budget=5, rules=rules, memory=mem_check)
    assert [b.level for b in planned] == [0, 0, 0, 0, 1, 1]

    words = {
        "seen": "gesehen",
        "staring blankly": "starrend",
        "hugged": "umarmt",
        "waved": "gewunken",
    }

    def tr(src: str) -> str:
        return words.get(src, f"DE {src}")

    def delay_fn(_idx: int, user: str) -> float:
        # Make one building-block batch slower so a premature level-1 submit would overtake it
        if "staring blankly" in user:
            return 0.08
        return 0.03

    mem = TranslationMemory(str(tmp_path / "rules.sqlite"), "de")
    prov = ConcurrentProvider(translate_fn=tr, per_call_delay=delay_fn)
    st = translate(units, mem, prov, ["m"], language="German", token_budget=5, rules=rules,
                   log=lambda *_: None, parallel=4)

    assert st.ok == 6 and st.batches == 6
    assert prov.max_active >= 2  # level 0 ran concurrently

    level0_ends = [i for i, (ev, _, u) in enumerate(prov.events)
                   if ev == "end" and any(w in u for w in words)]
    level1_starts = [i for i, (ev, _, u) in enumerate(prov.events)
                     if ev == "start" and ("Someone [saw]" in u or "Someone [hug]" in u)]
    assert len(level0_ends) == 4 and len(level1_starts) == 2
    assert max(level0_ends) < min(level1_starts)

    saw_payload = next(p for p in prov.payloads if "Someone [saw] me [staring]." in p)
    hug_payload = next(p for p in prov.payloads if "Someone [hug] me and [wave]." in p)
    assert "[saw] = gesehen" in saw_payload and "[staring] = starrend" in saw_payload
    assert "[hug] = umarmt" in hug_payload and "[wave] = gewunken" in hug_payload


# ------------------------------------------------------------------ stop, budget & max_batches
def test_stop_after_two_results_submits_nothing_new_and_applies_in_flight(tmp_path):
    texts = [f"Stop test line {i:02d}" for i in range(12)]
    units = _units(*texts)
    mem = TranslationMemory(str(tmp_path / "stop.sqlite"), "de")

    # Calls 0 and 1 finish quickly; calls 2, 3, 4 (submitted after call 0) are still in flight when stop flips
    def per_delay(call_no: int, _u: str) -> float:
        if call_no == 0:
            return 0.01
        if call_no == 1:
            return 0.025
        return 0.08

    prov = ConcurrentProvider(per_call_delay=per_delay)
    results = 0
    logs: list[str] = []

    def on_batch(_st, _n, _total, _model):
        nonlocal results
        results += 1

    st = translate(units, mem, prov, ["m"], language="German", token_budget=10,
                   log=logs.append, should_stop=lambda: results >= 2, on_batch=on_batch,
                   parallel=4)

    # Initial 4 + 1 after result #1 = 5 submitted; after result #2 should_stop is True -> no 6th submit
    assert prov.calls == 5
    assert st.batches == 5 and st.ok == 5
    assert logs[-1] == "stopped"

    reloaded = TranslationMemory(str(tmp_path / "stop.sqlite"), "de")
    for t in texts[:5]:
        assert reloaded.translation(t) == f"DE {t}"
    for t in texts[5:]:
        assert reloaded.status(t) == "open"


def test_token_budget_and_max_batches_with_parallel(tmp_path):
    texts = [f"Limit line {i:02d}" for i in range(10)]
    units = _units(*texts)

    # max_batches counts submitted batches even when parallel > max_batches
    mem_lim = TranslationMemory(str(tmp_path / "lim.sqlite"), "de")
    prov_lim = ConcurrentProvider(delay=0.02)
    logs_lim: list[str] = []
    st_lim = translate(units, mem_lim, prov_lim, ["m"], language="German", token_budget=10,
                       max_batches=3, log=logs_lim.append, parallel=6)
    assert prov_lim.calls == 3 and st_lim.batches == 3 and st_lim.ok == 3
    assert logs_lim[0] == "[m] 10 texts (English -> German) in 10 batches, running 3 of 10 batches (limit), 6 parallel"

    # max_tokens stops submitting once reached and applies paid-for in-flight batches
    mem_bud = TranslationMemory(str(tmp_path / "bud.sqlite"), "de")
    prov_bud = ConcurrentProvider(per_call_delay=lambda idx, _u: 0.01 if idx == 0 else 0.06)
    logs_bud: list[str] = []
    st_bud = translate(units, mem_bud, prov_bud, ["m"], language="German", token_budget=10,
                       max_tokens=50, log=logs_bud.append, parallel=3)
    # 3 submitted initially; after call 0 completes (> 50 prompt+completion tokens), nothing new is submitted
    assert prov_bud.calls == 3 and st_bud.batches == 3 and st_bud.ok == 3
    assert st_bud.budget_reached is True
    assert logs_bud[-1] == "token budget of 50 reached – stopped"


# ------------------------------------------------------------------ errors & rate limits
def test_auth_error_in_worker_waits_for_others_saves_and_reraises(tmp_path):
    texts = [f"Auth line {i:02d}" for i in range(8)]
    units = _units(*texts)
    mem = TranslationMemory(str(tmp_path / "auth.sqlite"), "de")

    class FailingProvider:
        def __init__(self):
            self.lock = threading.Lock()
            self.calls = 0
            self.finished_ok: list[int] = []

        def chat(self, model, system, user):
            with self.lock:
                idx = self.calls
                self.calls += 1
            if idx == 1:
                time.sleep(0.01)
                raise AuthError("access denied (401): invalid api key")
            time.sleep(0.05)
            lines = [ln.split("\t") for ln in user.splitlines() if "\t" in ln and not ln.startswith("#")]
            out = "\n".join(f"{i}\tDE {t}" for i, *_, t in lines)
            with self.lock:
                self.finished_ok.append(idx)
            return out, Usage(10, 10)

    prov = FailingProvider()
    with pytest.raises(AuthError, match="401"):
        translate(units, mem, prov, ["m"], language="German", token_budget=10,
                  log=lambda *_: None, parallel=4)

    # No new batches submitted after the AuthError; the other 3 in-flight workers finished and were saved
    assert prov.calls == 4
    assert sorted(prov.finished_ok) == [0, 2, 3]
    reloaded = TranslationMemory(str(tmp_path / "auth.sqlite"), "de")
    for i in (0, 2, 3):
        assert reloaded.status(texts[i]) == TRANSLATED
        assert reloaded.translation(texts[i]) == f"DE {texts[i]}"
    assert reloaded.status(texts[1]) == "open"
    for i in range(4, 8):
        assert reloaded.status(texts[i]) == "open"


def test_bad_request_and_rate_limit_hint_and_content_blocked_in_parallel(tmp_path):
    # Rate-limit ProviderError logs the hint once per parallel run (and never on parallel=1)
    units = _units(*[f"Rate line {i}" for i in range(5)])

    class RateLimited:
        def __init__(self):
            self.lock = threading.Lock()
            self.n = 0

        def chat(self, model, system, user):
            with self.lock:
                self.n += 1
                cur = self.n
            if cur in (1, 2):
                raise ProviderError("HTTP 429: Rate limit reached")
            lines = [ln.split("\t") for ln in user.splitlines() if "\t" in ln and not ln.startswith("#")]
            return "\n".join(f"{i}\tDE {t}" for i, *_, t in lines), Usage(5, 5)

    logs_par: list[str] = []
    st = translate(units, TranslationMemory(str(tmp_path / "rl_par.sqlite"), "de"),
                   RateLimited(), ["m"], language="German", token_budget=10, log=logs_par.append, parallel=3)
    assert st.ok == 3 and st.batches == 3
    assert logs_par.count(RATE_LIMIT_HINT) == 1

    logs_seq: list[str] = []
    translate(units, TranslationMemory(str(tmp_path / "rl_seq.sqlite"), "de"),
              RateLimited(), ["m"], language="German", token_budget=10, log=logs_seq.append, parallel=1)
    assert RATE_LIMIT_HINT not in logs_seq

    # ContentBlocked during a parallel run splits in the calling thread and isolates the blocked text
    class PolicyFilter:
        def chat(self, model, system, user):
            time.sleep(0.01)
            lines = [ln for ln in user.splitlines() if not ln.startswith("#") and "\t" in ln]
            if any("FORBIDDEN" in ln for ln in lines):
                raise ContentBlocked("blocked by the provider's content policy (403)")
            return "\n".join(f"{ln.split(chr(9))[0]}\tDE {ln.split(chr(9))[-1]}" for ln in lines), Usage(8, 8)

    cb_texts = ["good 1", "FORBIDDEN 2", "good 3", "good 4", "good 5", "good 6"]
    mem_cb = TranslationMemory(str(tmp_path / "cb.sqlite"), "de")
    st_cb = translate(_units(*cb_texts), mem_cb, PolicyFilter(), ["m"], language="German",
                      token_budget=30, log=lambda *_: None, parallel=2)
    assert st_cb.ok == 5 and st_cb.refused == 1
    assert mem_cb.status("FORBIDDEN 2") == REFUSED
    assert mem_cb.translation("good 1") == "DE good 1"

    # BadRequest is also fatal after draining in-flight batches
    class BadReqProvider:
        def __init__(self):
            self.lock = threading.Lock()
            self.n = 0

        def chat(self, model, system, user):
            with self.lock:
                self.n += 1
                cur = self.n
            if cur == 1:
                raise BadRequest("request rejected (400)")
            time.sleep(0.02)
            lines = [ln.split("\t") for ln in user.splitlines() if "\t" in ln]
            return "\n".join(f"{i}\tDE {t}" for i, *_, t in lines), Usage(5, 5)

    mem_br = TranslationMemory(str(tmp_path / "br.sqlite"), "de")
    with pytest.raises(BadRequest):
        translate(_units("a", "b", "c"), mem_br, BadReqProvider(), ["m"], language="German",
                  token_budget=1, log=lambda *_: None, parallel=2)
    assert TranslationMemory(str(tmp_path / "br.sqlite"), "de").translation("b") == "DE b"


# ------------------------------------------------------------------ Config / Workspace / Settings / CLI
def test_config_and_workspace_parallel_round_trip(tmp_path, monkeypatch):
    from gui.conftest import _make_game

    assert "parallel" in PROVIDER_KEYS
    assert (PARALLEL_MIN, PARALLEL_MAX) == (1, 32)
    assert clean_parallel(8) == 8
    assert clean_parallel("16") == 16
    assert clean_parallel(0) == 1
    assert clean_parallel(-5) == 1
    assert clean_parallel(99) == 32
    for bad in (None, True, False, "", "abc", 2.5, float("nan"), []):
        assert clean_parallel(bad, 1) == 1
    assert "parallel" not in make_provider("https://h.invalid/v1", "m")
    assert make_provider("https://h.invalid/v1", "m", parallel=6)["parallel"] == 6
    assert make_provider("https://h.invalid/v1", "m", parallel=99)["parallel"] == 32

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    store = {"fast": "sk-fast", "plain": "sk-plain"}
    monkeypatch.setattr(secrets, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "set_key", lambda p, k: store.__setitem__(p, k))

    cfg_path = tmp_path / "config" / "lokingual" / "config.json"
    cfg = Config(str(cfg_path))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    cfg.set_provider("fast", "https://h.invalid/v1", "m-fast", parallel=8)
    cfg.set_provider("plain", "https://h.invalid/v1", "m-plain")
    cfg.save()

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))["providers"]
    assert raw["fast"]["parallel"] == 8
    assert "parallel" not in raw["plain"]

    reloaded = Config(str(cfg_path))
    assert reloaded.provider("fast")["parallel"] == 8
    assert "parallel" not in reloaded.provider("plain")
    dup_copy, _ = reloaded.duplicate_provider("fast", model="m-fast-2")
    dup_override, _ = reloaded.duplicate_provider("fast", "fast-override", model="m-fast-3", parallel=4)
    assert reloaded.provider(dup_copy)["parallel"] == 8
    assert reloaded.provider(dup_override)["parallel"] == 4

    ws = Workspace(reloaded, "rimworld")
    ws.scan()
    assert ws.provider_info("fast").parallel == 8
    assert ws.provider_info("plain").parallel == 1

    seen_parallel: list[int] = []
    real_translate = translator_mod.translate

    def spy_translate(*args, **kwargs):
        seen_parallel.append(kwargs.get("parallel"))
        return real_translate(*args, **kwargs)

    monkeypatch.setattr("lokingual.core.workspace.translate", spy_translate)
    monkeypatch.setattr(OpenAICompatible, "chat",
                        lambda self, model, system, user: (
                            "\n".join(f"{ln.split(chr(9))[0]}\tDE {ln.split(chr(9))[-1]}"
                                      for ln in user.splitlines() if "\t" in ln),
                            Usage(5, 5),
                        ))

    ws.translate("fast", max_batches=1, log=lambda *_: None)
    ws.translate("plain", max_batches=1, log=lambda *_: None)
    ws.translate("fast", max_batches=1, log=lambda *_: None, parallel=3)
    assert seen_parallel == [8, 1, 3]


def test_settings_dialog_parallel_row_round_trip(qtbot, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "")
    monkeypatch.setattr(secrets, "_keyring_key", lambda _p: "")
    monkeypatch.setattr(secrets, "set_key", lambda _p, _k: None)
    monkeypatch.setattr(secrets, "backend_name", lambda: "test")
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: QMessageBox.StandardButton.No)

    cfg = Config(str(tmp_path / "config" / "lokingual" / "config.json"))
    cfg["providers"] = {"hub": {"url": "https://hub.invalid/v1", "model": "m1"}}
    cfg["default_provider"] = "hub"
    cfg.save()

    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab

    # Row "Parallel requests:" sits immediately after "Batch size (tokens):"
    provider_box = next(b for b in tab.findChildren(QGroupBox) if b.title() == "Provider")
    form = provider_box.layout()
    assert isinstance(form, QFormLayout)
    labels = [
        form.itemAt(r, QFormLayout.ItemRole.LabelRole).widget().text()
        for r in range(form.rowCount())
        if form.itemAt(r, QFormLayout.ItemRole.LabelRole) is not None
        and form.itemAt(r, QFormLayout.ItemRole.LabelRole).widget() is not None
    ]
    batch_idx = labels.index("Batch size (tokens):")
    assert labels[batch_idx + 1] == "Parallel requests:"

    assert isinstance(tab.parallel_spin, QSpinBox)
    assert (tab.parallel_spin.minimum(), tab.parallel_spin.maximum()) == (1, 32)
    assert tab.parallel_spin.value() == 1
    assert tab.parallel_spin.toolTip() == (
        "How many batches are sent at the same time. Local servers like vLLM and most cloud APIs are "
        "much faster with 4–16; lower it if the provider answers with rate-limit errors. 1 = one after another. "
        "Set it to the provider's limit of concurrent requests (sessions), if it has one."
    )
    assert tab.parallel_spin.toolTip() == PARALLEL_TOOLTIP
    assert not tab.form_dirty()

    tab.parallel_spin.setValue(8)
    assert tab.form_dirty()
    dlg.accept()

    raw1 = json.loads(open(cfg.path, encoding="utf-8").read())["providers"]
    assert raw1["hub"]["parallel"] == 8

    # Reopen: loads 8 cleanly, Duplicate copies 8, setting original back to 1 resets to default
    dlg2 = SettingsDialog(Config(cfg.path))
    qtbot.addWidget(dlg2)
    tab2 = dlg2.providers_tab
    assert tab2.parallel_spin.value() == 8 and not tab2.form_dirty()

    tab2.duplicate_provider()
    assert tab2.parallel_spin.value() == 8
    tab2.choose_model("m2")
    assert tab2.apply_form()

    tab2._set_list_row("hub")
    tab2._load("hub")
    tab2.parallel_spin.setValue(1)
    assert tab2.form_dirty()
    dlg2.accept()

    reloaded = Config(cfg.path)
    assert clean_parallel(reloaded.provider("hub").get("parallel"), 1) == 1
    assert reloaded.provider("hub · m2")["parallel"] == 8


def test_cli_provider_and_translate_parallel(tmp_path, monkeypatch, capsys):
    from gui.conftest import _make_game

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    store = {"vllm": "sk-v"}
    monkeypatch.setattr(secrets, "set_key", lambda p, k: store.__setitem__(p, k))
    monkeypatch.setattr(secrets, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: store.get(p, ""))
    monkeypatch.setattr("lokingual.core.llm.resolve_api_url", lambda url, *a, **k: (url, None))

    cfg_path = tmp_path / "config" / "lokingual" / "config.json"
    game_dir = _make_game(tmp_path)

    cli.main(["provider", "add", "vllm", "http://localhost:8000/v1", "--model", "qwen3", "--parallel", "8"])
    cli.main(["provider", "add", "seq", "http://localhost:8000/v1", "--model", "llama3"])
    cli.main(["provider", "duplicate", "vllm", "--model", "qwen3-coder"])
    cli.main(["provider", "duplicate", "vllm", "vllm-2", "--model", "qwen3-mini", "--parallel", "4"])
    capsys.readouterr()

    cfg = Config(str(cfg_path))
    assert cfg.provider("vllm")["parallel"] == 8
    assert "parallel" not in cfg.provider("seq")
    assert cfg.provider("vllm · qwen3-coder")["parallel"] == 8
    assert cfg.provider("vllm-2")["parallel"] == 4

    cli.main(["provider", "list"])
    out_list = capsys.readouterr().out.splitlines()
    by_substr = lambda name: next(ln for ln in out_list if f" {name} " in ln)
    assert "parallel: 8" in by_substr("vllm")
    assert "parallel: 1" in by_substr("seq")
    assert "parallel: 8" in by_substr("vllm · qwen3-coder")
    assert "parallel: 4" in by_substr("vllm-2")

    for bad in ("0", "-1", "33"):
        with pytest.raises(SystemExit, match="parallel"):
            cli.main(["provider", "add", "bad", "http://localhost:8000/v1", "--model", "m", "--parallel", bad])

    # CLI translate uses provider parallel by default, and --parallel N overrides for one run
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(game_dir)
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    cfg.save()
    cli.main(["scan", "rimworld"])
    capsys.readouterr()

    monkeypatch.setattr(OpenAICompatible, "chat",
                        lambda self, model, system, user: (
                            "\n".join(f"{ln.split(chr(9))[0]}\tDE {ln.split(chr(9))[-1]}"
                                      for ln in user.splitlines() if "\t" in ln and not ln.startswith("#")),
                            Usage(10, 10),
                        ))

    cli.main(["translate", "rimworld", "--provider", "vllm", "--max", "1"])
    out1 = capsys.readouterr().out
    assert ", 8 parallel" in out1

    cli.main(["translate", "rimworld", "--provider", "vllm", "--status", "translated", "--max", "1",
              "--parallel", "3"])
    out2 = capsys.readouterr().out
    assert ", 3 parallel" in out2
    assert Config(str(cfg_path)).provider("vllm")["parallel"] == 8

    with pytest.raises(SystemExit, match="parallel"):
        cli.main(["translate", "rimworld", "--provider", "vllm", "--parallel", "0"])
