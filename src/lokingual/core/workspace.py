"""Service layer shared by CLI and GUI: one game = plugin + install + scan + memory.

Never calls sys.exit; raises WorkspaceError with a user-facing message instead.
Long operations accept ``log`` and ``should_stop`` callbacks so the GUI can run
them in a worker thread.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Callable

from . import secrets
from .config import Config, data_dir
from .llm import OpenAICompatible
from .memory import TranslationMemory
from .translator import RunStats, estimate_tokens, translate
from .units import ModInfo, TextUnit
from ..plugins import load_plugins
from ..plugins.base import BuildResult

LANG_NAMES = {"de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "pl": "Polish", "ru": "Russian",
              "pt-br": "Brazilian Portuguese", "ja": "Japanese", "ko": "Korean", "zh": "Simplified Chinese",
              "nl": "Dutch", "cs": "Czech", "tr": "Turkish", "uk": "Ukrainian", "sv": "Swedish"}


class WorkspaceError(Exception):
    """Error with a message meant for the user."""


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
        self.memory.save()
        self._scan = None
        return stale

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

    def total_todo(self, wanted=None) -> tuple[int, int]:
        """(unique strings, estimated input tokens) still to translate."""
        units = self.select(wanted)
        todo = self.memory.pending([u for v in units.values() for u in v], model="")
        return len(todo), sum(estimate_tokens(t) for t in todo)

    # ------------------------------------------------------------ translate
    def provider(self, name: str | None = None) -> tuple[str, OpenAICompatible]:
        name = name or self.cfg.get("default_provider")
        p = self.cfg["providers"].get(name or "")
        if not p:
            raise WorkspaceError("No LLM provider configured. Add one in the settings "
                                 "(CLI: lokingual provider add NAME URL).")
        return name, OpenAICompatible(p["url"], secrets.get_key(name))

    def translate(self, models: list[str], provider: str | None = None, packages=None,
                  max_batches: int | None = None, batch_tokens: int | None = None,
                  log: Callable[[str], None] = print, should_stop: Callable[[], bool] = lambda: False,
                  max_tokens: int | None = None, on_batch=None) -> RunStats:
        models = [m.strip() for m in models if m and m.strip()]
        if not models:
            raise WorkspaceError("No model selected.")
        _, prov = self.provider(provider)
        units = [u for v in self.select(packages).values() for u in v]
        return translate(units, self.memory, prov, models, language=LANG_NAMES.get(self.lang, self.lang),
                         token_budget=batch_tokens or self.cfg["batch_tokens"], max_batches=max_batches,
                         log=log, should_stop=should_stop, max_tokens=max_tokens, on_batch=on_batch)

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
                row = {"source": u.source, "translation": e.get("dst", ""), "status": e.get("status", "open"),
                       "model": e.get("model", ""), "suggestion": e.get("suggestion", ""),
                       "last_output": e.get("last_output", ""), "refused_by": list(e.get("refused_by", [])),
                       "context": u.context, "packages": {mods[mid].name}}
                seen[u.source] = row
                out.append(row)
        for r in out:
            r["packages"] = sorted(r["packages"])
        return out
