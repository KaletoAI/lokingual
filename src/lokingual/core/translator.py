"""Batch translation with refusal detection.

``translate`` can still run a chain of models (each gets what the previous refused); the GUI
and CLI always pass exactly one model (one provider = one model, no automatic fallback)."""
from __future__ import annotations

import math
import re
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from itertools import groupby
from typing import Callable

from . import masking, refusal
from .length import count_chars, is_too_long
from .llm import (AuthError, BadRequest, ContentBlocked, OpenAICompatible, ProviderError, RunStopped, Usage,
                  attach_run)
from .memory import BLOCKED_PREFIX, FAILED, REFUSED, TRANSLATED, Selection, TranslationMemory
from .rules import RuleIndex
from .units import text_hash


_HASH_NOTE = (
    "Lines starting with # are context only "
    "(the glossary – its wording is required –, translations of [terms] used in the texts, "
    "similar texts translated before, "
    "reference translations, the situation a text appears in): use them for "
    "consistent wording and meaning (translate from the original), never output them. "
    "A line '# Before ID <ID>' quotes what is said in the game just before the text with that ID: "
    "translate only the text on the line starting with that ID, never the quoted context."
)
# per-text context line; worded so that models do not take the quote for the text itself
CONTEXT_LINE = "# Before ID {i} (context only, do not translate): «{c}»"
PROMPT = (
    "Translate texts from games and game mods ({audience}) from {source} into {language}. "
    "Input: one line per text, ID<TAB>text. Reply ONLY with the same lines as ID<TAB>translation, "
    "no other words. Copy each ID exactly from the line it belongs to. "
    "Keep everything inside [] and {{}}, every \\n and every <br> exactly. "
    "Keep lowercase starts lowercase. " + _HASH_NOTE
)
PROMPT_LIMITS = (
    "Translate texts from games and game mods ({audience}) from {source} into {language}. "
    "Input: one line per text, ID<TAB>MAX<TAB>text. MAX is the maximum number of characters "
    "the translation may have: keep it within MAX (use shorter wording or common abbreviations "
    "if needed, but never drop placeholders, [] or {{}} parts, \\n or <br>). "
    "Reply ONLY with lines ID<TAB>translation (do not repeat MAX), no other words. "
    "Copy each ID exactly from the line it belongs to. "
    "Keep everything inside [] and {{}}, every \\n and every <br> exactly. "
    "Keep lowercase starts lowercase. " + _HASH_NOTE
)
# batch note for texts of mods that replace their {PAWN_x} tokens with plain string replacement
LITERAL_NOTE = ("# {ids}: the game puts plain words into their {{}} placeholders – keep them, "
                "never write {{X_gender ? a : b}}; a pronoun placeholder always gives the same word, "
                "so where the grammar needs another form use the name placeholder of that person "
                "(e.g. {{X_nameShort}}, {{X_nameShortPossessive}}) or rephrase.")
SPEAKER_HEAD = "# Who says the texts (context only, do not output this line): "
CONTEXT_HEAD = "# Terms already translated (context only, do not output this line): "
SIMILAR_HEAD = "# Similar translated (context only, do not output this line): "
CONTEXT_CHARS = 600            # budget of all context lines of a batch (terms first, then similar texts)
MAX_SIMILAR = 2                # similar translated texts per batch
CONTEXT_MAX_SOURCE = 40        # max source length (chars) that receives per-text context lines
CONTEXT_LINE_MAX = 160         # max chars per context line
MAX_TEXT_CONTEXTS = 2          # max distinct context / reference lines per source text
REFERENCE_LINE_MAX = 200       # max chars per reference line
MAX_FAIL_LOG = 5               # max failure lines appended after the run summary
FAIL_SOURCE_PREVIEW = 60       # max chars of source preview in a failure log line
REASON_NO_LINE = "no translation line in the answer"
REASON_BATCH_REFUSED = "the whole answer was a refusal"
REASON_BLOCKED = "blocked by the provider's content policy"
_ID_LETTERS = "abcdefghijkmnpqrstuvwxyz"
_ID_DIGITS = "23456789"
_ID_SPACE = len(_ID_LETTERS) * len(_ID_DIGITS) * len(_ID_LETTERS)
_ID_PAT = r"[a-km-np-zA-KM-NP-Z][2-9][a-km-np-zA-KM-NP-Z]"
_STRICT_LINE = re.compile(r"^\s*(" + _ID_PAT + r")\s*\t(.*)$")
_LINE = re.compile(r"^\s*(" + _ID_PAT + r")\s*(?:\t|\s\|\s|:\s|\s{2,})(.*)$")
_RATE_LIMIT_RE = re.compile(r"(?i)\b429\b|rate[\s_-]?limit|too many requests")
RATE_LIMIT_HINT = ("Too many parallel requests? Lower 'Parallel requests' or set 'Requests per minute' "
                   "for this provider.")
