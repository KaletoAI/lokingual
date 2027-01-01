"""Command line interface."""
from __future__ import annotations

import argparse
import getpass
import json
import math
import os
import shlex
import sqlite3
import sys
import time

from .core import llm as _llm
from .core import reasoning, secrets
from .core.config import (PARALLEL_MAX, PARALLEL_MIN, RPM_MAX, _UNSET, Config, add_single_game, clean_context,
                          clean_parallel, clean_rpm, find_game_by_path, game_data_dir, game_display_name, game_ids,
                          game_plugin_id, is_game_added, is_instance_id, is_multi_instance, remove_game)
from .core.errors import LokingualError
from .core.exchange import FORMAT as EXCHANGE_FORMAT
from .core.games import (FIND_DEPTH, WORD_WRAP_MODES, add_detected, add_installs, detect_games, explain_folder,
                         find_game_installs, migrate_single_instance_games, probe_game, supports_word_wrap)
from .core.llm import AuthError, ProviderError
from .core.memory import REVIEWED, STATUSES, TODO, TRANSLATED, Selection, TranslationMemory
from .core.workspace import _CFG, LANG_NAMES, Workspace, WorkspaceError
from .plugins import load_plugins


def cmd_games(cfg, a):
    plugins = load_plugins()
    added_ids = game_ids(cfg, plugins)
    for gid in added_ids:
        p = plugins[game_plugin_id(gid)]
        try:
            installs = p.detect(dict(cfg.game(gid)))
        except Exception as e:                       # one broken game must not hide the others
            where = f"detection failed: {e}"
        else:
            where = "; ".join(f"{i.path} ({i.version})" for i in installs) or "not found"
        print(f"{gid:12} {game_display_name(cfg, plugins, gid):20} {where} [added]")
    for pid, p in plugins.items():
        if any(game_plugin_id(g) == pid for g in added_ids):
            continue
        if is_multi_instance(p):
            print(f"{pid:12} {p.name:20} no game added (lokingual game add {pid} /path/to/game)")
            continue
        try:
            installs = p.detect({})
        except Exception as e:
            where = f"detection failed: {e}"
            hint = f"lokingual game add {pid} /path/to/game"
        else:
            where = "; ".join(f"{i.path} ({i.version})" for i in installs) or "not found"
            hint = f"lokingual game add {pid}" if installs else f"lokingual game add {pid} /path/to/game"
        print(f"{pid:12} {p.name:20} {where} (not added – {hint})")


def cmd_game(cfg, a):
    plugins = load_plugins()
    if a.action == "list":
        ids = game_ids(cfg, plugins)
        if not ids:
            print("No games added. Add one: lokingual game add /path/to/game")
        for gid in ids:
            path = cfg.game(gid).get("game_path", "")
            if not path and not is_instance_id(gid):
                try:
                    found = plugins[game_plugin_id(gid)].detect(dict(cfg.game(gid)))
                except Exception:
                    found = []
                path = found[0].path if found else ""
            print(f"{gid}\t{game_display_name(cfg, plugins, gid)}\t{path}")
        return
    if a.action == "remove":
        if not a.target or a.path:
            raise WorkspaceError("Usage: lokingual game remove GAME_ID")
        name = game_display_name(cfg, plugins, a.target)
        try:
            remove_game(cfg, a.target)
        except KeyError:
            plugin = plugins.get(a.target)
            if plugin is not None and not is_multi_instance(plugin):
                raise WorkspaceError(
                    f"{plugin.name or a.target} is not added yet: lokingual game add {a.target} [path]"
                ) from None
            raise WorkspaceError(f"Unknown game '{a.target}'. Added: "
                                 f"{', '.join(game_ids(cfg, plugins)) or 'none'}") from None
        cfg.save()
        print(f"Removed '{name}' ({a.target}) from Lokingual. Its translation memory and scan stay on disk "
              f"in {game_data_dir(a.target)}; the game folder is not touched.")
        return
    # add PATH (the plugin is found automatically) or add PLUGIN [PATH]
    if not a.target:
        raise WorkspaceError("Usage: lokingual game add /path/to/game  (or: lokingual game add PLUGIN [PATH])")
    plugin = plugins.get(a.target)
    if plugin is None and not a.path:
        folder = os.path.abspath(os.path.expanduser(a.target))
        if os.path.isfile(folder):                  # the game's executable
            folder = os.path.dirname(folder)
        if os.path.isdir(folder):
            _add_detected_games(cfg, plugins, folder)
            return
        if os.sep in a.target or "/" in a.target:
            raise WorkspaceError(f"{folder} is not a folder.")
    if plugin is None:
        raise WorkspaceError(f"Unknown plugin '{a.target}'. Available: {', '.join(sorted(plugins)) or 'none'}")
    if not is_multi_instance(plugin):
        if is_game_added(cfg, plugin.id):
            print(f"{plugin.name} is already added.")
            print("No new game added.")
            return
        if a.path:
            folder = os.path.abspath(os.path.expanduser(a.path))
            inst = probe_game(plugin, folder)
            if inst is None:
                raise WorkspaceError(f"No {plugin.name} game found in {folder}.")
            add_single_game(cfg, plugin.id, inst.path)
        else:
            installs = plugin.detect({})
            if not installs:
                raise WorkspaceError(
                    f"{plugin.name} was not found automatically. Give the game folder: "
                    f"lokingual game add {plugin.id} /path/to/game"
                )
            inst = installs[0]
            add_single_game(cfg, plugin.id)
        cfg.save()
        print(f"{plugin.id}\t{game_display_name(cfg, plugins, plugin.id)}\t{inst.path}")
        return
    if not a.path:
        raise WorkspaceError(f"Usage: lokingual game add {a.target} /path/to/game")
    folder = os.path.abspath(os.path.expanduser(a.path))
    inst = probe_game(plugin, folder)
    installs = [inst] if inst is not None else find_game_installs(plugin, folder)
    if not installs:
        raise WorkspaceError("\n".join([f"No {plugin.name} game found in {folder} (searched up to {FIND_DEPTH} folder "
                                        f"levels deep).", *explain_folder([plugin], folder)]))
    added, notes = add_installs(cfg, plugin, installs)
    for n in notes:
        print(n)
    if added:
        cfg.save()
    for gid in added:
        print(f"{gid}\t{game_display_name(cfg, plugins, gid)}\t{cfg.game(gid)['game_path']}")
    if not added:
        print("No new game added.")


