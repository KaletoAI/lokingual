"""Game instances of multi-instance plugins (e.g. one RPG Maker plugin, many games).

Optional plugin hooks, used with ``getattr`` so plugins without them keep working:
``multi_instance`` (bool), ``probe(path) -> GameInstall | None``,
``find_installs(folder, max_depth=3) -> list[GameInstall]``, ``source_languages(install)``,
``source_language(install, settings) -> str`` and ``word_wrap_info(install) -> str``.
"""
from __future__ import annotations

import os
import shutil
import sqlite3

from .config import (add_game_instance, data_dir, find_game_by_path, game_data_dir, game_display_name,
                     install_title, is_multi_instance, new_instance_id, norm_path)
from .memory import TranslationMemory

FIND_DEPTH = 3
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


def migrate_single_instance_games(cfg, plugins: dict) -> list[str]:
    """One-time game migrations on startup (idempotent; saves the config when it changed):
    1) Old single game of a multi-instance plugin (``games[<plugin id>]`` with ``game_path``) ->
       game instance (files in ``data_dir()/<plugin id>/`` moved to the instance folder, units
       key renamed; never overwrites existing files).
    2) Existing single-instance game (settings in ``games[<plugin id>]`` besides ``added``, or
       files in ``game_data_dir(<plugin id>)``) without an explicit ``added`` flag -> ``added: True``.
    Returns notes for the user."""
    notes: list[str] = []
    raw_games = cfg.get("games")
    games = raw_games if isinstance(raw_games, dict) else {}
    changed = False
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
