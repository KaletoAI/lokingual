"""Service layer shared by CLI and GUI: one game = plugin + install + scan + memory.

Never calls sys.exit; raises WorkspaceError with a user-facing message instead.
Long operations accept ``log`` and ``should_stop`` callbacks so the GUI can run
them in a worker thread.
"""
from __future__ import annotations

import dataclasses

import json
import os
from collections import Counter
from dataclasses import dataclass
from typing import Callable

from . import masking, reasoning, refusal, secrets
from .config import Config, clean_context, data_dir
from .llm import OpenAICompatible
from .memory import DONE, REFUSED, REVIEWED, STALE, Selection, TranslationMemory
from .rules import RuleIndex
from .translator import RunStats, check_line, estimate_tokens, plan_batches, translate
from .units import ModInfo, TextUnit
from ..plugins import load_plugins
from ..plugins.base import BuildResult

LANG_NAMES = {"de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "pl": "Polish", "ru": "Russian",
              "pt-br": "Brazilian Portuguese", "ja": "Japanese", "ko": "Korean", "zh": "Simplified Chinese",
              "nl": "Dutch", "cs": "Czech", "tr": "Turkish", "uk": "Ukrainian", "sv": "Swedish"}


class WorkspaceError(Exception):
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

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float | None:
        if self.price_in is None or self.price_out is None:
            return None
        return (prompt_tokens * self.price_in + completion_tokens * self.price_out) / 1_000_000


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


def _line_ok(source: str, output: str) -> bool:
    """Revalidation check: only the relaxed placeholder rule can turn an old failure into a good
    line (an output that adds pawn symbols such as [RECIPIENT_pronoun]); outputs that failed for
    other reasons (length, missing line) are not promoted, even if today's check lets them pass."""
    added = masking.placeholders(output) - masking.placeholders(source)
    return bool(added) and check_line(source, output) is None


def _suggestion(row: dict) -> tuple[str, str]:
    """Best text to offer as a starting point in the review: ("stale"|"last_output"|"previous"|"", text).
    stale = translation of the old source text; last_output = what the last failed/attempted run
    returned (not a refusal); previous = the replaced translation (or the one before a reset)."""
    status = row["status"]
    if status == STALE and row.get("suggestion"):
        return "stale", row["suggestion"]
    out = row.get("last_output") or ""
    if status not in DONE and status != REFUSED and out and not refusal.looks_like_refusal(out, row["source"]):
        return "last_output", out
    prev = (row.get("previous") or {}).get("dst") or ""
    if status in DONE:
        return ("previous", prev) if prev and prev != row.get("translation") else ("", "")
    if row.get("suggestion"):
        return "previous", row["suggestion"]
    if prev:
        return "previous", prev
    return "", ""