def _add_detected_games(cfg, plugins, folder: str) -> None:
    found = detect_games(plugins, folder)
    if not found.games:
        raise WorkspaceError("\n".join([f"No supported game found in {folder} (searched up to {FIND_DEPTH} folder "
                                        f"levels deep).", *found.notes]))
    by_path: dict[str, list[str]] = {}
    for plugin, inst in found.games:
        by_path.setdefault(inst.path, []).append(plugin.id)
    for path, pids in by_path.items():
        if len(pids) > 1:
            found.notes.append(f"Several plugins know {path}. Choose one: "
                               + " or ".join(f'lokingual game add {pid} "{path}"' for pid in pids))
    added, notes = add_detected(cfg, [g for g in found.games if len(by_path[g[1].path]) == 1])
    for n in found.notes + notes:
        print(n)
    if added:
        cfg.save()
    for gid in added:
        print(f"{gid}\t{game_display_name(cfg, plugins, gid)}\t{cfg.game(gid)['game_path']}")
    if not added:
        print("No new game added.")


def _check_game(cfg, game: str) -> None:
    plugins = load_plugins()
    available = game_ids(cfg, plugins)
    if game not in available:
        plugin = plugins.get(game)
        if plugin is not None:
            if is_multi_instance(plugin):
                raise WorkspaceError(f"{plugin.name} handles several games: add each with "
                                     f"lokingual game add {game} /path/to/game")
            raise WorkspaceError(f"{plugin.name or game} is not added yet: lokingual game add {game} [path]")
        raise WorkspaceError(f"Unknown game '{game}'. Available: {', '.join(available) or 'none'}")


def cmd_set_path(cfg, a):
    plugins = load_plugins()
    plugin = plugins.get(a.game)
    if plugin is not None and is_multi_instance(plugin):
        raise WorkspaceError(f"{plugin.name} handles several games: add each with "
                             f"lokingual game add {a.game} /path/to/game")
    _check_game(cfg, a.game)
    path = os.path.abspath(os.path.expanduser(a.path))
    if is_instance_id(a.game):
        p = plugins[game_plugin_id(a.game)]
        inst = probe_game(p, path)
        if inst is None:
            raise WorkspaceError(f"No {p.name} game found in {path}.")
        other = find_game_by_path(cfg, p.id, inst.path)
        if other is not None and other != a.game:
            raise WorkspaceError(f"{inst.path} is already configured as '{other}'.")
        path = inst.path
    cfg.game(a.game)["game_path"] = path
    cfg.save()
    print("saved")


