"""Reasoning ("thinking") control: find out which request switch a provider/model honours.

Servers differ: OpenRouter uses ``reasoning: {...}``, OpenAI ``reasoning_effort``, Anthropic-style
gateways ``thinking: {...}``, vLLM/SGLang ``chat_template_kwargs.enable_thinking``, Qwen a
``/no_think`` prompt suffix. Many silently ignore what they do not know, so the only reliable way
is to try: ``probe`` sends one tiny fixed sentence per variant and compares the reported
reasoning / completion tokens with a request without any switch.

The result is stored in the provider config as ``providers[name]["reasoning"]``::

    {"mode": "default|off|low|medium|high", "tested": "2026-12-01", "model": "<model tested>",
     "off": {...extra body...} | None, "off_variant": "thinking_disabled", "off_suffix": "",
     "effort": {"low": {...}, "medium": {...}, "high": {...}} | None, "effort_variant": "...",
     "baseline": {"reasoning_tokens": n, "completion_tokens": n}}

``request_options`` turns that (plus a manual ``request_extra``) into the extra request body.
A test made for another model than the provider's current one is ignored (mode = default).
"""
from __future__ import annotations

import datetime
import json
import time
from dataclasses import dataclass, field
from typing import Callable

from . import llm as _llm
from .llm import AuthError, BadRequest, OpenAICompatible, ProviderError

MODES = ("default", "off", "low", "medium", "high")
LEVELS = ("low", "medium", "high")
CLAUDE_OFF_NOTE = "Claude: thinking cannot be switched off on current models; using effort low."
CLAUDE_NO_TEST_MSG = "Not needed for the Claude API – choose the effort directly"
PROBE_SOURCE = "The colonist waved at the trader and smiled."
PROBE_SYSTEM = ("Translate the text into {language}. Input: ID<TAB>text. "
                "Reply ONLY with ID<TAB>translation, no other words.")
PROBE_TIMEOUT = 180
# rough size of one probe request, for the cost estimate (reasoning models may think a lot even here)
PROBE_PROMPT_TOKENS = 70
PROBE_COMPLETION_TOKENS = 600


@dataclass(frozen=True, eq=False)
class Variant:
    """One way to ask for less (or no) reasoning. ``kind``: "off" (switch), "reduce" (low effort)
    or "hide" (only hides the reasoning text; never chosen as "off")."""
    name: str
    label: str
    extra: dict = field(default_factory=dict)
    suffix: str = ""
    kind: str = "off"


VARIANTS: tuple[Variant, ...] = (
    Variant("openrouter_enabled_false", "reasoning.enabled = false", {"reasoning": {"enabled": False}}),
    Variant("openrouter_effort_none", "reasoning.effort = none", {"reasoning": {"effort": "none"}}),
    Variant("openrouter_max_tokens_0", "reasoning.max_tokens = 0", {"reasoning": {"max_tokens": 0}}),
    Variant("openai_effort_none", "reasoning_effort = none", {"reasoning_effort": "none"}),
    Variant("openai_effort_minimal", "reasoning_effort = minimal", {"reasoning_effort": "minimal"}, kind="reduce"),
    Variant("openai_effort_low", "reasoning_effort = low", {"reasoning_effort": "low"}, kind="reduce"),
    Variant("openrouter_effort_low", "reasoning.effort = low", {"reasoning": {"effort": "low"}}, kind="reduce"),
    Variant("thinking_disabled", "thinking.type = disabled", {"thinking": {"type": "disabled"}}),
    Variant("enable_thinking_false", "chat_template_kwargs.enable_thinking = false",
            {"chat_template_kwargs": {"enable_thinking": False}}),
    Variant("no_think_suffix", 'prompt suffix "/no_think"', {}, "/no_think"),
    # OpenRouter: same as reasoning.exclude (the model still reasons and bills for it)
    Variant("include_reasoning_false", "include_reasoning = false (hides only)", {"include_reasoning": False},
            kind="hide"),
    Variant("openrouter_exclude", "reasoning.exclude = true (hides only)", {"reasoning": {"exclude": True}},
            kind="hide"),
)

THINKING_BUDGET = {"low": 1024, "medium": 4096, "high": 16384}
EFFORT_FAMILIES: tuple[tuple[str, str, dict], ...] = (
    ("openrouter_effort", "reasoning.effort", {lv: {"reasoning": {"effort": lv}} for lv in LEVELS}),
    ("openai_effort", "reasoning_effort", {lv: {"reasoning_effort": lv} for lv in LEVELS}),
    ("thinking_budget", "thinking.budget_tokens",
     {lv: {"thinking": {"type": "enabled", "budget_tokens": n}} for lv, n in THINKING_BUDGET.items()}),
)