RATE_LIMIT_HINT_ONE = "Too many requests? Set 'Requests per minute' for this provider."


def estimate_tokens(text: str) -> int:
    return int(len(text) / 3.5) + 1


def similar_line(sources: list[str], similar, used: int = 0, target: str = "",
                 no_switch: bool = False) -> str:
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
        if no_switch and masking.has_gender_switch(m.translation):
            continue                       # would contradict the note of a literal batch
        part = f"EN: {masking.to_line(m.source)} => {target or 'translation'}: {masking.to_line(m.translation)}"
        if len(part) + 2 > budget:
            continue
        parts.append(part)
        budget -= len(part) + 2
        if len(parts) >= MAX_SIMILAR:
            break
    return SIMILAR_HEAD + "; ".join(parts) if parts else ""


def speaker_line(batch: "Batch", glossary, speakers: dict[str, str] | None) -> str:
    """'# Who says the texts …: IDs a, b: Mia (female); …' for the texts of ``batch`` whose speaker
    (``speakers``: source -> name) is a character with a gender in the glossary."""
    if not glossary or not speakers:
        return ""
    by_name: dict[str, list[str]] = {}
    for i, src, _, _ in batch.items:
        name = speakers.get(src)
        if name and glossary.character(name) is not None:
            by_name.setdefault(name, []).append(i)
    parts = []
    for name, ids in by_name.items():
        t = glossary.character(name)
        who = "ID" if len(ids) == 1 else "IDs"
        parts.append(f"{who} {', '.join(ids)}: {masking.to_line(name)} ({GENDER_WORDS[t.gender]})")
    return SPEAKER_HEAD + "; ".join(parts) if parts else ""


GENDER_WORDS = {"m": "male", "f": "female", "n": "neutral"}


def batch_payload(batch: "Batch", rules, memory, similar=None, target: str = "", glossary=None,
                  speakers: dict[str, str] | None = None) -> str:
    """The user message of a batch with its context lines (glossary, speakers, terms, similar
    translated texts)."""
    ctx = rules.context(batch.sources, memory) if rules is not None else ""
    used = len(CONTEXT_HEAD) + len(ctx) if ctx else 0
    gloss = glossary.line(batch.sources) if glossary else ""
    who = speaker_line(batch, glossary, speakers)
    gloss = "\n".join(x for x in (gloss, who) if x)
    return batch.payload(ctx, similar_line(batch.sources, similar, used, target, no_switch=bool(batch.literal)),
                         gloss)


def _split_blocked(batch: "Batch", error: Exception, provider, model: str, system: str, rules, memory,
                   provider_name: str, include_reviewed: bool, outcomes: dict, log,
                   similar=None, target: str = "",
                   should_stop: Callable[[], bool] = lambda: False,
                   too_long: set | None = None, glossary=None,
                   speakers: dict[str, str] | None = None) -> tuple[int, int, int, Usage]:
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
                       overwrite_reviewed=include_reviewed, reason=REASON_BLOCKED)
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
            sub_ctxs = {i: batch.contexts[i] for i, *_ in part if i in batch.contexts} if batch.contexts else None
            sub_refs = {i: batch.references[i] for i, *_ in part if i in batch.references} if batch.references else None
            sub_lit = {i: batch.literal[i] for i, *_ in part if i in batch.literal} if batch.literal else None
            sub = Batch(part, sub_limits or None, sub_ctxs or None, sub_refs or None, literal=sub_lit or None)
            try:
                answer, usage = provider.chat(model, system, batch_payload(sub, rules, memory, similar, target,
                                                                           glossary, speakers))
            except ContentBlocked as e:
                error = e
                stack.append(part)
                continue
            except (AuthError, BadRequest):
                raise
            except RunStopped:
                continue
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
    items: list[tuple[str, str, str, dict]]                      # (id, source, masked, inverse)
    limits: dict[str, int] | None = None                         # id -> max chars
    contexts: dict[str, list[str]] | None = None                 # id -> context lines
    references: dict[str, list[tuple[str, str]]] | None = None   # id -> [(lang, text), ...]
    level: int = 0
    literal: dict[str, str] | None = None                        # id -> allowed extra tokens (literal mods)

    def payload(self, context: str = "", similar: str = "", glossary: str = "") -> str:
        """The user message: optional context lines (glossary, terms, then similar translated
        texts; not items), then ID<TAB>text (or ID<TAB>MAX<TAB>text) lines."""
        lines = [masking.to_line(g) for g in glossary.split("\n")] if glossary else []
        if context:
            lines.append(f"{CONTEXT_HEAD}{masking.to_line(context)}")
        if similar:
            lines.append(masking.to_line(similar))
        if self.literal:
            ids = [i for i, *_ in self.items if i in self.literal]
            lines.append(LITERAL_NOTE.format(ids="All IDs" if len(ids) == len(self.items)
                                             else "IDs " + ", ".join(ids)))
        limits = self.limits
        ctxs = self.contexts
        refs = self.references
        if not ctxs and not refs:
            if limits:
                lines += [f"{i}\t{limits[i]}\t{m}" if i in limits else f"{i}\t{m}" for i, _, m, _ in self.items]
            else:
                lines += [f"{i}\t{m}" for i, _, m, _ in self.items]
            return "\n".join(lines)
        for i, _, m, _ in self.items:
            if ctxs and i in ctxs:
                for c in ctxs[i]:
                    lines.append(CONTEXT_LINE.format(i=i, c=masking.to_line(c)))
            if refs and i in refs:
                for lang, r in refs[i]:
                    lines.append(
                        f"# Reference ({masking.to_line(lang)}, may be inaccurate) for ID {i}: {masking.to_line(r)}"
                    )
            lines.append(f"{i}\t{limits[i]}\t{m}" if limits and i in limits else f"{i}\t{m}")
        return "\n".join(lines)

    @property
    def sources(self) -> list[str]:
        return [s for _, s, _, _ in self.items]


