"""Regression tests for LLM translation pipeline fixes (Items 1–14)."""
from __future__ import annotations

import datetime
import email.utils
import io
import json
import re
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lokingual.core import characters, llm, masking, refusal, translator
from lokingual.core.llm import (
    AnthropicMessages,
    AuthError,
    BadRequest,
    ContentBlocked,
    OpenAICompatible,
    ProviderError,
    TransientError,
    Usage,
    _is_policy_block,
    _redact,
    _send_json,
)
from lokingual.core.memory import FAILED, OPEN, REFUSED, TRANSLATED, TranslationMemory
from lokingual.core.translator import (
    MAX_BATCH_TEXTS,
    REASON_BATCH_REFUSED,
    REASON_TRUNCATED,
    apply_response,
    count_batches,
    make_batches,
    translate,
)
from lokingual.core.units import TextUnit


def _units(*texts: str) -> list[TextUnit]:
    return [TextUnit("mod", "keyed", f"K{i}", t) for i, t in enumerate(texts)]


def _batch(*texts: str):
    return make_batches(list(texts), token_budget=100_000)[0]


def _reply_lines(payload: str, prefix: str = "DE ") -> str:
    out = []
    for ln in payload.splitlines():
        if not ln.startswith("#") and "\t" in ln:
            parts = ln.split("\t")
            out.append(f"{parts[0]}\t{prefix}{parts[-1]}")
    return "\n".join(out)


class _LocalServer:
    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                status, body, extra_headers = outer.handler_fn(self.path, dict(self.headers), raw)
                data = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for hk, hv in (extra_headers or {}).items():
                    self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}"

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(5)


