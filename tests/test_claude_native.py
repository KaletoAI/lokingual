"""Native Claude provider (Anthropic Messages API): client, redirect safety, usage/cost, provider type,
reasoning mapping, translator sums and CLI. Local HTTP servers and monkeypatches only (no real network)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lokingual import cli
from lokingual.core import reasoning, secrets
from lokingual.core.config import Config
from lokingual.core.llm import (
    ANTHROPIC_VERSION, AnthropicMessages, AuthError, BadRequest, ContentBlocked, ModelInfo, OpenAICompatible,
    ProviderError, Usage, make_client, provider_api,
)
from lokingual.core.memory import TranslationMemory
from lokingual.core.translator import translate
from lokingual.core.units import TextUnit
from lokingual.core.workspace import ProviderInfo, Workspace

KEY = "sk-ant-test-123"


def _reply(text_blocks=("0\tHallo",), stop="end_turn", usage=None, stop_details=None):
    content = [{"type": "thinking", "thinking": "let me think", "signature": "x"}]
    content += [{"type": "text", "text": t} for t in text_blocks]
    return {"id": "msg_1", "type": "message", "role": "assistant", "content": content, "stop_reason": stop,
            "stop_details": stop_details,
            "usage": usage or {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 0,
                               "cache_read_input_tokens": 0}}


class ClaudeHandler(BaseHTTPRequestHandler):
    routes: dict = {}          # path (incl. query) -> (status, body)
    seen: list = []

    def _record(self, body=None):
        self.seen.append({"method": self.command, "path": self.path,
                          "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})

    def do_GET(self):
        self._record()
        status, body = self.routes.get(self.path, (404, {"type": "error", "error": {"message": "not found"}}))
        self._send(status, body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._record(body)
        status, resp = self.routes.get(self.path, (404, {"type": "error", "error": {"message": "not found"}}))
        self._send(status, resp)

    def _send(self, status, body):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    ClaudeHandler.routes, ClaudeHandler.seen = {}, []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ClaudeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    t.join(5)


# ------------------------------------------------------------------ request / response
def test_request_url_headers_and_body(server):
    ClaudeHandler.routes["/v1/messages"] = (200, _reply())
    extra = {"output_config": {"effort": "high"}, "temperature": 0.2, "top_p": 0.9, "top_k": 40,
             "thinking": {"type": "disabled"}}
    client = AnthropicMessages(server + "/v1/", KEY, extra_body=extra)
    assert client.base_url == server                                     # trailing /v1 removed
    text, usage = client.chat("claude-sonnet-5", "SYSTEM PROMPT", "0\tHello")
    assert text == "0\tHallo"
    req = ClaudeHandler.seen[-1]
    assert req["method"] == "POST" and req["path"] == "/v1/messages"
    h = req["headers"]
    assert h["x-api-key"] == KEY and h["anthropic-version"] == ANTHROPIC_VERSION == "2026-10-21"
    assert h["content-type"] == "application/json" and "authorization" not in h
    assert req["body"] == {
        "output_config": {"effort": "high"},
        "model": "claude-sonnet-5",
        "max_tokens": 16000,
        "system": [{"type": "text", "text": "SYSTEM PROMPT", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": "0\tHello"}],
    }


def test_url_without_v1_and_max_tokens_arg(server):
    ClaudeHandler.routes["/v1/messages"] = (200, _reply())
    client = AnthropicMessages(server, KEY, max_tokens=4000)
    assert client.base_url == server
    client.chat("m", "s", "u")
    assert ClaudeHandler.seen[-1]["path"] == "/v1/messages"
    assert ClaudeHandler.seen[-1]["body"]["max_tokens"] == 4000
    assert AnthropicMessages("https://api.anthropic.com/v1", KEY).base_url == "https://api.anthropic.com"
    assert AnthropicMessages("https://api.anthropic.com/", KEY).base_url == "https://api.anthropic.com"


def test_text_from_mixed_blocks_and_usage_with_cache(server):
    usage = {"input_tokens": 100, "output_tokens": 40, "cache_creation_input_tokens": 2000,
             "cache_read_input_tokens": 3000}
    body = _reply(("0\tEins", "\n1\tZwei"), usage=usage)
    body["content"].insert(2, {"type": "redacted_thinking", "data": "xyz"})
    ClaudeHandler.routes["/v1/messages"] = (200, body)
    text, u = AnthropicMessages(server, KEY).chat("m", "s", "u")
    assert text == "0\tEins\n1\tZwei"
    assert u == Usage(prompt_tokens=5100, completion_tokens=40, reasoning_tokens=0,
                      cache_read_tokens=3000, cache_write_tokens=2000)


def test_max_tokens_stop_returns_text(server):
    ClaudeHandler.routes["/v1/messages"] = (200, _reply(("0\tHal",), stop="max_tokens"))
    assert AnthropicMessages(server, KEY).chat("m", "s", "u")[0] == "0\tHal"


def test_refusal_raises_content_blocked(server):
    ClaudeHandler.routes["/v1/messages"] = (200, _reply((), stop="refusal", stop_details={
        "type": "refusal", "category": "cyber", "explanation": "not allowed here"}))
    with pytest.raises(ContentBlocked) as e:
        AnthropicMessages(server, KEY).chat("m", "s", "u")
    assert "cyber" in str(e.value) and "not allowed here" in str(e.value)


def test_error_mapping_and_redaction(server):
    ClaudeHandler.routes["/v1/messages"] = (401, {"type": "error", "error": {
        "type": "authentication_error", "message": f"invalid x-api-key {KEY}"}})
    with pytest.raises(AuthError) as auth:
        AnthropicMessages(server, KEY).chat("m", "s", "u")
    assert KEY not in str(auth.value) and "[REDACTED]" in str(auth.value)

    ClaudeHandler.routes["/v1/messages"] = (400, {"type": "error", "error": {
        "type": "invalid_request_error", "message": "temperature: Extra inputs are not permitted"}})
    with pytest.raises(BadRequest) as bad:
        AnthropicMessages(server, KEY).chat("m", "s", "u")
    assert "request rejected (400)" in str(bad.value)
    assert "temperature: Extra inputs are not permitted" in str(bad.value)
    assert "invalid_request_error" not in str(bad.value)          # the message, not the raw JSON

    for status in (429, 500, 529):
        ClaudeHandler.routes["/v1/messages"] = (status, {"type": "error", "error": {"message": "busy"}})
        with pytest.raises(ProviderError) as other:
            AnthropicMessages(server, KEY).chat("m", "s", "u")
        assert not isinstance(other.value, (AuthError, BadRequest, ContentBlocked))
        assert f"HTTP {status}" in str(other.value)


def test_openai_error_text_unchanged(server):
    """The shared helper must not change OpenAICompatible's messages (raw body, not error.message)."""
    ClaudeHandler.routes["/v1/chat/completions"] = (400, {"error": {"message": "bad model"}})
    with pytest.raises(BadRequest) as e:
        OpenAICompatible(server + "/v1", KEY).chat("m", "s", "u")
    assert '{"error": {"message": "bad model"}}' in str(e.value)


