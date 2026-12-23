"""LLM providers. Only stdlib; OpenAI-compatible chat completions for now."""
from __future__ import annotations

import datetime
import email.utils
import http.client
import json
import math
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from typing import Callable
from urllib.parse import SplitResult, quote, urlsplit

from .config import clean_rpm, has_url_credentials
from .errors import CREDENTIALS_IN_URL_MSG

MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
DEFAULT_TEMPERATURE = 0.2
TEMP_MIN, TEMP_MAX = 0.0, 2.0
ANTHROPIC_VERSION = "2026-10-21"
ANTHROPIC_MAX_TOKENS = 16000
API_TYPES = ("openai", "anthropic")
_ANTHROPIC_DROP_KEYS = ("temperature", "top_p", "top_k", "thinking")
_KEEP = object()

_BEARER_RE = re.compile(r"(?i)\bBearer\s+(?!\[REDACTED\])[^\s\"'`,;)}\]]+")
_X_API_KEY_RE = re.compile(r"(?i)(x-api-key\s*:\s*)(?!\[REDACTED\])[^\s\"'`,;)}\]]+")
_SK_KEY_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9._-]+")
_URL_USERINFO_RE = re.compile(r"(://)(?!\[REDACTED\]@)[^/@\s]+@")


def _redact(text: str, api_key: str = "") -> str:
    """Strip the API key, Bearer tokens, sk-… keys and URL userinfo from error text."""
    if not text:
        return text
    out = str(text)
    if api_key and len(api_key) >= 8:
        out = out.replace(api_key, "[REDACTED]")
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _X_API_KEY_RE.sub(r"\1[REDACTED]", out)
    out = _SK_KEY_RE.sub("[REDACTED]", out)
    out = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", out)
    return out


def _is_ctl(ch: str) -> bool:
    o = ord(ch)
    return o < 0x20 or 0x7F <= o <= 0x9F


def _clean_api_key(api_key: str) -> str:
    """Strip edge whitespace/control chars; reject interior control chars without echoing the key."""
    if not api_key:
        return ""
    s = str(api_key)
    i, j = 0, len(s)
    while i < j and (s[i].isspace() or _is_ctl(s[i])):
        i += 1
    while j > i and (s[j - 1].isspace() or _is_ctl(s[j - 1])):
        j -= 1
    s = s[i:j]
    if any(_is_ctl(ch) for ch in s):
        raise AuthError("the API key contains invalid characters")
    return s


class ProviderError(Exception):
    pass


class AuthError(ProviderError):
    pass


class ContentBlocked(ProviderError):
    """The provider's content/safety filter blocked the request (not an authentication problem).
    Treated like a refusal of the texts in the request."""


_POLICY_CODES = frozenset({
    "content_filter",
    "content_policy_violation",
    "content_policy",
    "policy_violation",
    "responsibleaipolicyviolation",
    "moderation_blocked",
    "content_moderation",
    "invalid_prompt",
    "safety",
    "prohibited_content",
})
_POLICY_PHRASES = (
    "content policy",
    "content management policy",
    "content_filter",
    "content filter",
    "safety system",
)
# Wordings that also occur in answers about the account, the region or a firewall count only together
# with the text they are about.
_POLICY_RE = re.compile(
    r"\b(?:prompt|input|content|request|message|text)s?\b[^.\n]{0,60}\b(?:violat\w+|flagged)\b"
    r"|violat\w+[^.\n]{0,60}\busage polic(?:y|ies)\b"
    r"|\bblocked by [^.\n]{0,40}\b(?:safety|moderation|content)\b", re.I)
_POLICY_NOT_PHRASES = (
    "unknown name",
    "unknown field",
    "unknown parameter",
    "unrecognized",
    "invalid field",
    "unsupported parameter",
)


