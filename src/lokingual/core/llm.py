"""LLM providers. Only stdlib; OpenAI-compatible chat completions for now."""
from __future__ import annotations

import http.client
import json
import math
import urllib.error
import urllib.request
from dataclasses import dataclass


class ProviderError(Exception):
    pass


class AuthError(ProviderError):
    pass


class ContentBlocked(ProviderError):
    """The provider's content/safety filter blocked the request (not an authentication problem).
    Treated like a refusal of the texts in the request."""


_POLICY = ("policy", "safety", "content_filter", "content filter", "moderation", "flagged")


def _is_policy_block(status: int, body: str) -> bool:
    if status not in (400, 403, 422, 451):
        return False
    low = body.lower()
    return any(word in low for word in _POLICY)


class BadRequest(ProviderError):
    pass


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0          # part of completion_tokens spent on hidden "thinking"


@dataclass
class ModelInfo:
    """One entry of a server's model list. Prices are USD per 1 million tokens (None = unknown)."""
    id: str
    input_per_m: float | None = None
    output_per_m: float | None = None
    context_length: int | None = None
    chat: bool = True


# "task" values that still mean a text/chat model; any other task (tts, stt, music, …) is not a chat model.
CHAT_TASKS = {"chat", "text", "text-generation", "text_generation", "chat-completion", "chat-completions",
              "chat_completion", "completion", "completions", "llm"}


def _per_million(value) -> float | None:
    """USD per token (number or numeric string) -> USD per 1M tokens; anything unusable -> None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        x = float(value.strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x) or x < 0:
        return None
    return round(x * 1_000_000, 6)


def _positive_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        n = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


def parse_model_info(item) -> ModelInfo | None:
    """One /models entry (OpenAI / OpenRouter-style "pricing" / LiteLLM "model_info") -> ModelInfo."""
    if isinstance(item, str):
        return ModelInfo(item.strip()) if item.strip() else None
    if not isinstance(item, dict):
        return None
    name = item.get("id") or item.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    litellm = item.get("model_info") if isinstance(item.get("model_info"), dict) else {}
    price_in = _per_million(pricing.get("prompt"))
    price_out = _per_million(pricing.get("completion"))
    if price_in is None:
        price_in = _per_million(litellm.get("input_cost_per_token", item.get("input_cost_per_token")))
    if price_out is None:
        price_out = _per_million(litellm.get("output_cost_per_token", item.get("output_cost_per_token")))
    context = _positive_int(item.get("context_length"))
    if context is None:
        context = _positive_int(litellm.get("max_input_tokens")) or _positive_int(litellm.get("max_tokens"))
    task = item.get("task")
    chat = not (isinstance(task, str) and task.strip() and task.strip().lower() not in CHAT_TASKS)
    return ModelInfo(name.strip(), price_in, price_out, context, chat)


class OpenAICompatible:
    """Works with OpenAI, LiteLLM proxies, Ollama, LM Studio, koboldcpp, vLLM …"""

    def __init__(self, base_url: str, api_key: str = "", temperature: float = 0.2, timeout: int = 900,
                 extra_body: dict | None = None, prompt_suffix: str = ""):
        self.base_url = base_url.rstrip("/")
        self.api_key, self.temperature, self.timeout = api_key, temperature, timeout
        self.extra_body = dict(extra_body or {})   # e.g. {"thinking": {"type": "disabled"}} to switch reasoning off
        self.prompt_suffix = prompt_suffix or ""   # e.g. "/no_think", appended to the user message

    def chat(self, model: str, system: str, user: str) -> tuple[str, Usage]:
        body = {**self.extra_body, "model": model, "temperature": self.temperature, "stream": False,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user + ("\n" + self.prompt_suffix if self.prompt_suffix else "")}]}
        data = self._request("/chat/completions", body, timeout=self.timeout)
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise ProviderError(f"unexpected response: {str(data)[:200]}") from None
        u = data.get("usage") or {}
        details = u.get("completion_tokens_details") or {}
        return text, Usage(u.get("prompt_tokens", 0) or 0, u.get("completion_tokens", 0) or 0,
                           details.get("reasoning_tokens", 0) or 0)

    def list_model_infos(self, timeout: int = 20) -> list[ModelInfo]:
        """Models offered by the server (GET {base_url}/models), sorted and unique by id, with prices
        (USD per 1M tokens) and context length when the server reports them."""
        data = self._request("/models", None, timeout=timeout)
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise ProviderError(f"unexpected response: {str(data)[:200]}")
        infos: dict[str, ModelInfo] = {}
        for item in items:
            info = parse_model_info(item)
            if info is not None and info.id not in infos:
                infos[info.id] = info
        return sorted(infos.values(), key=lambda i: (i.id.lower(), i.id))

    def list_models(self, timeout: int = 20) -> list[str]:
        """Model ids offered by the server, sorted and unique."""
        return [i.id for i in self.list_model_infos(timeout=timeout)]

    def _request(self, path: str, body: dict | None, timeout: float):
        """POST `body` as JSON (GET if None) and return the decoded JSON. Maps errors to ProviderError."""
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        try:
            req = urllib.request.Request(self.base_url + path, headers=headers,
                                         data=None if body is None else json.dumps(body).encode())
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            full = e.read().decode("utf-8", "replace")
            msg = full[:300]
            if _is_policy_block(e.code, full):
                raise ContentBlocked(f"blocked by the provider's content policy ({e.code}): {msg}") from None
            if e.code in (401, 403):
                raise AuthError(f"access denied ({e.code}): {msg}") from None
            if e.code in (400, 404, 422):
                raise BadRequest(f"request rejected ({e.code}) – check model/URL: {msg}") from None
            raise ProviderError(f"HTTP {e.code}: {msg}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise ProviderError(f"connection failed: {e}") from None
        except (http.client.InvalidURL, ValueError) as e:      # e.g. a space in the host, bad port
            raise ProviderError(f"invalid URL {self.base_url!r}: {e}") from None
        except (http.client.HTTPException, OSError) as e:      # broken/incomplete HTTP response
            raise ProviderError(f"connection failed: {e}") from None
        try:
            return json.loads(raw)
        except ValueError as e:                     # invalid JSON (json.JSONDecodeError, bad encoding)
            raise ProviderError(f"invalid response from {self.base_url}: {e}") from None