def _source_preview(source: str, max_chars: int = FAIL_SOURCE_PREVIEW) -> str:
    s = " ".join(source.split())
    return s if len(s) <= max_chars else s[:max_chars - 1] + "…"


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
    failures: list[tuple[str, str]] = field(default_factory=list)  # (source, reason) for failed/refused texts

    def failure_lines(self, limit: int = MAX_FAIL_LOG) -> list[str]:
        return [f"  failed: {reason} – {_source_preview(src)}" for src, reason in self.failures[:limit]]


def check_line_reason(source: str, translation: str,
                      literal: str | None = None) -> tuple[str | None, str]:
    """``(None, "")`` if ``translation`` is acceptable for ``source``, else
    ``("refused" | "failed", reason)``. ``literal``: the source belongs to a mod that replaces its
    pawn tokens literally (see :func:`masking.literal_spec`)."""
    problem, reason = refusal.line_problem_reason(source, translation)
    if problem is None and not masking.placeholders_ok(source, translation):
        # placeholders_ok decides (as before); placeholder_problem only words the reason
        return FAILED, masking.placeholder_problem(source, translation) or "placeholders do not match the source"
    if problem is None:
        for o, c in (("{", "}"), ("[", "]")):
            if source.count(o) == source.count(c) and translation.count(o) != translation.count(c):
                return FAILED, f"unpaired {o if translation.count(o) > translation.count(c) else c} in the translation"
    if problem is None and literal is not None:
        why = masking.literal_problem(source, translation, literal)
        if why:
            return FAILED, why
    return problem, reason


REASON_CONTEXT = "much longer than the text – probably its context line was translated"
REASON_SHIFTED = "answer lines shifted – translations stood under the wrong IDs"


def _answers_shifted(ids: list[str], results: dict, literal: dict | None = None) -> bool:
    """The model put translations under the neighbouring IDs (e.g. after translating a context
    line as if it were a text): several lines fail their own source but fit the neighbour's."""
    for step in (1, -1):
        fixed = 0
        for n, i in enumerate(ids):
            j = n + step
            if i not in results or not 0 <= j < len(ids) or ids[j] not in results:
                continue
            src, _, problem, reason = results[i]
            if not problem or problem == "refused" or reason.startswith(masking.LITERAL_REASONS):
                continue
            other = results[ids[j]][1]
            if other.strip() and check_line_reason(src, other, (literal or {}).get(i))[0] is None \
                    and not _context_translated(src, other, []) and _plausible_pair(src, other):
                fixed += 1
        # one line alone can fit a neighbour by chance ({fi} lines); and in texts that share their
        # placeholders a few failing lines fit neighbours too: then the lengths decide whether the
        # answers as a whole fit the neighbours better than their own texts
        if fixed >= 2 and _length_fit(ids, results, step) < _length_fit(ids, results, 0):
            return True
    return False


def _length_fit(ids: list[str], results: dict, step: int) -> float:
    """Mean length mismatch (|log| of the length ratio) between each source and the answer
    ``step`` lines further on (0 = its own answer); inf when no pair exists."""
    diffs = []
    for n, i in enumerate(ids):
        j = n + step
        if i not in results or not 0 <= j < len(ids) or ids[j] not in results:
            continue
        src, out = results[i][0], results[ids[j]][1]
        if out.strip():
            diffs.append(abs(math.log(len(out.strip()) + 3) - math.log(len(src.strip()) + 3)))
    return sum(diffs) / len(diffs) if diffs else math.inf