@dataclass
class VariantResult:
    name: str
    label: str
    status: str = "ok"                 # ok | http_error | unsupported | skipped
    reasoning_tokens: int = 0
    completion_tokens: int = 0
    prompt_tokens: int = 0
    seconds: float = 0.0
    output: str = ""
    output_ok: bool = False
    error: str = ""
    level: str = ""                    # effort probes: low/medium/high
    kind: str = "off"
    cached: bool = False               # copy of an identical request made before (not sent again)

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.output_ok


@dataclass
class ProbeResult:
    model: str
    baseline: VariantResult
    results: list[VariantResult] = field(default_factory=list)       # off/reduce/hide variants
    effort_results: list[VariantResult] = field(default_factory=list)
    off: Variant | None = None
    effort: dict | None = None          # level -> extra body
    effort_variant: str = ""
    tested: str = ""
    notes: list[str] = field(default_factory=list)
    stopped: bool = False

    @property
    def reasoning_detected(self) -> bool:
        return self.baseline.reasoning_tokens > 0

    @property
    def usage(self) -> tuple[int, int]:
        """(prompt, completion) tokens the probe used."""
        rs = [r for r in (self.baseline, *self.results, *self.effort_results) if not r.cached]
        return sum(r.prompt_tokens for r in rs), sum(r.completion_tokens for r in rs)

    def to_config(self, mode: str | None = None) -> dict:
        """The ``providers[name]["reasoning"]`` entry. ``mode`` default: "off" when a working
        off switch was found, else "default"."""
        if mode is None:
            mode = "off" if self.off is not None else "default"
        if mode not in MODES:
            raise ValueError(f"unknown reasoning mode {mode!r}")
        return {"mode": mode, "tested": self.tested, "model": self.model,
                "off": dict(self.off.extra) if self.off is not None else None,
                "off_variant": self.off.name if self.off is not None else "",
                "off_suffix": self.off.suffix if self.off is not None else "",
                "effort": {k: dict(v) for k, v in self.effort.items()} if self.effort else None,
                "effort_variant": self.effort_variant,
                "baseline": {"reasoning_tokens": self.baseline.reasoning_tokens,
                             "completion_tokens": self.baseline.completion_tokens}}

    def summary(self) -> list[str]:
        """Human readable lines (English) for logs and dialogs."""
        def line(r: VariantResult) -> str:
            if r.status != "ok":
                return f"{r.label}: {r.status}" + (f" ({r.error[:80]})" if r.error else "")
            bad = "" if r.output_ok else ", broken output"
            return (f"{r.label}: reasoning {r.reasoning_tokens}, completion {r.completion_tokens}, "
                    f"{r.seconds:.1f}s{bad}")
        out = ["baseline (no switch): " + line(self.baseline).split(": ", 1)[1]]
        out += [line(r) for r in self.results]
        out += [f"{r.label} [{r.level}]: " + line(r).split(": ", 1)[1] for r in self.effort_results]
        out.append(f"best 'off' switch: {self.off.label}" if self.off else "no working 'off' switch found")
        out.append(f"effort levels via {self.effort_variant}" if self.effort else "no working effort levels found")
        return out + list(self.notes)


@dataclass
class ProbeEstimate:
    requests: int
    prompt_tokens: int
    completion_tokens: int
    usd: float | None


def probe_requests(include_effort: bool = True) -> int:
    """Upper bound of requests a probe sends (baseline + variants + effort levels)."""
    return 1 + len(VARIANTS) + (len(EFFORT_FAMILIES) * len(LEVELS) if include_effort else 0)


def estimate_probe_cost(price=None, include_effort: bool = True) -> ProbeEstimate:
    """Worst-case cost of ``probe``. ``price``: {"in": x, "out": y} USD per 1M tokens, a
    (in, out) tuple, an object with ``price_in``/``price_out`` (ProviderInfo) or None (unknown)."""
    n = probe_requests(include_effort)
    pt, ct = n * PROBE_PROMPT_TOKENS, n * PROBE_COMPLETION_TOKENS
    p_in = p_out = None
    if isinstance(price, dict):
        p_in, p_out = price.get("in"), price.get("out")
    elif isinstance(price, (tuple, list)) and len(price) == 2:
        p_in, p_out = price
    elif price is not None:
        p_in, p_out = getattr(price, "price_in", None), getattr(price, "price_out", None)
    usd = None if p_in is None or p_out is None else (pt * float(p_in) + ct * float(p_out)) / 1_000_000
    return ProbeEstimate(n, pt, ct, usd)


