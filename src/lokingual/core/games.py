"""Game instances of multi-instance plugins (e.g. one RPG Maker plugin, many games).

Optional plugin hooks, used with ``getattr`` so plugins without them keep working:
``multi_instance`` (bool), ``probe(path) -> GameInstall | None``,
``find_installs(folder, max_depth=3) -> list[GameInstall]``, ``source_languages(install)``,
``source_language(install, settings) -> str``, ``word_wrap_info(install) -> str``, ``generic`` (bool: a plugin
for a whole engine gives way to one made for the game) and ``explain(path) -> str`` (why a game the plugin
knows the engine of cannot be translated).
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from dataclasses import dataclass, field

from .config import (GAME_ID_SEP, add_game_instance, add_single_game, data_dir, find_game_by_path, game_data_dir,
                     game_display_name, game_plugin_id, install_title, is_game_added, is_instance_id, is_multi_instance, new_instance_id, norm_path)
from .memory import TranslationMemory

FIND_DEPTH = 3
RENAMED_PLUGINS = {"siliconlust": "unreal"}            # old plugin id -> the plugin that took over its games
WORD_WRAP_MODES = ("auto", "wordwrap", "off")


def probe_game(plugin, path: str):
    """The game in exactly ``path`` (or None): ``plugin.probe`` if it has one, else ``detect``."""
    if not isinstance(path, str) or not path.strip():
        return None
    probe = getattr(plugin, "probe", None)
    if callable(probe):
        return probe(path)
    installs = plugin.detect({"game_path": path})
    want = norm_path(path)
    return next((inst for inst in installs if norm_path(inst.path) == want), None)


def find_game_installs(plugin, folder: str, max_depth: int = FIND_DEPTH) -> list:
    """Games below ``folder``: ``plugin.find_installs`` if it has one, else ``[probe(folder)]``."""
    find = getattr(plugin, "find_installs", None)
    if callable(find):
        return list(find(folder, max_depth=max_depth))
    inst = probe_game(plugin, folder)
    return [inst] if inst is not None else []


@dataclass
class Detection:
    """Result of :func:`detect_games`."""
    games: list[tuple[object, object]] = field(default_factory=list)    # (plugin, install)
    notes: list[str] = field(default_factory=list)                      # plugins that failed, unsupported games


def explain_folder(plugins, folder: str) -> list[str]:
    """Why ``folder`` holds a game that ``plugins`` know the engine of but cannot translate."""
    out = []
    for plugin in plugins:
        explain = getattr(plugin, "explain", None)
        try:
            why = explain(folder) if callable(explain) else ""
        except Exception:
            continue
        if why:
            out.append(why)
    return out


def _find_for_detection(plugin, folder: str, max_depth: int) -> list:
    if callable(getattr(plugin, "find_installs", None)):
        return find_game_installs(plugin, folder, max_depth)
    try:                                                # without a search of its own: the folders right below
        below = sorted(e.path for e in os.scandir(folder) if e.is_dir() and not e.name.startswith("."))
    except OSError:
        below = []
    return [i for i in (probe_game(plugin, p) for p in below) if i is not None]


def detect_games(plugins: dict, folder: str, max_depth: int = FIND_DEPTH) -> Detection:
    """Which plugin fits the game in ``folder``? Asks all ``plugins`` about exactly this folder and, when none
    knows it, looks for games below it. A game that several plugins know is listed once per plugin, except
    that a generic plugin gives way to a specific one. Never raises: a failing plugin becomes a note."""
    out = Detection()
    failed: dict[str, str] = {}

    def ask(search) -> list[tuple[object, object]]:
        hits = []
        for pid, plugin in plugins.items():
            try:
                hits += [(plugin, inst) for inst in search(plugin)]
            except Exception as e:                      # a broken game or plugin must not hide the others
                failed[pid] = f"{plugin.name or pid} could not check the folder: {e}"
        return hits

    def exact(plugin) -> list:
        inst = probe_game(plugin, folder)
        return [inst] if inst is not None else []

    hits = ask(exact) or ask(lambda plugin: _find_for_detection(plugin, folder, max_depth))
    specific = [norm_path(i.path) for p, i in hits if not getattr(p, "generic", False)]

    def taken(path: str) -> bool:
        path = norm_path(path)
        return any(path == s or path.startswith(s.rstrip(os.sep) + os.sep)
                   or s.startswith(path.rstrip(os.sep) + os.sep) for s in specific)

    out.games = [(p, i) for p, i in hits if not getattr(p, "generic", False) or not taken(i.path)]
    out.games.sort(key=lambda g: (install_title(g[1]).casefold(), g[1].path))
    out.notes = list(failed.values())
    if not out.games:
        out.notes += explain_folder(plugins.values(), folder)
    return out


def known_game(cfg: dict, plugin, install) -> str | None:
    """Id of the added game that ``install`` already is (a single-instance plugin has one game only)."""
    if is_multi_instance(plugin):
        return find_game_by_path(cfg, plugin.id, install.path)
    return plugin.id if is_game_added(cfg, plugin.id) else None


def add_detected(cfg: dict, games) -> tuple[list[str], list[str]]:
    """Add (plugin, install) pairs of any plugins (not saved). Returns (new ids, notes) like :func:`add_installs`."""
    added, notes = [], []
    for plugin, inst in games:
        if is_multi_instance(plugin):
            new, skipped = add_installs(cfg, plugin, [inst])
            added += new
            notes += skipped
        elif is_game_added(cfg, plugin.id):
            notes.append(f"{plugin.name or plugin.id} is already added – {inst.path} not added again.")
        else:
            added.append(add_single_game(cfg, plugin.id, inst.path))
    return added, notes


def source_language_choices(plugin, install) -> list[str]:
    """Source languages a game offers (empty when the plugin has no choice)."""
    fn = getattr(plugin, "source_languages", None)
    if not callable(fn) or install is None:
        return []
    try:
        langs = fn(install)
    except Exception:                                   # a broken game must not break the caller
        return []
    return [str(x) for x in langs or [] if str(x)]


def game_source_language(plugin, install, settings: dict | None = None) -> str:
    """English name of the game's source language ("" if unknown; "English" when the plugin has no
    ``source_language`` hook). Lets ``ValueError`` (invalid setting) propagate to the caller."""
    fn = getattr(plugin, "source_language", None)
    if not callable(fn):
        return "English"
    val = fn(install, settings if settings is not None else {})
    return val.strip() if isinstance(val, str) else ""


def supports_word_wrap(plugin) -> bool:
    """True when ``plugin`` has a callable ``word_wrap_info`` hook."""
    return callable(getattr(plugin, "word_wrap_info", None))


def game_word_wrap_info(plugin, install) -> str | None:
    """Detected wrap plugin name ("" when none), or None when ``install`` is missing or the hook fails."""
    fn = getattr(plugin, "word_wrap_info", None)
    if not callable(fn) or install is None:
        return None
    try:
        info = fn(install)
    except Exception:                                   # a broken game must not break the caller
        return None
    return info.strip() if isinstance(info, str) else ""


def add_installs(cfg: dict, plugin, installs) -> tuple[list[str], list[str]]:
    """Add ``installs`` as game instances of ``plugin`` (not saved). Folders that are configured
    already are skipped. Returns (new ids, notes about skipped folders)."""
    added, notes = [], []
    for inst in installs:
        known = find_game_by_path(cfg, plugin.id, inst.path)
        if known is not None:
            notes.append(f"{inst.path} is already configured as '{known}' – not added again.")
            continue
        added.append(add_game_instance(cfg, plugin, inst))
    return added, notes


def _memory_lang(name: str) -> str:
    stem = name[len("memory-"):] if name.startswith("memory-") else name
    return stem.split(".", 1)[0] or "xx"


def rename_memory_games(folder: str, names, old: str, new: str) -> list[str]:
    """Rename the per-game units key ``old`` -> ``new`` in the SQLite memories ``names`` of ``folder``.
    Returns notes about files that could not be changed."""
    notes = []
    for name in names:
        if not (name.startswith("memory-") and name.endswith(".sqlite")):
            continue
        path = os.path.join(folder, name)
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            continue
        mem = None
        try:
            mem = TranslationMemory(path, _memory_lang(name), game=new)
            mem.rename_game(old, new)
        except (sqlite3.Error, ValueError, OSError) as e:
            notes.append(f"Could not update {path} for the new game id '{new}': {e}")
        finally:
            if mem is not None:
                mem.close()
    return notes


def _has_data_files(folder: str) -> bool:
    if not os.path.isdir(folder):
        return False
    for _root, _dirs, files in os.walk(folder):
        if files:
            return True
    return False


def _migrate_renamed_plugins(cfg, plugins: dict, notes: list[str]) -> bool:
    """Games of a renamed plugin -> games of its successor: data folder, memory key and config entry. The old
    scan is put aside (``scan.json.old``), because the new plugin sorts the texts into other packages;
    translations belong to the source text and stay. True when the config changed."""
    games = cfg.get("games") if isinstance(cfg.get("games"), dict) else {}
    changed = False
    for old in [g for g in games if is_instance_id(g) and game_plugin_id(g) in RENAMED_PLUGINS]:
        pid, slug = RENAMED_PLUGINS[game_plugin_id(old)], old.split(GAME_ID_SEP, 1)[1]
        entry = games[old]
        if pid not in plugins or not isinstance(entry, dict):
            continue
        src, new = game_data_dir(old), f"{pid}{GAME_ID_SEP}{slug}"
        moved_before = not os.path.isdir(src)           # an earlier start moved it but could not save the config
        n = 1
        while new in games or (os.path.lexists(game_data_dir(new)) and not moved_before):
            n += 1
            new = f"{pid}{GAME_ID_SEP}{slug}-{n}"
        target = game_data_dir(new)
        try:
            if not moved_before:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                os.rename(src, target)
            scan = os.path.join(target, "scan.json")
            if os.path.isfile(scan):
                os.replace(scan, scan + ".old")
            names = sorted(os.listdir(target)) if os.path.isdir(target) else []
        except OSError as e:
            notes.append(f"The game '{entry.get('title') or old}' could not be taken over by the plugin "
                         f"{plugins[pid].name}: {e}. Close other Lokingual windows and start again.")
            continue
        notes.extend(rename_memory_games(target, names, old, new))
        games[new] = {**games.pop(old), "plugin": pid}
        changed = True
        notes.append(f"The game '{game_display_name(cfg, plugins, new)}' now uses the plugin {plugins[pid].name}. "
                     f"Its translations are kept. Scan it again before you go on.")
    return changed


def migrate_single_instance_games(cfg, plugins: dict) -> list[str]:
    """One-time game migrations on startup (idempotent; saves the config when it changed):
    0) Games of a renamed plugin move to its successor (:func:`_migrate_renamed_plugins`).
    1) Old single game of a multi-instance plugin (``games[<plugin id>]`` with ``game_path``) ->
       game instance (files in ``data_dir()/<plugin id>/`` moved to the instance folder, units
       key renamed; never overwrites existing files).
    2) Existing single-instance game (settings in ``games[<plugin id>]`` besides ``added``, or
       files in ``game_data_dir(<plugin id>)``) without an explicit ``added`` flag -> ``added: True``.
    Returns notes for the user."""
    notes: list[str] = []
    raw_games = cfg.get("games")
    games = raw_games if isinstance(raw_games, dict) else {}
    changed = _migrate_renamed_plugins(cfg, plugins, notes)
    for pid, plugin in plugins.items():
        if not is_multi_instance(plugin):
            continue
        entry = games.get(pid)
        if not isinstance(entry, dict):
            continue
        path = entry.get("game_path")
        if not isinstance(path, str) or not path.strip():
            continue
        try:
            install = probe_game(plugin, path)
        except Exception:                               # an unreadable game folder must not stop the start
            install = None
        root = install.path if install is not None else path
        title = install_title(install, path) if install is not None else \
            (os.path.basename(os.path.normpath(path)) or plugin.name or pid)
        known = find_game_by_path(cfg, pid, root)
        gid = known or new_instance_id(cfg, pid, title, root)
        src = os.path.join(data_dir(), pid)
        target = game_data_dir(gid)
        try:
            names = sorted(n for n in os.listdir(src) if n != "games") if os.path.isdir(src) else []
        except OSError as e:
            notes.append(f"{plugin.name}: cannot read {src}: {e}. Nothing was moved.")
            continue
        conflicts = [n for n in names if os.path.lexists(os.path.join(target, n))]
        if conflicts:
            notes.append(f"{plugin.name}: cannot move your translation data from {src} to {target}: "
                         f"{', '.join(conflicts)} already exist there. Nothing was moved and nothing was "
                         f"overwritten; move one of them away and start Lokingual again.")
            continue
        moved = []
        try:
            os.makedirs(target, exist_ok=True)
            for n in names:
                shutil.move(os.path.join(src, n), os.path.join(target, n))
                moved.append(n)
        except OSError as e:
            left = [n for n in names if n not in moved]
            notes.append(f"{plugin.name}: moving {src} to {target} failed at {left[0] if left else '?'}: {e}. "
                         f"Moved: {', '.join(moved) or 'nothing'}; still in {src}: {', '.join(left)}. "
                         f"The game stays unchanged until this works.")
            continue
        notes.extend(rename_memory_games(target, moved, pid, gid))
        if known is None:
            settings = {k: v for k, v in entry.items() if k != "game_path"}
            settings.update({"plugin": pid, "title": title, "game_path": root})
            games[gid] = settings
        entry.pop("game_path", None)
        changed = True
        found = "" if install is not None else " (the folder is not recognised as a game right now)"
        notes.append(f"{plugin.name}: your game {root}{found} is now the game "
                     f"'{game_display_name(cfg, plugins, gid)}' (id {gid}). "
                     + (f"Moved to {target}: {', '.join(moved)}." if moved else f"Its data folder: {target}."))
    for pid, plugin in plugins.items():
        if is_multi_instance(plugin):
            continue
        entry = games.get(pid)
        if isinstance(entry, dict) and isinstance(entry.get("added"), bool):
            continue
        has_settings = isinstance(entry, dict) and any(k != "added" for k in entry)
        folder = game_data_dir(pid)
        has_files = _has_data_files(folder)
        if not (has_settings or has_files):
            continue
        if not isinstance(cfg.get("games"), dict):
            cfg["games"] = games
        if not isinstance(entry, dict):
            entry = games[pid] = {}
        entry["added"] = True
        changed = True
        why = "existing settings" if has_settings else f"existing data in {folder}"
        notes.append(f"{plugin.name or pid}: marked as added ({why}).")
    if changed:
        save = getattr(cfg, "save", None)
        if callable(save):
            try:
                save()
            except OSError as e:
                notes.append(f"The settings could not be saved after moving the games: {e}")
    return notes