def _policy_code_hit(obj: dict) -> bool:
    err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
    meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else None
    if meta is not None and (meta.get("reasons") is not None or meta.get("flagged_input") is not None):
        return True
    candidates = [
        err.get("code"), err.get("type"), err.get("status"),
        obj.get("code"), obj.get("type"), obj.get("status"),
    ]
    for container in (err, obj):
        inner = container.get("innererror")
        while isinstance(inner, dict):
            candidates.append(inner.get("code"))
            inner = inner.get("innererror")
    for val in candidates:
        if isinstance(val, str) and val.strip().lower() in _POLICY_CODES:
            return True
    return False


def _is_policy_block(status: int, body: str) -> bool:
    if status not in (400, 403, 422, 451):         # 451 alone is usually a blocked region
        return False
    parsed = None
    try:
        parsed = json.loads(body)
    except ValueError:
        pass
    if isinstance(parsed, dict):
        if _policy_code_hit(parsed):
            return True
        msgs: list[str] = []
        err = parsed.get("error")
        if isinstance(err, dict):
            if isinstance(err.get("message"), str):
                msgs.append(err["message"])
            inner = err.get("innererror")
            if isinstance(inner, dict) and isinstance(inner.get("message"), str):
                msgs.append(inner["message"])
        elif isinstance(err, str):
            msgs.append(err)
        for k in ("message", "detail"):
            if isinstance(parsed.get(k), str):
                msgs.append(parsed[k])
        msg_text = "\n".join(msgs) if msgs else body
    else:
        msg_text = body
    low_msg = msg_text.lower()
    low_body = body.lower()
    if any(p in low_msg or p in low_body for p in _POLICY_NOT_PHRASES):
        return False
    return any(p in low_msg for p in _POLICY_PHRASES) or bool(_POLICY_RE.search(msg_text))


class BadRequest(ProviderError):
    def __init__(self, message: str = "", status: int | None = None, detail: str | None = None):
        super().__init__(message)
        self.status = status
        self.detail = detail


_TRANSIENT_STATUSES = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})