def _clean_output(answer: str) -> str:
    for line in (answer or "").splitlines():
        line = line.strip("` ").strip()
        if not line:
            continue
        if "\t" in line:
            head, _, rest = line.partition("\t")
            if head.strip() == "0":
                return rest.strip()
        return line
    return ""


def _output_ok(output: str) -> bool:
    from .translator import check_line                      # avoid an import cycle at module load
    o = output.strip()
    return bool(o) and o != PROBE_SOURCE and check_line(PROBE_SOURCE, o) is None and "<think" not in o.lower()


def _run(provider: OpenAICompatible, model: str, language: str, name: str, label: str, extra: dict,
         suffix: str = "", timeout: int = PROBE_TIMEOUT) -> VariantResult:
    client = provider.clone(
        extra_body={**provider.extra_body, **extra},
        prompt_suffix=suffix or provider.prompt_suffix,
        timeout=min(provider.timeout, timeout),
    )
    r = VariantResult(name, label)
    t0 = time.monotonic()
    try:
        answer, usage = client.chat(model, PROBE_SYSTEM.format(language=language), "0\t" + PROBE_SOURCE)
    except AuthError:
        raise
    except BadRequest as e:
        r.status, r.error = "unsupported", str(e)
    except ProviderError as e:
        r.status, r.error = "http_error", str(e)
    else:
        r.output = _clean_output(answer)[:300]
        r.output_ok = _output_ok(r.output)
        r.prompt_tokens, r.completion_tokens = usage.prompt_tokens, usage.completion_tokens
        r.reasoning_tokens = usage.reasoning_tokens
    r.seconds = round(time.monotonic() - t0, 2)
    return r


def _clearly_lower(r: VariantResult, base: VariantResult) -> bool:
    """``r`` used clearly less reasoning than the baseline."""
    if base.reasoning_tokens > 0:
        if r.reasoning_tokens == 0:
            # a switch that only hides the reasoning still bills for it: when the completion count
            # includes the reasoning (the usual way), it has to drop by a good part of it too
            if base.completion_tokens >= base.reasoning_tokens:
                return r.completion_tokens <= base.completion_tokens - 0.5 * base.reasoning_tokens
            return True
        return r.reasoning_tokens <= 0.5 * base.reasoning_tokens and \
            r.completion_tokens <= 0.7 * base.completion_tokens
    # reasoning not reported: only a big drop of completion tokens counts
    return base.completion_tokens >= 40 and r.completion_tokens <= 0.5 * base.completion_tokens


def choose_off(base: VariantResult, results: list[VariantResult]) -> Variant | None:
    """Best "off" variant: working output and reasoning 0 (or clearly less than the baseline);
    real switches beat "low effort", then fewer completion tokens, then the listed order."""
    if base.status != "ok":
        return None
    by_name = {v.name: v for v in VARIANTS}
    good = [(i, r) for i, r in enumerate(results)
            if r.ok and r.kind != "hide" and r.name in by_name and _clearly_lower(r, base)]
    if not good:
        return None
    good.sort(key=lambda x: (x[1].reasoning_tokens > 0, x[1].kind != "off", x[1].completion_tokens, x[0]))
    return by_name[good[0][1].name]


# which effort family an "off" switch belongs to: if the server honours e.g. reasoning_effort=none,
# it honours reasoning_effort=low/medium/high as well
OFF_FAMILY = {"openai_effort_none": "openai_effort", "openai_effort_minimal": "openai_effort",
              "openai_effort_low": "openai_effort", "openrouter_effort_none": "openrouter_effort",
              "openrouter_effort_low": "openrouter_effort"}
# (thinking.type=disabled working says nothing about thinking budgets – no family link there)


def _effort_works(rs: dict[str, VariantResult], fam: str = "", base: VariantResult | None = None,
                  off: Variant | None = None) -> bool:
    """True if this effort family visibly changes the reasoning. One tiny test sentence gives only
    small differences between low and high, so three kinds of evidence count:
    1. high clearly above low (an ignored switch cannot pass this by chance);
    2. the working "off" switch belongs to the same family (the server honours the parameter);
    3. low clearly below the request without any switch, and high not below low."""
    if set(rs) != set(LEVELS) or not all(r.ok for r in rs.values()):
        return False
    lo, hi = rs["low"], rs["high"]
    if hi.reasoning_tokens or lo.reasoning_tokens:
        if hi.reasoning_tokens >= max(1.5 * lo.reasoning_tokens, lo.reasoning_tokens + 64):
            return True
    elif hi.completion_tokens >= max(1.5 * lo.completion_tokens, lo.completion_tokens + 64):
        return True
    if off is not None and OFF_FAMILY.get(off.name) == fam:
        # same parameter as the working off switch – unless "low" reasons as much as no switch at all
        return base is None or base.status != "ok" or lo.reasoning_tokens <= 1.1 * base.reasoning_tokens
    if base is not None and base.status == "ok" and base.reasoning_tokens >= 32:
        return lo.reasoning_tokens <= 0.7 * base.reasoning_tokens and hi.reasoning_tokens >= lo.reasoning_tokens
    return False


