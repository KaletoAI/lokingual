"""Service layer shared by CLI and GUI: one game = plugin + install + scan + memory.

Never calls sys.exit; raises WorkspaceError with a user-facing message instead.
Long operations accept ``log`` and ``should_stop`` callbacks so the GUI can run
them in a worker thread.
"""
from __future__ import annotations

import dataclasses
import functools

import json
import os
import sqlite3
import threading
import time
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Iterable

from . import characters as _characters, fonts as _fonts, glossary as _glossary, length, llm as _llm, masking, reasoning, refusal, secrets, translator as _translator
from .config import (Config, clean_context, clean_parallel, data_dir, game_data_dir, game_display_name, game_ids,
                     game_plugin_id, is_multi_instance)
from .errors import LokingualError
from .games import game_source_language
from .llm import DEFAULT_TEMPERATURE, OpenAICompatible
from .memory import BLOCKED_PREFIX, DONE, REFUSED, REVIEWED, STALE, Selection, TranslationMemory
from .reuse import Match, ReuseIndex
from .rules import RuleIndex
from .translator import (RunStats, check_line, count_batches, estimate_tokens,
                         text_cost, translate, unit_contexts, unit_literals, unit_references,
                         unit_speakers)
from .units import ModInfo, TextUnit, text_hash
from ..plugins import load_plugins
from ..plugins.base import BuildResult

# A long CPU-bound loop in a worker thread holds the GIL; the GUI thread then waits for it on every
# call into Python (table data, filters) and gets 10-25 times slower. Such loops (``_Breather``)
# check every WORKER_SLICE seconds whether the foreground is busy (``foreground_busy``, set by the
# GUI: its heartbeat timer is late) and then pause until it is idle again. A foreground that stays
# "busy" longer than WORKER_MAX_PAUSE is taken as blocked (not running Python) and no longer waited for.
WORKER_SLICE = 0.01
WORKER_PAUSE = 0.01
WORKER_MAX_PAUSE = 2.0
foreground_busy: Callable[[], bool] = lambda: False
_CFG = object()


def _clean_percent(value, default: int = 30) -> int:
    if isinstance(value, bool):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(length.PERCENT_MIN, min(length.PERCENT_MAX, n))


class _Breather:
    """Call ``tick()`` per item of a long loop that may run in a worker thread (no-op on the main
    thread and while the foreground is idle)."""

    def __init__(self, should_stop: Callable[[], bool] = lambda: False):
        self.active = threading.current_thread() is not threading.main_thread()
        self.should_stop = should_stop
        self.next = time.perf_counter() + WORKER_SLICE
        self.waited = 0.0            # paused since the foreground was last seen idle

    def tick(self) -> None:
        if not self.active or time.perf_counter() < self.next:
            return
        if not foreground_busy():
            self.waited = 0.0
        while self.waited < WORKER_MAX_PAUSE and foreground_busy() and not self.should_stop():
            time.sleep(WORKER_PAUSE)
            self.waited += WORKER_PAUSE
        self.next = time.perf_counter() + WORKER_SLICE


LANG_NAMES = {"de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "pl": "Polish", "ru": "Russian",
              "pt-br": "Brazilian Portuguese", "ja": "Japanese", "ko": "Korean", "zh": "Simplified Chinese",
              "nl": "Dutch", "cs": "Czech", "tr": "Turkish", "uk": "Ukrainian", "sv": "Swedish"}


class WorkspaceError(LokingualError):
    """Error with a message meant for the user."""


