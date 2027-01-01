"""Silicon Lust (Unreal Engine 5).

The game keeps its dialogue and its items in one data table per language, all inside one pak file; its
language menu is fixed. The scan reads the tables of one language, and the texts of menus and widgets
(``FText``), which the game has in English only. The build writes one small extra pak next to the game's:
the tables of a language the game ships (:meth:`SiliconLustPlugin._slot`) with the translation, and a
localization file for the widget texts. Unreal loads paks named ``*_P.pak`` after the normal ones, so the
game's own pak stays as it is, and deleting the extra pak restores the original.
"""
from __future__ import annotations

import base64
import os
import re

from ...core.fsutil import atomic_write_bytes, long_path
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit
from ..base import BuildResult, GameInstall, GamePlugin, inside
from ..conan import texts
from ..conan.locres import LocEntry, source_hash, write_locres
from ..conan.pak import PakFile, write_pak
from ..renpy import isolate
from .datatable import DataTable, parse_table, write_table

__all__ = ["LANGUAGES", "OUTPUT", "SiliconLustPlugin"]

PAKS = ("OST_Game", "Content", "Paks")
GAME_PAK = "OST_Game-Windows.pak"
OUTPUT = "Lokingual_P.pak"
OUTPUT_MOUNT = "../../../OST_Game/Content/"
CONTENT = "OST_Game/Content/"
TABLES = "OST_Engine/Localize/SiliconLustLNG/"
# language -> (code, dialogue table, item table)
TABLE_NAMES = {"English": ("en", "SLEng", "SLItemsENG"), "French": ("fr", "SLFra", "SLItemsFRA"),
               "Turkish": ("tr", "SL_TUR", "SLItemsTr")}
DEFAULT_SLOT = "Turkish"                 # the least complete of the game's translations
WIDGETS = ("OST_Engine/HUD/", "SLProject/UMG/")
# The widget texts follow the language of the system, not the game's menu: the engine knows these
CULTURES = ("ar", "de", "en", "es", "es-419", "fr", "it", "ja", "ko", "pl", "pt-BR", "ru", "tr", "zh-Hans")
LANGUAGES = {"de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "pl": "Polish",
             "pt-br": "Portuguese (Brazil)", "pt": "Portuguese", "nl": "Dutch", "cs": "Czech", "tr": "Turkish",
             "sv": "Swedish", "ru": "Russian", "uk": "Ukrainian"}
PACKAGES = {"dialogue": "Dialogue", "items": "Items", "widgets": "Menus"}
_SCAN_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "Engine"})
# widget texts that are no language: file names, resolutions, the labels of the language flags
_NO_TEXT = re.compile(r"\S+\.\w{2,4}|\d+x\d+|ENG|FRA|GER|TUR|RUS|CN|X")


def _game_pak(root: str) -> str:
    return os.path.join(root, *PAKS, GAME_PAK)


def _isolated_task(task: str, *args):
    """Runs in the reader process (``renpy/isolate.py``): Oodle decompression in C can crash on damaged data."""
    with PakFile(args[0]) as pak:
        if task == "files":
            out = {}
            for name in args[1]:
                entry = pak.entries.get(CONTENT + name)
                if entry is None:
                    raise ValueError(f"the game has no file {name}")
                out[name] = base64.b64encode(pak.read(entry)).decode("ascii")
            return out
        if task == "widgets":
            out = []
            for path in sorted(pak.entries):
                name = path.removeprefix(CONTENT)
                if path != name and name.startswith(WIDGETS) and name.endswith(".uexp"):
                    out += [[ns, key, src, name] for ns, key, src in texts.scan_texts(pak.read(pak.entries[path]))]
            return out
    raise ValueError(f"unknown task {task!r}")


