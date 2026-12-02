"""API URL resolution (/v1 detection), 404 hint, and CLI provider URL handling."""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lokingual import cli
from lokingual.core import secrets
from lokingual.core.config import Config
from lokingual.core.llm import BadRequest, OpenAICompatible, api_url_candidates, resolve_api_url

KEY = "sk-swap-test"


class SwapHandler(BaseHTTPRequestHandler):
    routes_get: dict = {}
    routes_post: dict = {}
    seen: list = []

    def do_GET(self):
        self.seen.append(("GET", self.path, self.headers.get("Authorization")))
        status, body = self.routes_get.get(self.path, (404, {"error": "not found"}))
        self._send(status, body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        body = json.loads(raw)
        self.seen.append(("POST", self.path, self.headers.get("Authorization"), body.get("model")))
        if self.path in self.routes_post:
            status, resp = self.routes_post[self.path]
            if callable(resp):
                status, resp = resp(body)
            return self._send(status, resp)
        self._send(404, {"error": "not found"})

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
    SwapHandler.routes_get = {}
    SwapHandler.routes_post = {}
    SwapHandler.seen = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), SwapHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    thread.join(5)


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    store = {}
    monkeypatch.setattr(secrets, "set_key", lambda p, k: store.__setitem__(p, k))
    monkeypatch.setattr(secrets, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "delete_key", lambda p: store.pop(p, None))
    cfg_path = tmp_path / "config" / "lokingual" / "config.json"
    return cfg_path, store


def test_api_url_candidates():
    assert api_url_candidates("http://192.168.8.35:8080") == [
        "http://192.168.8.35:8080",
        "http://192.168.8.35:8080/v1",
    ]
    assert api_url_candidates("http://192.168.8.35:8080/") == [
        "http://192.168.8.35:8080/",
        "http://192.168.8.35:8080/v1",
    ]
    assert api_url_candidates("https://api.example.com") == [
        "https://api.example.com",
        "https://api.example.com/v1",
    ]
    assert api_url_candidates("http://[::1]:8080") == [
        "http://[::1]:8080",
        "http://[::1]:8080/v1",
    ]
    # Already /v1 or another path: only the URL itself
    for with_path in (
        "http://192.168.8.35:8080/v1",
        "http://192.168.8.35:8080/v1/",
        "https://openrouter.ai/api/v1",
        "http://localhost:11434/api",
        "http://192.168.8.35:8080//",
    ):
        assert api_url_candidates(with_path) == [with_path]
    # Invalid / non-http / credential URLs never get /v1 appended
    for bad in ("", "not-a-url", "ftp://host:8080", "http://user:pass@host:8080"):
        assert api_url_candidates(bad) == [bad]


def test_resolve_api_url_with_v1_models_ok(server):
    SwapHandler.routes_get["/models"] = (200, {"data": [{"id": "qwen3"}]})
    SwapHandler.routes_get["/v1/models"] = (200, {"object": "list", "data": [{"id": "qwen3"}]})

    resolved, note = resolve_api_url(server, api_key=KEY)
    assert resolved == f"{server}/v1"
    assert note == f"Added /v1 to the URL: the server's API is at {server}/v1."
    assert SwapHandler.seen == [("GET", "/v1/models", f"Bearer {KEY}")]

    SwapHandler.seen.clear()
    resolved_slash, note_slash = resolve_api_url(server + "/")
    assert resolved_slash == f"{server}/v1"
    assert note_slash == f"Added /v1 to the URL: the server's API is at {server}/v1."
    assert SwapHandler.seen == [("GET", "/v1/models", None)]


def test_resolve_api_url_with_existing_path_makes_no_request(server):
    SwapHandler.routes_get["/v1/models"] = (200, {"data": [{"id": "qwen3"}]})
    for url in (f"{server}/v1", f"{server}/v1/", f"{server}/api/v1", f"{server}/custom"):
        assert resolve_api_url(url, api_key=KEY) == (url, None)
    assert SwapHandler.seen == []


def test_resolve_api_url_unchanged_on_missing_or_non_openai_models(server):
    # 404 on /v1/models
    assert resolve_api_url(server) == (server, None)

    # 500 error
    SwapHandler.routes_get["/v1/models"] = (500, {"error": "boom"})
    assert resolve_api_url(server) == (server, None)

    # 200 but not a JSON object with a "data" list
    for payload in (["m1", "m2"], {"models": [{"name": "m1"}]}, {"data": "not-a-list"}, "<html>hi</html>"):
        SwapHandler.routes_get["/v1/models"] = (200, payload)
        assert resolve_api_url(server) == (server, None)