def test_model_list_pagination(server):
    ClaudeHandler.routes["/v1/models?limit=1000"] = (200, {"data": [
        {"id": "claude-sonnet-5", "display_name": "Claude Sonnet 5", "max_input_tokens": 1000000,
         "max_tokens": 128000},
        {"id": "claude-haiku-5", "display_name": "Claude Haiku 5", "max_input_tokens": 200000}],
        "has_more": True, "first_id": "claude-sonnet-5", "last_id": "claude-haiku-5"})
    ClaudeHandler.routes["/v1/models?limit=1000&after_id=claude-haiku-5"] = (200, {"data": [
        {"id": "claude-opus-5", "display_name": "Claude Opus 5", "max_input_tokens": 1000000},
        {"id": "claude-haiku-5", "max_input_tokens": 200000}],
        "has_more": False, "last_id": "claude-opus-5"})
    client = AnthropicMessages(server + "/v1", KEY)
    infos = client.list_model_infos()
    assert infos == [ModelInfo("claude-haiku-5", None, None, 200000, True),
                     ModelInfo("claude-opus-5", None, None, 1000000, True),
                     ModelInfo("claude-sonnet-5", None, None, 1000000, True)]
    assert client.list_models() == ["claude-haiku-5", "claude-opus-5", "claude-sonnet-5"]
    gets = [r for r in ClaudeHandler.seen if r["method"] == "GET"]
    assert [r["path"] for r in gets][:2] == ["/v1/models?limit=1000", "/v1/models?limit=1000&after_id=claude-haiku-5"]
    assert all(r["headers"]["x-api-key"] == KEY and r["headers"]["anthropic-version"] == ANTHROPIC_VERSION
               for r in gets)


