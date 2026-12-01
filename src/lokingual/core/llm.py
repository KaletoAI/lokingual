"""LLM providers. Only stdlib; OpenAI-compatible chat completions for now."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass


class ProviderError(Exception):
    pass


class AuthError(ProviderError):
    pass


class BadRequest(ProviderError):
    pass


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0


class OpenAICompatible:
    """Works with OpenAI, LiteLLM proxies, Ollama, LM Studio, koboldcpp, vLLM …"""

    def __init__(self, base_url: str, api_key: str = "", temperature: float = 0.2, timeout: int = 900):
        self.base_url = base_url.rstrip("/")
        self.api_key, self.temperature, self.timeout = api_key, temperature, timeout

    def chat(self, model: str, system: str, user: str) -> tuple[str, Usage]:
        body = {"model": model, "temperature": self.temperature, "stream": False,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        req = urllib.request.Request(self.base_url + "/chat/completions", data=json.dumps(body).encode(),
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:300]
            if e.code in (401, 403):
                raise AuthError(f"access denied ({e.code}): {msg}") from None
            if e.code in (400, 404, 422):
                raise BadRequest(f"request rejected ({e.code}) – check model/URL: {msg}") from None
            raise ProviderError(f"HTTP {e.code}: {msg}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise ProviderError(f"connection failed: {e}") from None
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise ProviderError(f"unexpected response: {str(data)[:200]}") from None
        u = data.get("usage") or {}
        return text, Usage(u.get("prompt_tokens", 0) or 0, u.get("completion_tokens", 0) or 0)
