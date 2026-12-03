"""Per-provider temperature, Anthropic default, OpenAICompatible.clone, make_client, and CLI."""
import json

import pytest

from lokingual import cli
from lokingual.core import llm, reasoning, secrets
from lokingual.core.config import Config
from lokingual.core.llm import (
    DEFAULT_TEMPERATURE,
    OpenAICompatible,
    Usage,
    default_temperature,
    make_client,
    provider_temperature,
)
from lokingual.core.workspace import Workspace


def test_chat_body_omits_temperature_when_none_and_keeps_number(monkeypatch):
    bodies = []

    def fake_request(self, path, body, timeout):
        bodies.append((path, dict(body)))
        return {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 2, "completion_tokens": 1}}

    monkeypatch.setattr(OpenAICompatible, "_request", fake_request)

    # temperature=None omits the key completely (even if extra_body had one), keeping the rest identical
    c_none = OpenAICompatible(
        "https://api.anthropic.com/v1",
        "sk-ant",
        temperature=None,
        extra_body={"top_p": 0.9, "temperature": 0.5},
    )
    c_none.chat("claude-sonnet-4-7", "sys", "hello")
    assert bodies[-1] == (
        "/chat/completions",
        {
            "top_p": 0.9,
            "model": "claude-sonnet-4-7",
            "stream": False,
            "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}],
        },
    )
    assert "temperature" not in bodies[-1][1]

    # Default temperature is 0.2
    c_def = OpenAICompatible("https://api.openai.com/v1", "sk-oa")
    c_def.chat("gpt-4o", "sys", "hello")
    assert bodies[-1][1]["temperature"] == 0.2
    assert list(bodies[-1][1].keys()) == ["model", "temperature", "stream", "messages"]

    # 0.0 is a valid number (must not be treated like None)
    c_zero = OpenAICompatible("https://api.openai.com/v1", "sk-oa", temperature=0.0)
    c_zero.chat("gpt-4o", "sys", "hello")
    assert bodies[-1][1]["temperature"] == 0.0


def test_default_temperature_and_provider_temperature():
    assert DEFAULT_TEMPERATURE == 0.2
    assert default_temperature("https://api.anthropic.com/v1") is None
    assert default_temperature("https://API.ANTHROPIC.COM/v1/") is None
    assert default_temperature("https://eu.api.anthropic.com/v1") is None
    assert default_temperature("https://evil-api.anthropic.com/v1") == 0.2
    assert default_temperature("https://anthropic.com/v1") == 0.2
    assert default_temperature("https://api.openai.com/v1") == 0.2
    assert default_temperature("") == 0.2

    # Absent key -> default for URL
    assert provider_temperature({"url": "https://api.anthropic.com/v1"}) is None
    assert provider_temperature({"url": "https://api.openai.com/v1"}) == 0.2

    # Stored value wins (None = server default, numbers clamped 0..2)
    assert provider_temperature({"url": "https://api.anthropic.com/v1", "temperature": 1.0}) == 1.0
    assert provider_temperature({"url": "https://api.openai.com/v1", "temperature": None}) is None
    assert provider_temperature({"url": "https://api.openai.com/v1", "temperature": 0.75}) == 0.75
    assert provider_temperature({"url": "https://api.openai.com/v1", "temperature": -1}) == 0.0
    assert provider_temperature({"url": "https://api.openai.com/v1", "temperature": 9.5}) == 2.0

    # Garbage falls back to default for the URL
    for bad in ("garbage", "", True, False, float("nan"), float("inf"), [1], {}):
        assert provider_temperature({"url": "https://api.anthropic.com/v1", "temperature": bad}) is None
        assert provider_temperature({"url": "https://api.openai.com/v1", "temperature": bad}) == 0.2


