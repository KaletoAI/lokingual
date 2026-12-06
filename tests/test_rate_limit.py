"""Requests-per-minute limit of a provider: the sliding-window limiter, the provider setting in
config/CLI/settings dialog, and how a translation run waits for it or stops while waiting."""
from __future__ import annotations

import json
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from lokingual import cli
from lokingual.core import llm, secrets
from lokingual.core.config import RPM_MAX, Config, clean_rpm, make_provider
from lokingual.core.llm import RateLimiter, RunStopped, Usage
from lokingual.core.memory import TranslationMemory
from lokingual.core.translator import RATE_LIMIT_HINT_ONE, translate
from lokingual.core.units import TextUnit


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s
        self.slept += s


def _limiter(n: int) -> tuple[RateLimiter, FakeClock]:
    clock = FakeClock()
    return RateLimiter(n, clock=clock, sleep=clock.sleep), clock


# ------------------------------------------------------------------ limiter
def test_limiter_allows_n_per_minute_then_waits_for_the_oldest():
    lim, clock = _limiter(3)
    times = []
    for _ in range(7):
        assert lim.acquire()
        times.append(clock.t)
    assert times[:3] == [1000.0] * 3                  # a burst up to the limit goes out at once
    assert all(t >= 1060.0 for t in times[3:6])       # the 4th waits until the 1st is 60 s old
    assert times[6] >= 1120.0
    for i in range(len(times)):                       # never more than 3 within any 60 s
        assert sum(1 for t in times if times[i] <= t < times[i] + 60) <= 3


def test_limiter_reports_the_wait_once_and_stops_when_asked():
    lim, clock = _limiter(1)
    waits = []
    assert lim.acquire(on_wait=lambda s, n: waits.append((round(s), n)))
    assert lim.acquire(on_wait=lambda s, n: waits.append((round(s), n)))
    assert waits == [(61, 1)]                         # 60 s window + 1 s margin
    stop_at = clock.t + 5
    assert not lim.acquire(should_stop=lambda: clock.t >= stop_at)
    assert clock.t < stop_at + 1                      # gave up soon after the stop, no slot taken
    assert len(lim._times) == 1


