"""Batch translation with refusal detection.

``translate`` can still run a chain of models (each gets what the previous refused); the GUI
and CLI always pass exactly one model (one provider = one model, no automatic fallback)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from . import masking, refusal
from .length import is_too_long
from .llm import AuthError, BadRequest, ContentBlocked, OpenAICompatible, ProviderError, Usage
from .memory import BLOCKED_PREFIX, FAILED, REFUSED, TRANSLATED, Selection, TranslationMemory
from .rules import RuleIndex

PROMPT = ("Translate texts from game mods ({audience}) into {language}. "
          "Input: one line per text, ID<TAB>text. Reply ONLY with the same lines as ID<TAB>translation, "
          "no other words. Keep everything inside [] and {{}}, every \\n and every <br> exactly. "
          "Keep lowercase starts lowercase. Lines starting with # are context only "
          "(translations of [terms] used in the texts, similar texts translated before): use them for "
          "consistent wording, never output them.")
PROMPT_LIMITS = ("Translate texts from game mods ({audience}) into {language}. "
                 "Input: one line per text, ID<TAB>MAX<TAB>text. MAX is the maximum number of characters "
                 "the translation may have: keep it within MAX (use shorter wording or common abbreviations "
                 "if needed, but never drop placeholders, [] or {{}} parts, \\n or <br>). "
                 "Reply ONLY with lines ID<TAB>translation (do not repeat MAX), no other words. "
                 "Keep everything inside [] and {{}}, every \\n and every <br> exactly. "
                 "Keep lowercase starts lowercase. Lines starting with # are context only "
                 "(translations of [terms] used in the texts, similar texts translated before): use them for "
                 "consistent wording, never output them.")
CONTEXT_HEAD = "# Terms already translated (context only, do not output this line): "
SIMILAR_HEAD = "# Similar translated (context only, do not output this line): "
CONTEXT_CHARS = 600            # budget of all context lines of a batch (terms first, then similar texts)
MAX_SIMILAR = 2                # similar translated texts per batch
_STRICT_LINE = re.compile(r"^\s*([0-9a-fA-F]+)\s*\t(.*)$")
_LINE = re.compile(r"^\s*([0-9a-fA-F]+)\s*(?:\t|\s\|\s|:\s|\s{2,})(.*)$")


def estimate_tokens(text: str) -> int:
    return int(len(text) / 3.5) + 1


def similar_line(sources: list[str], similar, used: int = 0, target: str = "") -> str:
    """'# Similar translated …: EN: x => DE: y; …' with up to MAX_SIMILAR of the best similar
    translated texts of ``sources`` (``similar(source) -> Match | None``), within what is left of
    CONTEXT_CHARS after ``used`` characters of other context ("" when nothing fits)."""
    if similar is None:
        return ""
    found = {}
    for src in sources:
        m = similar(src)
        if m is not None and m.source not in found and m.source != src:
            found[m.source] = m
    budget = CONTEXT_CHARS - used - len(SIMILAR_HEAD)
    parts = []
    for m in sorted(found.values(), key=lambda m: -m.score):
        part = f"EN: {masking.to_line(m.source)} => {target or 'translation'}: {masking.to_line(m.translation)}"
        if len(part) + 2 > budget:
            continue
        parts.append(part)
        budget -= len(part) + 2
        if len(parts) >= MAX_SIMILAR:
            break
    return SIMILAR_HEAD + "; ".join(parts) if parts else ""


def batch_payload(batch: "Batch", rules, memory, similar=None, target: str = "") -> str:
    """The user message of a batch with its context lines (terms, similar translated texts)."""
    ctx = rules.context(batch.sources, memory) if rules is not None else ""
    used = len(CONTEXT_HEAD) + len(ctx) if ctx else 0
    return batch.payload(ctx, similar_line(batch.sources, similar, used, target))


def _split_blocked(batch: "Batch", error: Exception, provider, model: str, system: str, rules, memory,
                   provider_name: str, include_reviewed: bool, outcomes: dict, log,
                   similar=None, target: str = "",
                   should_stop: Callable[[], bool] = lambda: False,
                   too_long: set | None = None) -> tuple[int, int, int, Usage]:
    """A content filter blocked the whole batch, usually because of one or a few texts. Halve
    it until the blocked texts stand alone: those become REFUSED (a refusal by this model),
    the others are translated normally."""
    ok = ref = bad = 0
    total = Usage()
    stack = [batch.items]
    stopped = False
    while stack:
        items = stack.pop()
        if len(items) == 1:
            src = items[0][1]
            memory.set(src, f"{BLOCKED_PREFIX} {error}", REFUSED, model, provider_name,
                       overwrite_reviewed=include_reviewed)
            outcomes[src] = REFUSED
            ref += 1
            continue
        if stopped:
            continue
        half = len(items) // 2
        for part in (items[:half], items[half:]):
            if should_stop():
                stopped = True
                break
            sub_limits = {i: batch.limits[i] for i, *_ in part if i in batch.limits} if batch.limits else None
            sub = Batch(part, sub_limits or None)
            try:
                answer, usage = provider.chat(model, system, batch_payload(sub, rules, memory, similar, target))
            except ContentBlocked as e:
                error = e
                stack.append(part)
                continue
            except (AuthError, BadRequest):
                raise
            except ProviderError as e:
                log(f"    part of the batch failed: {e} – skipped, will be retried next run")
                continue
            o, r, b = apply_response(sub, answer, memory, model, provider_name, include_reviewed, outcomes,
                                     too_long=too_long)
            ok, ref, bad = ok + o, ref + r, bad + b
            total.prompt_tokens += usage.prompt_tokens
            total.completion_tokens += usage.completion_tokens
            total.reasoning_tokens += usage.reasoning_tokens
            total.cache_read_tokens += usage.cache_read_tokens
            total.cache_write_tokens += usage.cache_write_tokens
    log(f"    → {ref} text{'s' if ref != 1 else ''} blocked, {ok} translated, {bad} failed")
    return ok, ref, bad, total


@dataclass
class Batch:
    items: list[tuple[str, str, str, dict]]          # (id, source, masked, inverse)
    limits: dict[str, int] | None = None             # id -> max chars

    def payload(self, context: str = "", similar: str = "") -> str:
        """The user message: optional context lines (terms, then similar translated texts; not
        items), then ID<TAB>text (or ID<TAB>MAX<TAB>text) lines."""
        lines = [f"{CONTEXT_HEAD}{masking.to_line(context)}"] if context else []
        if similar:
            lines.append(masking.to_line(similar))
        limits = self.limits
        if limits:
            lines += [f"{i}\t{limits[i]}\t{m}" if i in limits else f"{i}\t{m}" for i, _, m, _ in self.items]
        else:
            lines += [f"{i}\t{m}" for i, _, m, _ in self.items]
        return "\n".join(lines)

    @property
    def sources(self) -> list[str]:
        return [s for _, s, _, _ in self.items]


@dataclass
class RunStats:
    ok: int = 0
    refused: int = 0
    failed: int = 0
    batches: int = 0
    usage: Usage = field(default_factory=Usage)
    by_model: dict = field(default_factory=dict)
    budget_reached: bool = False
    refused_texts: list = field(default_factory=list)   # unique source texts refused in this run
    failed_texts: list = field(default_factory=list)    # unique source texts that failed in this run
    provider: str = ""
    too_long: int = 0
    too_long_texts: list = field(default_factory=list)  # unique source texts exceeding their length limit


def check_line(source: str, translation: str) -> str | None:
    """None if ``translation`` is acceptable for ``source``, else "refused" or "failed"."""
    problem = refusal.line_problem(source, translation)
    if problem is None and not masking.placeholders_ok(source, translation):
        problem = FAILED
    return problem


def _valid_limit(value: int | None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def plan_batches(texts: list[str], token_budget: int, rules: RuleIndex | None = None,
                 memory: TranslationMemory | None = None,
                 max_chars: Callable[[str], int | None] | None = None) -> list[Batch]:
    """Batches of a run. With ``rules`` the texts are ordered so that grammar building blocks
    come first and texts using still untranslated building blocks of the same run come in later
    batches (never in the same batch as those blocks)."""
    if not rules or memory is None:
        return make_batches(texts, token_budget, max_chars)
    out: list[Batch] = []
    for level in rules.plan(texts, memory):
        out += make_batches(level, token_budget, max_chars)
    return out


def text_cost(text: str) -> int:
    """Tokens a text takes in a batch (its masked line + ID); what make_batches packs by."""
    return estimate_tokens(masking.to_line(masking.mask(text)[0])) + 3


def count_batches(texts: list[str], token_budget: int, rules: RuleIndex | None = None,
                  memory: TranslationMemory | None = None, cost=text_cost,
                  max_chars: Callable[[str], int | None] | None = None) -> int:
    """len(plan_batches(texts, token_budget, rules, memory, max_chars)) without building the batches;
    ``cost(text)`` may be a cached text_cost."""
    levels = rules.plan(texts, memory) if rules and memory is not None else [texts]
    total = 0
    for level in levels:
        n, cur = 0, False
        for text in level:
            t = cost(text)
            if max_chars is not None and _valid_limit(max_chars(text)) is not None:
                t += 2
            if cur and n + t > token_budget:
                total += 1
                n = 0
            cur = True
            n += t
        total += cur
    return total


def make_batches(texts: list[str], token_budget: int,
                 max_chars: Callable[[str], int | None] | None = None) -> list[Batch]:
    out, cur, limits, n = [], [], {}, 0
    for text in texts:
        masked, inv = masking.mask(text)
        masked = masking.to_line(masked)
        lim = _valid_limit(max_chars(text)) if max_chars is not None else None
        t = estimate_tokens(masked) + (5 if lim is not None else 3)
        if cur and n + t > token_budget:
            out.append(Batch(cur, limits or None))
            cur, limits, n = [], {}, 0
        item_id = format(len(cur), "x")
        cur.append((item_id, text, masked, inv))
        if lim is not None:
            limits[item_id] = lim
        n += t
    if cur:
        out.append(Batch(cur, limits or None))
    return out


def _strip_echoed_max(raw: str, limit: int) -> str:
    m = re.match(rf"^\s*{limit}\t(.*)$", raw, re.DOTALL)
    return m.group(1).lstrip() if m else raw


def apply_response(batch: Batch, response: str, memory: TranslationMemory, model: str, provider: str = "",
                   overwrite_reviewed: bool = False, outcomes: dict | None = None,
                   too_long: set | None = None) -> tuple[int, int, int]:
    """Parse an answer into the memory. Returns (ok, refused, failed). ``outcomes`` (if given)
    receives source -> "translated" / "refused" / "failed" for every text of the batch."""
    kw = {"provider": provider, "overwrite_reviewed": overwrite_reviewed}
    outcomes = {} if outcomes is None else outcomes
    expected = {i.lower(): (src, inv) for i, src, _, inv in batch.items}
    limits = {k.lower(): v for k, v in batch.limits.items()} if batch.limits else {}
    parsed: dict[str, str] = {}
    lines = [line.strip("` ") for line in response.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    for pat in (_STRICT_LINE, _LINE):
        if len(parsed) == len(expected):
            break
        for line in lines:
            m = pat.match(line)
            if m:
                k = m.group(1).lower()
                if k in expected and k not in parsed:
                    parsed[k] = m.group(2).strip()
    if refusal.batch_refused(response, len(parsed), len(expected)):
        for src, _ in expected.values():
            memory.set(src, response[:300], REFUSED, model, **kw)
            outcomes[src] = REFUSED
        return 0, len(expected), 0
    ok = ref = bad = 0
    for i, (src, inv) in expected.items():
        if i not in parsed:
            memory.set(src, None, FAILED, model, **kw)
            outcomes[src] = FAILED
            bad += 1
            continue
        raw = parsed[i]
        lim = _valid_limit(limits.get(i))
        if lim is not None:
            raw = _strip_echoed_max(raw, lim)
        dst = masking.from_line(masking.unmask(raw, inv), src)
        problem = check_line(src, dst)
        if problem == "refused":
            memory.set(src, dst, REFUSED, model, **kw)
            outcomes[src] = REFUSED
            ref += 1
        elif problem:
            memory.set(src, dst, FAILED, model, **kw)
            outcomes[src] = FAILED
            bad += 1
        else:
            memory.set(src, dst, TRANSLATED, model, **kw)
            outcomes[src] = TRANSLATED
            if too_long is not None and is_too_long(dst, lim):
                too_long.add(src)
            ok += 1
    return ok, ref, bad


def translate(units, memory: TranslationMemory, provider: OpenAICompatible, models: list[str], *,
              language: str, audience: str = "adult game", token_budget: int = 2000,
              max_batches: int | None = None, log: Callable[[str], None] = print,
              should_stop: Callable[[], bool] = lambda: False, max_tokens: int | None = None,
              on_batch: Callable[[RunStats, int, int, str], None] | None = None,
              selection: Selection | None = None, provider_name: str = "",
              rules: RuleIndex | None = None, similar: Callable | None = None, target: str = "",
              max_chars: Callable[[str], int | None] | None = None) -> RunStats:
    """Translate the texts ``selection`` picks (default: open/failed/stale/refused). With several
    ``models`` each one gets what the previous ones refused (fallback chain; GUI/CLI pass one).
    Results are recorded with ``model`` and ``provider_name``.

    ``max_tokens`` stops the run once prompt+completion tokens reach the limit
    (budget). ``on_batch(stats, batch_no, batch_count, model)`` is called after
    every batch for progress displays (``batch_count`` = batches this run will send).

    ``rules`` (default: built from ``units``) orders grammar building blocks before the
    sentences that use them and adds their current translations as a context line.
    ``similar(source) -> reuse.Match | None`` adds up to MAX_SIMILAR similar translated texts per
    batch as a second context line ("EN: … => ``target``: …")."""
    prompt = PROMPT_LIMITS if max_chars is not None else PROMPT
    system = prompt.format(language=language, audience=audience)
    stats = RunStats(provider=provider_name)
    selection = selection or Selection()
    units = list(units)
    if rules is None:
        rules = RuleIndex(units)
    outcomes: dict[str, str] = {}
    too_long_set: set[str] = set()

    def finish() -> RunStats:
        stats.refused_texts = [s for s, o in outcomes.items() if o == REFUSED]
        stats.failed_texts = [s for s, o in outcomes.items() if o == FAILED]
        stats.too_long_texts = [s for s, o in outcomes.items() if o == TRANSLATED and s in too_long_set]
        stats.too_long = len(stats.too_long_texts)
        return stats

    for i, model in enumerate(models):
        texts = memory.select(units, selection, model)
        if i:                                         # fallback: only what this run refused
            texts = [t for t in texts if outcomes.get(t) == REFUSED]
        if not texts:
            continue
        plan = plan_batches(texts, token_budget, rules, memory, max_chars)
        batches = plan
        if max_batches is not None:
            batches = plan[:max(0, max_batches - stats.batches)]
        log(f"[{model}] {len(texts)} texts in {len(plan)} batches"
            + (f", running {len(batches)} of {len(plan)} batches (limit)" if len(batches) < len(plan) else ""))
        for n, b in enumerate(batches, 1):
            if should_stop():
                log("stopped")
                memory.save()
                return finish()
            if max_tokens and stats.usage.prompt_tokens + stats.usage.completion_tokens >= max_tokens:
                log(f"token budget of {max_tokens} reached – stopped")
                stats.budget_reached = True
                memory.save()
                return finish()
            batch_over: set[str] = set()
            try:
                answer, usage = provider.chat(model, system, batch_payload(b, rules, memory, similar, target))
                ok, ref, bad = apply_response(b, answer, memory, model, provider_name,
                                              selection.include_reviewed, outcomes, too_long=batch_over)
            except (AuthError, BadRequest):
                memory.save()
                raise
            except ContentBlocked as e:
                log(f"  batch {n}/{len(plan)}: blocked by the provider's content policy – "
                    f"splitting it to find the blocked texts")
                try:
                    ok, ref, bad, usage = _split_blocked(b, e, provider, model, system, rules, memory,
                                                         provider_name, selection.include_reviewed, outcomes, log,
                                                         similar, target, should_stop, too_long=batch_over)
                except BaseException:
                    memory.save()
                    raise
            except ProviderError as e:
                log(f"  batch {n}/{len(plan)}: {e} – skipped, will be retried next run")
                if on_batch:                          # progress still moves on (stats unchanged)
                    on_batch(stats, n, len(batches), model)
                continue
            memory.save()
            too_long_set.update(batch_over)
            over = len(batch_over)
            stats.ok, stats.refused, stats.failed = stats.ok + ok, stats.refused + ref, stats.failed + bad
            stats.too_long = len(too_long_set)
            stats.batches += 1
            stats.usage.prompt_tokens += usage.prompt_tokens
            stats.usage.completion_tokens += usage.completion_tokens
            stats.usage.reasoning_tokens += usage.reasoning_tokens
            stats.usage.cache_read_tokens += usage.cache_read_tokens
            stats.usage.cache_write_tokens += usage.cache_write_tokens
            m = stats.by_model.setdefault(model, [0, 0])
            m[0] += usage.prompt_tokens
            m[1] += usage.completion_tokens
            log(f"  batch {n}/{len(plan)}: {ok} ok, {ref} refused, {bad} failed"
                + (f", {over} too long" if over else "")
                + f" (tokens {usage.prompt_tokens}+{usage.completion_tokens}"
                + (f", of which {usage.reasoning_tokens} reasoning" if usage.reasoning_tokens else "")
                + (f", cache read {usage.cache_read_tokens}" if usage.cache_read_tokens > 0 else "") + ")")
            if on_batch:
                on_batch(stats, n, len(batches), model)
        if max_batches is not None and stats.batches >= max_batches:
            break
    return finish()