def test_clone_keeps_temperature_and_allows_custom_client_in_probe():
    orig = OpenAICompatible("https://api.anthropic.com/v1", "sk", temperature=None, timeout=120,
                            extra_body={"a": 1}, prompt_suffix="/s")
    copy1 = orig.clone()
    assert (copy1.base_url, copy1.api_key, copy1.temperature, copy1.timeout, copy1.extra_body, copy1.prompt_suffix) == (
        "https://api.anthropic.com/v1", "sk", None, 120, {"a": 1}, "/s"
    )
    copy2 = orig.clone(extra_body={"b": 2}, prompt_suffix="", timeout=30)
    assert (copy2.temperature, copy2.timeout, copy2.extra_body, copy2.prompt_suffix) == (None, 30, {"b": 2}, "")

    # reasoning._run uses .clone() without instantiating OpenAICompatible directly
    seen_clones = []

    class FakeClient:
        def __init__(self, extra_body=None, prompt_suffix="", timeout=900, temperature=None):
            self.extra_body = dict(extra_body or {})
            self.prompt_suffix = prompt_suffix
            self.timeout = timeout
            self.temperature = temperature

        def clone(self, extra_body=None, prompt_suffix="", timeout=900):
            c = FakeClient(extra_body, prompt_suffix, timeout, self.temperature)
            seen_clones.append(c)
            return c

        def chat(self, model, system, user):
            return "0\tDer Kolonist winkte dem Händler zu und lächelte.", Usage(20, 10, 0)

    res = reasoning.probe(FakeClient(temperature=None), "claude-sonnet-4-7", include_effort=False)
    assert res.baseline.ok and seen_clones
    assert all(c.temperature is None for c in seen_clones)


def test_config_temperature_optional_and_copied_on_duplicate(tmp_path, monkeypatch):
    store = {"ant": "sk-ant", "oa": "sk-oa"}
    monkeypatch.setattr(secrets, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "set_key", lambda p, k: store.__setitem__(p, k))

    path = tmp_path / "config.json"
    cfg = Config(str(path))
    cfg.set_provider("ant", "https://api.anthropic.com/v1", "claude-sonnet-4-7", temperature=None)
    cfg.set_provider("oa", "https://api.openai.com/v1", "gpt-4o", temperature=0.8)
    cfg.set_provider("auto", "https://api.openai.com/v1", "gpt-4o-mini")
    cfg.save()

    raw = json.loads(path.read_text(encoding="utf-8"))["providers"]
    assert raw["ant"]["temperature"] is None
    assert raw["oa"]["temperature"] == 0.8
    assert "temperature" not in raw["auto"]

    reloaded = Config(str(path))
    assert reloaded.provider("ant")["temperature"] is None
    assert reloaded.provider("oa")["temperature"] == 0.8
    assert "temperature" not in reloaded.provider("auto")

    dup_ant, _ = reloaded.duplicate_provider("ant", model="claude-opus-4-7")
    dup_oa, _ = reloaded.duplicate_provider("oa", model="gpt-4.1")
    dup_auto, _ = reloaded.duplicate_provider("auto", model="gpt-4.1-mini")
    assert reloaded.provider(dup_ant)["temperature"] is None
    assert reloaded.provider(dup_oa)["temperature"] == 0.8
    assert "temperature" not in reloaded.provider(dup_auto)