class TransientError(ProviderError):
    def __init__(self, message: str = "", retry_after: float | None = None,
                 status: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0          # part of completion_tokens spent on hidden "thinking"
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    truncated: bool = False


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


def default_api(url: str) -> str:
    """Default API type for a newly added provider URL: ``'anthropic'`` on ``api.anthropic.com``
    (and subdomains), else ``'openai'``."""
    return "anthropic" if is_anthropic_url(url) else "openai"


def provider_api(provider_cfg: dict) -> str:
    """API type of a stored provider config: ``'anthropic'`` only when explicitly set, else ``'openai'``."""
    pcfg = provider_cfg if isinstance(provider_cfg, dict) else {}
    raw = pcfg.get("api")
    return "anthropic" if isinstance(raw, str) and raw.strip().lower() == "anthropic" else "openai"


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
    """Refuses non-http(s) redirects and https->http downgrades; drops Authorization and x-api-key across hosts."""

    _SECRET_HEADERS = ("authorization", "x-api-key")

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
        saved_secrets: list[tuple[str, str]] = []
        for store in (req.unredirected_hdrs, req.headers):
            for k, v in store.items():
                if k.lower() in self._SECRET_HEADERS:
                    saved_secrets.append((k, v))
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        for store in (new_req.headers, new_req.unredirected_hdrs):
            for k in [k for k in store if k.lower() in self._SECRET_HEADERS]:
                del store[k]
        if _same_host(old_parts, new_parts):
            seen_lower: set[str] = set()
            for k, v in saved_secrets:
                low = k.lower()
                if low not in seen_lower:
                    seen_lower.add(low)
                    new_req.add_unredirected_header(k, v)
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


def _error_detail(raw_text: str) -> str:
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return raw_text
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"].strip():
            return err["message"].strip()
        if isinstance(err, str) and err.strip():
            return err.strip()
        for k in ("message", "detail"):
            if isinstance(parsed.get(k), str) and parsed[k].strip():
                return parsed[k].strip()
    return raw_text


def _parse_retry_after(headers, now: float | None = None) -> float | None:
    if headers is None:
        return None
    raw = None
    if isinstance(headers, dict):
        for k, v in headers.items():
            if isinstance(k, str) and k.lower() == "retry-after":
                raw = v
                break
    elif hasattr(headers, "get"):
        raw = headers.get("Retry-After")
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        val = float(s)
    except ValueError:
        val = None
    if val is not None:
        return max(0.0, val) if math.isfinite(val) else None
    try:
        dt = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    ref = time.time() if now is None else now
    return max(0.0, dt.timestamp() - ref)


def _send_json(opener: urllib.request.OpenerDirector, base_url: str, path: str, body: dict | None,
               timeout: float, *, api_key: str = "", extra_headers: dict[str, str] | None = None,
               secret_header: tuple[str, str] | None = None, bare_chat_404_hint: bool = False,
               json_error_message: bool = False):
    """Send GET (``body is None``) or JSON POST and decode JSON, mapping HTTP/network errors to ``ProviderError``."""
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    full_url = base_url + path
    try:
        parts = urlsplit(full_url)
        _ = parts.port
        req = urllib.request.Request(full_url,
                                     data=None if body is None else json.dumps(body).encode())
    except (http.client.InvalidURL, ValueError) as e:
        raise ProviderError(_redact(f"invalid URL {base_url!r}: {e}", api_key)) from None
    try:
        for k, v in headers.items():
            req.add_header(k, v)
        if secret_header is not None:
            req.add_unredirected_header(secret_header[0], secret_header[1])
        with opener.open(req, timeout=timeout) as r:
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
        detail = _redact(_error_detail(full), api_key).strip()[:300] or f"HTTP {e.code}"
        msg = _redact(_error_detail(full) if json_error_message else full, api_key)[:300]
        if _is_policy_block(e.code, full):
            raise ContentBlocked(_redact(f"blocked by the provider's content policy ({e.code}): {msg}", api_key)) from None
        if e.code in (401, 403):
            raise AuthError(_redact(f"access denied ({e.code}): {msg}", api_key)) from None
        if e.code in (400, 404, 422):
            if bare_chat_404_hint and e.code == 404 and urlsplit(base_url).path in ("", "/"):
                raise BadRequest(_redact(
                    f"request rejected (404) – the URL probably needs /v1 at the end "
                    f"(e.g. http://host:port/v1); check model/URL: {msg}",
                    api_key,
                ), status=e.code, detail=detail) from None
            raise BadRequest(_redact(f"request rejected ({e.code}) – check model/URL: {msg}", api_key),
                             status=e.code, detail=detail) from None
        if e.code in _TRANSIENT_STATUSES:
            raise TransientError(_redact(f"HTTP {e.code}: {msg}", api_key),
                                 retry_after=_parse_retry_after(e.headers), status=e.code) from None
        raise ProviderError(_redact(f"HTTP {e.code}: {msg}", api_key)) from None
    except ProviderError as e:
        re_err = type(e)(_redact(str(e), api_key))
        re_err.__dict__.update(e.__dict__)
        raise re_err from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise TransientError(_redact(f"connection failed: {e}", api_key)) from None
    except http.client.InvalidURL as e:                    # e.g. a space in the host
        raise ProviderError(_redact(f"invalid URL {base_url!r}: {e}", api_key)) from None
    except ValueError:                                     # invalid header name/value: never echo the text
        raise ProviderError("invalid HTTP header") from None
    except (http.client.HTTPException, OSError) as e:      # broken/incomplete HTTP response
        raise TransientError(_redact(f"connection failed: {e}", api_key)) from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ProviderError("response too large")
    try:
        return json.loads(raw)
    except ValueError as e:                     # invalid JSON (json.JSONDecodeError, bad encoding)
        raise ProviderError(_redact(f"invalid response from {base_url}: {e}", api_key)) from None


class RunStopped(ProviderError):
    """The run was stopped while a request waited for the provider's request limit."""


class RateLimiter:
    """Requests in any 60 seconds (sliding window, plus a second of margin for network delays),
    shared by all threads, runs and provider entries that use the same host (see ``rate_limiter``).
    Every request counts; each caller waits for its own limit (``per_minute``; 0 = no limit)."""
    WINDOW = 61.0
    ANNOUNCE_EVERY = 15.0           # one "waiting" log line per this many seconds, not one per thread

    def __init__(self, per_minute: int = 0, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.per_minute = max(0, int(per_minute))
        self._clock, self._sleep = clock, sleep
        self._times: deque[float] = deque()
        self._lock = threading.Lock()
        self._announced = -1e18

    def acquire(self, should_stop: Callable[[], bool] | None = None,
                on_wait: Callable[[float, int], None] | None = None, per_minute: int | None = None) -> bool:
        """Wait until fewer than ``per_minute`` (default: the limiter's own) requests were sent
        within the window, then count this one. With 0 the request is only counted. False (not
        counted) when ``should_stop()`` turns true while waiting. ``on_wait(seconds, per_minute)``
        reports a wait of a second or more (once per call, once per ANNOUNCE_EVERY s overall)."""
        limit = self.per_minute if per_minute is None else max(0, int(per_minute))
        told = False
        while True:
            with self._lock:
                now = self._clock()
                while self._times and now - self._times[0] >= self.WINDOW:
                    self._times.popleft()
                if not limit or len(self._times) < limit:
                    self._times.append(now)
                    return True
                delay = self._times[len(self._times) - limit] + self.WINDOW - now
                announce = (on_wait is not None and not told and delay >= 1
                            and now - self._announced >= self.ANNOUNCE_EVERY)
                if announce:
                    self._announced = now
            if should_stop is not None and should_stop():
                return False
            if announce:
                told = True
                on_wait(delay, limit)
            self._sleep(min(max(delay, 0.01), 0.5))


_LIMITERS: dict[str, RateLimiter] = {}
_LIMITERS_LOCK = threading.Lock()


def host_key(base_url: str) -> str:
    """``host:port`` of a URL (default port filled in), the key of its shared limiter."""
    u = urlsplit(base_url)
    try:
        port = u.port
    except ValueError:
        port = None
    return f"{(u.hostname or '').lower()}:{port or (443 if u.scheme == 'https' else 80)}"


def rate_limiter(key: str) -> RateLimiter:
    """The shared request counter of ``key`` (``host_key``): requests sent shortly before (an
    earlier run, a model test, another provider entry on the same server) still count."""
    with _LIMITERS_LOCK:
        lim = _LIMITERS.get(key)
        if lim is None:
            lim = _LIMITERS[key] = RateLimiter()
        return lim


class _Limited:
    """Request limit of a client: ``limiter`` (the host's counter; None = not counted), ``rpm``
    (this client's limit; None = the limiter's own, 0 = count only), and for the run that uses
    the client ``should_stop`` (stops waiting) and ``on_wait`` (reports a wait)."""
    limiter: RateLimiter | None = None
    rpm: int | None = None
    should_stop: Callable[[], bool] | None = None
    on_wait: Callable[[float, int], None] | None = None

    def _wait_turn(self) -> None:
        if self.limiter is not None and not self.limiter.acquire(self.should_stop, self.on_wait, self.rpm):
            raise RunStopped("stopped while waiting for the provider's request limit")

    def _keep_limits(self, other: _Limited) -> _Limited:
        other.limiter, other.rpm = self.limiter, self.rpm
        other.should_stop, other.on_wait = self.should_stop, self.on_wait
        return other


def attach_run(client, should_stop: Callable[[], bool] | None, log: Callable[[str], None] | None) -> None:
    """Let a run stop ``client``'s waits for the request limit and log them."""
    if not isinstance(client, _Limited):
        return
    client.should_stop = should_stop
    client.on_wait = None if log is None else (lambda sec, per_minute: log(
        f"  waiting {math.ceil(sec)} s for the provider's request limit ({per_minute} per minute)"))


_REASONING_PART_TYPES = frozenset({"thinking", "redacted_thinking", "reasoning", "reasoning_text", "thought"})


def _raise_body_error(data: dict, api_key: str) -> None:
    """Classify an HTTP 200 JSON body that reports an ``error`` instead of choices."""
    err = data.get("error")
    raw_code = err.get("code") if isinstance(err, dict) else None
    status = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
    if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"].strip():
        msg = _redact(err["message"].strip(), api_key)[:300]
    elif isinstance(err, str) and err.strip():
        msg = _redact(err.strip(), api_key)[:300]
    else:
        msg = _redact(json.dumps(err), api_key)[:300]
    raw_json = json.dumps(data)
    policy_status = status if status is not None else 400
    if policy_status in (400, 403, 422, 451) and _is_policy_block(policy_status, raw_json):
        tag = f" ({status})" if status is not None else ""
        raise ContentBlocked(_redact(f"blocked by the provider's content policy{tag}: {msg}", api_key))
    if status in (401, 403):
        raise AuthError(_redact(f"access denied ({status}): {msg}", api_key))
    if status is not None and (status in _TRANSIENT_STATUSES or 500 <= status < 600):
        raise TransientError(_redact(f"HTTP {status}: {msg}", api_key), status=status)
    raise ProviderError(_redact(f"HTTP {status}: {msg}" if status is not None else msg, api_key))


def _extract_message_content(raw_content, data, api_key: str) -> str:
    if raw_content is None:
        return ""
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        parts: list[str] = []
        for item in raw_content:
            if not isinstance(item, dict):
                raise ProviderError(
                    _redact(f"unexpected response: {_redact(str(data), api_key)[:200]}", api_key)
                )
            ptype = item.get("type")
            if ptype in ("text", "output_text"):
                t = item.get("text")
                if not isinstance(t, str):
                    raise ProviderError(
                        _redact(f"unexpected response: {_redact(str(data), api_key)[:200]}", api_key)
                    )
                parts.append(t)
            elif ptype in _REASONING_PART_TYPES:
                continue
            else:
                raise ProviderError(
                    _redact(f"unexpected response: {_redact(str(data), api_key)[:200]}", api_key)
                )
        return "".join(parts)
    raise ProviderError(_redact(f"unexpected response: {_redact(str(data), api_key)[:200]}", api_key))


class OpenAICompatible(_Limited):
    """Works with OpenAI, LiteLLM proxies, Ollama, LM Studio, koboldcpp, vLLM …"""

    def __init__(self, base_url: str, api_key: str = "", temperature: float | None = DEFAULT_TEMPERATURE,
                 timeout: int = 900, extra_body: dict | None = None, prompt_suffix: str = ""):
        self.api_key = _clean_api_key(api_key)
        self.temperature, self.timeout = temperature, timeout
        self.base_url = _validate_base_url(base_url, self.api_key)
        self.extra_body = dict(extra_body or {})   # e.g. {"thinking": {"type": "disabled"}} to switch reasoning off
        self.prompt_suffix = prompt_suffix or ""   # e.g. "/no_think", appended to the user message
        self._opener = _build_opener()

    def clone(self, extra_body: dict | None = _KEEP, prompt_suffix: str | None = _KEEP,  # type: ignore[assignment]
              timeout: int | None = _KEEP) -> OpenAICompatible:                          # type: ignore[assignment]
        """Copy this client (keeping URL, API key, temperature and request limit), optionally replacing
        request options."""
        return self._keep_limits(type(self)(
            self.base_url,
            self.api_key,
            temperature=self.temperature,
            timeout=self.timeout if timeout is _KEEP or timeout is None else timeout,
            extra_body=self.extra_body if extra_body is _KEEP else extra_body,
            prompt_suffix=self.prompt_suffix if prompt_suffix is _KEEP or prompt_suffix is None else prompt_suffix,
        ))

    def chat(self, model: str, system: str, user: str) -> tuple[str, Usage]:
        body: dict = {**self.extra_body, "model": model}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        else:
            body.pop("temperature", None)
        body["stream"] = False
        self._wait_turn()
        body["messages"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user + ("\n" + self.prompt_suffix if self.prompt_suffix else "")},
        ]
        data = self._request("/chat/completions", body, timeout=self.timeout)
        if isinstance(data, dict) and not data.get("choices") and data.get("error"):
            _raise_body_error(data, self.api_key)
        try:
            choice = data["choices"][0]
            if not isinstance(choice, dict):
                raise TypeError
            finish_reason = choice.get("finish_reason")
            if isinstance(finish_reason, str) and finish_reason.lower() == "content_filter":
                raise ContentBlocked("blocked by the provider's content policy (finish_reason: content_filter)")
            msg_obj = choice["message"]
            if not isinstance(msg_obj, dict) or "content" not in msg_obj:
                raise KeyError("content")
            raw_content = msg_obj["content"]
        except ContentBlocked:
            raise
        except (KeyError, IndexError, TypeError):
            raise ProviderError(_redact(f"unexpected response: {_redact(str(data), self.api_key)[:200]}", self.api_key)) from None
        text = _extract_message_content(raw_content, data, self.api_key)
        u = data.get("usage") or {}
        details = u.get("completion_tokens_details") or {}
        return text, Usage(
            u.get("prompt_tokens", 0) or 0,
            u.get("completion_tokens", 0) or 0,
            details.get("reasoning_tokens", 0) or 0,
            truncated=(finish_reason == "length"),
        )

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
        secret = ("Authorization", "Bearer " + self.api_key) if self.api_key else None
        return _send_json(
            self._opener,
            self.base_url,
            path,
            body,
            timeout,
            api_key=self.api_key,
            secret_header=secret,
            bare_chat_404_hint=(path == "/chat/completions"),
        )


class AnthropicMessages(_Limited):
    """Native Claude client (Anthropic Messages API: POST {base_url}/v1/messages)."""

    def __init__(self, base_url: str = "https://api.anthropic.com", api_key: str = "",
                 max_tokens: int = ANTHROPIC_MAX_TOKENS, timeout: int = 900,
                 extra_body: dict | None = None, prompt_suffix: str = ""):
        self.api_key = _clean_api_key(api_key)
        self.max_tokens, self.timeout = max_tokens, timeout
        validated = _validate_base_url(base_url, self.api_key)
        if urlsplit(validated).path.endswith("/v1"):
            validated = validated[:-3].rstrip("/")
        self.base_url = validated
        self.extra_body = dict(extra_body or {})
        self.prompt_suffix = prompt_suffix or ""
        self._opener = _build_opener()

    def clone(self, extra_body: dict | None = _KEEP, prompt_suffix: str | None = _KEEP,  # type: ignore[assignment]
              timeout: int | None = _KEEP) -> AnthropicMessages:                         # type: ignore[assignment]
        """Copy this client (keeping URL, API key, max_tokens and request limit), optionally replacing
        request options."""
        return self._keep_limits(type(self)(
            self.base_url,
            self.api_key,
            max_tokens=self.max_tokens,
            timeout=self.timeout if timeout is _KEEP or timeout is None else timeout,
            extra_body=self.extra_body if extra_body is _KEEP else extra_body,
            prompt_suffix=self.prompt_suffix if prompt_suffix is _KEEP or prompt_suffix is None else prompt_suffix,
        ))

    def chat(self, model: str, system: str, user: str) -> tuple[str, Usage]:
        extra = {k: v for k, v in self.extra_body.items() if k not in _ANTHROPIC_DROP_KEYS}
        body: dict = {
            **extra,
            "model": model,
            "max_tokens": extra.get("max_tokens", self.max_tokens),
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": user + ("\n" + self.prompt_suffix if self.prompt_suffix else "")}],
        }
        self._wait_turn()
        data = self._request("/v1/messages", body, timeout=self.timeout)
        if not isinstance(data, dict):
            raise ProviderError(_redact(f"unexpected response: {_redact(str(data), self.api_key)[:200]}", self.api_key))
        if data.get("stop_reason") == "refusal":
            details = data.get("stop_details") if isinstance(data.get("stop_details"), dict) else {}
            cat = details.get("category") or ""
            expl = details.get("explanation") or ""
            parts = [str(x).strip() for x in (cat, expl) if x and str(x).strip()]
            why = ": ".join(parts) if parts else "refused by model"
            raise ContentBlocked(_redact(f"refused by Claude ({why})", self.api_key))
        blocks = data.get("content")
        if not isinstance(blocks, list):
            if data.get("error"):
                _raise_body_error(data, self.api_key)
            raise ProviderError(_redact(f"unexpected response: {_redact(str(data), self.api_key)[:200]}", self.api_key))
        texts: list[str] = []
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text")
                if isinstance(t, str):
                    texts.append(t)
        u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        in_tok = int(u.get("input_tokens", 0) or 0)
        out_tok = int(u.get("output_tokens", 0) or 0)
        cache_write = int(u.get("cache_creation_input_tokens", 0) or 0)
        cache_read = int(u.get("cache_read_input_tokens", 0) or 0)
        truncated = data.get("stop_reason") in ("max_tokens", "model_context_window_exceeded")
        return "".join(texts), Usage(
            prompt_tokens=in_tok + cache_write + cache_read,
            completion_tokens=out_tok,
            reasoning_tokens=0,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            truncated=truncated,
        )

    def list_model_infos(self, timeout: int = 20) -> list[ModelInfo]:
        """Models offered by the Claude API (GET {base_url}/v1/models?limit=1000, paginated)."""
        infos: dict[str, ModelInfo] = {}
        seen_cursors: set[str] = set()
        path = "/v1/models?limit=1000"
        while True:
            data = self._request(path, None, timeout=timeout)
            items = data.get("data") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise ProviderError(
                    _redact(f"unexpected response: {_redact(str(data), self.api_key)[:200]}", self.api_key)
                )
            for item in items:
                if not isinstance(item, dict):
                    continue
                mid = item.get("id")
                if not isinstance(mid, str) or not mid.strip():
                    continue
                mid = mid.strip()
                if mid not in infos:
                    infos[mid] = ModelInfo(mid, None, None, _positive_int(item.get("max_input_tokens")), True)
            last_id = data.get("last_id") if isinstance(data, dict) else None
            if (not isinstance(data, dict) or not data.get("has_more")
                    or not isinstance(last_id, str) or not last_id.strip() or last_id in seen_cursors):
                break
            seen_cursors.add(last_id)
            path = f"/v1/models?limit=1000&after_id={quote(last_id, safe='')}"
        return sorted(infos.values(), key=lambda i: (i.id.lower(), i.id))

    def list_models(self, timeout: int = 20) -> list[str]:
        """Model ids offered by the server, sorted and unique."""
        return [i.id for i in self.list_model_infos(timeout=timeout)]

    def _request(self, path: str, body: dict | None, timeout: float):
        secret = ("x-api-key", self.api_key) if self.api_key else None
        return _send_json(
            self._opener,
            self.base_url,
            path,
            body,
            timeout,
            api_key=self.api_key,
            extra_headers={"anthropic-version": ANTHROPIC_VERSION},
            json_error_message=True,
            secret_header=secret,
        )


def make_client(provider_cfg: dict, api_key: str = "", *, extra_body: dict | None = None,
                prompt_suffix: str = "", timeout: int = 900) -> OpenAICompatible | AnthropicMessages:
    """Build the LLM client for ``provider_cfg`` (``AnthropicMessages`` for ``api='anthropic'``,
    else ``OpenAICompatible``)."""
    pcfg = provider_cfg if isinstance(provider_cfg, dict) else {}
    url = pcfg.get("url") if isinstance(pcfg.get("url"), str) else ""
    client: OpenAICompatible | AnthropicMessages
    if provider_api(pcfg) == "anthropic":
        client = AnthropicMessages(
            url,
            api_key,
            timeout=timeout,
            extra_body=extra_body,
            prompt_suffix=prompt_suffix,
        )
    else:
        client = OpenAICompatible(
            url,
            api_key,
            temperature=provider_temperature(pcfg),
            timeout=timeout,
            extra_body=extra_body,
            prompt_suffix=prompt_suffix,
        )
    client.limiter = rate_limiter(host_key(client.base_url))     # every request counts, limited or not
    client.rpm = clean_rpm(pcfg.get("rpm"), 0)
    return client
