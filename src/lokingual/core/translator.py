"""Batch translation with refusal detection and a fallback model chain."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from . import masking, refusal
from .llm import AuthError, BadRequest, OpenAICompatible, ProviderError, Usage
from .memory import FAILED, REFUSED, TRANSLATED, TranslationMemory

PROMPT = ("Translate texts from game mods ({audience}) into {language}. "
          "Input: one line per text, ID<TAB>text. Reply ONLY with the same lines as ID<TAB>translation, "
          "no other words. Keep everything inside [] and {{}} and every \\n exactly. "
          "Keep lowercase starts lowercase.")
_LINE = re.compile(r"^\s*([0-9a-z]+)\s*(?:\t|\s\|\s|:\s|\s{2,})(.*)$")


def estimate_tokens(text: str) -> int:
    return int(len(text) / 3.5) + 1


@dataclass
class Batch:
    items: list[tuple[str, str, str, dict]]          # (id, source, masked, inverse)

    def payload(self) -> str:
        return "\n".join(f"{i}\t{m}" for i, _, m, _ in self.items)


@dataclass
class RunStats:
    ok: int = 0
    refused: int = 0
    failed: int = 0
    batches: int = 0
    usage: Usage = field(default_factory=Usage)
    by_model: dict = field(default_factory=dict)
    budget_reached: bool = False


def make_batches(texts: list[str], token_budget: int) -> list[Batch]:
    out, cur, n = [], [], 0
    for idx, text in enumerate(texts):
        masked, inv = masking.mask(text)
        masked = masking.to_line(masked)
        t = estimate_tokens(masked) + 3
        if cur and n + t > token_budget:
            out.append(Batch(cur))
            cur, n = [], 0
        cur.append((format(idx, "x"), text, masked, inv))
        n += t
    if cur:
        out.append(Batch(cur))
    return out


def apply_response(batch: Batch, response: str, memory: TranslationMemory, model: str) -> tuple[int, int, int]:
    """Parse an answer into the memory. Returns (ok, refused, failed)."""
    expected = {i: (src, inv) for i, src, _, inv in batch.items}
    parsed: dict[str, str] = {}
    for line in response.splitlines():
        m = _LINE.match(line.strip("` "))
        if m and m.group(1) in expected and m.group(1) not in parsed:
            parsed[m.group(1)] = m.group(2).strip()
    if refusal.batch_refused(response, len(parsed), len(expected)):
        for src, _ in expected.values():
            memory.set(src, response[:300], REFUSED, model)
        return 0, len(expected), 0
    ok = ref = bad = 0
    for i, (src, inv) in expected.items():
        if i not in parsed:
            memory.set(src, None, FAILED, model)
            bad += 1
            continue
        dst = masking.from_line(masking.unmask(parsed[i], inv), src)
        problem = refusal.line_problem(src, dst)
        if problem is None and not masking.placeholders_ok(src, dst):
            problem = FAILED
        if problem == "refused":
            memory.set(src, dst, REFUSED, model)
            ref += 1
        elif problem:
            memory.set(src, dst, FAILED, model)
            bad += 1
        else:
            memory.set(src, dst, TRANSLATED, model)
            ok += 1
    return ok, ref, bad


def translate(units, memory: TranslationMemory, provider: OpenAICompatible, models: list[str], *,
              language: str, audience: str = "adult game", token_budget: int = 2000,
              max_batches: int | None = None, log: Callable[[str], None] = print,
              should_stop: Callable[[], bool] = lambda: False, max_tokens: int | None = None,
              on_batch: Callable[[RunStats, int, int, str], None] | None = None) -> RunStats:
    """Translate all pending texts. Each model in ``models`` gets the texts the
    previous ones refused (fallback chain).

    ``max_tokens`` stops the run once prompt+completion tokens reach the limit
    (budget). ``on_batch(stats, batch_no, batch_count, model)`` is called after
    every batch for progress displays."""
    system = PROMPT.format(language=language, audience=audience)
    stats = RunStats()
    units = list(units)
    for model in models:
        texts = memory.pending(units, model)
        if not texts:
            continue
        batches = make_batches(texts, token_budget)
        if max_batches is not None:
            batches = batches[:max(0, max_batches - stats.batches)]
        log(f"[{model}] {len(texts)} texts in {len(batches)} batches")
        for n, b in enumerate(batches, 1):
            if should_stop():
                log("stopped")
                memory.save()
                return stats
            if max_tokens and stats.usage.prompt_tokens + stats.usage.completion_tokens >= max_tokens:
                log(f"token budget of {max_tokens} reached – stopped")
                stats.budget_reached = True
                memory.save()
                return stats
            try:
                answer, usage = provider.chat(model, system, b.payload())
            except (AuthError, BadRequest):
                memory.save()
                raise
            except ProviderError as e:
                log(f"  batch {n}: {e} – skipped, will be retried next run")
                continue
            ok, ref, bad = apply_response(b, answer, memory, model)
            memory.save()
            stats.ok, stats.refused, stats.failed = stats.ok + ok, stats.refused + ref, stats.failed + bad
            stats.batches += 1
            stats.usage.prompt_tokens += usage.prompt_tokens
            stats.usage.completion_tokens += usage.completion_tokens
            m = stats.by_model.setdefault(model, [0, 0])
            m[0] += usage.prompt_tokens
            m[1] += usage.completion_tokens
            log(f"  batch {n}/{len(batches)}: {ok} ok, {ref} refused, {bad} failed "
                f"(tokens {usage.prompt_tokens}+{usage.completion_tokens})")
            if on_batch:
                on_batch(stats, n, len(batches), model)
        if max_batches is not None and stats.batches >= max_batches:
            break
    return stats
