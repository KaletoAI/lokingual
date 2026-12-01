"""Command line interface."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys

from .core import secrets
from .core.config import Config
from .core.llm import AuthError, BadRequest
from .core.workspace import Workspace, WorkspaceError
from .plugins import load_plugins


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
    stale = ws.scan(only_active=a.only_active)
    mods, _ = ws.load_scan()
    print(f"{ws.plugin.name} {ws.install.version}: {len(mods)} packages with text, "
          f"{stale} changed strings marked stale.")
    cmd_status(cfg, a, ws)


def cmd_status(cfg, a, ws=None):
    ws = ws or Workspace(cfg, a.game)
    rows = sorted(ws.status(), key=lambda r: r.todo)
    print(f"\n{'todo':>6} {'done':>6} {'refused':>7} {'stale':>6} {'~tokens':>8}  package")
    for r in rows:
        print(f"{r.todo:6} {r.done:6} {r.refused:7} {r.stale:6} {r.tokens:8}  {r.name}")
    n, t = ws.total_todo()
    print(f"\nTotal to translate (unique): {n} strings, ~{t} input tokens + ~{int(t * 1.3)} output tokens.")


def cmd_translate(cfg, a):
    ws = Workspace(cfg, a.game)
    models = [a.model] + (a.fallback or "").split(",")
    try:
        st = ws.translate(models, a.provider, a.mods, max_batches=a.max, batch_tokens=a.tokens)
    except AuthError as e:
        raise WorkspaceError(f"{e}\nSet the key: lokingual key set {a.provider or cfg.get('default_provider')}")
    except BadRequest as e:
        raise WorkspaceError(str(e))
    print(f"Done: {st.ok} translated, {st.refused} refused, {st.failed} failed in {st.batches} batches; "
          f"tokens {st.usage.prompt_tokens}+{st.usage.completion_tokens}.")
    if st.refused and not a.fallback:
        print("Refused strings stay open. Add a fallback model: --fallback OTHER_MODEL")
    if a.build:
        cmd_build(cfg, a, ws)


def cmd_build(cfg, a, ws=None):
    ws = ws or Workspace(cfg, a.game)
    res = ws.build()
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
            raise WorkspaceError("Empty key – nothing saved.")
        secrets.set_key(a.provider, key)
        print(f"Saved in the system keyring ({secrets.backend_name()}).")
    else:
        secrets.delete_key(a.provider)
        print("deleted")


def cmd_import_legacy(cfg, a):
    ws = Workspace(cfg, a.game)
    with open(a.file, encoding="utf-8") as f:
        pairs = json.load(f)
    n = ws.memory.import_pairs(pairs)
    ws.memory.save()
    print(f"Imported {n} translations.")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lokingual", description="Translate games and game mods with LLMs.")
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
    return p


def main(argv=None):
    cfg = Config()
    p = build_parser()
    a = p.parse_args(argv)
    if a.cmd == "provider" and a.action == "add" and not (a.name and a.url):
        p.error("provider add NAME URL")
    try:
        {"games": cmd_games, "set-path": cmd_set_path, "scan": cmd_scan, "status": cmd_status,
         "translate": cmd_translate, "build": cmd_build, "provider": cmd_provider, "key": cmd_key,
         "import-legacy": cmd_import_legacy}[a.cmd](cfg, a)
    except WorkspaceError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
