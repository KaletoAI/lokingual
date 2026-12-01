"""OpenAICompatible against a local HTTP server (no real network)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lokingual.core.llm import AuthError, BadRequest, ModelInfo, OpenAICompatible, ProviderError, parse_model_info

KEY = "sk-test"


class Handler(BaseHTTPRequestHandler):
    routes: dict = {}                       # path -> (status, body)
    seen: list = []

    def do_GET(self):
        self.seen.append((self.path, self.headers.get("Authorization")))
        if self.path.endswith("/models") and self.headers.get("Authorization") != f"Bearer {KEY}":
            return self._send(401, {"error": "invalid key"})
        status, body = self.routes.get(self.path, (404, {"error": "not found"}))
        self._send(status, body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append((self.path, self.headers.get("Authorization"), body["model"]))
        if body["model"] == "missing":
            return self._send(404, {"error": "model not found"})
        self._send(200, {"choices": [{"message": {"content": "hallo"}}],
                         "usage": {"prompt_tokens": 3, "completion_tokens": 1}})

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
    Handler.routes, Handler.seen = {}, []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    thread.join(5)


def test_list_models_sorted_unique_with_bearer(server):
    Handler.routes["/v1/models"] = (200, {"object": "list", "data": [
        {"id": "qwen3:32b", "object": "model"}, {"id": "Claude-Sonnet"}, {"id": "gpt-4o"},
        {"id": "gpt-4o"}, {"id": ""}, {"object": "model"}]})
    models = OpenAICompatible(server + "/v1/", KEY).list_models()
    assert models == ["Claude-Sonnet", "gpt-4o", "qwen3:32b"]
    assert Handler.seen == [("/v1/models", f"Bearer {KEY}")]


def test_list_models_auth_error(server):
    Handler.routes["/v1/models"] = (200, {"data": []})
    with pytest.raises(AuthError):
        OpenAICompatible(server + "/v1", "wrong").list_models()
    with pytest.raises(AuthError):
        OpenAICompatible(server + "/v1").list_models()          # no key at all


def test_list_models_not_found(server):
    with pytest.raises(BadRequest):
        OpenAICompatible(server + "/nope", KEY).list_models()


def test_list_models_server_error_and_bad_json(server):
    Handler.routes["/a/models"] = (500, {"error": "boom"})
    Handler.routes["/b/models"] = (200, "<html>not json</html>")
    Handler.routes["/c/models"] = (200, {"unexpected": True})
    for path in ("/a", "/b", "/c"):
        with pytest.raises(ProviderError) as e:
            OpenAICompatible(server + path, KEY).list_models()
        assert not isinstance(e.value, (AuthError, BadRequest))


def test_list_models_connection_refused():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                               # nothing listens here any more
    with pytest.raises(ProviderError, match="connection failed"):
        OpenAICompatible(f"http://127.0.0.1:{port}/v1", KEY).list_models(timeout=5)


def test_chat_still_works(server):
    llm = OpenAICompatible(server + "/v1", KEY)
    text, usage = llm.chat("m", "sys", "hello")
    assert text == "hallo" and (usage.prompt_tokens, usage.completion_tokens) == (3, 1)
    assert Handler.seen == [("/v1/chat/completions", f"Bearer {KEY}", "m")]
    with pytest.raises(BadRequest):
        llm.chat("missing", "sys", "hello")


# ---------------------------------------------------------------- model infos (prices per 1M tokens)
HUB_MODELS = {"object": "list", "data": [
    {"id": "openrouter/aion-labs/aion-2.0", "object": "model", "created": 1796155441, "owned_by": "openrouter",
     "context_length": 131072,
     "pricing": {"prompt": "0.0000008", "completion": "0.0000016", "input_cache_read": "0.0000002"}},
    {"id": "lulabs/MiniMaxAI/MiniMax-M3", "object": "model", "owned_by": "lulabs", "context_length": 524288},
    {"id": "trustedrouter/x/tts-model", "object": "model", "owned_by": "trustedrouter", "task": "tts"},
    {"id": "x/stt", "task": "stt"}, {"id": "x/music", "task": "music"}, {"id": "x/chat-task", "task": "chat"},
    {"id": "openrouter/free:free", "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "numbers", "pricing": {"prompt": 0.000003, "completion": 0.000015}},
    {"id": "garbage", "context_length": "lots", "pricing": {"prompt": "n/a", "completion": None}},
    {"id": "negative", "pricing": {"prompt": "-1", "completion": "-1"}},
    {"id": "half", "pricing": {"prompt": "0.000001"}},
    {"id": "badpricing", "pricing": "cheap"},
    {"id": "litellm/gpt-4o", "model_info": {"input_cost_per_token": 2.5e-06, "output_cost_per_token": "1e-05",
                                            "max_input_tokens": 128000, "mode": "chat"}},
]}


def test_list_model_infos_real_hub_format(server):
    Handler.routes["/v1/models"] = (200, HUB_MODELS)
    infos = {i.id: i for i in OpenAICompatible(server + "/v1", KEY).list_model_infos()}
    assert infos["openrouter/aion-labs/aion-2.0"] == ModelInfo("openrouter/aion-labs/aion-2.0", 0.8, 1.6, 131072, True)
    assert infos["lulabs/MiniMaxAI/MiniMax-M3"] == ModelInfo("lulabs/MiniMaxAI/MiniMax-M3", None, None, 524288, True)
    assert not infos["trustedrouter/x/tts-model"].chat and not infos["x/stt"].chat and not infos["x/music"].chat
    assert infos["x/chat-task"].chat
    assert (infos["openrouter/free:free"].input_per_m, infos["openrouter/free:free"].output_per_m) == (0.0, 0.0)
    assert (infos["numbers"].input_per_m, infos["numbers"].output_per_m) == (3.0, 15.0)
    g = infos["garbage"]
    assert (g.input_per_m, g.output_per_m, g.context_length, g.chat) == (None, None, None, True)
    assert (infos["negative"].input_per_m, infos["negative"].output_per_m) == (None, None)
    assert (infos["half"].input_per_m, infos["half"].output_per_m) == (1.0, None)
    assert infos["badpricing"].input_per_m is None
    assert infos["litellm/gpt-4o"] == ModelInfo("litellm/gpt-4o", 2.5, 10.0, 128000, True)


def test_list_models_keeps_all_ids(server):
    Handler.routes["/v1/models"] = (200, HUB_MODELS)
    ids = OpenAICompatible(server + "/v1", KEY).list_models()
    assert len(ids) == len(HUB_MODELS["data"]) and "trustedrouter/x/tts-model" in ids
    assert ids == sorted(ids, key=lambda n: (n.lower(), n))


def test_parse_model_info_tolerates_junk():
    assert parse_model_info(None) is None and parse_model_info(42) is None
    assert parse_model_info({"object": "model"}) is None and parse_model_info({"id": "  "}) is None
    assert parse_model_info("plain-name") == ModelInfo("plain-name")
    assert parse_model_info({"id": "m", "pricing": {"prompt": True, "completion": "nan"},
                             "model_info": "x", "task": 5}) == ModelInfo("m")
    assert parse_model_info({"id": "m", "pricing": {"prompt": "inf", "completion": [1]}}) == ModelInfo("m")


@pytest.mark.parametrize("url", ["http://my server/v1", "http://host:abc/v1"])
def test_invalid_url_is_provider_error(url):
    with pytest.raises(ProviderError, match="invalid URL"):
        OpenAICompatible(url, KEY).list_models(timeout=5)
    with pytest.raises(ProviderError):
        OpenAICompatible(url, KEY).chat("m", "s", "u")


def test_broken_http_response_is_provider_error():
    """A server that answers with garbage instead of HTTP (http.client.HTTPException)."""
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def answer():
        conn, _ = srv.accept()
        conn.recv(4096)
        conn.sendall(b"this is not http\r\n\r\n")
        conn.close()
    t = threading.Thread(target=answer, daemon=True)
    t.start()
    try:
        with pytest.raises(ProviderError):
            OpenAICompatible(f"http://127.0.0.1:{port}/v1", KEY).list_models(timeout=5)
    finally:
        t.join(5)
        srv.close()


def test_extra_body_and_reasoning_tokens(monkeypatch):
    from lokingual.core.llm import OpenAICompatible
    sent = {}

    def fake_request(self, path, body, timeout):
        sent.update(body)
        return {"choices": [{"message": {"content": "x"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 97, "completion_tokens_details": {"reasoning_tokens": 79}}}

    monkeypatch.setattr(OpenAICompatible, "_request", fake_request)
    p = OpenAICompatible("http://h/v1", extra_body={"thinking": {"type": "disabled"}, "model": "ignored"})
    text, u = p.chat("m", "sys", "user")
    assert sent["thinking"] == {"type": "disabled"} and sent["model"] == "m"
    assert u.reasoning_tokens == 79 and u.completion_tokens == 97