@dataclass
class ProviderInfo:
    """A configured provider: exactly one model. Prices in USD per 1M tokens (None = unknown)."""
    name: str
    url: str
    model: str
    price_in: float | None = None
    price_out: float | None = None
    context: int | None = None
    batch_tokens: int | None = None     # provider's own batch size (None = global default)
    temperature: float | None = DEFAULT_TEMPERATURE
    api: str = "openai"
    parallel: int = 1

    def cost(self, prompt_tokens: int, completion_tokens: int,
             cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> float | None:
        if self.price_in is None or self.price_out is None:
            return None
        uncached = max(0, prompt_tokens - cache_read_tokens - cache_write_tokens)
        eff_in = uncached + 0.1 * cache_read_tokens + 1.25 * cache_write_tokens
        return (eff_in * self.price_in + completion_tokens * self.price_out) / 1_000_000


@dataclass
class PackageStatus:
    mod_id: str
    name: str
    total: int          # unique strings
    todo: int           # still to translate (open/failed/stale/refused)
    done: int           # translated + reviewed
    reviewed: int
    refused: int
    failed: int
    stale: int
    tokens: int         # estimated input tokens for the todo strings


def _line_ok(source: str, output: str, plain_brackets: bool = False) -> bool:
    """Revalidation check: only the relaxed placeholder rule or restored edge codes can turn an
    old failure into a good line; outputs that failed for other reasons (length, missing line)
    are not promoted, even if today's check lets them pass."""
    if check_line(source, output, plain_brackets) is not None:
        return False
    if masking.placeholders(output) - masking.placeholders(source):
        return True
    start_run, _, end_run, _ = masking._edge_runs(source)
    return bool(start_run or end_run)


def _refusal_ok(source: str, output: str, plain_brackets: bool = False) -> bool:
    """Revalidation of refused entries: the output passes today's checks (false refusal)."""
    return check_line(source, output, plain_brackets) is None


@dataclass
class ReuseReport:
    """What reusing existing translations would do for a run's untranslated strings."""
    exact: int = 0             # equal after normalising: can take over a translation (apply_reuse)
    fuzzy: int = 0             # a similar (>= 90 %) translated string exists: sent as context
    remaining: int = 0         # strings the run still sends after applying the exact reuse
    saved_tokens: int = 0      # estimated input tokens the exact reuse saves
    examples: list = dataclasses.field(default_factory=list)   # [(source, reused source, translation)]


def _suggestion(row: dict, source: str | None = None) -> tuple[str, str]:
    """Best text to offer as a starting point in the review:
    ("stale"|"last_output"|"previous"|"similar"|"", text).
    stale = translation of the old source text; last_output = what the last failed/refused run
    returned (when usable); previous = the replaced translation (or the one before a reset);
    similar = translation of a very similar translated string (row["similar"])."""
    status = row.get("status", "open")
    if status == STALE and row.get("suggestion"):
        return "stale", row["suggestion"]
    out = row.get("last_output") or ""
    src = row.get("source", "") if source is None else source
    if status not in DONE and out and not out.startswith(BLOCKED_PREFIX):
        reason = row.get("fail_reason") or ""
        if status == REFUSED:
            if reason:
                if reason not in (_translator.REASON_BATCH_REFUSED, _translator.REASON_BLOCKED):
                    return "last_output", out
            elif not refusal.looks_like_refusal(out, src):
                return "last_output", out
        elif not refusal.looks_like_refusal(out, src):
            return "last_output", out
    prev = (row.get("previous") or {}).get("dst") or ""
    if status in DONE:
        return ("previous", prev) if prev and prev != row.get("translation") else ("", "")
    if row.get("suggestion"):
        return "previous", row["suggestion"]
    if prev:
        return "previous", prev
    if row.get("similar"):
        return "similar", row["similar"]
    return "", ""


class Workspace:
    def __init__(self, cfg: Config, game: str):
        plugins = load_plugins()
        available = game_ids(cfg, plugins)
        pid = game_plugin_id(game)
        if game not in available:
            plugin = plugins.get(pid)
            if game == pid and plugin is not None:
                if is_multi_instance(plugin):
                    raise WorkspaceError(
                        f"{plugin.name} handles several games: add a game first (Game: New … in the main "
                        f"window, CLI: lokingual game add {pid} /path/to/game). "
                        f"Available: {', '.join(available) or 'none'}")
                raise WorkspaceError(f"{plugin.name or pid} is not added yet: lokingual game add {pid} [path]")
            raise WorkspaceError(f"Unknown game '{game}'. Available: {', '.join(available) or 'none'}")
        self.cfg, self.plugin = cfg, plugins[pid]
        self.game_id = game
        self.name = game_display_name(cfg, plugins, game)
        self.settings = dict(cfg.game(game))
        installs = self.plugin.detect(self.settings)
        if not installs:
            raise WorkspaceError(f"{self.name} not found. Set the game folder in the settings "
                                 f"(CLI: lokingual set-path {game} /path/to/game).")
        self.install = installs[0]
        self.lang = cfg["target_language"]
        # every game has its own folder (memory, scan, backups); game instances never share one
        self.dir = game_data_dir(game)
        self.scan_path = os.path.join(self.dir, "scan.json")
        try:
            self.memory = TranslationMemory(
                os.path.join(self.dir, f"memory-{self.lang}.sqlite"), self.lang, game=game
            )
        except (sqlite3.DatabaseError, ValueError):
            raise WorkspaceError(f"The translation memory in {self.dir} is damaged. "
                                 f"Restore it from a backup or move it away.") from None
        self.memory.plain_brackets = self.plugin.plain_brackets
        if self.memory.migrated_from is not None:
            kept = self.memory._migrated_to or f"{self.memory.migrated_from}.migrated"
            self.memory_note: str | None = (
                f"Translation memory converted to SQLite: {len(self.memory.entries)} strings "
                f"(old file kept as {kept})"
            )
        else:
            self.memory_note = None
        self._scan: tuple[dict[str, ModInfo], dict[str, list[TextUnit]]] | None = None
        self._rules: RuleIndex | None = None
        self._costs: dict[str, int] = {}                        # text -> batch tokens (batch_plan)
        # (memory state, index, its similar lookups, its exact lookups): caches belong to one index,
        # so a worker that still uses an older index never fills the caches of a newer one
        self._reuse: tuple[tuple, ReuseIndex, dict, dict] | None = None
        self._reuse_lock = threading.Lock()                     # one thread builds the index, others wait for it
        self._reuse_urgent = False                              # the main thread waits: build without pauses
        # failed entries whose last output passes the current checks (e.g. after a rule change)
        self.revalidated = self.revalidate()
        self.memory.rewrite_once("align_quotes", masking.align_quotes)

    def close(self) -> None:
        self.memory.close()

    def source_language(self) -> str:
        """English name of the game's source language ('' if unknown)."""
        try:
            return game_source_language(self.plugin, self.install, self.settings)
        except ValueError as e:
            raise WorkspaceError(str(e)) from None

    # ------------------------------------------------------------------ scan
    @property
    def has_scan(self) -> bool:
        """A scan exists and was made from the current installation."""
        if self._scan is not None:
            return True
        try:
            self.load_scan()
            return True
        except (WorkspaceError, OSError):
            return False

    def scan(self, only_active: bool = False, log: Callable[[str], None] = lambda _: None,
             should_stop: Callable[[], bool] = lambda: False) -> int:
        """Extract all texts. Returns the number of strings that changed since the last scan."""
        settings = dict(self.settings, only_active=only_active)
        mods = self.plugin.list_mods(self.install, settings)
        units: dict[str, list[TextUnit]] = {}
        self.plugin.begin_scan(self.install, settings)
        for n, m in enumerate(mods, 1):
            if should_stop():
                raise WorkspaceError("Scan cancelled.")
            log(f"[{n}/{len(mods)}] {m.name}")
            u = self.plugin.extract(self.install, m)
            if any(x.translatable for x in u):
                units[m.mod_id] = u
        kept_mods = {m.mod_id: m for m in mods if m.mod_id in units}
        from .fsutil import atomic_write_json
        atomic_write_json(self.scan_path, {
            "install": self.install.path, "version": self.install.version,
            "mods": [vars(m) for m in kept_mods.values()],
            "units": {k: [x.to_dict() for x in v] for k, v in units.items()}})
        from .migration import migrate_legacy
        from .translator import check_line_reason
        self.migrated = migrate_legacy((u for v in units.values() for u in v), self.memory, self.plugin,
                                       functools.partial(check_line_reason,
                                                         plain_brackets=self.memory.plain_brackets))
        if self.migrated.summary():
            log(self.migrated.summary())
        stale = self.memory.sync(u for v in units.values() for u in v)
        self.revalidated = self._recheck()
        self.memory.save()
        self._scan = (kept_mods, units)
        self._rules = None
        self._costs.clear()
        return stale

    def _recheck(self) -> int:
        plain = self.memory.plain_brackets
        return self.memory.revalidate(functools.partial(_line_ok, plain_brackets=plain),
                                      functools.partial(_refusal_ok, plain_brackets=plain),
                                      masking.restore_edge_codes)

    def revalidate(self) -> int:
        """Promote failed entries whose last output now passes the checks, and refused entries
        that were false refusals (not content-policy blocks); saves if any.
        Returns the number of promoted entries (also done on open and after a scan)."""
        n = self._recheck()
        if n:
            self.memory.save()
        return n

    def load_scan(self) -> tuple[dict[str, ModInfo], dict[str, list[TextUnit]]]:
        if self._scan is None:
            if not os.path.exists(self.scan_path):
                raise WorkspaceError(f"No scan yet for {self.plugin.name}. Run a scan first.")
            try:
                with open(self.scan_path, encoding="utf-8") as f:
                    data = json.load(f)
            except ValueError:
                raise WorkspaceError("The scan file is damaged. Run a new scan.") from None
            if not isinstance(data, dict):
                raise WorkspaceError("The scan file is damaged. Run a new scan.")
            if os.path.realpath(data.get("install", "")) != os.path.realpath(self.install.path):
                raise WorkspaceError("The last scan was made from a different game folder. Run a new scan.")
            try:
                mods = {m["mod_id"]: ModInfo(**m) for m in data["mods"]}
                units = {k: [TextUnit.from_dict(u) for u in v] for k, v in data["units"].items()}
            except (KeyError, TypeError, ValueError):
                raise WorkspaceError("The scan file is damaged. Run a new scan.") from None
            self._scan = (mods, units)
        return self._scan

    def select(self, wanted: list[str] | str | None) -> dict[str, list[TextUnit]]:
        """Units of the given packages (folder names or display names). None/empty = all."""
        mods, units = self.load_scan()
        if not wanted:
            return units
        if isinstance(wanted, str):
            wanted = wanted.split(",")
        names = {w.strip().lower() for w in wanted if w.strip()}
        sel = {k: v for k, v in units.items() if k.lower() in names or mods[k].name.lower() in names}
        if not sel:
            raise WorkspaceError(f"No package matches: {', '.join(sorted(names))}")
        return sel

    # ---------------------------------------------------------------- status
    def status(self) -> list[PackageStatus]:
        mods, units = self.load_scan()
        rows = []
        for mid, us in units.items():
            c = self.memory.counts(us)
            todo = self.memory.pending(us, model="")
            rows.append(PackageStatus(mid, mods[mid].name, sum(c.values()), len(todo),
                                      c["translated"] + c["reviewed"], c["reviewed"], c["refused"], c["failed"],
                                      c["stale"], sum(estimate_tokens(t) for t in todo)))
        return rows

    def _selection(self, selection: Selection | list | str | None, wanted=None) -> Selection:
        if isinstance(selection, Selection):
            return selection
        return Selection(packages=selection if selection is not None else wanted)

    def _literals(self) -> dict[str, str]:
        """source -> allowed extra tokens for texts of mods that replace their pawn tokens
        literally, over ALL scanned packages (a text shared with an unselected literal mod counts)."""
        return unit_literals(u for v in self.load_scan()[1].values() for u in v)

    def _units(self, selection: Selection) -> list[TextUnit]:
        return [u for v in self.select(selection.packages).values() for u in v]

    def strings_for(self, selection: Selection | None = None, provider: str | None = None,
                    skipped: list | None = None) -> list[str]:
        """Unique source texts a run with ``selection`` and ``provider`` would send (without a
        provider, refused strings count regardless of who refused them)."""
        sel = self._selection(selection)
        model = self.provider_info(provider).model if provider is not None else ""
        return self.memory.select(self._units(sel), sel, model, skipped=skipped)

    def estimate(self, selection: Selection | None = None, provider: str | None = None,
                 texts: list[str] | None = None) -> tuple[int, int]:
        """(unique strings, estimated input tokens) a run with ``selection``/``provider`` would send.
        ``texts``: strings_for(selection, provider) when the caller has it already."""
        todo = self.strings_for(selection, provider) if texts is None else texts
        return len(todo), sum(estimate_tokens(t) for t in todo)

    def total_todo(self, wanted=None, selection: Selection | None = None,
                   provider: str | None = None) -> tuple[int, int]:
        """(unique strings, estimated input tokens) still to translate. ``wanted`` = packages
        (or a Selection); default selection = open/failed/stale/refused."""
        return self.estimate(selection or self._selection(wanted), provider)

    def models(self, packages=None) -> Counter:
        """Model -> number of translated/reviewed strings (unique) made by it, within ``packages``.
        "" = old entries without a known model, "human" = reviewed by hand."""
        return self.memory.models(u for v in self.select(packages).values() for u in v)

    # ------------------------------------------------------------ providers
    def provider_info(self, name: str | None = None) -> ProviderInfo:
        name = name or self.cfg.get("default_provider") or ""
        try:
            p = self.cfg.provider(name)
        except KeyError:
            if not name:
                raise WorkspaceError("No LLM provider configured. Add one in the settings "
                                     "(CLI: lokingual provider add NAME URL --model MODEL).") from None
            raise WorkspaceError(f"Unknown provider '{name}'.") from None
        price = p.get("price") or {}
        return ProviderInfo(name, p.get("url", ""), p.get("model", ""), price.get("in"), price.get("out"),
                            p.get("context"), clean_context(p.get("batch_tokens")),
                            _llm.provider_temperature(p), _llm.provider_api(p),
                            clean_parallel(p.get("parallel"), 1))

    def provider(self, name: str | None = None) -> tuple[str, OpenAICompatible]:
        info = self.provider_info(name)
        return info.name, self._client(info.name)

    def _client(self, name: str, url: str | None = None, reasoning_mode: str | None = None) -> OpenAICompatible:
        extra, suffix, _, _ = self.request_options(name, reasoning_mode)
        resolved_name = self.provider_info(name).name
        pcfg = self.cfg.provider(resolved_name)
        if url is not None:
            pcfg = {**pcfg, "url": url}
        return _llm.make_client(pcfg, secrets.get_key(resolved_name), extra_body=extra, prompt_suffix=suffix)

    def request_options(self, name: str | None = None, mode: str | None = None) -> tuple[dict, str, str, str]:
        """(extra request body, prompt suffix, note, effective reasoning mode) of a provider.
        ``mode`` overrides the stored reasoning mode for one run. ``note`` is non-empty when the
        mode is not applied (see reasoning.state)."""
        name = self.provider_info(name).name
        return reasoning.request_options(self.cfg.provider(name), mode)

    # ------------------------------------------------------------ reasoning
    def reasoning_state(self, provider: str | None = None) -> reasoning.ReasoningState:
        """Stored reasoning choice/test of a provider and what is applied now."""
        return reasoning.state(self.cfg.provider(self.provider_info(provider).name))

    def probe_estimate(self, provider: str | None = None, include_effort: bool = True) -> reasoning.ProbeEstimate:
        """Worst-case requests/tokens/USD of probe_reasoning (usd None = price unknown)."""
        return reasoning.estimate_probe_cost(self.provider_info(provider), include_effort)

    def probe_reasoning(self, provider: str | None = None, *, include_effort: bool = True,
                        log: Callable[[str], None] = lambda _: None,
                        should_stop: Callable[[], bool] = lambda: False) -> reasoning.ProbeResult:
        """Test which reasoning switches the provider's model honours (sends ~22 tiny requests,
        without the provider's current switches). Does not store anything: see store_reasoning."""
        info = self.provider_info(provider)
        if not info.model:
            raise WorkspaceError(f"Provider '{info.name}' has no model set.")
        client = _llm.make_client(self.cfg.provider(info.name), secrets.get_key(info.name))
        _llm.attach_run(client, should_stop, log)
        return reasoning.probe(client, info.model, language=LANG_NAMES.get(self.lang, self.lang),
                               include_effort=include_effort, log=log, should_stop=should_stop)

    def store_reasoning(self, provider: str | None, result: reasoning.ProbeResult, mode: str | None = None,
                        save: bool = True) -> dict:
        """Store a probe result as providers[name]["reasoning"] (mode default: "off" if a switch
        was found, else "default") and save the config. Returns the stored entry."""
        name = self.provider_info(provider).name
        entry = result.to_config(mode)
        self.cfg["providers"][name]["reasoning"] = entry
        if save:
            self.cfg.save()
        return entry

    def set_reasoning_mode(self, provider: str | None, mode: str, save: bool = True) -> reasoning.ReasoningState:
        """Choose default/off/low/medium/high for a provider (needs a stored test for anything but
        default). A mode the test found no switch for is stored but not applied (see state.note)."""
        name = self.provider_info(provider).name
        try:
            reasoning.set_mode(self.cfg["providers"][name], mode)
        except ValueError as e:
            raise WorkspaceError(str(e)) from None
        if save:
            self.cfg.save()
        return self.reasoning_state(name)

    # ------------------------------------------------------------ batches
    def batch_tokens_for(self, provider: str | None = None, batch_tokens: int | None = None) -> int:
        """Effective batch size: run override > provider "batch_tokens" > global "batch_tokens"."""
        if batch_tokens:
            return int(batch_tokens)
        return self.provider_info(provider).batch_tokens or int(self.cfg["batch_tokens"])

    def set_batch_tokens(self, provider: str | None, value: int | None, save: bool = True) -> None:
        """Set (or with None/0 remove) the provider's own batch size."""
        name = self.provider_info(provider).name
        p = self.cfg["providers"][name]
        v = clean_context(value) if value else None
        if v is None:
            p.pop("batch_tokens", None)
        else:
            p["batch_tokens"] = v
        if save:
            self.cfg.save()

    def batch_plan(self, selection: Selection | None = None, provider: str | None = None,
                   batch_tokens: int | None = None, texts: list[str] | None = None,
                   length_rule: object = _CFG,
                   max_chars: dict[str, int | None] | None = None, *,
                   length_percent: object = _CFG) -> tuple[int, int, float, int]:
        """(texts, batches, average texts per batch, estimated input tokens) of a run, for
        "N texts -> ~M batches of ~K texts". ``texts``: strings_for(selection, provider) if known."""
        if length_rule is _CFG and length_percent is not _CFG:
            length_rule = length_percent
        if texts is None:
            texts = self.strings_for(selection, provider)
        if not texts:
            return 0, 0, 0.0, 0
        costs = self._costs

        def cost(text: str) -> int:
            c = costs.get(text)
            if c is None:
                c = costs[text] = text_cost(text)
            return c
        _, _, limit_fn = self._run_limits(texts, length_rule, max_chars)
        batches = count_batches(texts, self.batch_tokens_for(provider, batch_tokens), self.rule_index(),
                                self.memory, cost, max_chars=limit_fn)
        return len(texts), batches, round(len(texts) / batches, 1), \
            sum(estimate_tokens(t) for t in texts)

    # ------------------------------------------------------------ length limits
    def length_settings(self) -> tuple[bool, tuple[length.Tier, ...]]:
        """(enabled, cleaned tiers) from the config."""
        raw_on = self.cfg.get("length_limit", True)
        enabled = raw_on if isinstance(raw_on, bool) else bool(raw_on)
        return enabled, length.clean_tiers(self.cfg.get("length_tiers"))

    def limit_for(self, source: str, rule: object = None, *, percent: int | None = None) -> int | None:
        """Effective tier-based character limit of ``source`` for a new run (None when off)."""
        if rule is None and percent is not None:
            rule = percent
        enabled, cfg_tiers = self.length_settings()
        if rule is None:
            if not enabled:
                return None
            tiers = cfg_tiers
        elif isinstance(rule, int) and not isinstance(rule, bool):
            tiers = ((None, _clean_percent(rule), 0),)
        else:
            tiers = length.clean_tiers(rule)
        return length.limit_for(source, tiers)

    def effective_limit(self, source: str, entry: dict | None = None) -> int | None:
        """Manual ``max_chars`` of the entry if set, else the configured tier limit (None when off)."""
        if entry is None:
            entry = self.memory.get(source)
        mc = entry.get("max_chars") if entry else None
        if isinstance(mc, int) and not isinstance(mc, bool) and mc > 0:
            return mc
        return self.limit_for(source)

    def _run_limits(self, texts: Iterable[str], length_rule: object = _CFG,
                    max_chars: dict[str, int | None] | None = None
                    ) -> tuple[tuple[length.Tier, ...] | None, int, Callable[[str], int | None] | None]:
        if length_rule is _CFG:
            enabled, cfg_tiers = self.length_settings()
            tiers: tuple[length.Tier, ...] | None = cfg_tiers if enabled else None
        elif length_rule is None:
            tiers = None
        elif isinstance(length_rule, int) and not isinstance(length_rule, bool):
            tiers = ((None, _clean_percent(length_rule), 0),)
        else:
            tiers = length.clean_tiers(length_rule)

        def manual_of(source: str) -> int | None:
            if max_chars is not None and source in max_chars:
                v = max_chars[source]
                return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None
            e = self.memory.get(source)
            mc = e.get("max_chars") if e else None
            return mc if isinstance(mc, int) and not isinstance(mc, bool) and mc > 0 else None

        resolved_manual = {t: manual_of(t) for t in dict.fromkeys(texts)}
        manual_count = sum(1 for v in resolved_manual.values() if v is not None)
        if tiers is None and not manual_count:
            return None, 0, None

        def limit_fn(source: str) -> int | None:
            m = resolved_manual[source] if source in resolved_manual else manual_of(source)
            if m is not None:
                return m
            return length.limit_for(source, tiers) if tiers is not None else None

        return tiers, manual_count, limit_fn

    # ---------------------------------------------------------------- rules
    def rule_index(self) -> RuleIndex:
        """Grammar rule keywords of the whole scan (cached until the next scan)."""
        if self._rules is None:
            _, units = self.load_scan()
            self._rules = RuleIndex(u for v in units.values() for u in v)
        return self._rules

    def rule_values(self, source: str) -> dict[str, list[tuple[str, str | None]]]:
        """keyword -> [(english, translation or None), ...] for the [keywords] ``source`` uses
        (rule items of the same def first, else shared ones across the scan)."""
        try:
            return self.rule_index().values(source, self.memory)
        except WorkspaceError:
            return {}

    # ---------------------------------------------------------------- reuse
    def reuse_index(self, should_stop: Callable[[], bool] = lambda: False) -> ReuseIndex:
        """Index of the translated/reviewed strings (rebuilt when the memory changed). Built by one
        thread at a time; ``should_stop`` cancels building and waiting (WorkspaceError)."""
        cur = self._reuse
        if cur is not None and cur[0] == self._reuse_key():
            return cur[1]
        main = threading.current_thread() is threading.main_thread()
        if main:
            self._reuse_urgent = True
        try:
            while not self._reuse_lock.acquire(timeout=0.05):
                if should_stop():
                    raise WorkspaceError("Reuse check cancelled.")
        finally:
            if main:
                self._reuse_urgent = False
        try:
            key = self._reuse_key()
            cur = self._reuse
            if cur is not None and cur[0] == key:      # built while this thread waited
                return cur[1]
            breather = _Breather(lambda: self._reuse_urgent or should_stop())

            def tick() -> None:
                if should_stop():
                    raise WorkspaceError("Reuse check cancelled.")
                breather.tick()

            index = ReuseIndex.from_memory(self.memory, tick)
            self._reuse = (key, index, {}, {})
            return index
        finally:
            self._reuse_lock.release()

    def _reuse_key(self) -> tuple:
        return self.memory.state()

    def reuse_index_pending(self) -> int:
        """0 if reuse_index() is built and current, else the number of translated strings it would
        index (building takes ~0.2 s per 10k: the review builds a large one in a worker)."""
        cur = self._reuse
        if cur is not None and cur[0] == self._reuse_key():
            return 0
        entries = list(self.memory.entries.values())             # snapshot: a run may add entries meanwhile
        return max(sum(1 for e in entries if e.get("status") in DONE), 1)

    def _caches(self, index: ReuseIndex) -> tuple[dict, dict]:
        """(similar, exact) lookup caches of ``index`` (throwaway ones for an outdated index)."""
        cur = self._reuse
        return (cur[2], cur[3]) if cur is not None and cur[1] is index else ({}, {})

    def similar(self, source: str) -> Match | None:
        """Best very similar (>= 90 %) translated string for ``source`` (cached)."""
        return self._similar_in(self.reuse_index(), source)

    def _similar_in(self, index: ReuseIndex, source: str) -> Match | None:
        """similar() with an index the caller already has (no memory check per string)."""
        cache = self._caches(index)[0]
        if source not in cache:
            cache[source] = index.similar(source)
        return cache[source]

    def _exact_in(self, index: ReuseIndex, source: str) -> Match | None:
        """index.exact_match(source), cached; also caches the similar match when there is no exact
        one (both need the normalised text)."""
        similar_cache, cache = self._caches(index)
        if source not in cache:
            exact, similar = index.lookup(source)
            cache[source] = exact
            if exact is None:
                similar_cache.setdefault(source, similar)
        return cache[source]

    def _reuse_candidates(self, selection, provider: str | None = None) -> list[str]:
        """Strings of the run that have no translation yet (open/failed/stale/refused)."""
        return [t for t in self.strings_for(selection, provider) if self.memory.status(t) not in DONE]

    def reuse_report(self, selection: Selection | None = None, provider: str | None = None,
                     examples: int = 5, should_stop: Callable[[], bool] = lambda: False,
                     texts: list[str] | None = None) -> ReuseReport:
        """How many untranslated strings of a run can take over a translation of an equal string
        (``exact``) and how many have a similar translated one (``fuzzy``, used as context).
        Takes seconds for ~100k strings the first time (results are cached until the memory
        changes): the GUI runs it in a worker. ``should_stop`` cancels (WorkspaceError).
        ``texts``: strings_for(selection, provider) when the caller has it already."""
        index = self.reuse_index(should_stop)
        todo = self.strings_for(selection, provider) if texts is None else texts
        rep = ReuseReport()
        literal = self._literals()
        breather = _Breather(should_stop)
        for n, t in enumerate(todo):
            if not n % 500 and should_stop():
                raise WorkspaceError("Reuse check cancelled.")
            breather.tick()
            m = self._exact_in(index, t) if self.memory.status(t) not in DONE else None
            if m is not None and t in literal and masking.literal_problem(t, m.translation, literal[t]):
                m = None                     # apply_reuse skips it too
            if m is not None:
                rep.exact += 1
                rep.saved_tokens += estimate_tokens(t)
                if len(rep.examples) < examples:
                    rep.examples.append((t, m.source, m.translation))
            elif self._similar_in(index, t) is not None:
                rep.fuzzy += 1
        rep.remaining = len(todo) - rep.exact
        return rep

    def apply_reuse(self, selection: Selection | None = None) -> int:
        """Give every untranslated string of ``selection`` that equals a translated one (after
        normalising) that translation (model "reuse", "reused_from"); saves. Confirm first
        (show reuse_report). Returns the number of reused strings."""
        index = self.reuse_index()
        literal = self._literals()
        n = 0
        for t in self._reuse_candidates(self._selection(selection)):
            m = self._exact_in(index, t)
            if m is not None and t in literal and masking.literal_problem(t, m.translation, literal[t]):
                continue                     # e.g. a gender switch the mod of this text cannot resolve
            if m is not None and self.memory.reuse(t, m.translation, m.source):
                n += 1
        if n:
            self.memory.save()
        return n

    # ------------------------------------------------------------ translate
    def translate(self, provider: str | None = None, selection: Selection | None = None, *, packages=None,
                  max_batches: int | None = None, batch_tokens: int | None = None,
                  log: Callable[[str], None] = print, should_stop: Callable[[], bool] = lambda: False,
                  max_tokens: int | None = None, on_batch=None, reasoning_mode: str | None = None,
                  length_rule: object = _CFG,
                  max_chars: dict[str, int | None] | None = None,
                  length_percent: object = _CFG,
                  parallel: int | None = None) -> RunStats:
        """One run with exactly one provider (= one model); never falls back to another one.
        ``reasoning_mode`` (default/off/low/medium/high) overrides the provider's stored mode for this run.
        ``selection`` picks what to (re)translate (default: open/failed/stale/refused);
        ``packages`` is a shortcut for ``Selection(packages=...)``. A translated/reviewed entry
        keeps its translation unless a valid new one arrives. RunStats.refused_texts lists what
        this provider refused (offer Selection.retry(stats.refused_texts) with another provider)."""
        if not isinstance(selection, Selection) and selection is not None:
            raise TypeError("selection must be a Selection")
        sel = selection or Selection(packages=packages)
        if selection is not None and packages is not None:
            sel = dataclasses.replace(sel, packages=packages)
        if REVIEWED in sel.statuses and not sel.include_reviewed:
            sel = dataclasses.replace(sel, statuses=set(sel.statuses) - {REVIEWED}, include_reviewed=False)
        if isinstance(provider, (list, tuple)):
            # deprecated old call translate([model, ...]): default provider, first model, no fallback
            models = [m.strip() for m in provider if isinstance(m, str) and m.strip()]
            if not models:
                raise WorkspaceError("No model selected.")
            info = self.provider_info(None)
            if info.model not in models:
                info = ProviderInfo(info.name, info.url, models[0], None, None, info.context,
                                    info.batch_tokens, info.temperature, info.api, info.parallel)
        else:
            info = self.provider_info(provider)
        if not info.model:
            raise WorkspaceError(f"Provider '{info.name}' has no model set. Choose one in the settings.")
        src_lang = self.source_language()
        _, _, note, mode = self.request_options(info.name, reasoning_mode)
        if note:
            log(note)
        elif mode != "default":
            log(f"reasoning: {mode}" + (" (this run)" if reasoning_mode else ""))
        if max_chars:
            rev_before = self.memory.rev
            for src, val in max_chars.items():
                self.memory.set_max_chars(src, val)
            if self.memory.rev != rev_before:
                self.memory.save()
        if length_rule is _CFG and length_percent is not _CFG:
            length_rule = length_percent
        units = self._units(sel)
        texts = self.memory.select(units, sel, info.model)
        tiers, manual_count, limit_fn = self._run_limits(texts, length_rule, max_chars)
        limit_msg = f"length limit: {length.describe_tiers(tiers)}" if tiers is not None else "length limit: off"
        if manual_count:
            limit_msg += f" (+ {manual_count} manual limits)"
        log(limit_msg)
        contexts = unit_contexts(units, max_source=_translator.CONTEXT_MAX_SOURCE) or None
        use_ref = self.settings.get("use_reference") is True
        references = (unit_references(units) or None) if use_ref else None
        prov = self._client(info.name, info.url, reasoning_mode)
        eff_parallel = info.parallel if parallel is None else clean_parallel(parallel, info.parallel)
        return translate(units, self.memory, prov, [info.model], literal=self._literals(),
                         language=LANG_NAMES.get(self.lang, self.lang),
                         token_budget=self.batch_tokens_for(info.name, batch_tokens), max_batches=max_batches,
                         log=log, should_stop=should_stop, max_tokens=max_tokens, on_batch=on_batch,
                         selection=sel, provider_name=info.name, rules=self.rule_index(),
                         similar=self._run_similar(), target=self.lang.upper(), max_chars=limit_fn,
                         source_language=src_lang, contexts=contexts, references=references,
                         parallel=eff_parallel, glossary=self.glossary() or None,
                         speakers=unit_speakers(u for v in self.load_scan()[1].values() for u in v) or None)

    # ------------------------------------------------------------------ glossary
    def glossary_paths(self) -> tuple[str, str]:
        """(file of this game, file shared by all games) for the target language."""
        return _glossary.game_path(self.dir, self.lang), _glossary.shared_path(data_dir(), self.lang)

    def glossary(self) -> _glossary.Glossary:
        """The glossary of this game (its terms over the shared ones), read from disk."""
        return _glossary.load(self.dir, data_dir(), self.lang)

    def speakers(self) -> list[tuple[str, int]]:
        """(speaker name, lines) of all scanned texts, most lines first."""
        return _characters.speaker_counts(u for v in self.load_scan()[1].values() for u in v)

    def suggest_genders(self, names: list[str], provider: str | None = None,
                        log: Callable[[str], None] = lambda _: None,
                        should_stop: Callable[[], bool] = lambda: False) -> dict[str, tuple[str, str]]:
        """name -> (gender, evidence) suggested by the provider's model from the game's texts."""
        info = self.provider_info(provider)
        if not info.model:
            raise WorkspaceError(f"Provider '{info.name}' has no model set. Choose one in the settings.")
        client = self._client(info.name)
        _llm.attach_run(client, should_stop, log)
        units = [u for v in self.load_scan()[1].values() for u in v]
        log(f"[{info.model}] asking for the gender of {len(names)} character(s)")
        return _characters.suggest(lambda system, user: client.chat(info.model, system, user)[0],
                                   names, units, log, should_stop)

    def _run_similar(self):
        return self.similar_snapshot()

    def similar_snapshot(self):
        """similar() over a snapshot of the index taken now (no rebuild when the memory changes
        later): for a translation run, or the review (looks up the shown rows only)."""
        index = self.reuse_index()
        cache = dict(self._caches(index)[0])

        def lookup(source: str) -> Match | None:
            if source not in cache:
                cache[source] = index.similar(source)
            return cache[source]
        return lookup

    # --------------------------------------------------------- model backfill
    def backfill_count(self) -> int:
        """Translated entries without a known model ("" or "legacy"); reviewed ones are excluded."""
        return self.memory.backfill_candidates()

    def backfill_model(self, provider: str | None = None) -> int:
        """Record the model of ``provider`` (default provider) on all translated entries without a
        known model, and save. Confirm with the user first (show backfill_count())."""
        info = self.provider_info(provider)
        if not info.model:
            raise WorkspaceError(f"Provider '{info.name}' has no model set.")
        n = self.memory.backfill_model(info.model, info.name)
        if n:
            self.memory.save()
        return n

    # ---------------------------------------------------------------- build
    def build(self) -> BuildResult:
        mods, units = self.load_scan()
        result = self.plugin.build(self.install, units, mods, self.memory, self.lang, self.settings,
                                   os.path.join(self.dir, "backups"))
        if getattr(self.plugin, "font_check", False) and not getattr(self.plugin, "font_fallback", False):
            try:
                note = self.font_warning(self.font_report(), getattr(self.plugin, "font_replacement", False))
            except (OSError, ValueError, LokingualError):
                note = ""
            if note:
                result.warnings.append(note)
        return result

    # --------------------------------------------------------------- fonts
    def translated_chars(self) -> Counter:
        """character -> translations using it, over the finished translations of all scanned texts."""
        texts, seen = [], set()
        for us in self.load_scan()[1].values():
            for u in us:
                if u.source in seen:
                    continue
                seen.add(u.source)
                dst = self.memory.translation(u.source)
                if dst:
                    texts.append(dst)
        return _fonts.used_chars(texts)

    def replacement_font(self) -> str:
        """The replacement font set for this game ("" = none; only plugins with font_replacement)."""
        if not getattr(self.plugin, "font_replacement", False):
            return ""
        path = self.settings.get("font")
        return path if isinstance(path, str) else ""

    def set_replacement_font(self, path: str | None) -> None:
        """Store (or clear with None/"") the replacement font; applied by the next deploy."""
        if not getattr(self.plugin, "font_replacement", False):
            raise WorkspaceError(f"{self.plugin.name} games cannot get a replacement font.")
        entry = self.cfg.game(self.game_id)
        if path:
            entry["font"] = os.path.abspath(path)
        else:
            entry.pop("font", None)
        self.cfg.save()
        self.settings = dict(entry)

    def font_report(self, needed: Counter | None = None) -> list[_fonts.FontReport]:
        """One report per font of the game (and the replacement font, labelled "Replacement: …")."""
        needed = self.translated_chars() if needed is None else needed
        sources = list(self.plugin.font_sources(self.install)) if getattr(self.plugin, "font_check", False) else []
        repl = self.replacement_font()
        if repl:
            sources.insert(0, (f"Replacement: {repl}", lambda: _fonts.cmap_of_file(repl)))
        return _fonts.check(sources, needed)

    @staticmethod
    def font_warning(reports: list[_fonts.FontReport], replaceable: bool = True) -> str:
        """One deploy warning when fonts lack characters of the translations ("" = none)."""
        repl = next((r for r in reports if r.label.startswith("Replacement: ")), None)
        if repl is not None:
            if repl.error:
                return f"The replacement font could not be read: {repl.error}"
            return "" if repl.ok else f"The replacement font lacks characters of the translation: {repl.summary(8)}"
        bad = [r for r in reports if r.missing]
        if not bad:
            return ""
        chars = sorted({ch for r in bad for ch in r.missing}, key=lambda ch: -max(r.missing.get(ch, 0) for r in bad))
        return (f"{len(bad)} of the game's {len(reports)} font(s) lack characters of the translation "
                f"({' '.join(chars[:8])}{' …' if len(chars) > 8 else ''}) – they may show as boxes. "
                "Tools › Check fonts… shows which fonts"
                + (" and can set a replacement font." if replaceable else "."))

    # --------------------------------------------------------------- review
    @staticmethod
    def suggestion_for(row: dict, source: str | None = None) -> tuple[str, str]:
        """Best text to offer as a starting point in the review:
        ``("stale"|"last_output"|"previous"|"similar"|"", text)``."""
        return _suggestion(row, source)

    @staticmethod
    def entry_fields(source: str, entry: dict | None, prev_row: dict | None = None) -> dict:
        """Memory-derived fields of a review row for ``source`` (``entry`` may be None/{}).
        ``prev_row`` keeps an already looked-up ``similar`` suggestion while the row is not done."""
        sim = prev_row.get("similar", "") if prev_row else ""
        sim_src = prev_row.get("similar_source", "") if prev_row else ""
        if not entry:
            return {
                "translation": "", "status": "open", "model": "", "provider": "",
                "attempt_model": "", "attempt_provider": "", "backfilled": False,
                "previous": {}, "suggestion": "", "last_output": "", "refused_by": [],
                "fail_reason": "",
                "revalidated": False, "reused_from": "",
                "src_chars": length.count_chars(source), "dst_chars": 0, "max_chars": None,
                "similar": sim, "similar_source": sim_src,
                "suggestion_source": "similar" if sim else "",
                "suggestion_text": sim if sim else "",
            }
        status = entry.get("status", "open")
        done = status in DONE
        if done:
            sim = sim_src = ""
        src_chars = entry["src_chars"] if "src_chars" in entry else length.count_chars(source)
        dst_chars = entry["dst_chars"] if "dst_chars" in entry else length.count_chars(entry.get("dst"))
        # "model"/"provider": maker of the current translation (none without one);
        # "attempt_model": the last model that tried without a result (refused/failed)
        fields = {
            "translation": entry.get("dst", ""),
            "status": status,
            "model": entry.get("model", "") if done else "",
            "provider": entry.get("provider", "") if done else "",
            "attempt_model": "" if done else (entry.get("attempt_model") or entry.get("model", "")),
            "attempt_provider": "" if done else (entry.get("attempt_provider") or entry.get("provider", "")),
            "backfilled": bool(entry.get("backfilled")),
            "previous": dict(entry.get("previous") or {}),
            "suggestion": entry.get("suggestion", ""),
            "last_output": entry.get("last_output", ""),
            "refused_by": list(entry.get("refused_by", [])),
            "fail_reason": entry.get("fail_reason") or "",
            "revalidated": bool(entry.get("revalidated")),
            "reused_from": entry.get("reused_from", ""),
            "src_chars": src_chars,
            "dst_chars": dst_chars,
            "max_chars": entry.get("max_chars"),
            "similar": sim,
            "similar_source": sim_src,
        }
        fields["suggestion_source"], fields["suggestion_text"] = _suggestion(fields, source)
        return fields

    def packages_of(self, source: str) -> list[str]:
        """Names of all scanned packages with the text ``source``."""
        mods, units = self.load_scan()
        return [mods[mid].name for mid, us in units.items()
                if any(u.source == source and u.translatable for u in us)]

    def strings(self, packages=None, similar: bool = True) -> list[dict]:
        """Unique strings of the selection with their memory entry, for the review view.
        ``similar=False`` skips the (slow for 100k strings) lookup of very similar translated
        strings: "similar"/"similar_source" stay empty (the review looks them up per shown row)."""
        units = self.select(packages)
        mods, _ = self.load_scan()
        index = None
        out, seen = [], {}
        entries = self.memory.entries
        entry_fields = self.entry_fields
        for mid, us in units.items():
            name = mods[mid].name
            for u in us:
                if not u.translatable:
                    continue
                if u.source in seen:
                    seen[u.source]["packages"].add(name)
                    continue
                h = text_hash(u.source)
                e = entries.get(h)
                dk = u.def_key
                row = {
                    "source": u.source,
                    "hash": h,
                    **entry_fields(u.source, e),
                    "context": u.context,
                    "rule_keyword": u.rule_keyword,
                    "def": "{} {}".format(*dk) if dk else "",
                    "packages": {name},
                }
                if similar and row["status"] not in DONE and not row["suggestion_source"]:
                    if index is None:
                        index = self.reuse_index()
                    m = self._similar_in(index, u.source)   # nothing better: a very similar translated string
                    if m is not None:
                        row["similar"], row["similar_source"] = m.translation, m.source
                        row["suggestion_source"], row["suggestion_text"] = _suggestion(row)
                seen[u.source] = row
                out.append(row)
        for r in out:
            r["packages"] = sorted(r["packages"])
        return out