def test_clone_keeps_url_key_and_max_tokens():
    c = AnthropicMessages("https://api.anthropic.com/v1", KEY, max_tokens=8000, timeout=60,
                          extra_body={"a": 1}, prompt_suffix="/s")
    d = c.clone(extra_body={"output_config": {"effort": "low"}}, prompt_suffix="", timeout=30)
    assert isinstance(d, AnthropicMessages)
    assert (d.base_url, d.api_key, d.max_tokens, d.timeout, d.extra_body, d.prompt_suffix) == (
        "https://api.anthropic.com", KEY, 8000, 30, {"output_config": {"effort": "low"}}, "")
    assert c.clone().extra_body == {"a": 1} and c.clone().timeout == 60


# ------------------------------------------------------------------ redirect safety
def _redirect_servers(location_path):
    seen_a, seen_b = [], []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_b.append((self.path, self.headers.get("x-api-key"), self.headers.get("Authorization")))
            data = json.dumps({"data": [{"id": "m-target"}], "has_more": False}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv_b = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    url_b = f"http://127.0.0.1:{srv_b.server_address[1]}"

    class Redirector(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_a.append((self.path, self.headers.get("x-api-key")))
            if self.path.startswith("/cross/"):
                self.send_response(302)
                self.send_header("Location", f"{url_b}/v1/models?limit=1000")
                self.end_headers()
                return
            if self.path.startswith("/same/"):
                self.send_response(302)
                self.send_header("Location", "/dest/v1/models?limit=1000")
                self.end_headers()
                return
            data = json.dumps({"data": [{"id": "m-same"}], "has_more": False}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv_a = ThreadingHTTPServer(("127.0.0.1", 0), Redirector)
    servers = [srv_a, srv_b]
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
    for t in threads:
        t.start()
    return f"http://127.0.0.1:{srv_a.server_address[1]}", seen_a, seen_b, servers, threads


def test_x_api_key_dropped_on_cross_host_redirect_kept_on_same_host():
    url_a, seen_a, seen_b, servers, threads = _redirect_servers(None)
    try:
        assert AnthropicMessages(url_a + "/cross", KEY).list_models() == ["m-target"]
        assert seen_a == [("/cross/v1/models?limit=1000", KEY)]
        assert seen_b == [("/v1/models?limit=1000", None, None)]          # key never reaches the other host

        seen_a.clear()
        assert AnthropicMessages(url_a + "/same", KEY).list_models() == ["m-same"]
        assert seen_a == [("/same/v1/models?limit=1000", KEY), ("/dest/v1/models?limit=1000", KEY)]
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()
        for t in threads:
            t.join(5)


# ------------------------------------------------------------------ cost / usage sums
def test_cost_with_cache_tokens():
    info = ProviderInfo("c", "https://api.anthropic.com", "m", price_in=10.0, price_out=20.0)
    assert info.cost(1000, 100) == pytest.approx((1000 * 10 + 100 * 20) / 1e6)
    # 300 uncached + 500 cache reads at 0.1x + 200 cache writes at 1.25x
    assert info.cost(1000, 100, cache_read_tokens=500, cache_write_tokens=200) == pytest.approx(
        ((300 + 0.1 * 500 + 1.25 * 200) * 10 + 100 * 20) / 1e6)
    assert ProviderInfo("c", "u", "m").cost(1000, 100, 500, 200) is None


def test_translator_sums_cache_fields_and_logs_cache_read(tmp_path):
    class Fake:
        def chat(self, model, system, user):
            lines = [ln.split("\t") for ln in user.splitlines() if "\t" in ln]
            return "\n".join(f"{i}\tDE {t}" for i, *_, t in lines), Usage(1000, 50, 0, 800, 150)

    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    units = [TextUnit("mod", "keyed", f"K{i}", f"text number {i}") for i in range(4)]
    logs = []
    st = translate(units, mem, Fake(), ["m"], language="German", token_budget=10, log=logs.append)
    assert st.batches == 4
    assert (st.usage.prompt_tokens, st.usage.cache_read_tokens, st.usage.cache_write_tokens) == (4000, 3200, 600)
    batch_lines = [ln for ln in logs if "batch " in ln and "tokens" in ln]
    assert batch_lines and all(ln.endswith("(tokens 1000+50, cache read 800)") for ln in batch_lines)


# ------------------------------------------------------------------ provider type / factory
def test_make_client_by_api_and_provider_api_default():
    claude = make_client({"url": "https://api.anthropic.com/v1", "api": "anthropic", "temperature": 0.7}, KEY,
                         extra_body={"output_config": {"effort": "low"}})
    assert isinstance(claude, AnthropicMessages)
    assert claude.base_url == "https://api.anthropic.com" and claude.extra_body == {"output_config": {"effort": "low"}}
    assert not hasattr(claude, "temperature")
    # stored providers without the key stay OpenAI-compatible (no silent change), even on api.anthropic.com
    compat = make_client({"url": "https://api.anthropic.com/v1"}, KEY)
    assert type(compat) is OpenAICompatible and compat.temperature is None
    assert type(make_client({"url": "https://h.invalid/v1", "api": "openai"}, KEY)) is OpenAICompatible
    assert provider_api({"url": "https://api.anthropic.com/v1"}) == "openai"
    assert provider_api({"api": "anthropic"}) == "anthropic"
    assert provider_api({"api": "garbage"}) == "openai"


def test_no_temperature_sent_even_if_configured(monkeypatch):
    bodies = []
    monkeypatch.setattr(AnthropicMessages, "_request",
                        lambda self, path, body, timeout: bodies.append(body) or _reply())
    client = make_client({"url": "https://api.anthropic.com", "api": "anthropic", "temperature": 1.5}, KEY,
                         extra_body={"temperature": 0.3, "top_k": 5})
    client.chat("m", "s", "u")
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(bodies[0])


def test_config_api_key_persists_and_is_copied(tmp_path, monkeypatch):
    store = {"c": "sk"}
    monkeypatch.setattr(secrets, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "set_key", lambda p, k: store.__setitem__(p, k))
    path = tmp_path / "config.json"
    cfg = Config(str(path))
    cfg.set_provider("c", "https://api.anthropic.com", "claude-sonnet-5", api="anthropic")
    cfg.set_provider("o", "https://h.invalid/v1", "m")
    cfg.save()
    raw = json.loads(path.read_text(encoding="utf-8"))["providers"]
    assert raw["c"]["api"] == "anthropic" and "api" not in raw["o"]
    again = Config(str(path))
    dup, copied = again.duplicate_provider("c", model="claude-opus-5")
    assert copied and again.provider(dup)["api"] == "anthropic"


# ------------------------------------------------------------------ reasoning mapping
def test_request_options_mapping_without_test():
    base = {"url": "https://api.anthropic.com", "model": "claude-sonnet-5", "api": "anthropic"}
    assert reasoning.request_options(base) == ({}, "", "", "default")
    for lv in ("low", "medium", "high"):
        extra, suffix, note, mode = reasoning.request_options(base, lv)
        assert (extra, suffix, note, mode) == ({"output_config": {"effort": lv}}, "", "", lv)
    extra, _, note, mode = reasoning.request_options(base, "off")
    assert extra == {"output_config": {"effort": "low"}} and mode == "low"
    assert note == "Claude: thinking cannot be switched off on current models; using effort low."
    # the stored mode applies without a reasoning test
    stored = dict(base, reasoning={"mode": "medium"})
    assert reasoning.request_options(stored)[0] == {"output_config": {"effort": "medium"}}
    st = reasoning.state(stored)
    assert st.modes == list(reasoning.MODES) and st.effective == "medium" and not st.stale
    # set_mode works without a test for Claude (and still needs one for OpenAI-compatible)
    p = dict(base)
    reasoning.set_mode(p, "high")
    assert reasoning.request_options(p)[3] == "high"
    with pytest.raises(ValueError):
        reasoning.set_mode({"url": "u", "model": "m"}, "high")
    # OpenAI-compatible providers keep the old behaviour
    assert "no reasoning test" in reasoning.request_options({"url": "u", "model": "m"}, "high")[2]


def test_workspace_translation_sends_effort_and_cached_system(tmp_path, monkeypatch):
    from gui.conftest import _make_game
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda p: KEY if p == "claude" else "")
    cfg = Config(str(tmp_path / "config" / "lokingual" / "config.json"))
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(_make_game(tmp_path))
    cfg.game("rimworld")["config_path"] = str(tmp_path / "rwconfig")
    cfg.set_provider("claude", "https://api.anthropic.com/v1", "claude-sonnet-5", {"in": 3, "out": 15},
                     temperature=0.2, api="anthropic")
    reasoning.set_mode(cfg["providers"]["claude"], "high")
    cfg.save()
    ws = Workspace(cfg, "rimworld")
    ws.scan()
    sent = []

    def fake_request(self, path, body, timeout):
        sent.append((self.base_url, path, body))
        user = body["messages"][0]["content"]
        lines = [ln.split("\t") for ln in user.splitlines() if "\t" in ln]
        return _reply(("\n".join(f"{i}\tDE {t}" for i, *_, t in lines),),
                      usage={"input_tokens": 50, "output_tokens": 20, "cache_creation_input_tokens": 0,
                             "cache_read_input_tokens": 900})

    monkeypatch.setattr(AnthropicMessages, "_request", fake_request)
    logs = []
    st = ws.translate("claude", max_batches=1, log=logs.append)
    assert "reasoning: high" in logs
    base_url, path, body = sent[0]
    assert (base_url, path) == ("https://api.anthropic.com", "/v1/messages")
    assert body["output_config"] == {"effort": "high"} and "temperature" not in body
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert st.usage.cache_read_tokens == 900 and st.usage.prompt_tokens == 950
    assert any("cache read 900" in ln for ln in logs)


# ------------------------------------------------------------------ CLI
@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    store = {"claude": KEY}
    monkeypatch.setattr(secrets, "set_key", lambda p, k: store.__setitem__(p, k))
    monkeypatch.setattr(secrets, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: store.get(p, ""))
    return tmp_path / "config" / "lokingual" / "config.json"


def test_cli_add_list_and_test_reasoning(cli_env, capsys, monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("no /v1 resolution for the Claude type")
    with monkeypatch.context() as m:
        m.setattr("lokingual.core.llm.resolve_api_url", no_network)
        cli.main(["provider", "add", "claude", "https://api.anthropic.com", "--model", "claude-sonnet-5"])
    cli.main(["provider", "add", "compat", "https://api.anthropic.com/v1", "--model", "claude-sonnet-5",
              "--api", "openai"])
    cli.main(["provider", "add", "local", "https://h.invalid/v1", "--model", "m"])
    cli.main(["provider", "add", "forced", "https://proxy.invalid", "--model", "m", "--api", "anthropic"])
    capsys.readouterr()
    cfg = Config(str(cli_env))
    assert cfg.provider("claude")["api"] == "anthropic"
    assert cfg.provider("compat")["api"] == "openai"
    assert "api" not in cfg.provider("local") and provider_api(cfg.provider("local")) == "openai"
    assert cfg.provider("forced")["api"] == "anthropic"

    cli.main(["provider", "list"])
    lines = {ln.split()[1 if ln.startswith("*") else 0]: ln for ln in capsys.readouterr().out.splitlines()}
    assert "api: anthropic" in lines["claude"] and "temp:" not in lines["claude"]
    assert "api: openai" in lines["compat"] and "temp: default" in lines["compat"]
    assert "api: openai" in lines["local"] and "temp: 0.2" in lines["local"]

    monkeypatch.setattr(reasoning, "probe", lambda *a, **k: pytest.fail("no probe for the Claude type"))
    cli.main(["provider", "test-reasoning", "claude", "-y"])                     # returns normally (exit 0)
    assert "Not needed for the Claude API – choose the effort directly" in capsys.readouterr().out
    cli.main(["provider", "reasoning", "claude", "off"])                         # no test required
    out = capsys.readouterr().out
    assert "reasoning: off (applied: low)" in out and "using effort low" in out
