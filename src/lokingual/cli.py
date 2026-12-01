"""Command line interface."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys

from .core import secrets
from .core.config import Config, data_dir
from .core.llm import AuthError, BadRequest, OpenAICompatible
from .core.memory import TranslationMemory
from .core.translator import estimate_tokens, translate
from .core.units import ModInfo, TextUnit
from .plugins import load_plugins

LANG_NAMES = {"de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "pl": "Polish", "ru": "Russian",
              "pt-br": "Brazilian Portuguese", "ja": "Japanese", "ko": "Korean", "zh": "Simplified Chinese",
              "nl": "Dutch", "cs": "Czech", "tr": "Turkish", "uk": "Ukrainian", "sv": "Swedish"}


class Workspace:
    """Everything one game needs: plugin, install, scan results, memory."""

    def __init__(self, cfg: Config, game: str):
        plugins = load_plugins()
        if game not in plugins:
            sys.exit(f"Unknown game '{game}'. Available: {', '.join(plugins)}")
        self.cfg, self.plugin = cfg, plugins[game]
        self.settings = dict(cfg.game(game))
        installs = self.plugin.detect(self.settings)
        if not installs:
            sys.exit(f"{self.plugin.name} not found. Set a path: lokingual set-path {game} /path/to/game")
        self.install = installs[0]
        self.lang = cfg["target_language"]
        self.dir = os.path.join(data_dir(), game)
        self.scan_path = os.path.join(self.dir, "scan.json")
        self.memory = TranslationMemory(os.path.join(self.dir, f"memory-{self.lang}.json"), self.lang)

    def load_scan(self) -> tuple[dict[str, ModInfo], dict[str, list[TextUnit]]]:
        if not os.path.exists(self.scan_path):
            sys.exit("No scan yet – run: lokingual scan " + self.plugin.id)
        data = json.load(open(self.scan_path, encoding="utf-8"))
        mods = {m["mod_id"]: ModInfo(**m) for m in data["mods"]}
        units = {k: [TextUnit.from_dict(u) for u in v] for k, v in data["units"].items()}
        return mods, units

    def select(self, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo], wanted: str | None):
        if not wanted:
            return units
        names = {w.strip().lower() for w in wanted.split(",")}
        sel = {k: v for k, v in units.items() if k.lower() in names or mods[k].name.lower() in names}
        if not sel:
            sys.exit(f"No mod matches: {wanted}")
        return sel


def cmd_games(cfg, a):
    for pid, p in load_plugins().items():
        installs = p.detect(cfg.game(pid))
        where = "; ".join(f"{i.path} ({i.version})" for i in installs) or "not found"
        print(f"{pid:12} {p.name:20} {where}")


def cmd_set_path(cfg, a):
    cfg.game(a.game)["game_path"] = os.path.abspath(os.path.expanduser(a.path))
    cfg.save()
    print("saved")


def cmd_scan(cfg, a):
    ws = Workspace(cfg, a.game)
    settings = dict(ws.settings, only_active=a.only_active)
    mods = ws.plugin.list_mods(ws.install, settings)
    units = {}
    for m in mods:
        u = ws.plugin.extract(ws.install, m)
        if u:
            units[m.mod_id] = u
    os.makedirs(ws.dir, exist_ok=True)
    with open(ws.scan_path, "w", encoding="utf-8") as f:
        json.dump({"install": ws.install.path, "version": ws.install.version,
                   "mods": [vars(m) for m in mods if m.mod_id in units],
                   "units": {k: [x.to_dict() for x in v] for k, v in units.items()}}, f, ensure_ascii=False)
    stale = ws.memory.sync(u for v in units.values() for u in v)
    ws.memory.save()
    print(f"{ws.plugin.name} {ws.install.version}: {len(units)} packages with text, {stale} changed strings marked stale.")
    cmd_status(cfg, a)


def cmd_status(cfg, a):
    ws = Workspace(cfg, a.game)
    mods, units = ws.load_scan()
    rows, all_open = [], {}
    for mid, us in units.items():
        c = ws.memory.counts(us)
        todo = ws.memory.pending(us, model="")
        tok = sum(estimate_tokens(t) for t in todo)
        for t in todo:
            all_open[t] = 1
        rows.append((len(todo), c, mods[mid].name, tok))
    print(f"\n{'todo':>6} {'done':>6} {'refused':>7} {'stale':>6} {'~tokens':>8}  package")
    for todo, c, name, tok in sorted(rows, key=lambda r: r[0]):
        print(f"{todo:6} {c['translated'] + c['reviewed']:6} {c['refused']:7} {c['stale']:6} {tok:8}  {name}")
    t = sum(estimate_tokens(x) for x in all_open)
    print(f"\nTotal to translate (unique): {len(all_open)} strings, ~{t} input tokens + ~{int(t * 1.3)} output tokens.")


def _provider(cfg, name):
    name = name or cfg.get("default_provider")
    p = cfg["providers"].get(name)
    if not p:
        sys.exit(f"Unknown provider '{name}'. Add one: lokingual provider add NAME URL")
    return name, OpenAICompatible(p["url"], secrets.get_key(name))


def cmd_translate(cfg, a):
    ws = Workspace(cfg, a.game)
    mods, units = ws.load_scan()
    sel = ws.select(units, mods, a.mods)
    name, prov = _provider(cfg, a.provider)
    models = [a.model] + [m for m in (a.fallback or "").split(",") if m]
    flat = [u for v in sel.values() for u in v]
    try:
        st = translate(flat, ws.memory, prov, models, language=LANG_NAMES.get(ws.lang, ws.lang),
                       token_budget=a.tokens or cfg["batch_tokens"], max_batches=a.max)
    except AuthError as e:
        sys.exit(f"{e}\nSet the key: lokingual key set {name}")
    except BadRequest as e:
        sys.exit(str(e))
    print(f"Done: {st.ok} translated, {st.refused} refused, {st.failed} failed in {st.batches} batches; "
          f"tokens {st.usage.prompt_tokens}+{st.usage.completion_tokens}.")
    if st.refused and len(models) == 1:
        print("Refused strings stay open. Add a fallback model: --fallback OTHER_MODEL")
    if a.build:
        cmd_build(cfg, a)


def cmd_build(cfg, a):
    ws = Workspace(cfg, a.game)
    mods, units = ws.load_scan()
    res = ws.plugin.build(ws.install, units, mods, ws.memory, ws.lang, ws.settings,
                          os.path.join(ws.dir, "backups"))
    print(f"Wrote {res.entries} entries for {len(res.mods)} packages to {res.output_path}")
    if res.backup_path:
        print(f"Previous version backed up to {res.backup_path}")
    for e in res.errors:
        print("XML error:", e)


def cmd_provider(cfg, a):
    if a.action == "add":
        cfg["providers"][a.name] = {"url": a.url}
        if not cfg.get("default_provider"):
            cfg["default_provider"] = a.name
        cfg.save()
        print(f"Provider '{a.name}' saved. Now: lokingual key set {a.name}")
    elif a.action == "list":
        for n, p in cfg["providers"].items():
            mark = "*" if n == cfg.get("default_provider") else " "
            print(f"{mark} {n:15} {p['url']}  key: {'yes' if secrets.get_key(n) else 'no'}")


def cmd_key(cfg, a):
    if a.action == "set":
        key = getpass.getpass(f"API key for {a.provider} (input hidden): ").strip()
        if not key:
            sys.exit("empty key – nothing saved")
        secrets.set_key(a.provider, key)
        print(f"Saved in the system keyring ({secrets.backend_name()}).")
    else:
        secrets.delete_key(a.provider)
        print("deleted")


def cmd_import_legacy(cfg, a):
    ws = Workspace(cfg, a.game)
    pairs = json.load(open(a.file, encoding="utf-8"))
    n = ws.memory.import_pairs(pairs)
    ws.memory.save()
    print(f"Imported {n} translations.")


def main(argv=None):
    cfg = Config()
    p = argparse.ArgumentParser(prog="lokingual", description="Translate game mods with LLMs.")
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("games", help="list plugins and detected installations")
    x = s.add_parser("set-path", help="set the game folder manually")
    x.add_argument("game"); x.add_argument("path")
    x = s.add_parser("scan", help="read all texts of a game")
    x.add_argument("game"); x.add_argument("--only-active", action="store_true")
    x = s.add_parser("status", help="progress per package")
    x.add_argument("game")
    x = s.add_parser("translate", help="translate open strings")
    x.add_argument("game")
    x.add_argument("--model", required=True)
    x.add_argument("--fallback", help="comma separated models used for strings the first model refused")
    x.add_argument("--provider")
    x.add_argument("--mods", help="comma separated package names or folder names")
    x.add_argument("--max", type=int, help="maximum number of batches (for testing)")
    x.add_argument("--tokens", type=int, help="input token budget per batch")
    x.add_argument("--build", action="store_true", help="deploy afterwards")
    x = s.add_parser("build", help="write/deploy the translation")
    x.add_argument("game")
    x = s.add_parser("provider", help="manage LLM endpoints")
    x.add_argument("action", choices=["add", "list"])
    x.add_argument("name", nargs="?"); x.add_argument("url", nargs="?")
    x = s.add_parser("key", help="store an API key in the system keyring")
    x.add_argument("action", choices=["set", "delete"]); x.add_argument("provider")
    x = s.add_parser("import-legacy", help="import an en->target JSON dictionary")
    x.add_argument("game"); x.add_argument("file")
    a = p.parse_args(argv)
    if a.cmd == "provider" and a.action == "add" and not (a.name and a.url):
        p.error("provider add NAME URL")
    {"games": cmd_games, "set-path": cmd_set_path, "scan": cmd_scan, "status": cmd_status,
     "translate": cmd_translate, "build": cmd_build, "provider": cmd_provider, "key": cmd_key,
     "import-legacy": cmd_import_legacy}[a.cmd](cfg, a)


if __name__ == "__main__":
    main()