def test_make_client_used_by_workspace_and_reasoning_probe(tmp_path, monkeypatch):
    from gui.conftest import _make_game

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    keys = {"claude": "sk-ant", "custom": "sk-custom"}
    monkeypatch.setattr(secrets, "get_key", lambda p: keys.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: keys.get(p, ""))

    cfg = Config(str(tmp_path / "config" / "lokingual" / "config.json"))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    cfg.set_provider("claude", "https://api.anthropic.com/v1", "claude-sonnet-4-7")
    cfg.set_provider("custom", "https://api.openai.com/v1", "gpt-4o", temperature=0.9)
    cfg.save()

    ws = Workspace(cfg, "rimworld")
    ws.scan()
    assert ws.provider_info("claude").temperature is None
    assert ws.provider_info("custom").temperature == 0.9

    factory_calls = []
    real_make_client = make_client

    def spy_make_client(provider_cfg, api_key="", **kw):
        factory_calls.append((dict(provider_cfg), api_key, dict(kw)))
        return real_make_client(provider_cfg, api_key, **kw)

    sent_bodies = []

    def fake_request(self, path, body, timeout):
        sent_bodies.append(dict(body))
        user_msg = body["messages"][-1]["content"]
        lines = [ln.split("\t") for ln in user_msg.splitlines() if "\t" in ln]
        out = "\n".join(f"{i}\tDer Kolonist {t}" for i, *_, t in lines)
        return {"choices": [{"message": {"content": out}}], "usage": {"prompt_tokens": 10, "completion_tokens": 10}}

    monkeypatch.setattr(llm, "make_client", spy_make_client)
    monkeypatch.setattr(OpenAICompatible, "_request", fake_request)

    # Workspace translation on api.anthropic.com sends no temperature field
    ws.translate("claude", max_batches=1, log=lambda *_: None)
    assert factory_calls and factory_calls[-1][0]["url"] == "https://api.anthropic.com/v1"
    assert sent_bodies and all("temperature" not in b for b in sent_bodies)

    # Workspace reasoning probe on api.anthropic.com uses make_client + clone and sends no temperature
    factory_calls.clear()
    sent_bodies.clear()
    ws.probe_reasoning("claude", include_effort=False)
    assert len(factory_calls) == 1 and factory_calls[0][1] == "sk-ant"
    assert sent_bodies and all("temperature" not in b for b in sent_bodies)

    # Provider with stored temperature=0.9 sends 0.9 in both translate and probe_reasoning
    sent_bodies.clear()
    ws.probe_reasoning("custom", include_effort=False)
    assert sent_bodies and all(b.get("temperature") == 0.9 for b in sent_bodies)


def test_cli_provider_add_list_and_test_reasoning_temperature(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    store = {"claude": "sk-ant"}
    monkeypatch.setattr(secrets, "set_key", lambda p, k: store.__setitem__(p, k))
    monkeypatch.setattr(secrets, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: store.get(p, ""))
    cfg_path = tmp_path / "config" / "lokingual" / "config.json"

    cli.main(["provider", "add", "claude", "https://api.anthropic.com/v1", "--model", "claude-sonnet-4-7",
              "--api", "openai"])
    cli.main(["provider", "add", "srvdef", "https://api.openai.com/v1", "--model", "gpt-4o",
              "--temperature", "default"])
    cli.main(["provider", "add", "warm", "https://api.anthropic.com/v1", "--model", "claude-opus-4-7",
              "--temperature", "1.2", "--api", "openai"])
    capsys.readouterr()

    cfg = Config(str(cfg_path))
    assert "temperature" not in cfg.provider("claude")
    assert provider_temperature(cfg.provider("claude")) is None
    assert cfg.provider("srvdef")["temperature"] is None
    assert cfg.provider("warm")["temperature"] == 1.2

    cli.main(["provider", "list"])
    lines = {
        ln.split()[1 if ln.startswith("*") else 0]: ln
        for ln in capsys.readouterr().out.splitlines()
    }
    assert "temp: default" in lines["claude"]
    assert "temp: default" in lines["srvdef"]
    assert "temp: 1.2" in lines["warm"]

    for invalid in ("-0.1", "2.5", "hot"):
        with pytest.raises(SystemExit, match="temperature"):
            cli.main(["provider", "add", "bad", "https://api.openai.com/v1", "--model", "m",
                      "--temperature", invalid])

    # CLI test-reasoning builds client via make_client and omits temperature for claude
    sent = []

    def fake_request(self, path, body, timeout):
        sent.append(dict(body))
        return {
            "choices": [{"message": {"content": "0\tDer Kolonist winkte dem Händler zu und lächelte."}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        }

    monkeypatch.setattr(OpenAICompatible, "_request", fake_request)
    cli.main(["provider", "test-reasoning", "claude", "-y", "--no-effort"])
    capsys.readouterr()
    assert sent and all("temperature" not in b for b in sent)