class Workspace:
    def __init__(self, cfg: Config, game: str):
        plugins = load_plugins()
        if game not in plugins:
            raise WorkspaceError(f"Unknown game '{game}'. Available: {', '.join(plugins)}")
        self.cfg, self.plugin = cfg, plugins[game]
        self.settings = dict(cfg.game(game))
        installs = self.plugin.detect(self.settings)
        if not installs:
            raise WorkspaceError(f"{self.plugin.name} not found. Set the game folder in the settings "
                                 f"(CLI: lokingual set-path {game} /path/to/game).")
        self.install = installs[0]
        self.lang = cfg["target_language"]
        self.dir = os.path.join(data_dir(), game)
        self.scan_path = os.path.join(self.dir, "scan.json")
        try:
            self.memory = TranslationMemory(os.path.join(self.dir, f"memory-{self.lang}.json"), self.lang)
        except ValueError:
            raise WorkspaceError(f"The translation memory in {self.dir} is damaged (invalid JSON). "
                                 f"Restore it from a backup or move it away.") from None
        self._scan: tuple[dict[str, ModInfo], dict[str, list[TextUnit]]] | None = None
        self._rules: RuleIndex | None = None
        # failed entries whose last output passes the current checks (e.g. after a rule change)
        self.revalidated = self.revalidate()

    # ------------------------------------------------------------------ scan
    @property
    def has_scan(self) -> bool:
        """A scan exists and was made from the current installation."""
        if not os.path.exists(self.scan_path):
            return False
        try:
            with open(self.scan_path, encoding="utf-8") as f:
                head = json.load(f).get("install")
        except (OSError, ValueError):
            return False
        return os.path.realpath(head or "") == os.path.realpath(self.install.path)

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
        os.makedirs(self.dir, exist_ok=True)
        tmp = self.scan_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"install": self.install.path, "version": self.install.version,
                       "mods": [vars(m) for m in mods if m.mod_id in units],
                       "units": {k: [x.to_dict() for x in v] for k, v in units.items()}}, f, ensure_ascii=False)
        os.replace(tmp, self.scan_path)
        stale = self.memory.sync(u for v in units.values() for u in v)
        self.revalidated = self.memory.revalidate(_line_ok)
        self.memory.save()
        self._scan, self._rules = None, None
        return stale

    def revalidate(self) -> int:
        """Promote failed entries whose last output now passes the checks; saves if any.
        Returns the number of promoted entries (also done on open and after a scan)."""
        n = self.memory.revalidate(_line_ok)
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
            if os.path.realpath(data.get("install", "")) != os.path.realpath(self.install.path):
                raise WorkspaceError("The last scan was made from a different game folder. Run a new scan.")
            mods = {m["mod_id"]: ModInfo(**m) for m in data["mods"]}
            units = {k: [TextUnit.from_dict(u) for u in v] for k, v in data["units"].items()}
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

    def _units(self, selection: Selection) -> list[TextUnit]:
        return [u for v in self.select(selection.packages).values() for u in v]

    def strings_for(self, selection: Selection | None = None, provider: str | None = None) -> list[str]:
        """Unique source texts a run with ``selection`` and ``provider`` would send (without a
        provider, refused strings count regardless of who refused them)."""
        sel = self._selection(selection)
        model = self.provider_info(provider).model if provider is not None else ""
        return self.memory.select(self._units(sel), sel, model)

    def estimate(self, selection: Selection | None = None, provider: str | None = None) -> tuple[int, int]:
        """(unique strings, estimated input tokens) a run with ``selection``/``provider`` would send."""
        todo = self.strings_for(selection, provider)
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
                            p.get("context"), clean_context(p.get("batch_tokens")))

    def provider(self, name: str | None = None) -> tuple[str, OpenAICompatible]:
        info = self.provider_info(name)
        return info.name, self._client(info.name)

    def _client(self, name: str, url: str | None = None, reasoning_mode: str | None = None) -> OpenAICompatible:
        extra, suffix, _, _ = self.request_options(name, reasoning_mode)
        if url is None:
            url = self.provider_info(name).url
        return OpenAICompatible(url, secrets.get_key(name), extra_body=extra, prompt_suffix=suffix)

    def _pcfg(self, name: str) -> dict:
        p = (self.cfg.get("providers") or {}).get(name)
        return p if isinstance(p, dict) else {}

    def _extra(self, name: str) -> dict:
        """Extra request fields of a provider: tested reasoning switch + manual "request_extra"."""
        return self.request_options(name)[0]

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
        client = OpenAICompatible(info.url, secrets.get_key(info.name))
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
                   batch_tokens: int | None = None) -> tuple[int, int, float, int]:
        """(texts, batches, average texts per batch, estimated input tokens) of a run, for
        "N texts -> ~M batches of ~K texts"."""
        texts = self.strings_for(selection, provider)
        if not texts:
            return 0, 0, 0.0, 0
        batches = plan_batches(texts, self.batch_tokens_for(provider, batch_tokens), self.rule_index(),
                               self.memory)
        return len(texts), len(batches), round(len(texts) / len(batches), 1), \
            sum(estimate_tokens(t) for t in texts)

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

    # ------------------------------------------------------------ translate
    def translate(self, provider: str | None = None, selection: Selection | None = None, *, packages=None,
                  max_batches: int | None = None, batch_tokens: int | None = None,
                  log: Callable[[str], None] = print, should_stop: Callable[[], bool] = lambda: False,
                  max_tokens: int | None = None, on_batch=None, reasoning_mode: str | None = None) -> RunStats:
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
                info = ProviderInfo(info.name, info.url, models[0], None, None, info.context)
        else:
            info = self.provider_info(provider)
        if not info.model:
            raise WorkspaceError(f"Provider '{info.name}' has no model set. Choose one in the settings.")
        _, _, note, mode = self.request_options(info.name, reasoning_mode)
        if note:
            log(note)
        elif mode != "default":
            log(f"reasoning: {mode}" + (" (this run)" if reasoning_mode else ""))
        prov = self._client(info.name, info.url, reasoning_mode)
        return translate(self._units(sel), self.memory, prov, [info.model],
                         language=LANG_NAMES.get(self.lang, self.lang),
                         token_budget=self.batch_tokens_for(info.name, batch_tokens), max_batches=max_batches,
                         log=log, should_stop=should_stop, max_tokens=max_tokens, on_batch=on_batch,
                         selection=sel, provider_name=info.name, rules=self.rule_index())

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
        return self.plugin.build(self.install, units, mods, self.memory, self.lang, self.settings,
                                 os.path.join(self.dir, "backups"))

    # --------------------------------------------------------------- review
    def strings(self, packages=None) -> list[dict]:
        """Unique strings of the selection with their memory entry, for the review view."""
        units = self.select(packages)
        mods, _ = self.load_scan()
        out, seen = [], {}
        for mid, us in units.items():
            for u in us:
                if not u.translatable:
                    continue
                if u.source in seen:
                    seen[u.source]["packages"].add(mods[mid].name)
                    continue
                e = self.memory.get(u.source) or {}
                status = e.get("status", "open")
                done = status in DONE
                # "model"/"provider": maker of the current translation (none without one);
                # "attempt_model": the last model that tried without a result (refused/failed)
                attempt = "" if done else (e.get("attempt_model") or e.get("model", ""))
                row = {"source": u.source, "translation": e.get("dst", ""), "status": status,
                       "model": e.get("model", "") if done else "", "provider": e.get("provider", "") if done else "",
                       "attempt_model": attempt,
                       "attempt_provider": "" if done else (e.get("attempt_provider") or e.get("provider", "")),
                       "backfilled": bool(e.get("backfilled")), "previous": dict(e.get("previous") or {}),
                       "suggestion": e.get("suggestion", ""),
                       "last_output": e.get("last_output", ""), "refused_by": list(e.get("refused_by", [])),
                       "revalidated": bool(e.get("revalidated")),
                       "context": u.context, "rule_keyword": u.rule_keyword,
                       "def": "{} {}".format(*u.def_key) if u.def_key else "", "packages": {mods[mid].name}}
                row["suggestion_source"], row["suggestion_text"] = _suggestion(row)
                seen[u.source] = row
                out.append(row)
        for r in out:
            r["packages"] = sorted(r["packages"])
        return out