def test_limiter_is_thread_safe():
    lim = RateLimiter(5)
    got = []
    threads = [threading.Thread(target=lambda: got.append(lim.acquire(should_stop=lambda: True)))
               for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got.count(True) == 5 and got.count(False) == 15


# ------------------------------------------------------------------ config + client
def test_clean_rpm_and_provider_entry():
    assert clean_rpm(None) is not None and clean_rpm(None, None) is None
    assert clean_rpm(0, None) is None and clean_rpm(-3, None) is None and clean_rpm("x", None) is None
    assert clean_rpm("12") == 12 and clean_rpm(12.0) == 12 and clean_rpm(True, None) is None
    assert clean_rpm(10 ** 9) == RPM_MAX
    assert make_provider("https://x.invalid/v1", "m", rpm=20)["rpm"] == 20
    assert "rpm" not in make_provider("https://x.invalid/v1", "m", rpm=0)


def test_make_client_counts_per_host_and_each_entry_waits_for_its_own_limit(monkeypatch):
    monkeypatch.setattr(llm, "_LIMITERS", {})
    a = llm.make_client({"url": "https://rpm.invalid/v1", "model": "m", "rpm": 10})
    b = llm.make_client({"url": "https://RPM.invalid:443/v1", "model": "n", "rpm": 4, "api": "anthropic"})
    free = llm.make_client({"url": "https://rpm.invalid/v1", "model": "o"})
    other = llm.make_client({"url": "https://other.invalid/v1", "model": "m", "rpm": 4})
    assert a.limiter is b.limiter is free.limiter is not other.limiter
    assert (a.rpm, b.rpm, free.rpm) == (10, 4, 0)
    assert a.clone(prompt_suffix="/no_think").limiter is a.limiter and a.clone().rpm == 10
    lim, clock = _limiter(0)
    for c in (a, b, free):
        c.limiter = lim
    for _ in range(3):
        free._wait_turn()                              # not limited, but counted
    b._wait_turn()                                     # 4th request: still within b's 4
    start = clock.t
    b._wait_turn()                                     # 5th: b waits, a (10) does not
    assert clock.t >= start + 61
    start = clock.t
    a._wait_turn()
    assert clock.t == start
    a.should_stop = lambda: True
    for _ in range(10):
        lim.acquire()
    with pytest.raises(RunStopped):
        a.chat("m", "sys", "user")                     # stopped before anything is sent


def test_config_duplicate_and_cli_keep_rpm(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    store = {}
    monkeypatch.setattr(secrets, "set_key", lambda p, k: store.__setitem__(p, k))
    monkeypatch.setattr(secrets, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: store.get(p, ""))
    monkeypatch.setattr("lokingual.core.llm.resolve_api_url", lambda url, *a, **k: (url, None))
    cfg_path = tmp_path / "config" / "lokingual" / "config.json"

    cli.main(["provider", "add", "inf", "https://api.totalgpt.invalid/v1", "--model", "m",
              "--parallel", "2", "--rpm", "12"])
    cli.main(["provider", "add", "free", "https://other.invalid/v1", "--model", "m", "--rpm", "0"])
    cli.main(["provider", "duplicate", "inf", "--model", "m2"])
    capsys.readouterr()
    cfg = Config(str(cfg_path))
    assert cfg.provider("inf")["rpm"] == 12 and cfg.provider("inf")["parallel"] == 2
    assert "rpm" not in cfg.provider("free")
    assert cfg.provider("inf · m2")["rpm"] == 12
    cli.main(["provider", "list"])
    out = capsys.readouterr().out
    assert "rpm: 12" in next(ln for ln in out.splitlines() if " inf " in ln)
    assert "rpm" not in next(ln for ln in out.splitlines() if " free " in ln)
    cli.main(["provider", "duplicate", "inf", "inf-free", "--model", "m3", "--rpm", "0"])
    assert "rpm" not in Config(str(cfg_path)).provider("inf-free")
    with pytest.raises(SystemExit, match="rpm"):
        cli.main(["provider", "add", "bad", "https://x.invalid/v1", "--model", "m", "--rpm", "-1"])


def test_settings_dialog_rpm_round_trip(qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from lokingual.gui.settings_dialog import SettingsDialog
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "")
    monkeypatch.setattr(secrets, "_keyring_key", lambda _p: "")
    monkeypatch.setattr(secrets, "set_key", lambda _p, _k: None)
    monkeypatch.setattr(secrets, "backend_name", lambda: "test")
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: QMessageBox.StandardButton.No)
    cfg = Config(str(tmp_path / "config.json"))
    cfg["providers"] = {"inf": {"url": "https://api.totalgpt.invalid/v1", "model": "m1"}}
    cfg["default_provider"] = "inf"
    cfg.save()
    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    assert tab.rpm_spin.value() == 0 and tab.rpm_spin.specialValueText() == "no limit"
    assert not tab.form_dirty()
    tab.rpm_spin.setValue(15)
    assert tab.form_dirty()
    dlg.accept()
    assert json.loads(open(cfg.path, encoding="utf-8").read())["providers"]["inf"]["rpm"] == 15

    dlg2 = SettingsDialog(Config(cfg.path))
    qtbot.addWidget(dlg2)
    tab2 = dlg2.providers_tab
    assert tab2.rpm_spin.value() == 15 and not tab2.form_dirty()
    tab2.duplicate_provider()
    assert tab2.rpm_spin.value() == 15
    tab2.choose_model("m2")
    assert tab2.apply_form()
    tab2._set_list_row("inf")
    tab2._load("inf")
    tab2.rpm_spin.setValue(0)                          # back to "no limit": the key goes away
    dlg2.accept()
    reloaded = Config(cfg.path)
    assert "rpm" not in reloaded.provider("inf")
    assert reloaded.provider("inf · m2")["rpm"] == 15


# ------------------------------------------------------------------ translation run
class LimitedProvider(llm._Limited):
    def __init__(self, limiter):
        self.limiter = limiter
        self.calls = 0
        self.lock = threading.Lock()

    def chat(self, model, system, user):
        self._wait_turn()
        with self.lock:
            self.calls += 1
        out = [f"{ln.split(chr(9))[0]}\tDE {ln.split(chr(9))[-1]}"
               for ln in user.splitlines() if "\t" in ln and not ln.startswith("#")]
        return "\n".join(out), Usage(10, 10)


def _units(n: int) -> list[TextUnit]:
    return [TextUnit("mod", "keyed", f"K{i}", f"Text item number {i:02d}") for i in range(n)]


@pytest.mark.parametrize("parallel", [1, 3])
def test_translation_waits_for_the_limit(tmp_path, parallel):
    lim, clock = _limiter(2)
    prov = LimitedProvider(lim)
    logs = []
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    st = translate(_units(5), mem, prov, ["m"], language="German", token_budget=10, log=logs.append,
                   parallel=parallel)
    assert st.ok == 5 and prov.calls == 5
    assert clock.slept >= 120                          # 5 requests at 2 per minute: two full waits
    assert any("waiting" in ln and "request limit (2 per minute)" in ln for ln in logs)
    assert not any("skipped" in ln for ln in logs)


@pytest.mark.parametrize("parallel", [1, 3])
def test_stop_while_waiting_sends_nothing_more(tmp_path, parallel):
    lim, clock = _limiter(2)
    prov = LimitedProvider(lim)
    logs = []
    mem = TranslationMemory(str(tmp_path / "m.sqlite"), "de")
    stop_at = clock.t + 10
    st = translate(_units(5), mem, prov, ["m"], language="German", token_budget=10, log=logs.append,
                   should_stop=lambda: clock.t >= stop_at, parallel=parallel)
    assert prov.calls == 2 and st.ok == 2
    assert clock.t < stop_at + 5                       # did not sit out the minute
    assert not any("skipped" in ln for ln in logs)


def test_rate_limit_hint_for_one_request_at_a_time(tmp_path):
    class Busy:
        def chat(self, model, system, user):
            raise llm.ProviderError("HTTP 429: Too Many Requests")
    logs = []
    translate(_units(2), TranslationMemory(str(tmp_path / "m.sqlite"), "de"), Busy(), ["m"],
              language="German", token_budget=10, log=logs.append)
    assert logs.count(RATE_LIMIT_HINT_ONE) == 1


def test_parallel_run_error_stops_the_queued_requests(tmp_path):
    import time
    lim = RateLimiter(1)
    lim.WINDOW = 30.0                                  # real time: queued requests would wait 30 s
    prov = LimitedProvider(lim)
    real_chat = prov.chat
    t0 = time.monotonic()

    def chat(model, system, user):
        real_chat(model, system, user)
        raise llm.AuthError("HTTP 401: invalid key")
    prov.chat = chat
    with pytest.raises(llm.AuthError):
        translate(_units(6), TranslationMemory(str(tmp_path / "m.sqlite"), "de"), prov, ["m"],
                  language="German", token_budget=10, log=lambda _: None, parallel=4)
    assert prov.calls == 1                             # the 3 queued batches were not sent
    assert time.monotonic() - t0 < 3


def test_reasoning_probe_and_gender_suggestion_stop_while_waiting(monkeypatch):
    from lokingual.core import reasoning
    lim, clock = _limiter(1)
    client = llm.make_client({"url": "https://rpm.invalid/v1", "model": "m", "rpm": 1})
    client.limiter = lim
    sent = []
    monkeypatch.setattr(type(client), "_request", lambda self, path, body, timeout: sent.append(1) or {
        "choices": [{"message": {"content": "Hallo"}}], "usage": {}})
    logs = []
    stop_at = clock.t + 3
    llm.attach_run(client, lambda: clock.t >= stop_at, logs.append)
    try:
        reasoning.probe(client, "m", language="German", log=logs.append, should_stop=lambda: clock.t >= stop_at)
    except llm.ProviderError:
        pass
    assert len(sent) == 1 and clock.t < stop_at + 5
    assert any("request limit (1 per minute)" in ln for ln in logs)