def cmd_set_option(cfg, a):
    _check_game(cfg, a.game)
    val = (a.value or "").strip().lower()
    if a.option == "use_reference":
        if val not in ("on", "off"):
            raise WorkspaceError("Invalid value for use_reference: use 'on' or 'off'.")
        enabled = val == "on"
        cfg.game(a.game)["use_reference"] = enabled
        cfg.save()
        print(f"{a.game}: use_reference = {'on' if enabled else 'off'}")
        return
    if a.option == "word_wrap":
        plugins = load_plugins()
        plugin = plugins[game_plugin_id(a.game)]
        if not supports_word_wrap(plugin):
            raise WorkspaceError(f"{game_display_name(cfg, plugins, a.game)} does not support word_wrap.")
        if val not in WORD_WRAP_MODES:
            raise WorkspaceError("Invalid value for word_wrap: use 'auto', 'wordwrap' or 'off'.")
        cfg.game(a.game)["word_wrap"] = val
        cfg.save()
        print(f"{a.game}: word_wrap = {val}")
        return
    raise WorkspaceError(f"Unknown option '{a.option}'. Available: use_reference, word_wrap")


def _open_workspace(cfg, game: str) -> Workspace:
    ws = Workspace(cfg, game)
    if ws.memory_note:
        print(f"Note: {ws.memory_note}", file=sys.stderr)
    return ws


def cmd_scan(cfg, a):
    ws = _open_workspace(cfg, a.game)
    stale = ws.scan(only_active=a.only_active)
    mods, _ = ws.load_scan()
    print(f"{ws.plugin.name} {ws.install.version}: {len(mods)} packages with text, "
          f"{stale} changed strings marked stale.")
    cmd_status(cfg, a, ws)


def cmd_status(cfg, a, ws=None):
    ws = ws or _open_workspace(cfg, a.game)
    rows = sorted(ws.status(), key=lambda r: r.todo)
    print(f"\n{'todo':>6} {'done':>6} {'refused':>7} {'stale':>6} {'~tokens':>8}  package")
    for r in rows:
        print(f"{r.todo:6} {r.done:6} {r.refused:7} {r.stale:6} {r.tokens:8}  {r.name}")
    n, t = ws.total_todo()
    print(f"\nTotal to translate (unique): {n} strings, ~{t} input tokens + ~{int(t * 1.3)} output tokens.")