def _plausible_pair(source: str, translation: str) -> bool:
    n, m = len(source.strip()), len(translation.strip())
    return m <= max(4 * n, n + 30) and n <= max(4 * m, m + 30)


def _context_translated(source: str, translation: str, contexts: list[str]) -> bool:
    """A short text whose "translation" is far longer than the text but about as long as one of
    its context lines: the model translated the context instead (the general length check skips
    sources under 20 chars)."""
    n, m = len(source.strip()), len(translation.strip())
    if m <= max(4 * n, n + 30):
        return False
    for c in contexts:
        # only spoken lines ("Ноэми: Есть догадки?"), not descriptions ("ThoughtDef X, field label")
        if not c.rstrip()[-1:] in ".!?…»\"'":
            continue
        quote = c.split(":", 1)[-1].strip(" «»")
        # the context itself must be a long line (a real line spoken before, not a short label)
        if len(quote) > max(3 * n, n + 25) and 0.5 <= m / len(quote) <= 2.0:
            return True
    return False


def check_line(source: str, translation: str) -> str | None:
    """None if ``translation`` is acceptable for ``source``, else "refused" or "failed"."""
    return check_line_reason(source, translation)[0]


def _valid_limit(value: int | None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _clean_context_lines(lines) -> list[str]:
    if not lines:
        return []
    if isinstance(lines, str):
        lines = [lines]
    out: list[str] = []
    for raw in lines:
        if not isinstance(raw, str):
            continue
        s = raw.strip()[:CONTEXT_LINE_MAX]
        if s and s not in out:
            out.append(s)
            if len(out) >= MAX_TEXT_CONTEXTS:
                break
    return out


def _clean_reference_lines(refs) -> list[tuple[str, str]]:
    if not refs:
        return []
    if isinstance(refs, dict):
        items = refs.items()
    elif isinstance(refs, tuple) and len(refs) == 2 and isinstance(refs[0], str):
        items = [refs]
    else:
        items = refs
    out: list[tuple[str, str]] = []
    for item in items:
        if not (isinstance(item, (tuple, list)) and len(item) == 2):
            continue
        lang, raw = item
        if not (isinstance(lang, str) and isinstance(raw, str)):
            continue
        lang_s = lang.strip()
        txt_s = raw.strip()[:REFERENCE_LINE_MAX]
        if lang_s and txt_s and (lang_s, txt_s) not in out:
            out.append((lang_s, txt_s))
            if len(out) >= MAX_TEXT_CONTEXTS:
                break
    return out


def _hint_cost(ctx_lines: list[str], ref_lines: list[tuple[str, str]]) -> int:
    extra = 0
    for c in ctx_lines:
        extra += estimate_tokens(CONTEXT_LINE.format(i="k7q", c=masking.to_line(c)))
    for lang, r in ref_lines:
        extra += estimate_tokens(
            f"# Reference ({masking.to_line(lang)}, may be inaccurate) for ID k7q: {masking.to_line(r)}"
        )
    return extra


def unit_contexts(units, max_source: int = CONTEXT_MAX_SOURCE) -> dict[str, list[str]]:
    """source -> up to MAX_TEXT_CONTEXTS distinct stripped context lines (<= CONTEXT_LINE_MAX chars)
    from ``unit.extra["context"]`` for translatable units with ``count_chars(source) <= max_source``."""
    out: dict[str, list[str]] = {}
    for u in units:
        if not getattr(u, "translatable", True):
            continue
        src = u.source
        if count_chars(src) > max_source:
            continue
        extra = u.extra if isinstance(u.extra, dict) else None
        raw = extra.get("context") if extra else None
        if not isinstance(raw, str):
            continue
        line = raw.strip()[:CONTEXT_LINE_MAX]
        if not any(ch.isalpha() for ch in line):     # "...", "?!" – costs tokens, tells nothing
            continue
        lst = out.get(src)
        if lst is None:
            out[src] = [line]
        elif len(lst) < MAX_TEXT_CONTEXTS and line not in lst:
            lst.append(line)
    return out


def unit_references(units) -> dict[str, list[tuple[str, str]]]:
    """source -> up to MAX_TEXT_CONTEXTS distinct ``(lang, text)`` pairs (text <= REFERENCE_LINE_MAX
    chars) from ``unit.extra["reference"]`` (no source length restriction)."""
    out: dict[str, list[tuple[str, str]]] = {}
    for u in units:
        if not getattr(u, "translatable", True):
            continue
        extra = u.extra if isinstance(u.extra, dict) else None
        ref = extra.get("reference") if extra else None
        if not isinstance(ref, dict):
            continue
        for lang, raw in ref.items():
            if not (isinstance(lang, str) and isinstance(raw, str)):
                continue
            lang_s = lang.strip()
            txt_s = raw.strip()[:REFERENCE_LINE_MAX]
            if not lang_s or not txt_s:
                continue
            pair = (lang_s, txt_s)
            lst = out.get(u.source)
            if lst is None:
                out[u.source] = [pair]
            elif len(lst) < MAX_TEXT_CONTEXTS and pair not in lst:
                lst.append(pair)
    return out


def unit_literals(units) -> dict[str, str]:
    """source -> allowed extra tokens for texts of mods that replace their pawn tokens literally
    (``unit.extra["literal"]``, set by the plugin)."""
    out: dict[str, str] = {}
    for u in units:
        extra = u.extra if isinstance(u.extra, dict) else None
        spec = extra.get("literal") if extra else None
        if isinstance(spec, str) and getattr(u, "translatable", True):
            # one source in several mods: only tokens every literal mod knows
            out[u.source] = spec if u.source not in out else \
                " ".join(sorted(set(out[u.source].split()) & set(spec.split())))
    return out


def unit_speakers(units) -> dict[str, str]:
    """source -> speaker name (``unit.extra["speaker"]`` or the name of an RPG Maker name window)
    for texts that always have the same speaker."""
    from .characters import speaker_of
    names: dict[str, str] = {}             # source -> its one speaker ("" = none / several)
    for u in units:
        if not getattr(u, "translatable", True):
            continue
        name = speaker_of(u)
        if names.setdefault(u.source, name) != name:
            names[u.source] = ""            # said by several people, or also without a known speaker
    return {src: name for src, name in names.items() if name}


def plan_batches(texts: list[str], token_budget: int, rules: RuleIndex | None = None,
                 memory: TranslationMemory | None = None,
                 max_chars: Callable[[str], int | None] | None = None,
                 contexts: dict[str, list[str]] | None = None,
                 references: dict | None = None,
                 literal: dict[str, str] | None = None) -> list[Batch]:
    """Batches of a run. With ``rules`` the texts are ordered so that grammar building blocks
    come first and texts using still untranslated building blocks of the same run come in later
    batches (never in the same batch as those blocks)."""
    if not rules or memory is None:
        return make_batches(texts, token_budget, max_chars, contexts=contexts, references=references,
                            literal=literal)
    out: list[Batch] = []
    for lv, level in enumerate(rules.plan(texts, memory)):
        for b in make_batches(level, token_budget, max_chars, contexts=contexts, references=references,
                              literal=literal):
            b.level = lv
            out.append(b)
    return out


def text_cost(text: str, contexts: dict[str, list[str]] | None = None,
              references: dict | None = None) -> int:
    """Tokens a text takes in a batch (its masked line + ID, plus any context/reference lines);
    what make_batches packs by."""
    base = estimate_tokens(masking.to_line(masking.mask(text)[0])) + 3
    if not contexts and not references:
        return base
    ctxs = _clean_context_lines(contexts.get(text)) if contexts else []
    refs = _clean_reference_lines(references.get(text)) if references else []
    return base + _hint_cost(ctxs, refs)


def count_batches(texts: list[str], token_budget: int, rules: RuleIndex | None = None,
                  memory: TranslationMemory | None = None, cost=text_cost,
                  max_chars: Callable[[str], int | None] | None = None,
                  contexts: dict[str, list[str]] | None = None,
                  references: dict | None = None) -> int:
    """len(plan_batches(texts, token_budget, rules, memory, max_chars)) without building the batches;
    ``cost(text)`` may be a cached text_cost."""
    levels = rules.plan(texts, memory) if rules and memory is not None else [texts]
    total = 0
    for level in levels:
        n, cur = 0, False
        for text in level:
            t = cost(text)
            if contexts or references:
                ctxs = _clean_context_lines(contexts.get(text)) if contexts else []
                refs = _clean_reference_lines(references.get(text)) if references else []
                t += _hint_cost(ctxs, refs)
            if max_chars is not None and _valid_limit(max_chars(text)) is not None:
                t += 2
            if cur and n + t > token_budget:
                total += 1
                n = 0
            cur = True
            n += t
        total += cur
    return total


def _id_at(index: int) -> str:
    q, c2 = divmod(index % _ID_SPACE, len(_ID_LETTERS))
    c1, d = divmod(q, len(_ID_DIGITS))
    return _ID_LETTERS[c1] + _ID_DIGITS[d] + _ID_LETTERS[c2]


def _item_id(text: str, used: set) -> str:
    """Deterministic 3-char ID (letter-digit-letter, without l/o/0/1) for ``text``, unique in ``used``."""
    start = int(text_hash(text), 16) % _ID_SPACE
    for step in range(_ID_SPACE):
        cand = _id_at(start + step)
        if cand not in used and cand.upper() not in used:
            used.add(cand)
            return cand
    raise ValueError("batch exceeds available item IDs")


def make_batches(texts: list[str], token_budget: int,
                 max_chars: Callable[[str], int | None] | None = None,
                 contexts: dict[str, list[str]] | None = None,
                 references: dict | None = None,
                 literal: dict[str, str] | None = None) -> list[Batch]:
    out, cur, used, limits, batch_ctxs, batch_refs, n = [], [], set(), {}, {}, {}, 0
    batch_lit: dict[str, str] = {}
    for text in texts:
        masked, inv = masking.mask(text)
        masked = masking.to_line(masked)
        lim = _valid_limit(max_chars(text)) if max_chars is not None else None
        ctxs = _clean_context_lines(contexts.get(text)) if contexts else []
        refs = _clean_reference_lines(references.get(text)) if references else []
        t = estimate_tokens(masked) + (5 if lim is not None else 3) + _hint_cost(ctxs, refs)
        if cur and n + t > token_budget:
            out.append(Batch(cur, limits or None, batch_ctxs or None, batch_refs or None,
                             literal=batch_lit or None))
            cur, used, limits, batch_ctxs, batch_refs, n = [], set(), {}, {}, {}, 0
            batch_lit = {}
        item_id = _item_id(text, used)
        cur.append((item_id, text, masked, inv))
        if lim is not None:
            limits[item_id] = lim
        if ctxs:
            batch_ctxs[item_id] = ctxs
        if refs:
            batch_refs[item_id] = refs
        if literal and text in literal:
            batch_lit[item_id] = literal[text]
        n += t
    if cur:
        out.append(Batch(cur, limits or None, batch_ctxs or None, batch_refs or None,
                         literal=batch_lit or None))
    return out


_ECHOED_NUMBER = re.compile(r"^\s*\d{1,4}\t(.*)$", re.DOTALL)


def _strip_echoed_max(raw: str, source: str) -> str:
    """Drop a number + TAB the model put before the translation (an echoed or recounted MAX
    column: "85\tAh… Ja"), unless the source itself starts like that."""
    m = _ECHOED_NUMBER.match(raw)
    return m.group(1).lstrip() if m and not _ECHOED_NUMBER.match(source) else raw


def apply_response(batch: Batch, response: str, memory: TranslationMemory, model: str, provider: str = "",
                   overwrite_reviewed: bool = False, outcomes: dict | None = None,
                   too_long: set | None = None) -> tuple[int, int, int]:
    """Parse an answer into the memory. Returns (ok, refused, failed). ``outcomes`` (if given)
    receives source -> "translated" / "refused" / "failed" for every text of the batch."""
    kw = {"provider": provider, "overwrite_reviewed": overwrite_reviewed}
    outcomes = {} if outcomes is None else outcomes
    expected = {i.lower(): (src, inv) for i, src, _, inv in batch.items}
    limits = {k.lower(): v for k, v in batch.limits.items()} if batch.limits else {}
    contexts = {k.lower(): v for k, v in batch.contexts.items()} if batch.contexts else {}
    literal = {k.lower(): v for k, v in batch.literal.items()} if batch.literal else {}
    parsed: dict[str, str] = {}
    lines = [line.strip("` ") for line in response.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    for pat in (_STRICT_LINE, _LINE):
        if len(parsed) == len(expected):
            break
        for line in lines:
            if line.startswith("#"):
                continue
            m = pat.match(line)
            if m:
                k = m.group(1).lower()
                if k in expected and k not in parsed:
                    parsed[k] = m.group(2).strip()
    if refusal.batch_refused(response, len(parsed), len(expected)):
        for src, _ in expected.values():
            memory.set(src, response[:300], REFUSED, model, reason=REASON_BATCH_REFUSED, **kw)
            outcomes[src] = REFUSED
        return 0, len(expected), 0
    raw_results: dict[str, tuple[str, str, str | None, str]] = {}   # id -> (src, dst, problem, reason)
    results: dict[str, tuple[str, str, str | None, str]] = {}
    for i, (src, inv) in expected.items():
        if i not in parsed:
            continue
        raw = parsed[i]
        raw = _strip_echoed_max(raw, src)
        raw_dst = masking.from_line(masking.unmask(raw, inv), src)
        raw_prob, raw_reason = check_line_reason(src, raw_dst, literal.get(i))
        if raw_prob is None and contexts.get(i) and _context_translated(src, raw_dst, contexts[i]):
            raw_prob, raw_reason = FAILED, REASON_CONTEXT
        raw_results[i] = (src, raw_dst, raw_prob, raw_reason)
        dst = masking.restore_edge_codes(src, raw_dst)
        if dst != raw_dst:
            problem, reason = check_line_reason(src, dst, literal.get(i))
            if problem is None and contexts.get(i) and _context_translated(src, dst, contexts[i]):
                problem, reason = FAILED, REASON_CONTEXT
        else:
            problem, reason = raw_prob, raw_reason
        results[i] = (src, dst, problem, reason)
    shifted = any(p for _, _, p, _ in results.values()) and _answers_shifted([i for i in expected], raw_results, literal)
    if shifted:
        results = raw_results
    ok = ref = bad = 0
    for i, (src, inv) in expected.items():
        if i not in results:
            memory.set(src, None, FAILED, model, reason=REASON_NO_LINE, **kw)
            outcomes[src] = FAILED
            bad += 1
            continue
        src, dst, problem, reason = results[i]
        if shifted:
            problem, reason = FAILED, REASON_SHIFTED
        if problem == "refused":
            memory.set(src, dst, REFUSED, model, reason=reason, **kw)
            outcomes[src] = REFUSED
            ref += 1
        elif problem:
            memory.set(src, dst, FAILED, model, reason=reason, **kw)
            outcomes[src] = FAILED
            bad += 1
        else:
            memory.set(src, dst, TRANSLATED, model, **kw)
            outcomes[src] = TRANSLATED
            if too_long is not None and is_too_long(dst, _valid_limit(limits.get(i))):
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
              max_chars: Callable[[str], int | None] | None = None,
              source_language: str = "English",
              contexts: dict[str, list[str]] | None = None,
              references: dict | None = None,
              parallel: int = 1,
              literal: dict[str, str] | None = None,
              glossary=None,
              speakers: dict[str, str] | None = None) -> RunStats:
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
    workers = 1 if isinstance(parallel, bool) else max(1, int(parallel))
    src_name = (source_language or "").strip() or "the original language"
    src_log = (source_language or "").strip() or "original language"
    prompt = PROMPT_LIMITS if max_chars is not None else PROMPT
    system = prompt.format(language=language, audience=audience, source=src_name)
    stats = RunStats(provider=provider_name)
    selection = selection or Selection()
    units = list(units)
    if rules is None:
        rules = RuleIndex(units)
    literal = unit_literals(units) if literal is None else literal
    outcomes: dict[str, str] = {}
    too_long_set: set[str] = set()
    submitted_total = 0
    rate_limit_warned = False
    halt = threading.Event()        # parallel run ends (error, budget): queued requests stop waiting
    attach_run(provider, lambda: halt.is_set() or should_stop(), log)

    def finish() -> RunStats:
        stats.refused_texts = [s for s, o in outcomes.items() if o == REFUSED]
        stats.failed_texts = [s for s, o in outcomes.items() if o == FAILED]
        stats.too_long_texts = [s for s, o in outcomes.items() if o == TRANSLATED and s in too_long_set]
        stats.too_long = len(stats.too_long_texts)
        failures: list[tuple[str, str]] = []
        for s, o in outcomes.items():
            if o in (FAILED, REFUSED):
                e = memory.get(s)
                failures.append((s, (e.get("fail_reason") if e else None) or o))
        stats.failures = failures
        return stats

    def _apply_ok(n: int, plan_len: int, batch_count: int, model: str, done_no: int,
                  ok: int, ref: int, bad: int, usage: Usage, batch_over: set[str]) -> None:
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
        log(f"  batch {n}/{plan_len}: {ok} ok, {ref} refused, {bad} failed"
            + (f", {over} too long" if over else "")
            + f" (tokens {usage.prompt_tokens}+{usage.completion_tokens}"
            + (f", of which {usage.reasoning_tokens} reasoning" if usage.reasoning_tokens else "")
            + (f", cache read {usage.cache_read_tokens}" if usage.cache_read_tokens > 0 else "") + ")")
        if on_batch:
            on_batch(stats, done_no, batch_count, model)

    def _skip_batch(n: int, plan_len: int, batch_count: int, model: str, done_no: int,
                    err: ProviderError) -> None:
        nonlocal rate_limit_warned
        if isinstance(err, RunStopped):      # stopped while waiting for the request limit: not sent
            if on_batch:
                on_batch(stats, done_no, batch_count, model)
            return
        log(f"  batch {n}/{plan_len}: {err} – skipped, will be retried next run")
        if not rate_limit_warned and _RATE_LIMIT_RE.search(str(err)):
            rate_limit_warned = True
            log(RATE_LIMIT_HINT if workers > 1 else RATE_LIMIT_HINT_ONE)
        if on_batch:                          # progress still moves on (stats unchanged)
            on_batch(stats, done_no, batch_count, model)

    for i, model in enumerate(models):
        texts = memory.select(units, selection, model)
        if i:                                         # fallback: only what this run refused
            texts = [t for t in texts if outcomes.get(t) == REFUSED]
        if not texts:
            continue
        plan = plan_batches(texts, token_budget, rules, memory, max_chars,
                            contexts=contexts, references=references, literal=literal)
        batches = plan
        if max_batches is not None:
            batches = plan[:max(0, max_batches - submitted_total)]
        log(f"[{model}] {len(texts)} texts ({src_log} -> {language}) in {len(plan)} batches"
            + (f", running {len(batches)} of {len(plan)} batches (limit)" if len(batches) < len(plan) else "")
            + (f", {workers} parallel" if workers > 1 else ""))
        if workers == 1:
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
                submitted_total += 1
                batch_over: set[str] = set()
                try:
                    answer, usage = provider.chat(model, system,
                                                  batch_payload(b, rules, memory, similar, target, glossary,
                                                                speakers))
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
                                                             similar, target, should_stop, too_long=batch_over,
                                                             glossary=glossary, speakers=speakers)
                    except BaseException:
                        memory.save()
                        raise
                except ProviderError as e:
                    _skip_batch(n, len(plan), len(batches), model, n, e)
                    continue
                _apply_ok(n, len(plan), len(batches), model, n, ok, ref, bad, usage, batch_over)
        else:
            done_count = 0
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for _, group in groupby(enumerate(batches, 1), key=lambda nb: nb[1].level):
                    level_batches = list(group)
                    idx = 0
                    in_flight: dict[Future, tuple[int, Batch]] = {}
                    stop_reason: str | None = None
                    fatal_error: BaseException | None = None

                    def refill() -> None:
                        nonlocal idx, submitted_total, stop_reason
                        while (idx < len(level_batches) and stop_reason is None
                               and fatal_error is None and len(in_flight) < workers):
                            if should_stop():
                                stop_reason = "stop"
                                break
                            if max_tokens and stats.usage.prompt_tokens + stats.usage.completion_tokens >= max_tokens:
                                stop_reason = "budget"
                                break
                            n_sub, b_sub = level_batches[idx]
                            idx += 1
                            submitted_total += 1
                            payload = batch_payload(b_sub, rules, memory, similar, target, glossary, speakers)
                            fut = pool.submit(provider.chat, model, system, payload)
                            in_flight[fut] = (n_sub, b_sub)

                    refill()
                    while in_flight:
                        done_futs, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                        for fut in sorted(done_futs, key=lambda f: in_flight[f][0]):
                            n, b = in_flight.pop(fut)
                            batch_over = set()
                            try:
                                answer, usage = fut.result()
                                ok, ref, bad = apply_response(b, answer, memory, model, provider_name,
                                                              selection.include_reviewed, outcomes,
                                                              too_long=batch_over)
                            except (AuthError, BadRequest) as e:
                                if fatal_error is None:
                                    fatal_error = e
                                continue
                            except ContentBlocked as e:
                                if fatal_error is not None:
                                    continue
                                log(f"  batch {n}/{len(plan)}: blocked by the provider's content policy – "
                                    f"splitting it to find the blocked texts")
                                try:
                                    ok, ref, bad, usage = _split_blocked(
                                        b, e, provider, model, system, rules, memory,
                                        provider_name, selection.include_reviewed, outcomes, log,
                                        similar, target, should_stop, too_long=batch_over, glossary=glossary,
                                        speakers=speakers,
                                    )
                                except BaseException as split_err:
                                    if fatal_error is None:
                                        fatal_error = split_err
                                    continue
                            except ProviderError as e:
                                done_count += 1
                                _skip_batch(n, len(plan), len(batches), model, done_count, e)
                                refill()
                                continue
                            except BaseException as e:
                                if fatal_error is None:
                                    fatal_error = e
                                continue
                            done_count += 1
                            _apply_ok(n, len(plan), len(batches), model, done_count, ok, ref, bad, usage, batch_over)
                            refill()
                        if fatal_error is not None or stop_reason is not None:
                            halt.set()

                    if fatal_error is not None:
                        memory.save()
                        raise fatal_error
                    if stop_reason == "stop":
                        log("stopped")
                        memory.save()
                        return finish()
                    if stop_reason == "budget":
                        log(f"token budget of {max_tokens} reached – stopped")
                        stats.budget_reached = True
                        memory.save()
                        return finish()
        if max_batches is not None and submitted_total >= max_batches:
            break
    return finish()
