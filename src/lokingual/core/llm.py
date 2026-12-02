"""LLM providers. Only stdlib; OpenAI-compatible chat completions for now."""
from __future__ import annotations

import http.client
import json
import math
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit

from .config import has_url_credentials
from .errors import CREDENTIALS_IN_URL_MSG

MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
DEFAULT_TEMPERATURE = 0.2
TEMP_MIN, TEMP_MAX = 0.0, 2.0
_KEEP = object()

_BEARER_RE = re.compile(r"(?i)\bBearer\s+(?!\[REDACTED\])[^\s\"'`,;)}\]]+")
_SK_KEY_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9._-]+")
_URL_USERINFO_RE = re.compile(r"(://)(?!\[REDACTED\]@)[^/@\s]+@")


def _redact(text: str, api_key: str = "") -> str:
    """Strip the API key, Bearer tokens, sk-… keys and URL userinfo from error text."""
    if not text:
        return text
    out = str(text)
    if api_key:
        out = out.replace(api_key, "[REDACTED]")
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _SK_KEY_RE.sub("[REDACTED]", out)
    out = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", out)
    return out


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


def _validate_base_url(base_url: str, api_key: str = "") -> str:
    url = (base_url or "").strip()
    if has_url_credentials(url):
        raise ProviderError(CREDENTIALS_IN_URL_MSG)
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as e:
        raise ProviderError(_redact(f"invalid URL {url!r}: {e}", api_key)) from None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        redacted = _redact(url, api_key)
        raise ProviderError(f"invalid URL {redacted!r}: only http:// and https:// are supported")
    if any(c.isspace() for c in url):
        raise ProviderError(_redact(f"invalid URL {url!r}: URL must not contain whitespace", api_key))
    return url.rstrip("/")


def _has_no_api_path(url: str) -> bool:
    u = (url or "").strip()
    if not u or has_url_credentials(u) or any(c.isspace() for c in u):
        return False
    try:
        parts = urlsplit(u)
        _ = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return False
    if parts.query or parts.fragment:
        return False
    return parts.path in ("", "/")


def api_url_candidates(url: str) -> list[str]:
    """``url`` itself, plus ``url.rstrip("/") + "/v1"`` when its path is empty or "/"."""
    u = (url or "").strip()
    if _has_no_api_path(u):
        return [u, u.rstrip("/") + "/v1"]
    return [u]


def resolve_api_url(url: str, api_key: str = "", timeout: float = 10) -> tuple[str, str | None]:
    """If ``url`` has no path and ``GET <url>/v1/models`` returns a JSON object with a ``data`` list,
    return ``(<url>/v1, note)``; otherwise ``(url, None)``. Never raises for network errors."""
    candidates = api_url_candidates(url)
    if len(candidates) < 2:
        return url, None
    v1_url = candidates[1]
    try:
        data = OpenAICompatible(v1_url, api_key)._request("/models", None, timeout=timeout)
    except (ProviderError, OSError, ValueError, http.client.HTTPException):
        return url, None
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        shown = _redact(v1_url, api_key)
        return v1_url, f"Added /v1 to the URL: the server's API is at {shown}."
    return url, None