class SiliconLustPlugin(GamePlugin):
    id = "siliconlust"
    name = "Silicon Lust"
    languages = LANGUAGES
    multi_instance = True

    def __init__(self) -> None:
        self._settings: dict = {}
        self._cache: dict[tuple, object] = {}      # (pak, size, time, what) -> tables or widget texts

    # ------------------------------------------------------------- detect
    def detect(self, settings: dict) -> list[GameInstall]:
        if isinstance(settings, dict):
            self._settings = dict(settings)
        raw = settings.get("game_path") if isinstance(settings, dict) else ""
        inst = self.probe(raw) if isinstance(raw, str) else None
        return [inst] if inst is not None else []

    def probe(self, path: str) -> GameInstall | None:
        if not isinstance(path, str) or not path.strip():
            return None
        base = os.path.realpath(os.path.expanduser(path.strip()))
        if os.path.isfile(base):
            base = os.path.dirname(base)
        for root in (base, os.path.dirname(base)):
            if os.path.isfile(long_path(_game_pak(root))):
                break
        else:
            return None
        try:
            with PakFile(long_path(_game_pak(root))) as pak:        # other games may use the same project name
                if f"{CONTENT}{TABLES}{TABLE_NAMES['English'][1]}.uasset" not in pak.entries:
                    return None
        except (OSError, ValueError):
            return None
        return GameInstall(self.id, root, "", {"title": self.name})

    def find_installs(self, folder: str, max_depth: int = 3) -> list[GameInstall]:
        if not isinstance(folder, str) or not folder.strip():
            return []
        found: dict[str, GameInstall] = {}

        def walk(path: str, depth: int) -> None:
            inst = self.probe(path)
            if inst is not None:
                found.setdefault(inst.path, inst)
                return
            if depth >= max_depth:
                return
            try:
                entries = sorted(os.scandir(long_path(path)), key=lambda e: e.name)
            except OSError:
                return
            for e in entries:
                if e.name.startswith(".") or e.name in _SCAN_SKIP_DIRS or e.name.endswith("_Data"):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        walk(os.path.join(path, e.name), depth + 1)
                except OSError:
                    continue

        walk(os.path.realpath(os.path.expanduser(folder.strip())), 0)
        return sorted(found.values(), key=lambda i: i.path)

    # ------------------------------------------------------------- the game's texts
    def _read(self, install: GameInstall, task: str, *args):
        pak = _game_pak(install.path)
        try:
            st = os.stat(long_path(pak))
        except OSError as e:
            raise ValueError(f"{pak} cannot be read: {e}") from e
        key = (pak, st.st_size, st.st_mtime_ns, task, *map(tuple, args))
        if key not in self._cache:
            self._cache = {k: v for k, v in self._cache.items() if k[:3] == key[:3]}
            self._cache[key] = isolate.run(task, long_path(pak), *args, module=__name__, what="the game's texts")
        return self._cache[key]

    def _table(self, install: GameInstall, name: str) -> DataTable:
        files = [f"{TABLES}{name}.uasset", f"{TABLES}{name}.uexp"]
        raw = self._read(install, "files", files)
        try:
            asset, data = (base64.b64decode(raw[f]) for f in files)
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"{name}: unexpected answer of the reader") from e
        return parse_table(asset, data, name)

    @staticmethod
    def _source(settings: dict | None) -> str:
        req = str((settings or {}).get("source_language") or "").strip() or "English"
        if req not in TABLE_NAMES:
            raise ValueError(f"Unknown source_language {req!r}. Valid values: {', '.join(TABLE_NAMES)}")
        return req

    def source_languages(self, install: GameInstall) -> list[str]:
        return list(TABLE_NAMES)

    def source_language(self, install: GameInstall, settings: dict | None) -> str:
        return self._source(settings)

    @classmethod
    def _slot(cls, lang: str, settings: dict | None) -> str:
        """The language whose tables the translation replaces: the setting ``language_slot``, else the game's
        own version of the target language, else DEFAULT_SLOT."""
        src = cls._source(settings)
        own = next((n for n, (code, *_t) in TABLE_NAMES.items() if code == lang), None)
        if own == src:
            raise ValueError(f"The target language is the source language ({src}).")
        req = str((settings or {}).get("language_slot") or "").strip()
        valid = [n for n in TABLE_NAMES if n != src]
        if req and req not in valid:
            raise ValueError(f"Invalid language_slot {req!r}. Valid values: {', '.join(valid)}")
        return req or own or (DEFAULT_SLOT if src != DEFAULT_SLOT else "French")

    # ------------------------------------------------------------- scan
    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        self._source(self._settings)

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        return [ModInfo(pid, f"{self.name} – {label}", install.path) for pid, label in PACKAGES.items()]

    def _units(self, install: GameInstall, package: str, settings: dict | None) -> list[TextUnit]:
        language = self._source(settings)
        out: list[TextUnit] = []
        if package == "widgets":
            seen = set()
            for row in self._read(install, "widgets"):
                if not isinstance(row, list) or len(row) != 4 or not all(isinstance(x, str) for x in row):
                    continue
                ns, key, src, asset = row
                if (ns, key) in seen:
                    continue
                seen.add((ns, key))
                widget = asset.rsplit("/", 1)[-1].removesuffix(".uexp")
                out.append(TextUnit(package, "text", f"{ns}::{key}" if ns else key, texts.encode(src), context="menu",
                                    extra={"locale": language, "namespace": ns, "key": key, "context": widget},
                                    translatable=texts.is_text(src) and not _NO_TEXT.fullmatch(src.strip())))
            return out
        kind = "dialogue" if package == "dialogue" else "item"
        last = ""
        for row in self._table(install, TABLE_NAMES[language][1 if kind == "dialogue" else 2]).rows:
            for c, text in enumerate(row.texts):
                if not text or not text.strip():
                    continue
                extra: dict = {"locale": language}
                if last and (kind == "dialogue" or c):       # the previous line; for an item its name
                    extra["context"] = last
                last = " ".join(text.split())
                out.append(TextUnit(package, kind, row.name if len(row.texts) == 1 else f"{row.name}/{c}",
                                    texts.encode(text), context=kind, extra=extra, translatable=texts.is_text(text)))
        return out

    def extract(self, install: GameInstall, mod: ModInfo, settings: dict | None = None) -> list[TextUnit]:
        if mod.mod_id not in PACKAGES:
            return []
        return self._units(install, mod.mod_id, self._settings if settings is None else settings)

    # ------------------------------------------------------------- build
    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str = "") -> BuildResult:
        if lang not in self.languages:
            raise ValueError(f"{self.name} has no language {lang!r}")
        target = os.path.join(install.path, *PAKS, OUTPUT)
        if not inside(target, os.path.join(install.path, *PAKS)) or os.path.islink(long_path(target)):
            raise ValueError(f"Refusing to write {target}")
        source, slot = self._source(settings), self._slot(lang, settings)
        given = {(u.mod_id, u.key): u for us in units.values() for u in us}
        stale = {str(u.extra.get("locale")) for u in given.values()} - {source}
        if stale:
            raise ValueError(f"The texts were scanned from another source language ({', '.join(sorted(stale))}) "
                             f"than the one set now ({source}). Scan again, then build.")
        counts: dict[str, int] = {}
        changed = 0
        done: dict[tuple[str, str], str] = {}      # (package, key) -> text for the game
        current = {p: self._units(install, p, settings) for p in PACKAGES}
        for package, rows in current.items():
            for u in rows:
                done[package, u.key] = texts.decode(u.source)
                old = given.get((package, u.key))
                if not u.translatable:
                    continue
                if old is None or old.source != u.source:
                    changed += 1
                    continue
                dst = memory.translation(u.source)
                if dst:
                    done[package, u.key] = texts.decode(dst)
                    counts[package] = counts.get(package, 0) + 1
        if not counts:
            raise ValueError("The scanned texts do not match the game (a game update?). Scan again, then build."
                             if changed else "Nothing is translated yet – nothing to build.")

        files: list[tuple[str, bytes]] = []
        for package, name in zip(("dialogue", "items"), TABLE_NAMES[slot][1:]):
            table = self._table(install, name)
            for row in table.rows:                 # what is not translated shows the source language
                for c, text in enumerate(row.texts):
                    new = done.get((package, row.name if len(row.texts) == 1 else f"{row.name}/{c}"))
                    if text is not None and new is not None:
                        row.texts[c] = new
            asset, data = write_table(table)
            files += [(f"{TABLES}{name}.uasset", asset), (f"{TABLES}{name}.uexp", data)]
        entries = [LocEntry(u.extra["namespace"], u.extra["key"], source_hash(texts.decode(u.source)),
                            done["widgets", u.key]) for u in current["widgets"]
                   if done["widgets", u.key] != texts.decode(u.source)]
        if entries:
            locres = write_locres(entries)
            files += [(f"Localization/Game/{c}/Game.locres", locres) for c in CULTURES]
        atomic_write_bytes(target, write_pak(files, OUTPUT_MOUNT))

        warnings = [f"Choose the {slot} flag in the game's settings: the translation takes the place of {slot}. "
                    f"Restart a running game. To undo it, delete {OUTPUT}.",
                    "Build again after every game update, otherwise new texts stay missing."]
        if changed:
            warnings.insert(0, f"{changed} texts are new or changed in the game since the last scan and stay in "
                               f"{source}. Scan again to translate them.")
        return BuildResult(target, sum(counts.values()),
                           [(mods[m].name if m in mods else m, n) for m, n in counts.items()], warnings=warnings)