def probe(provider: OpenAICompatible, model: str, *, language: str = "German", include_effort: bool = True,
          log: Callable[[str], None] = lambda _: None, should_stop: Callable[[], bool] = lambda: False,
          today: str | None = None) -> ProbeResult:
    """Try every reasoning switch with one tiny request each. ``provider`` gives URL/key and the
    base extra body (pass one without reasoning switches). Raises AuthError (wrong key);
    other errors are recorded per variant. Costs about ``estimate_probe_cost()``."""
    if not model:
        raise ValueError("model is empty")
    log(f"reasoning test for {model}: baseline")
    base = _run(provider, model, language, "baseline", "baseline (no switch)", {})
    res = ProbeResult(model, base, tested=today or datetime.date.today().isoformat())
    if base.status != "ok":
        res.notes.append(f"the request without any switch failed ({base.status}): {base.error[:120]}")
    cache: dict[str, VariantResult] = {}
    for v in VARIANTS:
        if should_stop():
            res.stopped = True
            break
        log(f"  {v.label}")
        r = _run(provider, model, language, v.name, v.label, v.extra, v.suffix)
        r.kind = v.kind
        res.results.append(r)
        if not v.suffix:
            cache[json.dumps(v.extra, sort_keys=True)] = r
    res.off = choose_off(base, res.results)
    if base.status == "ok" and not res.reasoning_detected and res.off is None:
        res.notes.append("the model reported no reasoning tokens: it probably does not reason "
                         "(or the server does not report it)")
    if include_effort and not res.stopped:
        for fam, label, extras in EFFORT_FAMILIES:
            rs: dict[str, VariantResult] = {}
            for lv in LEVELS:
                if should_stop():
                    res.stopped = True
                    break
                key = json.dumps(extras[lv], sort_keys=True)
                if key in cache:
                    r = VariantResult(**{**cache[key].__dict__, "name": fam, "label": label, "level": lv,
                                         "cached": True})
                else:
                    log(f"  {label} = {lv}")
                    r = _run(provider, model, language, fam, label, extras[lv])
                    r.level = lv
                    cache[key] = r
                rs[lv] = r
                res.effort_results.append(r)
                if r.status != "ok":
                    break                       # unsupported/error: the other levels will not work either
            if res.stopped:
                break
            if res.effort is None and _effort_works(rs, fam, base, res.off):
                res.effort, res.effort_variant = {lv: dict(extras[lv]) for lv in LEVELS}, fam
    return res


# ------------------------------------------------------------------ config side
def request_options(pcfg: dict, override: str | None = None) -> tuple[dict, str, str, str]:
    """Provider config -> (extra body, prompt suffix, note, effective mode). The reasoning switch
    from a stored test is applied first, a manual ``request_extra`` on top. ``note`` explains
    why a chosen mode is not applied (test made for another model, no working switch)."""
    pcfg = pcfg or {}
    extra: dict = {}
    suffix, note, mode = "", "", "default"
    r = pcfg.get("reasoning")
    if _llm.provider_api(pcfg) == "anthropic":
        wanted = r.get("mode", "default") if isinstance(r, dict) else "default"
        if override is not None:
            wanted = override
        if wanted not in MODES:
            wanted = "default"
        if wanted in LEVELS:
            extra, mode = {"output_config": {"effort": wanted}}, wanted
        elif wanted == "off":
            extra, mode, note = {"output_config": {"effort": "low"}}, "low", CLAUDE_OFF_NOTE
        manual = pcfg.get("request_extra")
        if isinstance(manual, dict):
            clash = _overrides(extra, manual)
            extra = deep_merge(extra, manual)
            if clash and mode != "default":
                note = (f"The manual request_extra changes {', '.join(clash)} of the reasoning switch; "
                        f"reasoning '{mode}' may not be applied as configured.")
        return extra, suffix, note, mode
    has_test = isinstance(r, dict) and any(k in r for k in ("tested", "model", "off", "off_suffix", "effort"))
    wanted = r.get("mode", "default") if isinstance(r, dict) else "default"
    if override is not None:                      # per-run override (e.g. raise the effort for a re-translation)
        wanted = override
        if not isinstance(r, dict):
            r = {}
    if wanted not in MODES:
        wanted = "default"
    if wanted != "default":
        model = pcfg.get("model", "")
        if not has_test:
            note = f"Reasoning setting '{wanted}' ignored: no reasoning test has been run for this provider yet."
        elif r.get("model") != model:
            note = (f"Reasoning setting '{wanted}' ignored: it was tested with model {r.get('model') or '?'}, "
                    f"the provider now uses {model or '(none)'}. Run the reasoning test again.")
        elif wanted == "off":
            if isinstance(r.get("off"), dict) or r.get("off_suffix"):
                extra, suffix, mode = dict(r.get("off") or {}), r.get("off_suffix") or "", "off"
            else:
                note = "Reasoning 'off' ignored: the test found no working switch for this model."
        else:
            eff = r.get("effort") if isinstance(r.get("effort"), dict) else {}
            if isinstance(eff.get(wanted), dict):
                extra, mode = dict(eff[wanted]), wanted
            else:
                note = f"Reasoning '{wanted}' ignored: the test found no working effort setting for this model."
    manual = pcfg.get("request_extra")
    if isinstance(manual, dict):
        clash = _overrides(extra, manual)
        extra = deep_merge(extra, manual)
        if clash and mode != "default":
            note = (f"The manual request_extra changes {', '.join(clash)} of the reasoning switch; "
                    f"reasoning '{mode}' may not be applied as tested.")
    return extra, suffix, note, mode