def test_resolve_api_url_network_error_returns_unchanged():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    dead_url = f"http://127.0.0.1:{port}"
    assert resolve_api_url(dead_url, api_key=KEY, timeout=2) == (dead_url, None)


def test_404_error_message_hints_missing_v1_only_for_bare_chat_url(server):
    # Bare URL (empty path or "/") + 404 on /chat/completions -> /v1 hint
    for bare in (server, server + "/"):
        with pytest.raises(BadRequest) as exc:
            OpenAICompatible(bare, KEY).chat("qwen3", "sys", "hello")
        msg = str(exc.value)
        assert msg.startswith(
            "request rejected (404) – the URL probably needs /v1 at the end "
            "(e.g. http://host:port/v1); check model/URL: "
        )

    # URL already has /v1 + 404 (e.g. missing model) -> standard message without /v1 hint
    SwapHandler.routes_post["/v1/chat/completions"] = (404, {"error": "model not found"})
    with pytest.raises(BadRequest) as exc_v1:
        OpenAICompatible(server + "/v1", KEY).chat("missing", "sys", "hello")
    assert str(exc_v1.value).startswith("request rejected (404) – check model/URL: ")
    assert "probably needs /v1" not in str(exc_v1.value)

    # 404 on /models (not /chat/completions) -> standard message
    with pytest.raises(BadRequest) as exc_models:
        OpenAICompatible(server, KEY).list_models()
    assert str(exc_models.value).startswith("request rejected (404) – check model/URL: ")
    assert "probably needs /v1" not in str(exc_models.value)

    # 400 on /chat/completions with bare URL -> standard message
    SwapHandler.routes_post["/chat/completions"] = (400, {"error": "bad parameter"})
    with pytest.raises(BadRequest) as exc_400:
        OpenAICompatible(server, KEY).chat("qwen3", "sys", "hello")
    assert str(exc_400.value).startswith("request rejected (400) – check model/URL: ")
    assert "probably needs /v1" not in str(exc_400.value)


def test_cli_provider_add_resolves_url_and_prints_note(cli_env, server, capsys):
    cfg_path, _ = cli_env
    SwapHandler.routes_get["/v1/models"] = (200, {"object": "list", "data": [{"id": "qwen3"}]})

    cli.main(["provider", "add", "swap", server, "--model", "qwen3"])
    out = capsys.readouterr().out
    assert f"Added /v1 to the URL: the server's API is at {server}/v1." in out
    assert Config(str(cfg_path)).provider("swap")["url"] == f"{server}/v1"

    # URL with /v1 already: unchanged, no note, no request
    SwapHandler.seen.clear()
    cli.main(["provider", "add", "direct", f"{server}/v1", "--model", "qwen3"])
    out2 = capsys.readouterr().out
    assert "Added /v1" not in out2
    assert SwapHandler.seen == []
    assert Config(str(cfg_path)).provider("direct")["url"] == f"{server}/v1"


def test_cli_provider_test_reasoning_resolves_and_stores_bare_url(cli_env, server, capsys):
    cfg_path, store = cli_env
    store["swap"] = KEY
    cfg = Config(str(cfg_path))
    cfg.set_provider("swap", server, "qwen3")
    cfg.save()

    SwapHandler.routes_get["/v1/models"] = (200, {"data": [{"id": "qwen3"}]})
    SwapHandler.routes_post["/v1/chat/completions"] = (
        200,
        {
            "choices": [{"message": {"content": "0\tDer Kolonist winkte dem Händler zu und lächelte."}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 12, "completion_tokens_details": {"reasoning_tokens": 0}},
        },
    )

    cli.main(["provider", "test-reasoning", "swap", "-y", "--no-effort"])
    out = capsys.readouterr().out
    assert f"Added /v1 to the URL: the server's API is at {server}/v1." in out
    assert f"{server}/v1" in out
    saved = Config(str(cfg_path)).provider("swap")
    assert saved["url"] == f"{server}/v1"
    assert saved["reasoning"]["model"] == "qwen3"