def is_anthropic_url(url: str) -> bool:
    """True when ``url`` points to ``api.anthropic.com`` or one of its subdomains."""
    s = (url or "").strip()
    if not s:
        return False
    try:
        host = (urlsplit(s).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    return host == "api.anthropic.com" or host.endswith(".api.anthropic.com")


def default_temperature(url: str) -> float | None:
    """Default temperature for ``url``: ``None`` (server default) on ``api.anthropic.com``
    (and subdomains), else ``DEFAULT_TEMPERATURE``."""
    return None if is_anthropic_url(url) else DEFAULT_TEMPERATURE


def provider_temperature(provider_cfg: dict) -> float | None:
    """Effective temperature of ``provider_cfg``: stored ``"temperature"`` if present (``None`` = server
    default, numbers clamped to 0..2, garbage -> default for the URL), else ``default_temperature(url)``."""
    pcfg = provider_cfg if isinstance(provider_cfg, dict) else {}
    url = pcfg.get("url") if isinstance(pcfg.get("url"), str) else ""
    if "temperature" not in pcfg:
        return default_temperature(url)
    raw = pcfg["temperature"]
    if raw is None:
        return None
    if isinstance(raw, bool):
        return default_temperature(url)
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return default_temperature(url)
        try:
            val = float(s)
        except ValueError:
            return default_temperature(url)
    else:
        return default_temperature(url)
    if not math.isfinite(val):
        return default_temperature(url)
    return max(TEMP_MIN, min(TEMP_MAX, val))


def _same_host(old: SplitResult, new: SplitResult) -> bool:
    if (old.hostname or "").lower() != (new.hostname or "").lower():
        return False
    old_scheme, new_scheme = old.scheme.lower(), new.scheme.lower()
    old_port = old.port or (443 if old_scheme == "https" else 80)
    new_port = new.port or (443 if new_scheme == "https" else 80)
    if old_scheme == new_scheme:
        return old_port == new_port
    if old_scheme == "http" and new_scheme == "https":
        return old.port in (None, 80) and new.port in (None, 443)
    return False


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuses non-http(s) redirects and https->http downgrades; drops Authorization across hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if has_url_credentials(newurl):
            raise ProviderError(CREDENTIALS_IN_URL_MSG)
        try:
            old_parts = urlsplit(req.full_url)
            new_parts = urlsplit(newurl)
            _ = new_parts.port
        except ValueError as e:
            raise ProviderError(_redact(f"invalid redirect URL {newurl!r}: {e}")) from None
        old_scheme, new_scheme = old_parts.scheme.lower(), new_parts.scheme.lower()
        if new_scheme not in ("http", "https") or not new_parts.hostname:
            raise ProviderError(f"invalid redirect URL {_redact(newurl)!r}: only http:// and https:// are supported")
        if old_scheme == "https" and new_scheme != "https":
            raise ProviderError(f"refusing redirect from https:// to http:// ({_redact(newurl)!r})")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        for store in (new_req.headers, new_req.unredirected_hdrs):
            for k in [k for k in store if k.lower() == "authorization"]:
                del store[k]
        if _same_host(old_parts, new_parts):
            auth = req.get_header("Authorization")
            if auth:
                new_req.add_unredirected_header("Authorization", auth)
        return new_req


def _build_opener() -> urllib.request.OpenerDirector:
    # OpenerDirector directly: urllib.request.build_opener() always includes FileHandler,
    # FTPHandler and DataHandler from its default_classes.
    opener = urllib.request.OpenerDirector()
    proxies = {k: v for k, v in urllib.request.getproxies().items() if k in ("http", "https", "no")}
    handlers: list[urllib.request.BaseHandler] = [
        urllib.request.ProxyHandler(proxies),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        _RedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
    ]
    if hasattr(urllib.request, "HTTPSHandler"):
        handlers.append(urllib.request.HTTPSHandler())
    for h in handlers:
        opener.add_handler(h)
    return opener


class OpenAICompatible:
    """Works with OpenAI, LiteLLM proxies, Ollama, LM Studio, koboldcpp, vLLM …"""

    def __init__(self, base_url: str, api_key: str = "", temperature: float | None = DEFAULT_TEMPERATURE,
                 timeout: int = 900, extra_body: dict | None = None, prompt_suffix: str = ""):
        self.api_key, self.temperature, self.timeout = api_key, temperature, timeout
        self.base_url = _validate_base_url(base_url, api_key)
        self.extra_body = dict(extra_body or {})   # e.g. {"thinking": {"type": "disabled"}} to switch reasoning off
        self.prompt_suffix = prompt_suffix or ""   # e.g. "/no_think", appended to the user message
        self._opener = _build_opener()

    def clone(self, extra_body: dict | None = _KEEP, prompt_suffix: str | None = _KEEP,  # type: ignore[assignment]
              timeout: int | None = _KEEP) -> OpenAICompatible:                          # type: ignore[assignment]
        """Copy this client (keeping URL, API key and temperature), optionally replacing request options."""
        return type(self)(
            self.base_url,
            self.api_key,
            temperature=self.temperature,
            timeout=self.timeout if timeout is _KEEP or timeout is None else timeout,
            extra_body=self.extra_body if extra_body is _KEEP else extra_body,
            prompt_suffix=self.prompt_suffix if prompt_suffix is _KEEP or prompt_suffix is None else prompt_suffix,
        )

    def chat(self, model: str, system: str, user: str) -> tuple[str, Usage]:
        body: dict = {**self.extra_body, "model": model}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        else:
            body.pop("temperature", None)
        body["stream"] = False
        body["messages"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user + ("\n" + self.prompt_suffix if self.prompt_suffix else "")},
        ]
        data = self._request("/chat/completions", body, timeout=self.timeout)
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise ProviderError(_redact(f"unexpected response: {_redact(str(data), self.api_key)[:200]}", self.api_key)) from None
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
            raise ProviderError(_redact(f"unexpected response: {_redact(str(data), self.api_key)[:200]}", self.api_key))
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
        try:
            req = urllib.request.Request(self.base_url + path, headers=headers,
                                         data=None if body is None else json.dumps(body).encode())
            if self.api_key:
                req.add_unredirected_header("Authorization", "Bearer " + self.api_key)
            with self._opener.open(req, timeout=timeout) as r:
                raw = r.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as e:
            try:
                err_bytes = e.read(MAX_ERROR_BYTES) if e.fp is not None else b""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
            full = err_bytes.decode("utf-8", "replace")
            msg = _redact(full, self.api_key)[:300]
            if _is_policy_block(e.code, full):
                raise ContentBlocked(_redact(f"blocked by the provider's content policy ({e.code}): {msg}", self.api_key)) from None
            if e.code in (401, 403):
                raise AuthError(_redact(f"access denied ({e.code}): {msg}", self.api_key)) from None
            if e.code in (400, 404, 422):
                if e.code == 404 and path == "/chat/completions" and urlsplit(self.base_url).path in ("", "/"):
                    raise BadRequest(_redact(
                        f"request rejected (404) – the URL probably needs /v1 at the end "
                        f"(e.g. http://host:port/v1); check model/URL: {msg}",
                        self.api_key,
                    )) from None
                raise BadRequest(_redact(f"request rejected ({e.code}) – check model/URL: {msg}", self.api_key)) from None
            raise ProviderError(_redact(f"HTTP {e.code}: {msg}", self.api_key)) from None
        except ProviderError as e:
            raise type(e)(_redact(str(e), self.api_key)) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise ProviderError(_redact(f"connection failed: {e}", self.api_key)) from None
        except (http.client.InvalidURL, ValueError) as e:      # e.g. a space in the host, bad port
            raise ProviderError(_redact(f"invalid URL {self.base_url!r}: {e}", self.api_key)) from None
        except (http.client.HTTPException, OSError) as e:      # broken/incomplete HTTP response
            raise ProviderError(_redact(f"connection failed: {e}", self.api_key)) from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ProviderError("response too large")
        try:
            return json.loads(raw)
        except ValueError as e:                     # invalid JSON (json.JSONDecodeError, bad encoding)
            raise ProviderError(_redact(f"invalid response from {self.base_url}: {e}", self.api_key)) from None


def make_client(provider_cfg: dict, api_key: str = "", *, extra_body: dict | None = None,
                prompt_suffix: str = "", timeout: int = 900) -> OpenAICompatible:
    """Build the LLM client for ``provider_cfg`` (applies its URL and temperature)."""
    pcfg = provider_cfg if isinstance(provider_cfg, dict) else {}
    url = pcfg.get("url") if isinstance(pcfg.get("url"), str) else ""
    return OpenAICompatible(
        url,
        api_key,
        temperature=provider_temperature(pcfg),
        timeout=timeout,
        extra_body=extra_body,
        prompt_suffix=prompt_suffix,
    )