def deep_merge(base: dict, over: dict) -> dict:
    """``over`` on top of ``base``; nested dicts are merged key by key (new dict, inputs unchanged)."""
    out = dict(base)
    for k, v in over.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _overrides(base: dict, over: dict, prefix: str = "") -> list[str]:
    """Dotted keys whose value in ``base`` is replaced by a different one from ``over``."""
    out = []
    for k, v in over.items():
        if k not in base:
            continue
        if isinstance(v, dict) and isinstance(base[k], dict):
            out += _overrides(base[k], v, f"{prefix}{k}.")
        elif base[k] != v:
            out.append(f"{prefix}{k}")
    return out


@dataclass
class ReasoningState:
    mode: str                 # stored choice
    effective: str            # what is applied now
    tested: str               # date of the test ("" = never tested)
    model: str                # model tested
    stale: bool               # test belongs to another model than the provider's current one
    modes: list               # modes that can be chosen (default always, off/low/medium/high if tested ok)
    note: str
    off_variant: str = ""
    effort_variant: str = ""


def state(pcfg: dict) -> ReasoningState:
    pcfg = pcfg or {}
    r = pcfg.get("reasoning") if isinstance(pcfg.get("reasoning"), dict) else {}
    _, _, note, effective = request_options({k: v for k, v in pcfg.items() if k != "request_extra"})
    if _llm.provider_api(pcfg) == "anthropic":
        chosen = r.get("mode", "default") if r else "default"
        if chosen not in MODES:
            chosen = "default"
        return ReasoningState(chosen, effective, "", "", False, list(MODES), note, "", "output_config.effort")
    stale = bool(r) and r.get("model") != pcfg.get("model", "")
    modes = ["default"]
    if r and not stale:
        if isinstance(r.get("off"), dict) or r.get("off_suffix"):
            modes.append("off")
        eff = r.get("effort") if isinstance(r.get("effort"), dict) else {}
        modes += [lv for lv in LEVELS if isinstance(eff.get(lv), dict)]
    if stale and not note:
        note = (f"The reasoning test was made with model {r.get('model') or '?'}; the provider now uses "
                f"{pcfg.get('model') or '(none)'}. Run the test again.")
    return ReasoningState(r.get("mode", "default") if r else "default", effective, r.get("tested", "") if r else "",
                          r.get("model", "") if r else "", stale, modes, note,
                          r.get("off_variant", "") if r else "", r.get("effort_variant", "") if r else "")


def set_mode(provider_cfg: dict, mode: str) -> None:
    """Change the chosen mode inside a (raw) provider config dict; keeps the test results."""
    if mode not in MODES:
        raise ValueError(f"unknown reasoning mode {mode!r}")
    r = provider_cfg.get("reasoning")
    if _llm.provider_api(provider_cfg) == "anthropic":
        if not isinstance(r, dict):
            if mode != "default":
                provider_cfg["reasoning"] = {"mode": mode}
            return
        r["mode"] = mode
        return
    if not isinstance(r, dict):
        if mode != "default":
            raise ValueError("run the reasoning test first")
        return
    r["mode"] = mode