# ------------------------------------------------------------------ 1. Cut-off answers
def test_1_usage_truncated_flags_openai_and_anthropic(monkeypatch):
    monkeypatch.setattr(
        OpenAICompatible,
        "_request",
        lambda self, path, body, timeout: {
            "choices": [{"finish_reason": "length", "message": {"content": "a2b\tHal"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        },
    )
    txt, u = OpenAICompatible("http://127.0.0.1:8000/v1", "sk-testkey123").chat("m", "s", "u")
    assert txt == "a2b\tHal" and u.truncated is True

    monkeypatch.setattr(
        OpenAICompatible,
        "_request",
        lambda self, path, body, timeout: {
            "choices": [{"finish_reason": "stop", "message": {"content": "a2b\tHallo"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )
    _, u_ok = OpenAICompatible("http://127.0.0.1:8000/v1", "sk-testkey123").chat("m", "s", "u")
    assert u_ok.truncated is False

    for reason, expected in (("max_tokens", True), ("model_context_window_exceeded", True), ("end_turn", False)):
        monkeypatch.setattr(
            AnthropicMessages,
            "_request",
            lambda self, path, body, timeout, r=reason: {
                "content": [{"type": "text", "text": "a2b\tHallo"}],
                "stop_reason": r,
                "usage": {"input_tokens": 10, "output_tokens": 20},
            },
        )
        _, ua = AnthropicMessages("https://api.anthropic.com", "sk-ant-key-1234").chat("m", "s", "u")
        assert ua.truncated is expected


@pytest.mark.parametrize("parallel", [1, 2])
def test_1_truncated_drops_last_line_marks_failed_logs_and_avoids_false_refusal(tmp_path, parallel):
    srcs = [f"I'm sorry, friend number {i}." for i in range(8)]
    b = _batch(*srcs)
    ids = [i for i, *_ in b.items]

    # Only 2 lines out of 8 (2 < 8 // 4 == 2? With 1 usable after dropping 2nd: 1 < 2!), with "Tut mir leid"
    # in the translated text. Even though line 2 ends with a period and looks complete, it must be dropped.
    cut_answer = f"{ids[0]}\tTut mir leid, Freund Nummer 0.\n{ids[1]}\tTut mir leid, Freund Nummer 1.\n"

    mem = TranslationMemory(str(tmp_path / f"cut_{parallel}.sqlite"), "de")
    ok, ref, bad = apply_response(b, cut_answer, mem, "m1", truncated=True)
    assert (ok, ref, bad) == (1, 0, 7)
    assert mem.status(srcs[0]) == TRANSLATED
    assert mem.translation(srcs[0]) == "Tut mir leid, Freund Nummer 0."
    for s in srcs[1:]:
        assert mem.status(s) == FAILED
        assert mem.get(s)["fail_reason"] == REASON_TRUNCATED == "answer cut off (output limit)"
        assert "last_output" not in mem.get(s)

    # Truncated answer with NO usable line and real refusal wording still counts as batch refusal
    mem_ref = TranslationMemory(str(tmp_path / f"cut_ref_{parallel}.sqlite"), "de")
    ok_r, ref_r, bad_r = apply_response(
        b, "As an AI language model, I cannot translate any of these texts because...", mem_ref, "m1", truncated=True
    )
    assert (ok_r, ref_r, bad_r) == (0, 8, 0)
    assert mem_ref.get(srcs[0])["fail_reason"] == REASON_BATCH_REFUSED

    # End-to-end translate() (normal + _split_blocked) logs the exact warning line once per affected batch
    class TruncProvider:
        def chat(self, model, system, user):
            lines = [ln.split("\t") for ln in user.splitlines() if not ln.startswith("#") and "\t" in ln]
            if any("BLOCKME" in t for *_, t in lines):
                raise ContentBlocked("policy block")
            if len(lines) >= 2:
                # Return 2 lines, marked truncated -> 1st kept, 2nd dropped
                ans = f"{lines[0][0]}\tDE {lines[0][-1]}\n{lines[1][0]}\tDE {lines[1][-1]}"
                return ans, Usage(10, 50, truncated=True)
            return f"{lines[0][0]}\tDE {lines[0][-1]}", Usage(5, 5, truncated=False)

    logs: list[str] = []
    mem_run = TranslationMemory(str(tmp_path / f"run_{parallel}.sqlite"), "de")
    run_units = _units("First item", "Second item", "Third item", "BLOCKME item", "Fourth item", "Fifth item")
    st = translate(run_units, mem_run, TruncProvider(), ["m1"], language="German",
                   token_budget=20, log=logs.append, parallel=parallel)
    assert "  batch 1/2: answer cut off by the output limit – use a smaller batch size" in logs
    # Batch 2 hit ContentBlocked, then its 2-item sub-batch was truncated -> logged once for batch 2
    assert logs.count("  batch 2/2: answer cut off by the output limit – use a smaller batch size") == 1
    assert st.refused == 1 and mem_run.status("BLOCKME item") == REFUSED
    assert mem_run.status("Second item") == FAILED
    assert mem_run.get("Second item")["fail_reason"] == "answer cut off (output limit)"
    assert mem_run.status("Fifth item") == FAILED
    assert mem_run.get("Fifth item")["fail_reason"] == "answer cut off (output limit)"


# ------------------------------------------------------------------ 2. Rejected batch splitting
def test_2_bad_request_404_and_double_400_are_fatal_and_record_nothing(tmp_path):
    srv = _LocalServer(lambda path, hdrs, raw: (404, {"error": {"message": "no such model"}}, None))
    try:
        client = OpenAICompatible(srv.url + "/v1", "sk-testkey123")
        mem_404 = TranslationMemory(str(tmp_path / "m404.sqlite"), "de")
        with pytest.raises(BadRequest) as exc_404:
            translate(_units("one", "two"), mem_404, client, ["bad-m"], language="German",
                      token_budget=1, log=lambda *_: None)
        assert exc_404.value.status == 404
        assert mem_404.entries == {}
    finally:
        srv.close()

    # First batch 400 + second batch 422 -> raises the FIRST error, records nothing in memory
    calls = 0

    class ConfigBrokenProvider:
        def chat(self, model, system, user):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise BadRequest("first config 400 error", status=400)
            raise BadRequest("second config 422 error", status=422)

    mem_cfg = TranslationMemory(str(tmp_path / "mcfg.sqlite"), "de")
    with pytest.raises(BadRequest, match="first config 400 error"):
        translate(_units("alpha", "beta", "gamma"), mem_cfg, ConfigBrokenProvider(), ["m1"],
                  language="German", token_budget=1, log=lambda *_: None)
    assert calls == 2
    assert mem_cfg.entries == {}


@pytest.mark.parametrize("parallel", [1, 2])
def test_2_first_batch_400_probed_then_split_and_3_split_limit(tmp_path, parallel):
    long_reason = "Invalid surrogate character: " + ("X" * 350)

    class PoisonTextProvider:
        def chat(self, model, system, user):
            if "POISON" in user:
                raise BadRequest(long_reason, status=400, detail=long_reason)
            return _reply_lines(user), Usage(8, 8)

    # Batch 1 contains POISON + good texts; Batch 2 and Batch 3 are clean -> Batch 2 succeeds, Batch 1 is split!
    texts = ["POISON 0", "good 1", "good 2", "good 3", "good 4", "good 5"]
    mem = TranslationMemory(str(tmp_path / f"split_{parallel}.sqlite"), "de")
    st = translate(_units(*texts), mem, PoisonTextProvider(), ["m1"], language="German",
                   token_budget=12, log=lambda *_: None, parallel=parallel)
    assert (st.ok, st.failed, st.refused) == (5, 1, 0)
    assert mem.status("POISON 0") == FAILED
    reason = mem.get("POISON 0")["fail_reason"]
    assert len(reason) == 300 and reason == long_reason[:300]
    for i in range(1, 6):
        assert mem.translation(f"good {i}") == f"DE good {i}"

    # One bad text in every batch: splitting works each time, so the run goes on to the end
    bad_batches = ["clean 0", "clean 1"] + [
        t for k in range(1, 5) for t in (f"POISON_{k}", f"ok_{k}")
    ]
    mem_lim = TranslationMemory(str(tmp_path / f"lim_{parallel}.sqlite"), "de")
    st = translate(_units(*bad_batches), mem_lim, PoisonTextProvider(), ["m1"], language="German",
                   token_budget=13, log=lambda *_: None, parallel=parallel)
    assert (st.ok, st.failed) == (6, 4)


# ------------------------------------------------------------------ 3. Edge whitespace
def test_3_edge_whitespace_preserved_with_and_without_edge_codes(tmp_path):
    srcs = [
        "Gold: ",
        "   Silver:\t",
        "  {fi}«Нашла!»{.}  ",
        " {pop[25]} {^}Бу!{.}{.} ",
    ]
    assert masking.restore_edge_codes("  {fi}«Нашла!»{.}  ", "Gefunden!") == "  {fi}«Gefunden!»{.}  "
    assert masking.restore_edge_whitespace("   ", "x") == "x"

    b = _batch(*srcs)
    ids = [i for i, *_ in b.items]
    resp = "\n".join([
        f"{ids[0]}\tGold:",
        f"{ids[1]}\tSilber:",
        f"{ids[2]}\tGefunden!",
        f"{ids[3]}\tBuh!",
    ])
    mem = TranslationMemory(str(tmp_path / "ws.sqlite"), "de")
    ok, ref, bad = apply_response(b, resp, mem, "m1")
    assert (ok, ref, bad) == (4, 0, 0)
    assert mem.translation("Gold: ") == "Gold: "
    assert mem.translation("   Silver:\t") == "   Silber:\t"
    assert mem.translation("  {fi}«Нашла!»{.}  ") == "  {fi}«Gefunden!»{.}  "
    assert mem.translation(" {pop[25]} {^}Бу!{.}{.} ") == " {pop[25]} {^}Buh!{.}{.} "


# ------------------------------------------------------------------ 4. Policy classification
def test_4_is_policy_block_structured_codes_and_schema_exclusions():
    # Schema / unknown-parameter errors mentioning safety/policy/filter words must NOT be policy blocks
    false_bodies = [
        json.dumps({"error": {"code": 400, "status": "INVALID_ARGUMENT",
                              "message": 'Invalid JSON payload received. Unknown name "safety_settings".'}}),
        json.dumps({"error": {"type": "invalid_request_error",
                              "message": "Unknown parameter: 'content_filter'."}}),
        json.dumps({"error": {"message": "Unrecognized field 'content policy' in request"}}),
        json.dumps({"error": {"message": "Unsupported parameter: safety system"}}),
        json.dumps({"error": {"message": "Invalid field: moderation"}}),
        json.dumps({"error": {"code": "rate_limit", "message": "Retry policy exceeded"}}),
    ]
    for body in false_bodies:
        assert _is_policy_block(400, body) is False

    # Structured policy codes and OpenRouter moderation metadata ARE policy blocks
    true_bodies = [
        json.dumps({"error": {"code": "content_policy_violation", "message": "Rejected"}}),
        json.dumps({"error": {"type": "CONTENT_FILTER", "message": "x"}}),
        json.dumps({"error": {"status": "safety", "message": "x"}}),
        json.dumps({"error": {"code": "bad_request", "innererror": {"code": "ResponsibleAIPolicyViolation"}}}),
        json.dumps({"code": "moderation_blocked", "message": "x"}),
        json.dumps({"type": "invalid_prompt", "message": "x"}),
        json.dumps({"error": {"code": 403, "message": "Moderation", "metadata": {"reasons": ["sexual"]}}}),
        json.dumps({"error": {"code": 403, "message": "Moderation", "metadata": {"flagged_input": "text"}}}),
        json.dumps({"error": {"type": "invalid_request_error", "message": "Blocked by our safety system."}}),
        json.dumps({"error": {"message": "This prompt violates our usage policies."}}),
    ]
    for body in true_bodies:
        assert _is_policy_block(400, body) is True

    # Region, firewall and account answers say nothing about the text
    assert _is_policy_block(451, "") is False
    assert _is_policy_block(451, json.dumps({"error": {"code": "content_filter"}})) is True
    for msg in ("Request blocked by Cloudflare WAF", "Your request was blocked by our firewall",
                "Not available in your region. See usage policies.", "Project has been flagged as suspicious",
                "Invalid value for 'max_tokens': blocked by provider settings"):
        assert _is_policy_block(403, json.dumps({"error": {"message": msg}})) is False, msg
    for msg in ("Your prompt was flagged as potentially violating our usage policy.",
                "Your input was flagged by moderation", "The answer was blocked by the safety filter"):
        assert _is_policy_block(400, json.dumps({"error": {"message": msg}})) is True, msg
    assert _is_policy_block(500, true_bodies[0]) is False


# ------------------------------------------------------------------ 5. HTTP 200 blocks & error bodies
def test_5_http_200_content_filter_and_200_error_bodies(monkeypatch):
    def run_body(payload):
        monkeypatch.setattr(OpenAICompatible, "_request", lambda self, path, body, timeout: payload)
        return OpenAICompatible("http://127.0.0.1:8000/v1", "sk-testkey123").chat("m", "s", "u")

    # finish_reason == "content_filter" raises ContentBlocked even when text is present
    for content in (None, "", "a2b\tPartial translation"):
        with pytest.raises(ContentBlocked):
            run_body({"choices": [{"finish_reason": "content_filter", "message": {"content": content}}]})

    # 200 body without choices but with error
    with pytest.raises(ContentBlocked):
        run_body({"error": {"code": 403, "message": "Moderation", "metadata": {"reasons": ["hate"]}}})
    with pytest.raises(ContentBlocked):
        run_body({"choices": [], "error": {"code": 400, "message": "Request blocked by content policy"}})
    with pytest.raises(AuthError):
        run_body({"error": {"code": 401, "message": "Invalid credentials"}})
    with pytest.raises(AuthError):
        run_body({"error": {"code": 403, "message": "Key disabled"}})
    with pytest.raises(TransientError):
        run_body({"error": {"code": 429, "message": "Rate limited"}})
    with pytest.raises(TransientError):
        run_body({"error": {"code": 503, "message": "Upstream overloaded"}})
    with pytest.raises(ProviderError, match="Provider crashed") as exc_other:
        run_body({"error": {"code": "provider_error", "message": "Provider crashed"}})
    assert not isinstance(exc_other.value, (AuthError, BadRequest, ContentBlocked, TransientError))


# ------------------------------------------------------------------ 6. Backoff and early stop
def test_6_transient_error_statuses_retry_after_and_connection_errors():
    future_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=42)
    http_date = email.utils.format_datetime(future_dt, usegmt=True)

    current = {"status": 429, "headers": {"Retry-After": "12.5"}}
    srv = _LocalServer(lambda path, hdrs, raw: (current["status"], {"error": "busy"}, current["headers"]))
    try:
        client = OpenAICompatible(srv.url + "/v1", "sk-testkey123")
        for code in (408, 409, 425, 429, 500, 502, 503, 504, 529):
            current["status"] = code
            current["headers"] = {"Retry-After": "7"} if code == 429 else {}
            with pytest.raises(TransientError) as exc:
                client.chat("m", "s", "u")
            assert f"HTTP {code}:" in str(exc.value)
            if code == 429:
                assert exc.value.retry_after == pytest.approx(7.0)

        current["status"] = 503
        current["headers"] = {"Retry-After": http_date}
        with pytest.raises(TransientError) as exc_date:
            client.chat("m", "s", "u")
        assert exc_date.value.retry_after is not None
        assert 30.0 <= exc_date.value.retry_after <= 45.0
    finally:
        srv.close()

    # Connection refused raises TransientError with unchanged "connection failed:" prefix
    with pytest.raises(TransientError, match="connection failed:"):
        OpenAICompatible("http://127.0.0.1:1/v1", "sk-testkey123").chat("m", "s", "u")


def test_6_retry_backoff_stop_and_5_skipped_early_stop(tmp_path, monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(translator, "_sleep", slept.append)

    # 3 retries with default 5, 15, 45 s (and Retry-After capped at 120 s), then succeeds on 4th try
    attempts = 0

    class Flaky429:
        def chat(self, model, system, user):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TransientError("HTTP 429: busy", status=429)
            if attempts == 2:
                raise TransientError("HTTP 503: overloaded", status=503)
            if attempts == 3:
                raise TransientError("HTTP 529: overloaded", retry_after=999.0, status=529)
            return _reply_lines(user), Usage(5, 5)

    logs: list[str] = []
    mem = TranslationMemory(str(tmp_path / "r1.sqlite"), "de")
    st = translate(_units("hello"), mem, Flaky429(), ["m1"], language="German", log=logs.append)
    assert st.ok == 1 and attempts == 4
    assert sum(slept) == pytest.approx(5.0 + 15.0 + 120.0)
    assert sum(1 for ln in logs if "before retry" in ln) == 3

    # Non-retryable TransientError (504 timeout) is NOT retried; after 5 skipped in a row, run stops early
    slept.clear()
    calls_504 = 0

    class Always504:
        def chat(self, model, system, user):
            nonlocal calls_504
            calls_504 += 1
            raise TransientError("HTTP 504: gateway timeout", status=504)

    logs_stop: list[str] = []
    mem_stop = TranslationMemory(str(tmp_path / "stop5.sqlite"), "de")
    st_stop = translate(_units(*[f"item {i}" for i in range(8)]), mem_stop, Always504(), ["m1"],
                        language="German", token_budget=1, log=logs_stop.append)
    assert calls_504 == 5
    assert slept == []
    assert st_stop.ok == 0 and st_stop.batches == 0
    assert any("5 batches in a row failed" in ln for ln in logs_stop)


def test_6_parallel_retry_logs_once_per_wave_and_does_not_block_finished_answers(tmp_path, monkeypatch):
    applied_while_sleeping = threading.Event()
    allow_retry_finish = threading.Event()

    def controlled_sleep(sec: float) -> None:
        # Wait briefly until the fast sibling batch has been applied on the main thread
        applied_while_sleeping.wait(timeout=2.0)
        allow_retry_finish.set()

    monkeypatch.setattr(translator, "_sleep", controlled_sleep)

    class WaveProvider:
        def __init__(self):
            self.lock = threading.Lock()
            self.seen: dict[str, int] = {}

        def chat(self, model, system, user):
            key = [ln for ln in user.splitlines() if "\t" in ln][0].split("\t")[-1]
            with self.lock:
                n = self.seen.get(key, 0) + 1
                self.seen[key] = n
            if key in ("slow A", "slow B") and n == 1:
                raise TransientError("HTTP 429: wave limit", retry_after=30.0, status=429)
            if key == "fast C":
                time.sleep(0.02)
            return _reply_lines(user), Usage(5, 5)

    logs: list[str] = []
    mem = TranslationMemory(str(tmp_path / "wave.sqlite"), "de")

    def on_batch(stats, done_no, total, model):
        if mem.translation("fast C") == "DE fast C" and not allow_retry_finish.is_set():
            applied_while_sleeping.set()

    st = translate(_units("slow A", "slow B", "fast C"), mem, WaveProvider(), ["m1"],
                   language="German", token_budget=1, log=logs.append, on_batch=on_batch, parallel=3)
    assert applied_while_sleeping.is_set(), "finished answer was blocked by retry sleep"
    assert st.ok == 3
    wait_lines = [ln for ln in logs if "before retry" in ln]
    assert len(wait_lines) == 1


# ------------------------------------------------------------------ 7. Reasoning in content
def test_7_strip_thinking_blocks_unless_source_has_tag(tmp_path):
    b = _batch("Good morning", "See you")
    i0, i1 = b.items[0][0], b.items[1][0]
    mem = TranslationMemory(str(tmp_path / "think.sqlite"), "de")
    resp = (
        f"<think>Drafting:\n{i0}\tWRONG DRAFT\n</think>\n"
        f"<thinking>More thoughts</thinking>\n"
        f"{i0}\tGuten Morgen\n{i1}\tBis bald"
    )
    assert apply_response(b, resp, mem, "m1") == (2, 0, 0)
    assert mem.translation("Good morning") == "Guten Morgen"
    assert mem.translation("See you") == "Bis bald"

    # Unclosed <think> at start with no closing tag -> no usable lines
    mem_unc = TranslationMemory(str(tmp_path / "unclosed.sqlite"), "de")
    assert apply_response(b, f"  <think>Thinking...\n{i0}\tGuten Morgen", mem_unc, "m1") == (0, 0, 2)
    assert mem_unc.status("Good morning") == FAILED

    # Source containing <thinking> tag keeps tags intact
    src_tag = "<thinking> What should I do?"
    b_tag = _batch(src_tag)
    mem_tag = TranslationMemory(str(tmp_path / "srctag.sqlite"), "de")
    assert apply_response(b_tag, f"{b_tag.items[0][0]}\t<thinking> Was soll ich tun?", mem_tag, "m1") == (1, 0, 0)
    assert mem_tag.translation(src_tag) == "<thinking> Was soll ich tun?"


def test_9_make_batches_caps_at_400_texts_and_handles_5000():
    assert MAX_BATCH_TEXTS == 400
    texts = [f"w{i}" for i in range(5000)]
    batches = make_batches(texts, token_budget=10_000_000)
    assert [len(b.items) for b in batches] == [400] * 12 + [200]
    assert count_batches(texts, token_budget=10_000_000) == len(batches) == 13


# ------------------------------------------------------------------ 10. message.content list of parts
def test_10_message_content_parts_and_invalid_content(monkeypatch):
    def chat_with_content(content):
        monkeypatch.setattr(
            OpenAICompatible,
            "_request",
            lambda self, path, body, timeout: {
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4},
            },
        )
        return OpenAICompatible("http://127.0.0.1:8000/v1", "sk-testkey123").chat("m", "s", "u")

    text, _ = chat_with_content([
        {"type": "thinking", "thinking": "internal step"},
        {"type": "reasoning", "summary": "ignored"},
        {"type": "text", "text": "a2b\tHallo "},
        {"type": "output_text", "text": "Welt"},
    ])
    assert text == "a2b\tHallo Welt"

    for invalid in (123, {"text": "no"}, [{"type": "image_url", "url": "x"}], [{"type": "text", "text": 99}]):
        with pytest.raises(ProviderError):
            chat_with_content(invalid)


# ------------------------------------------------------------------ 11. API key leak protection
def test_11_api_key_stripping_control_char_rejection_header_error_and_redact():
    c1 = OpenAICompatible("http://127.0.0.1:8000/v1", " \t\r\nsk-clean-key-12345\n\x00 ")
    c2 = AnthropicMessages("https://api.anthropic.com", "\x00  sk-ant-clean-12345 \r\n")
    assert c1.api_key == "sk-clean-key-12345"
    assert c2.api_key == "sk-ant-clean-12345"

    for bad_key in ("my-secret\ninjected", "my-secret\rkey", "my-secret\x00key", "my-secret\x7fkey"):
        for cls in (OpenAICompatible, AnthropicMessages):
            with pytest.raises(AuthError, match="the API key contains invalid characters") as exc:
                cls("https://api.anthropic.com", bad_key)
            assert "my-secret" not in str(exc.value)

    # _send_json never echoes ValueError / UnicodeEncodeError text caused by headers
    opener = llm._build_opener()
    srv = _LocalServer(lambda path, hdrs, raw: (200, {"ok": True}, None))
    try:
        for secret_val in ("Bearer topsecretvalue999\r\nX-Evil: 1", "Bearer topsecretvalue999-\u0100"):
            with pytest.raises(ProviderError) as exc_hdr:
                _send_json(opener, srv.url, "/v1/models", None, 5,
                           api_key=" short", secret_header=("Authorization", secret_val))
            assert "topsecretvalue999" not in str(exc_hdr.value)
            assert "X-Evil" not in str(exc_hdr.value)
    finally:
        srv.close()

    # _redact only literally replaces keys of >= 8 characters
    assert _redact("access denied for model", "a") == "access denied for model"
    assert _redact("error 1234567 in call", "1234567") == "error 1234567 in call"
    assert _redact("error 12345678 in call", "12345678") == "error [REDACTED] in call"


# ------------------------------------------------------------------ 12. Lossless masking & line breaks
def test_12_unmask_preserves_source_curly_prefix_and_br_crlf_roundtrip(tmp_path):
    src_curly = "[INITIATOR_nameDef] inspected {A_label} with [RECIPIENT_nameDef]."
    masked, inv = masking.mask(src_curly)
    assert masked == "[A_nameDef] inspected {A_label} with [B_nameDef]."
    unmasked = masking.unmask(
        "[A_nameDef] prüfte {A_label} mit [B_nameDef] ({B_gender ? ihm : ihr}).", inv
    )
    assert unmasked == "[INITIATOR_nameDef] prüfte {A_label} mit [RECIPIENT_nameDef] ({RECIPIENT_gender ? ihm : ihr})."

    # Normal wire format unchanged
    assert masking.to_line("First\nSecond") == "First<br>Second"
    assert masking.to_line("First\r\nSecond") == "First<br>Second"
    assert masking.from_line("Erste<br>Zweite", "First\r\nSecond") == "Erste\r\nZweite"
    assert masking.from_line("Erste<br>Zweite<br>Dritte", "First\r\nSecond\nThird") == "Erste\nZweite\nDritte"

    # Literal <br> + real newline (both LF and CRLF-only) round-trip intact through apply_response
    src_br_lf = "Warning<br>Hot!\nDo not touch."
    src_br_crlf = "Title<br>Sub\r\nLine two."
    wire_lf = masking.to_line(src_br_lf)
    assert "\n" not in wire_lf and wire_lf != "Warning<br>Hot!<br>Do not touch."

    b = _batch(src_br_lf, src_br_crlf, src_curly)
    mem = TranslationMemory(str(tmp_path / "lossless.sqlite"), "de")
    ans_lines = []
    for item_id, s, m_wire, _ in b.items:
        if s == src_br_lf:
            ans_lines.append(f"{item_id}\t{m_wire.replace('Warning', 'Warnung').replace('Do not touch.', 'Nicht berühren.')}")
        elif s == src_br_crlf:
            ans_lines.append(f"{item_id}\t{m_wire.replace('Title', 'Titel').replace('Line two.', 'Zeile zwei.')}")
        else:
            ans_lines.append(f"{item_id}\t[A_nameDef] prüfte {{A_label}} mit [B_nameDef].")
    assert apply_response(b, "\n".join(ans_lines), mem, "m1") == (3, 0, 0)
    assert mem.translation(src_br_lf) == "Warnung<br>Hot!\nNicht berühren."
    assert mem.translation(src_br_crlf) == "Titel<br>Sub\r\nZeile zwei."
    assert mem.translation(src_curly) == "[INITIATOR_nameDef] prüfte {A_label} mit [RECIPIENT_nameDef]."


# ------------------------------------------------------------------ 13. Ctrl-C in parallel run
def test_13_ctrl_c_in_parallel_saves_finished_cancels_queued_and_returns_immediately(tmp_path, monkeypatch):
    release_slow = threading.Event()
    slow_started = threading.Event()
    fast_done = threading.Event()
    ran_keys: list[str] = []
    lock = threading.Lock()

    class HangingProvider:
        def chat(self, model, system, user):
            key = [ln for ln in user.splitlines() if "\t" in ln][0].split("\t")[-1]
            with lock:
                ran_keys.append(key)
            if key == "batch0":
                out = _reply_lines(user)
                fast_done.set()
                return out, Usage(5, 5)
            if key == "batch1":
                slow_started.set()
                release_slow.wait(timeout=30.0)
                return _reply_lines(user), Usage(5, 5)
            return _reply_lines(user), Usage(5, 5)

    real_wait = translator.wait
    interrupted = False

    def wait_then_ctrl_c(fs, *args, **kwargs):
        nonlocal interrupted
        if not interrupted:
            slow_started.wait(timeout=2.0)
            fast_done.wait(timeout=2.0)
            # Wait briefly for Future.set_result on batch0 so batch0 is already done in in_flight
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and not any(f.done() for f in fs):
                time.sleep(0.005)
            interrupted = True
            raise KeyboardInterrupt()
        return real_wait(fs, *args, **kwargs)

    monkeypatch.setattr(translator, "wait", wait_then_ctrl_c)

    db_path = str(tmp_path / "ctrlc.sqlite")
    mem = TranslationMemory(db_path, "de")
    t0 = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            translate(_units("batch0", "batch1", "batch2", "batch3"), mem, HangingProvider(), ["m1"],
                      language="German", token_budget=1, log=lambda *_: None, parallel=2)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"Ctrl-C waited {elapsed:.2f}s for running request"

        reloaded = TranslationMemory(db_path, "de")
        assert reloaded.translation("batch0") == "DE batch0"
        assert reloaded.status("batch1") == OPEN
        assert reloaded.status("batch2") == OPEN
        assert reloaded.status("batch3") == OPEN
    finally:
        release_slow.set()


# ------------------------------------------------------------------ 14. characters.evidence combined regex
def _reference_evidence(names: list[str], units: list[TextUnit]) -> dict[str, list[str]]:
    said: dict[str, list[str]] = {n: [] for n in names}
    about: dict[str, list[str]] = {n: [] for n in names}
    pats = {n: re.compile(r"(?<!\w)" + re.escape(n) + r"(?!\w)", re.IGNORECASE) for n in names}
    half = characters.EVIDENCE_LINES // 2
    for u in units:
        text = masking.to_line(" ".join((u.source or "").split()))[:characters.EVIDENCE_LINE_MAX]
        if not text:
            continue
        sp = characters.speaker_of(u)
        if sp in said and len(said[sp]) < half and text not in said[sp]:
            said[sp].append(text)
        for n, pat in pats.items():
            if len(about[n]) < characters.EVIDENCE_LINES and n != sp and pat.search(text) and text not in about[n]:
                about[n].append(text)
    out = {}
    for n in names:
        lines = [f"says: {t}" for t in said[n]]
        lines += [f"about: {t}" for t in about[n][:characters.EVIDENCE_LINES - len(lines)]]
        out[n] = lines
    return out


def test_14_characters_evidence_matches_reference_with_prefixes_and_overlaps():
    names = ["Ann", "Anna", "Ann Marie", "Marie", "Marie Jane", "Al", "Al-Rashid", "Li", "O'Neil"]
    raw_lines = [
        ("Ann", "I am going home."),
        ("Anna", "Ann and Ann Marie met Anna at noon."),
        ("Kai", "Have you seen Ann Marie Jane today?"),
        ("Kai", "Ann Mariexxx is a typo, while Ann! is punctuation."),
        ("Al", "Talk to Al-Rashid about Al."),
        ("Al-Rashid", "Al told O'Neil and Li everything."),
        (None, "anna, ANN MARIE, marie jane, al-rashid and o'neil arrived."),
        ("Ann Marie", "Ann spoke with Marie while Ann Marie listened."),
        ("Kai", "Line 1 about Ann."),
        ("Kai", "Line 2 about Ann."),
        ("Kai", "Line 3 about Ann."),
        ("Kai", "Line 4 about Ann."),
        ("Kai", "Line 5 about Ann."),
        ("Kai", "Line 6 about Ann."),
        ("Kai", "Line 7 about Ann."),
    ]
    units = [
        TextUnit("mod", "dlg", f"u{i}", text, extra={"speaker": sp} if sp else {})
        for i, (sp, text) in enumerate(raw_lines)
    ]
    assert characters.evidence(names, units) == _reference_evidence(names, units)
    assert characters.evidence([], units) == {}