def _split(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def _provider_for_model(cfg, model: str) -> str:
    names = [n for n in cfg.provider_names() if cfg.provider(n).get("model") == model]
    if len(names) == 1:
        return names[0]
    if not names:
        raise WorkspaceError(f"No provider uses model '{model}'. Add one: "
                             f"lokingual provider add NAME URL --model {model}")
    raise WorkspaceError(f"Several providers use model '{model}' ({', '.join(names)}). Choose one with --provider.")


def selection_from_args(a, cfg=None) -> Selection:
    explicit = bool(a.status)
    models = (set(_split(a.model_filter)) or {""}) if a.model_filter is not None else None
    refused_by = None
    refused_items = _split(getattr(a, "refused_by", None))
    if refused_items:
        names = set(cfg.provider_names()) if cfg is not None else set()
        refused_by = set()
        for v in refused_items:
            if v in names:
                m = cfg.provider(v)["model"]
                if not m:
                    raise WorkspaceError(f"Provider '{v}' has no model set.")
                refused_by.add(m)
            else:
                refused_by.add(v)
    if explicit:
        statuses = set(_split(a.status))
        unknown = statuses - set(STATUSES)
        if unknown:
            raise WorkspaceError(f"Unknown status: {', '.join(sorted(unknown))}. Known: {', '.join(STATUSES)}")
        if REVIEWED in statuses and not a.include_reviewed:
            raise WorkspaceError("Re-translating reviewed (hand-checked) strings replaces your own work. "
                                 "Add --include-reviewed to really do that.")
        if models is not None and not (statuses & {TRANSLATED, REVIEWED}):
            print("Warning: --model-filter only applies to translated/reviewed strings; add "
                  "--status translated to re-translate them.", file=sys.stderr)
    elif refused_by is not None:
        statuses = set(TODO) | {TRANSLATED} | ({REVIEWED} if a.include_reviewed else set())
    elif models is not None:
        statuses = {TRANSLATED}
        print("Note: --model-filter without --status re-translates translated strings of these models "
              "(--status translated).", file=sys.stderr)
    else:
        statuses = set(TODO)
    return Selection(statuses, models, _split(a.mods) or None, bool(a.include_reviewed), refused_by=refused_by,
                     src_min=getattr(a, "min_chars", None), src_max=getattr(a, "max_chars", None))


def _retry_hint(a, provider: str) -> str:
    """Command that translates exactly what ``provider`` refused (same statuses/packages) elsewhere."""
    parts = ["lokingual", "translate", a.game, "--provider", "OTHER", "--refused-by", provider]
    if a.status:
        parts += ["--status", a.status]
    if getattr(a, "model_filter", None) is not None:
        parts += ["--model-filter", a.model_filter]
    if a.include_reviewed:
        parts.append("--include-reviewed")
    if a.mods:
        parts += ["--mods", a.mods]
    if getattr(a, "min_chars", None) is not None:
        parts += ["--min-chars", str(a.min_chars)]
    if getattr(a, "max_chars", None) is not None:
        parts += ["--max-chars", str(a.max_chars)]
    return " ".join(p if p == "OTHER" else shlex.quote(p) for p in parts)


def cmd_translate(cfg, a):
    if a.fallback:
        raise WorkspaceError("--fallback is no longer supported: a run uses exactly one provider. "
                             "Run again with --provider OTHER for the refused strings.")
    par = _parallel(getattr(a, "parallel", None), unset=None)
    provider = a.provider
    if a.model:
        found = _provider_for_model(cfg, a.model)
        if provider and provider != found:
            raise WorkspaceError(f"Provider '{provider}' does not use model '{a.model}'.")
        provider = found
    ws = _open_workspace(cfg, a.game)
    sel = selection_from_args(a, cfg)
    name = ws.provider_info(provider).name
    if getattr(a, "no_length_limit", False):
        length_rule: object = None
    elif getattr(a, "max_length_percent", None) is not None:
        length_rule = a.max_length_percent
    else:
        length_rule = _CFG
    n, batches, avg, _ = ws.batch_plan(sel, name, a.tokens, length_rule=length_rule)
    if n:
        print(f"{n} texts -> ~{batches} batches of ~{avg:g} texts")
    try:
        st = ws.translate(name, sel, max_batches=a.max, batch_tokens=a.tokens, length_rule=length_rule,
                          parallel=par)
    except AuthError as e:
        extra = f"\nKeyring error: {secrets.last_error}" if secrets.last_error else ""
        raise WorkspaceError(f"{e}{extra}\nSet the key: lokingual key set {name}") from None
    except ProviderError as e:
        raise WorkspaceError(str(e)) from None
    cached = f", cache read {st.usage.cache_read_tokens}" if st.usage.cache_read_tokens > 0 else ""
    over = f", {st.too_long} too long (over their length limit)" if st.too_long else ""
    print(f"Done: {st.ok} translated, {st.refused} refused, {st.failed} failed in {st.batches} batches; "
          f"tokens {st.usage.prompt_tokens}+{st.usage.completion_tokens}{cached}{over}.")
    for line in st.failure_lines():
        print(line)
    if st.refused_texts:
        others = [n for n in cfg.provider_names() if n != name]
        hint = f" (e.g. {', '.join(others[:3])})" if others else ""
        print(f"{len(st.refused_texts)} strings were refused by {name}. Translate them with another "
              f"provider{hint}: {_retry_hint(a, name)}")
    if st.ok == 0 and st.failed:
        sys.exit(1)
    if a.build:
        cmd_build(cfg, a, ws)


def cmd_build(cfg, a, ws=None):
    ws = ws or _open_workspace(cfg, a.game)
    res = ws.build()
    print(f"Wrote {res.entries} entries for {len(res.mods)} packages to {res.output_path}")
    if res.backup_path:
        print(f"Previous version backed up to {res.backup_path}")
    for w in getattr(res, "warnings", []):
        print("Warning:", w)
    for e in res.errors:
        print("XML error:", e)
    if res.errors:
        sys.exit(1)


def _price(a):
    if a.price_in is None and a.price_out is None:
        return None
    if a.price_in is None or a.price_out is None:
        raise WorkspaceError("Give both --price-in and --price-out (USD per 1M tokens).")
    return {"in": a.price_in, "out": a.price_out}


def _temperature(value: str | None):
    if value is None:
        return _UNSET
    s = value.strip()
    if s.lower() == "default":
        return None
    try:
        val = float(s)
    except ValueError:
        raise WorkspaceError("Give a temperature between 0 and 2, or 'default'.") from None
    if not math.isfinite(val) or val < _llm.TEMP_MIN or val > _llm.TEMP_MAX:
        raise WorkspaceError("Give a temperature between 0 and 2, or 'default'.")
    return val


def _parallel(value: int | None, unset=_UNSET):
    if value is None:
        return unset
    if isinstance(value, bool) or value < PARALLEL_MIN or value > PARALLEL_MAX:
        raise WorkspaceError(f"Give --parallel between {PARALLEL_MIN} and {PARALLEL_MAX}.")
    return value


def _rpm(value: int | None):
    if value is None:
        return _UNSET
    if isinstance(value, bool) or value < 0 or value > RPM_MAX:
        raise WorkspaceError(f"Give --rpm between 0 (no limit) and {RPM_MAX}.")
    return value or None                # 0: no limit (also on duplicate: not copied)


def cmd_provider(cfg, a):
    if a.action == "add":
        if a.name in cfg.provider_names():
            raise WorkspaceError(f"Provider '{a.name}' already exists.")
        price = _price(a)
        temp = _temperature(a.temperature)
        par = _parallel(a.parallel)
        api = a.api or _llm.default_api(a.url)
        if api == "anthropic":
            url, note = a.url, None
        else:
            url, note = _llm.resolve_api_url(a.url, secrets.get_key(a.name))
        stored_api = api if (a.api is not None or api != "openai") else _UNSET
        try:
            cfg.set_provider(a.name, url, a.model or "", price, a.context,
                             temperature=temp, api=stored_api, parallel=par, rpm=_rpm(a.rpm))
        except ValueError as e:
            raise WorkspaceError(str(e)) from None
        cfg.save()
        if note:
            print(note)
        if not a.model:
            print("Note: no model set (--model). Translation needs one.")
        print(f"Provider '{a.name}' saved. Now: lokingual key set {a.name}")
    elif a.action == "duplicate":
        if a.name not in cfg.provider_names():
            raise WorkspaceError(f"Unknown provider '{a.name}'.")
        dup_api = a.api if a.api is not None else _UNSET
        par = _parallel(a.parallel)
        try:
            new, copied = cfg.duplicate_provider(a.name, a.url, a.model, _price(a), a.context,
                                                 temperature=_temperature(a.temperature), api=dup_api,
                                                 parallel=par, rpm=_rpm(a.rpm))
        except ValueError as e:
            raise WorkspaceError(str(e)) from None
        cfg.save()
        print(f"Provider '{new}' saved (model {cfg.provider(new)['model'] or '-'}).")
        if not copied:
            print(f"The API key was not copied. Set it: lokingual key set {new}")
    elif a.action == "reasoning":
        _known(cfg, a.name)
        if a.url:
            try:
                reasoning.set_mode(cfg["providers"][a.name], a.url)
            except ValueError as e:
                raise WorkspaceError(f"{e} (modes: {', '.join(reasoning.MODES)})") from None
            cfg.save()
        st = reasoning.state(cfg.provider(a.name))
        print(f"reasoning: {st.mode} (applied: {st.effective}); tested: {st.tested or 'never'}"
              + (f" with {st.model}" if st.model else "") + f"; available: {', '.join(st.modes)}")
        if st.note:
            print(st.note)
    elif a.action == "test-reasoning":
        _known(cfg, a.name)
        p = cfg.provider(a.name)
        if _llm.provider_api(p) == "anthropic":
            print(reasoning.CLAUDE_NO_TEST_MSG)
            return
        if not p["model"]:
            raise WorkspaceError(f"Provider '{a.name}' has no model set.")
        est = reasoning.estimate_probe_cost(p.get("price"), not a.no_effort)
        cost = f", at most ${est.usd:.4f}" if est.usd is not None else ""
        print(f"Testing reasoning switches of {p['model']}: up to {est.requests} tiny requests{cost}.")
        if not a.yes and not _confirm():
            print("Nothing sent.")
            return
        lang = LANG_NAMES.get(cfg["target_language"], cfg["target_language"])
        key = secrets.get_key(a.name)
        url, note = _llm.resolve_api_url(p["url"], key)
        if note:
            cfg["providers"][a.name]["url"] = url
            cfg.save()
            print(note)
            print(f"Updated provider '{a.name}' URL to {url}.")
        elif len(_llm.api_url_candidates(url)) > 1:
            print(f"Note: URL {url} has no API path (such as /v1); "
                  f"if requests fail with 404, try {_llm.api_url_candidates(url)[1]}.")
        try:
            client = _llm.make_client({**p, "url": url}, key)
            _llm.attach_run(client, None, print)
            res = reasoning.probe(client, p["model"], language=lang, include_effort=not a.no_effort, log=print)
        except AuthError as e:
            extra = f"\nKeyring error: {secrets.last_error}" if secrets.last_error else ""
            raise WorkspaceError(f"{e}{extra}\nSet the key: lokingual key set {a.name}") from None
        except ProviderError as e:
            raise WorkspaceError(str(e)) from None
        for line in res.summary():
            print(" ", line)
        cfg["providers"][a.name]["reasoning"] = res.to_config(a.mode)
        cfg.save()
        print(f"Saved. Reasoning mode: {cfg['providers'][a.name]['reasoning']['mode']}")
    elif a.action == "batch":
        _known(cfg, a.name)
        entry = cfg["providers"][a.name]
        if a.url is not None:
            v = clean_context(a.url) if a.url not in ("0", "default") else None
            if v is None and a.url not in ("0", "default"):
                raise WorkspaceError("Give a positive number of tokens, or 0 for the default.")
            if v is None:
                entry.pop("batch_tokens", None)
            else:
                entry["batch_tokens"] = v
            cfg.save()
        own = entry.get("batch_tokens")
        print(f"batch size of {a.name}: {own or cfg['batch_tokens']} tokens" + ("" if own else " (default)"))
    elif a.action == "list":
        missing = set(cfg.get("keys_to_reenter") or [])
        keyring_err = None
        for n in cfg.provider_names():
            p = cfg.provider(n)
            mark = "*" if n == cfg.get("default_provider") else " "
            price = p.get("price")
            price = f"  ${price['in']:g}/${price['out']:g} per 1M" if price else ""
            secrets.last_error = None
            if secrets.has_env_key(n):
                key = "env"
            elif secrets.get_key(n):
                key = "keyring"
            elif n in missing:
                key = "re-enter!"
            else:
                key = "no"
            if secrets.last_error and keyring_err is None:
                keyring_err = secrets.last_error
            api = _llm.provider_api(p)
            if api == "anthropic":
                detail = f"api: {api}"
            else:
                temp = _llm.provider_temperature(p)
                temp_str = "default" if temp is None else f"{temp:g}"
                detail = f"api: {api}  temp: {temp_str}"
            detail += f"  parallel: {clean_parallel(p.get('parallel'), 1)}"
            if clean_rpm(p.get("rpm"), None):
                detail += f"  rpm: {clean_rpm(p.get('rpm'))}"
            print(f"{mark} {n:20} {p['model'] or '-':30} {p['url']}  {detail}  key: {key}{price}")
        if keyring_err:
            print(f"Warning: {keyring_err}", file=sys.stderr)


def _known(cfg, name):
    if not name or name not in cfg.provider_names():
        raise WorkspaceError(f"Unknown provider '{name}'.")


def _confirm() -> bool:
    try:
        return input("Continue? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_backfill_model(cfg, a):
    ws = _open_workspace(cfg, a.game)
    info = ws.provider_info(a.provider)
    if not info.model:
        raise WorkspaceError(f"Provider '{info.name}' has no model set.")
    n = ws.backfill_count()
    if not n:
        print("No translated strings without a known model.")
        return
    print(f"{n} translated strings have no recorded model. They will be marked as translated by "
          f"{info.model} ({info.name}). Reviewed strings are not changed.")
    if not a.yes and not _confirm():
        print("Nothing changed.")
        return
    print(f"Updated {ws.backfill_model(info.name)} strings.")


def cmd_key(cfg, a):
    if a.action == "set":
        _known(cfg, a.provider)
        if secrets.has_env_key(a.provider):
            print(f"Warning: {secrets.env_name(a.provider)} is set in the environment and overrides the keyring.",
                  file=sys.stderr)
        key = getpass.getpass(f"API key for {a.provider} (input hidden): ").strip()
        if not key:
            raise WorkspaceError("Empty key – nothing saved.")
        secrets.set_key(a.provider, key)
        if a.provider in (cfg.get("keys_to_reenter") or []):
            cfg.key_entered(a.provider)
            cfg.save()
        print(f"Saved in the system keyring ({secrets.backend_name()}).")
    else:
        if secrets.has_env_key(a.provider):
            print(f"Warning: {secrets.env_name(a.provider)} is set in the environment and overrides the keyring.",
                  file=sys.stderr)
        secrets.delete_key(a.provider)
        print("deleted")


def cmd_import_legacy(cfg, a):
    ws = _open_workspace(cfg, a.game)
    try:
        with open(a.file, encoding="utf-8") as f:
            pairs = json.load(f)
    except (OSError, UnicodeDecodeError) as e:
        raise WorkspaceError(f"Cannot read {a.file}: {e}") from None
    except json.JSONDecodeError as e:
        raise WorkspaceError(f"{a.file} is not valid JSON: {e}") from None
    if isinstance(pairs, dict) and pairs.get("format") == EXCHANGE_FORMAT:
        raise WorkspaceError(
            f"{a.file} is a Lokingual exchange file (.lokingual.json) – use the exchange import instead."
        )
    try:
        n = ws.memory.import_pairs(pairs)
    except ValueError as e:
        raise WorkspaceError(f"{a.file}: {e}") from None
    ws.memory.save()
    print(f"Imported {n} translations.")


def cmd_memory(cfg, a):
    plugins = load_plugins()
    _check_game(cfg, a.game)
    if plugins[game_plugin_id(a.game)].detect(dict(cfg.game(a.game))):
        ws = _open_workspace(cfg, a.game)
        mem, mem_dir, lang = ws.memory, ws.dir, ws.lang
    else:
        lang = cfg["target_language"]
        mem_dir = game_data_dir(a.game)
        try:
            mem = TranslationMemory(os.path.join(mem_dir, f"memory-{lang}.sqlite"), lang, game=a.game)
        except (sqlite3.DatabaseError, ValueError):
            raise WorkspaceError(f"The translation memory in {mem_dir} is damaged. "
                                 f"Restore it from a backup or move it away.") from None
        if mem.migrated_from is not None:
            kept = mem._migrated_to or f"{mem.migrated_from}.migrated"
            print(f"Note: Translation memory converted to SQLite: {len(mem.entries)} strings "
                  f"(old file kept as {kept})", file=sys.stderr)
    ext = "json" if a.json else "sqlite"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = (
        os.path.expanduser(a.path)
        if a.path
        else os.path.join(mem_dir, f"memory-{lang}.backup-{stamp}.{ext}")
    )
    try:
        if a.json:
            mem.export_json(dest)
        else:
            mem.backup(dest)
    except (OSError, ValueError, sqlite3.Error) as e:
        raise WorkspaceError(f"Cannot back up translation memory to {dest}: {e}") from None
    print(dest)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lokingual", description="Translate games and game mods with LLMs.")
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("games", help="list games and detected installations")
    x = s.add_parser("game", help="add, list or remove games")
    x.add_argument("action", choices=["add", "list", "remove"],
                   help="add PATH: add the game in PATH, its plugin is found automatically; "
                        "add PLUGIN [PATH]: with this plugin; list; remove GAME_ID")
    x.add_argument("target", nargs="?", help="add: game folder (or a folder with several games), or a plugin id as listed by "
                                                  "'lokingual games'; remove: game id")
    x.add_argument("path", nargs="?", help="add PLUGIN: game folder (not needed for games found in Steam)")
    x = s.add_parser("set-path", help="set the game folder manually")
    x.add_argument("game"); x.add_argument("path")
    x = s.add_parser("set-option", help="set a per-game option")
    x.add_argument("game")
    x.add_argument("option", choices=["use_reference", "word_wrap"],
                   help="option name (use_reference, word_wrap)")
    x.add_argument("value", help="use_reference: on|off; word_wrap: auto|wordwrap|off")
    x = s.add_parser("scan", help="read all texts of a game")
    x.add_argument("game"); x.add_argument("--only-active", action="store_true")
    x = s.add_parser("status", help="progress per package")
    x.add_argument("game")
    x = s.add_parser("translate", help="translate open strings (or re-translate a selection)")
    x.add_argument("game")
    x.add_argument("--provider", help="provider to use (one provider = one model); default: the default provider")
    x.add_argument("--model", help="use the provider with this model (must be unambiguous)")
    x.add_argument("--fallback", help=argparse.SUPPRESS)
    x.add_argument("--status", help=f"comma separated states to (re)translate: {','.join(STATUSES)} "
                                    f"(default: open,failed,stale,refused)")
    x.add_argument("--model-filter", help="comma separated models: only re-translate translations made by them "
                                          "('' or legacy = unknown model); without --status: "
                                          "--status translated")
    x.add_argument("--refused-by", help="comma separated providers or models: only strings they refused "
                                        "(e.g. to retry them with another --provider)")
    x.add_argument("--include-reviewed", action="store_true",
                   help="allow re-translating hand-reviewed strings (status 'reviewed')")
    x.add_argument("--mods", help="comma separated package names or folder names")
    x.add_argument("--min-chars", type=int, metavar="N", help="only strings with at least N source characters")
    x.add_argument("--max-chars", type=int, metavar="N", help="only strings with at most N source characters")
    x.add_argument("--max", type=int, help="maximum number of batches (for testing)")
    x.add_argument("--tokens", type=int, help="input token budget per batch")
    x.add_argument("--parallel", type=int, metavar="N",
                   help=f"parallel requests for this run ({PARALLEL_MIN}..{PARALLEL_MAX})")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--max-length-percent", type=int, metavar="N",
                   help="maximum translation length as source + N %% (overrides config)")
    g.add_argument("--no-length-limit", action="store_true",
                   help="do not set a maximum translation length for this run")
    x.add_argument("--build", "--deploy", dest="build", action="store_true", help="deploy afterwards")
    x = s.add_parser("build", aliases=["deploy"], help="write/deploy the translation")
    x.add_argument("game")
    x = s.add_parser("backfill-model", help="record a model for translations made before models were tracked")
    x.add_argument("game")
    x.add_argument("--provider", help="provider whose model is recorded (default: the default provider)")
    x.add_argument("-y", "--yes", action="store_true", help="do not ask")
    x = s.add_parser("provider", help="manage LLM endpoints (one provider = one model)")
    x.add_argument("action", choices=["add", "list", "duplicate", "reasoning", "test-reasoning", "batch"],
                   help="reasoning NAME [MODE]: show/set default|off|low|medium|high; "
                        "test-reasoning NAME: find the working reasoning switch; batch NAME [TOKENS]: own batch size")
    x.add_argument("name", nargs="?", help="add: NAME, duplicate: SOURCE")
    x.add_argument("url", nargs="?", help="add: URL, duplicate: NEW name (optional), reasoning: MODE, "
                                          "batch: TOKENS (0 = default)")
    x.add_argument("--mode", choices=reasoning.MODES, help="test-reasoning: mode to store (default: off if found)")
    x.add_argument("--no-effort", action="store_true", help="test-reasoning: skip the effort levels")
    x.add_argument("-y", "--yes", action="store_true", help="test-reasoning: do not ask")
    x.add_argument("--model")
    x.add_argument("--price-in", type=float, help="USD per 1M input tokens")
    x.add_argument("--price-out", type=float, help="USD per 1M output tokens")
    x.add_argument("--context", type=int, help="context length in tokens")
    x.add_argument("--temperature", metavar="N|default",
                   help="sampling temperature (0..2), or 'default' for the server default")
    x.add_argument("--api", choices=list(_llm.API_TYPES),
                   help="API type: openai or anthropic (default: anthropic for api.anthropic.com, else openai)")
    x.add_argument("--parallel", type=int, metavar="N",
                   help=f"parallel requests ({PARALLEL_MIN}..{PARALLEL_MAX}, default: {PARALLEL_MIN})")
    x.add_argument("--rpm", type=int, metavar="N",
                   help="the provider's limit of requests per minute (default: no limit)")
    x = s.add_parser("key", help="store an API key in the system keyring")
    x.add_argument("action", choices=["set", "delete"]); x.add_argument("provider")
    x = s.add_parser("import-legacy", help="import an en->target JSON dictionary")
    x.add_argument("game"); x.add_argument("file")
    x = s.add_parser("memory", help="manage the translation memory")
    x.add_argument("action", choices=["backup"])
    x.add_argument("game")
    x.add_argument("path", nargs="?", help="destination file (default: timestamped file in the data folder)")
    x.add_argument("--json", action="store_true", help="write a JSON export instead of an SQLite copy")
    return p


def _tolerant_output() -> None:
    """A redirected output on Windows uses the ANSI code page: print "?" for names it cannot show
    (such as Chinese package names) instead of ending with an error."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")


def main(argv=None):
    _tolerant_output()
    p = build_parser()
    a = p.parse_args(argv)
    try:
        cfg = Config()
        for note in migrate_single_instance_games(cfg, load_plugins()):
            print(f"Note: {note}", file=sys.stderr)
        for name in cfg.get("keys_to_reenter") or []:
            if not secrets.get_key(name):
                print(f"Note: the API key of provider '{name}' could not be copied. Set it: lokingual key set {name}",
                      file=sys.stderr)
        if a.cmd == "provider" and a.action == "add" and not (a.name and a.url):
            p.error("provider add NAME URL --model MODEL")
        if a.cmd == "provider" and a.action == "duplicate" and not (a.name and (a.url or a.model)):
            p.error("provider duplicate SOURCE [NEW] --model MODEL")
        {"games": cmd_games, "game": cmd_game, "set-path": cmd_set_path, "set-option": cmd_set_option,
         "scan": cmd_scan, "status": cmd_status,
         "translate": cmd_translate, "build": cmd_build, "deploy": cmd_build, "provider": cmd_provider,
         "key": cmd_key, "import-legacy": cmd_import_legacy, "backfill-model": cmd_backfill_model,
         "memory": cmd_memory}[a.cmd](cfg, a)
    except LokingualError as e:
        sys.exit(str(e))
    except (sqlite3.Error, OSError) as e:
        msg = " ".join(str(e).splitlines()).strip() or type(e).__name__
        prefix = "Database error" if isinstance(e, sqlite3.Error) else "I/O error"
        sys.exit(f"{prefix}: {msg}")


if __name__ == "__main__":
    main()
