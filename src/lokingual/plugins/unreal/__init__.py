"""Unreal Engine games (UE 4.26 – 5.x) without an interface for translations.

Texts come from three places, all found by their format, not by the game's name:

* data tables with one version per language, e.g. ``TalkENG`` / ``TalkFRA`` (columns must be strings),
* Unreal's own localization files, ``Content/Localization/<target>/<culture>/<target>.locres``,
* texts (``FText``) inside widgets and other assets, which the two above do not have.

The build writes one small extra pak next to the game's: the tables and localization files of a language the
game ships (:meth:`UnrealPlugin._slot`) with the translation. Unreal loads paks named ``*_P.pak`` after the
normal ones, so the game's own files stay as they are, and deleting the extra pak restores the original.

Not readable: encrypted or signed paks. Of games that keep their assets in IoStore containers
(``.utoc``/``.ucas``) only the localization files are read.
"""
from __future__ import annotations

import base64
import os
import re

from ...core.fsutil import atomic_write_bytes, long_path
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit
from ..base import BuildResult, GameInstall, GamePlugin, inside
from ..conan import iostore, texts
from ..conan.locres import LocEntry, read_locres, source_hash, write_locres
from ..conan.pak import PakFile, write_pak
from ..renpy import isolate
from .datatable import DataTable, parse_table, write_table

__all__ = ["LANGUAGES", "OUTPUT", "UnrealPlugin", "split_language"]

OUTPUT = "Lokingual_P.pak"
OWN_PREFIX = "lokingual"                 # our paks: never read as part of the game
# The game's languages: name -> (code, endings of table names)
GAME_LANGUAGES = {
    "English": ("en", ("english", "eng", "en")), "French": ("fr", ("french", "fra", "fre", "fr")),
    "German": ("de", ("german", "ger", "deu", "de")), "Spanish": ("es", ("spanish", "spa", "esp", "es")),
    "Italian": ("it", ("italian", "ita", "it")), "Polish": ("pl", ("polish", "pol", "pl")),
    "Portuguese": ("pt", ("portuguese", "por", "ptbr", "pt")), "Dutch": ("nl", ("dutch", "nld", "nl")),
    "Czech": ("cs", ("czech", "cze", "ces", "cs")), "Turkish": ("tr", ("turkish", "tur", "tr")),
    "Swedish": ("sv", ("swedish", "swe", "sv")), "Russian": ("ru", ("russian", "rus", "ru")),
    "Ukrainian": ("uk", ("ukrainian", "ukr", "ua", "uk")), "Japanese": ("ja", ("japanese", "jpn", "jap", "jp", "ja")),
    "Korean": ("ko", ("korean", "kor", "kr", "ko")), "Chinese": ("zh", ("chinese", "chn", "chi", "cn", "zh")),
}
# Which language gives way when the game has no version of the target language: latin script first (fonts)
SLOT_ORDER = ("Turkish", "Portuguese", "Polish", "Italian", "Spanish", "French", "German", "English")
# Without localization files of its own the game follows the language of the system: the engine knows these
CULTURES = ("ar", "de", "en", "es", "es-419", "fr", "it", "ja", "ko", "pl", "pt-BR", "ru", "tr", "zh-Hans")
LANGUAGES = {"de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "pl": "Polish",
             "pt-br": "Portuguese (Brazil)", "pt": "Portuguese", "nl": "Dutch", "cs": "Czech", "tr": "Turkish",
             "sv": "Swedish", "ru": "Russian", "uk": "Ukrainian"}
LOCRES, WIDGETS, OTHER = "localization", "widgets", "other"
TABLE = "table:"                         # + name of the table without its language
_SCAN_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "Engine"})
_PLATFORM_DIRS = frozenset({"windows", "windowsnoeditor", "win64", "linux", "linuxnoeditor"})
_MAX_ASSET = 64 << 20                    # bytes; bigger ones are textures, sounds and meshes
# widget texts that are no language: file names, resolutions, the labels of language buttons
_NO_TEXT = re.compile(r"\S+\.\w{2,4}|\d+x\d+|[A-Z]|" +
                      "|".join(e.upper() for _c, ends in GAME_LANGUAGES.values() for e in ends if len(e) == 3) + "|CN")


def split_language(name: str) -> tuple[str, str] | None:
    """("SLItems", "English") for "SLItemsENG": a table name that ends with a language."""
    found = None
    for language, (_code, endings) in GAME_LANGUAGES.items():
        for end in endings:
            stem, tail = name[:-len(end)], name[-len(end):]
            if not stem or tail.lower() != end or (found and len(found[2]) >= len(end)):
                continue
            before = stem[-1]
            if not before.isalnum() or (tail.isupper() and (before.islower() or before.isdigit())) or \
                    (tail == end.capitalize() and (len(end) > 2 or before.islower() or before.isdigit())):
                found = stem.rstrip("_-. ") or stem, language, end
    return found[:2] if found else None


def _culture_language(culture: str) -> str:
    code = culture.split("-")[0].lower()
    return next((n for n, (c, _e) in GAME_LANGUAGES.items() if c == code), culture)


class _Game:
    """The files of all paks of a game as one tree; a later pak replaces files of the ones before."""

    def __init__(self, paks: list[str], project: str) -> None:
        self.content = f"{project}/Content/"
        self.paks: list[PakFile] = []
        self.files: dict[str, tuple[PakFile, object]] = {}
        try:
            for path in paks:
                pak = PakFile(path)
                self.paks.append(pak)
                for name, entry in pak.entries.items():
                    if name.startswith(self.content):
                        self.files[name[len(self.content):]] = pak, entry
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        for pak in self.paks:
            pak.close()

    def __enter__(self) -> "_Game":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def read(self, name: str) -> bytes:
        pak, entry = self.files[name]
        return pak.read(entry)

    def locres(self) -> dict[str, tuple[str, str]]:
        """file -> (target, culture)"""
        out = {}
        for name in self.files:
            part = name.split("/")
            if len(part) == 4 and part[0] == "Localization" and part[3] == f"{part[1]}.locres":
                out[name] = part[1], part[2]
        return out

    def table_groups(self) -> dict[str, dict[str, str]]:
        """Candidates by name: folder/stem -> language -> file without extension (two languages at least)."""
        groups: dict[str, dict[str, str]] = {}
        for name in sorted(self.files):
            if not name.endswith(".uasset") or name[:-7] + ".uexp" not in self.files:
                continue
            folder, _, base = name[:-7].rpartition("/")
            hit = split_language(base)
            if hit:
                groups.setdefault(f"{folder}/{hit[0]}".lower(), {}).setdefault(hit[1], name[:-7])
        return {k: v for k, v in groups.items() if len(v) > 1}


def _isolated_task(task: str, *args):
    """Runs in the reader process (``renpy/isolate.py``): Oodle decompression in C can crash on damaged data."""
    with _Game(args[0], args[1]) as game:
        if task == "languages":
            tables = []
            for versions in game.table_groups().values():
                group = {}
                for language, name in versions.items():
                    asset = game.read(name + ".uasset")
                    if b"DataTable\0" in asset:
                        group[language] = [name, base64.b64encode(asset).decode("ascii"),
                                           base64.b64encode(game.read(name + ".uexp")).decode("ascii")]
                if len(group) > 1:
                    tables.append(group)
            locres = [[target, culture, base64.b64encode(game.read(name)).decode("ascii")]
                      for name, (target, culture) in sorted(game.locres().items())]
            return {"tables": tables, "locres": locres}
        if task == "assets":
            out = []
            for name in sorted(game.files):
                stem, dot, ext = name.rpartition(".")
                data = game.files.get(stem + ".uexp")
                if ext not in ("uasset", "umap") or data is None or data[1].usize > _MAX_ASSET:
                    continue
                asset = game.read(name)
                kind = WIDGETS if b"WidgetBlueprintGeneratedClass\0" in asset else OTHER
                if b"UserDefinedEnum\0" in asset and not any(
                        c in asset for c in (b"BlueprintGeneratedClass\0", b"DataTable\0", b"DataAsset\0")):
                    continue                               # an enum itself: names of settings in the editor
                out += [[ns, key, src, stem, kind] for ns, key, src in texts.scan_texts(game.read(stem + ".uexp"))]
            return out
    raise ValueError(f"unknown task {task!r}")


class _Texts:
    """What the "languages" task found, parsed."""

    def __init__(self, answer) -> None:
        self.groups: dict[str, dict[str, tuple[str, DataTable]]] = {}      # title -> language -> file, table
        self.locres: dict[str, dict[str, list[LocEntry]]] = {}             # target -> culture -> entries
        self.problems: list[str] = []
        try:
            tables = [{str(k): (str(n), base64.b64decode(a), base64.b64decode(d)) for k, (n, a, d) in g.items()}
                      for g in answer["tables"]]
            locres = [(str(t), str(c), base64.b64decode(d)) for t, c, d in answer["locres"]]
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise ValueError("unexpected answer of the reader") from e
        for group in tables:
            parsed = {}
            for language, (name, asset, data) in group.items():
                try:
                    parsed[language] = name, parse_table(asset, data, name)
                except ValueError as e:
                    self.problems.append(str(e))
            if len(parsed) > 1:
                first = os.path.basename(next(iter(parsed.values()))[0])
                hit = split_language(first)
                base = title = hit[0] if hit else first
                n = 1
                while title in self.groups:
                    n += 1
                    title = f"{base} {n}"
                self.groups[title] = parsed
        for target, culture, data in locres:
            try:
                self.locres.setdefault(target, {})[culture] = read_locres(data, f"{target}/{culture}")
            except ValueError as e:
                self.problems.append(str(e))

    def languages(self) -> list[str]:
        """The languages of the game, English first."""
        names = {n for g in self.groups.values() for n in g}
        names |= {_culture_language(c) for t in self.locres.values() for c in t}
        return sorted(names, key=lambda n: (n != "English", n))

    def cultures(self, target: str, language: str | None) -> list[str]:
        """The cultures of a target that belong to ``language``, the most general one first."""
        return sorted((c for c in self.locres.get(target, {}) if _culture_language(c) == language),
                      key=lambda c: (len(c), c))


class UnrealPlugin(GamePlugin):
    id = "unreal"
    name = "Unreal Engine"
    languages = LANGUAGES
    multi_instance = True
    generic = True                       # a plugin made for one game goes first

    def __init__(self) -> None:
        self._settings: dict = {}
        self._cache: dict[tuple, object] = {}      # (paks with size and time, what) -> texts

    # ------------------------------------------------------------- detect
    def detect(self, settings: dict) -> list[GameInstall]:
        if isinstance(settings, dict):
            self._settings = dict(settings)
        raw = settings.get("game_path") if isinstance(settings, dict) else ""
        inst = self.probe(raw) if isinstance(raw, str) else None
        return [inst] if inst is not None else []

    @staticmethod
    def _project(path: str) -> tuple[str, str] | None:
        """(game folder, project name): the project is the folder with ``Content/Paks``."""
        if not isinstance(path, str) or not path.strip():
            return None
        base = os.path.realpath(os.path.expanduser(path.strip()))
        if os.path.isfile(base):
            base = os.path.dirname(base)

        def has_paks(folder: str) -> bool:
            return os.path.isdir(long_path(os.path.join(folder, "Content", "Paks")))

        if has_paks(base):                          # the project folder itself
            return os.path.dirname(base), os.path.basename(base)
        try:
            names = sorted(e.name for e in os.scandir(long_path(base)) if e.is_dir())
        except OSError:
            return None
        return next(((base, n) for n in names if n != "Engine" and has_paks(os.path.join(base, n))), None)

    @staticmethod
    def _paks_dir(root: str, project: str) -> str:
        return os.path.join(root, project, "Content", "Paks")

    @classmethod
    def _paks(cls, root: str, project: str) -> list[str]:
        """The game's paks in loading order."""
        folder = cls._paks_dir(root, project)
        names = [n for n in os.listdir(long_path(folder))
                 if n.lower().endswith(".pak") and not n.lower().startswith(OWN_PREFIX)]
        return [long_path(os.path.join(folder, n)) for n in sorted(names, key=lambda n: (n.lower().endswith("_p.pak"), n))]

    def _look(self, path: str) -> tuple[GameInstall | None, str]:
        """(the game, "") or (None, why this Unreal game cannot be translated; "" if it is none)."""
        found = self._project(path)
        if found is None:
            return None, ""
        root, project = found
        try:
            paks = self._paks(root, project)
            if not paks:
                return None, ""
            if any(os.path.isfile(p[:-4] + ".sig") for p in paks):
                return None, "its paks are signed, so it accepts no extra pak"
            with _Game(paks, project) as game:
                if not game.locres() and not any(n.endswith(".uexp") for n in game.files):
                    return None, "its texts are in IoStore containers without localization files"
        except (OSError, ValueError) as e:
            return None, str(e)
        name = os.path.basename(root)
        if name.lower() in _PLATFORM_DIRS:
            name = os.path.basename(os.path.dirname(root)) or name
        return GameInstall(self.id, root, "", {"title": name.replace("_", " ").strip() or name, "project": project}), ""

    def probe(self, path: str) -> GameInstall | None:
        return self._look(path)[0]

    def explain(self, path: str) -> str:
        """Why an Unreal game in ``path`` is not supported ("" if there is none or it is supported)."""
        why = self._look(path)[1]
        return f"This is an Unreal Engine game that Lokingual cannot read: {why}." if why else ""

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
    def _place(self, install: GameInstall) -> tuple[str, str]:
        project = install.extra.get("project") if isinstance(install.extra, dict) else None
        if isinstance(project, str) and project:
            return install.path, project
        found = self._project(install.path)
        if found is None:
            raise ValueError(f"{install.path} has no folder Content/Paks")
        return found

    def _read(self, install: GameInstall, task: str):
        root, project = self._place(install)
        try:
            paks = self._paks(root, project)
            state = tuple((p, os.stat(p).st_size, os.stat(p).st_mtime_ns) for p in paks)
        except OSError as e:
            raise ValueError(f"The game's paks cannot be read: {e}") from e
        if (state, task) not in self._cache:
            self._cache = {k: v for k, v in self._cache.items() if k[0] == state}
            answer = isolate.run(task, paks, project, module=__name__, what="the game's texts")
            self._cache[state, task] = answer
        return self._cache[state, task]

    def _texts(self, install: GameInstall) -> _Texts:
        return _Texts(self._read(install, "languages"))

    @staticmethod
    def _source(found: _Texts, settings: dict | None) -> str:
        req = str((settings or {}).get("source_language") or "").strip()
        known = found.languages()
        if not known:                               # texts inside the assets only: nothing names their language
            return req or "English"
        if req and req not in known:
            raise ValueError(f"Unknown source_language {req!r}. Valid values: {', '.join(known)}")
        return req or known[0]

    def source_languages(self, install: GameInstall) -> list[str]:
        return self._texts(install).languages()

    def source_language(self, install: GameInstall, settings: dict | None) -> str:
        return self._source(self._texts(install), settings)

    @classmethod
    def _slot(cls, found: _Texts, lang: str, settings: dict | None) -> str | None:
        """The language of the game the translation replaces: the setting ``language_slot``, else the game's own
        version of the target language, else the first of SLOT_ORDER. None: the game has one language only."""
        src = cls._source(found, settings)
        own = _culture_language(lang)
        if own == src:
            raise ValueError(f"The target language is the source language ({src}).")
        valid = [n for n in found.languages() if n != src]
        req = str((settings or {}).get("language_slot") or "").strip()
        if req and req not in valid:
            raise ValueError(f"Invalid language_slot {req!r}. Valid values: {', '.join(valid) or 'none'}")
        if req or own in valid:
            return req or own
        return next((n for n in SLOT_ORDER if n in valid), valid[0] if valid else None)

    # ------------------------------------------------------------- scan
    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        self._source(self._texts(install), self._settings)

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        title = str(install.extra.get("title") or "") or self.name
        labels = {LOCRES: "Localization files", WIDGETS: "Menus", OTHER: "Other texts"}
        return [ModInfo(p, f"{title} – {labels.get(p) or p.removeprefix(TABLE)}", install.path)
                for p, units in self._packages(install, self._settings).items() if units]

    def _packages(self, install: GameInstall, settings: dict | None) -> dict[str, list[TextUnit]]:
        """All texts of the game in its source language, by package."""
        found = self._texts(install)
        language = self._source(found, settings)
        out: dict[str, list[TextUnit]] = {}
        for title, versions in found.groups.items():
            if language in versions:
                out[TABLE + title] = self._table_units(TABLE + title, versions[language][1], language)
        seen = set()

        def text(package: str, ns: str, key: str, src: str, context: str, extra: dict) -> None:
            if (ns, key) in seen or not src.strip():
                return
            seen.add((ns, key))
            out.setdefault(package, []).append(TextUnit(
                package, "text", f"{ns}::{key}" if ns else key, texts.encode(src), context=context,
                extra={"locale": language, "namespace": ns, "key": key, **extra},
                translatable=texts.is_text(src) and not _NO_TEXT.fullmatch(src.strip())))

        for target in found.locres:
            for culture in found.cultures(target, language)[:1]:
                for e in found.locres[target][culture]:
                    text(LOCRES, e.namespace, e.key, e.text, "text", {"target": target, "hash": e.source_hash})
        for row in self._read(install, "assets"):
            if isinstance(row, list) and len(row) == 5 and all(isinstance(x, str) for x in row):
                ns, key, src, asset, package = row
                text(package, ns, key, src, "menu" if package == WIDGETS else "text",
                     {"context": asset.rsplit("/", 1)[-1]})
        return out

    @staticmethod
    def _table_units(package: str, table: DataTable, language: str) -> list[TextUnit]:
        out: list[TextUnit] = []
        last = ""
        for row in table.rows:
            kind = "dialogue" if len(row.texts) == 1 else "item"
            for c, text in enumerate(row.texts):
                if not text or not text.strip():
                    continue
                extra: dict = {"locale": language}
                if last and (kind == "dialogue" or c):       # the previous line; for an item its name
                    extra["context"] = last
                last = " ".join(text.split())
                out.append(TextUnit(package, kind, _cell(row, c), texts.encode(text), context=kind, extra=extra,
                                    translatable=texts.is_text(text)))
        return out

    def extract(self, install: GameInstall, mod: ModInfo, settings: dict | None = None) -> list[TextUnit]:
        return self._packages(install, self._settings if settings is None else settings).get(mod.mod_id, [])

    # ------------------------------------------------------------- build
    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str = "") -> BuildResult:
        if lang not in self.languages:
            raise ValueError(f"{self.name} has no language {lang!r}")
        root, project = self._place(install)
        folder = self._paks_dir(root, project)
        target = os.path.join(folder, OUTPUT)
        if not inside(target, folder) or os.path.islink(long_path(target)):
            raise ValueError(f"Refusing to write {target}")
        found = self._texts(install)
        source, slot = self._source(found, settings), self._slot(found, lang, settings)
        given = {(u.mod_id, u.key): u for us in units.values() for u in us}
        stale = {str(u.extra.get("locale")) for u in given.values()} - {source}
        if stale:
            raise ValueError(f"The texts were scanned from another source language ({', '.join(sorted(stale))}) "
                             f"than the one set now ({source}). Scan again, then build.")
        counts: dict[str, int] = {}
        changed = 0
        done: dict[tuple[str, str], str] = {}      # (package, key) -> text for the game
        current = self._packages(install, settings)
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

        files, warnings = self._table_files(found, source, slot, done)
        files += self._locres_files(found, source, slot, current, done)
        if not files:
            raise ValueError("None of the translated texts has a place in the game.")
        self._write(target, files, project)

        undo = f"Restart a running game. To undo it, delete {OUTPUT}" + (
            " and the .utoc and .ucas files of the same name." if os.path.isfile(long_path(target[:-4] + ".utoc")) else ".")
        warnings.insert(0, f"Choose {slot} in the game's language settings: the translation takes the place of {slot}. "
                        f"{undo}" if slot else f"The game has one language only and shows the translation in its place. {undo}")
        warnings.append("Build again after every game update, otherwise new texts stay missing.")
        if changed:
            warnings.insert(0, f"{changed} texts are new or changed in the game since the last scan and stay in "
                               f"{source}. Scan again to translate them.")
        return BuildResult(target, sum(counts.values()),
                           [(mods[m].name if m in mods else m, n) for m, n in counts.items()], warnings=warnings)

    @staticmethod
    def _table_files(found: _Texts, source: str, slot: str | None, done: dict) -> tuple[list[tuple[str, bytes]], list[str]]:
        files, warnings = [], []
        for title, versions in found.groups.items():
            if source not in versions:
                continue
            if slot not in versions:
                warnings.append(f"The table {title} has no version in {slot} and is left out.")
                continue
            name, table = versions[slot]
            for row in table.rows:                 # what is not translated shows the source language
                for c, text in enumerate(row.texts):
                    new = done.get((TABLE + title, _cell(row, c)))
                    if text is not None and new is not None:
                        row.texts[c] = new
            asset, data = write_table(table)
            files += [(name + ".uasset", asset), (name + ".uexp", data)]
        return files, warnings

    @staticmethod
    def _locres_files(found: _Texts, source: str, slot: str | None, current: dict, done: dict) -> list[tuple[str, bytes]]:
        """One file per target and culture. Texts of the game's own files are written in full, because the new
        file replaces the old one; texts inside assets only when they are translated (the asset has the rest)."""
        entries: dict[str, list[LocEntry]] = {}
        for package in (LOCRES, WIDGETS, OTHER):
            for u in current.get(package, ()):
                src, new = texts.decode(u.source), done[package, u.key]
                if package == LOCRES or new != src:
                    entries.setdefault(u.extra.get("target", "Game"), []).append(
                        LocEntry(u.extra["namespace"], u.extra["key"], u.extra.get("hash", source_hash(src)), new))
        languages = {_culture_language(c) for t in found.locres.values() for c in t}
        files = []
        for target, rows in entries.items():
            if slot and len(languages) > 1:        # the game's menu switches the localization files, too
                cultures = found.cultures(target, slot) or [GAME_LANGUAGES[slot][0] if slot in GAME_LANGUAGES else slot]
            else:
                cultures = sorted({*CULTURES, *found.cultures(target, source)})
            data = write_locres(rows)
            files += [(f"Localization/{target}/{c}/{target}.locres", data) for c in cultures]
        return files

    @staticmethod
    def _write(target: str, files: list[tuple[str, bytes]], project: str) -> None:
        """The pak; for games with IoStore containers also an empty container of the same name, without which
        they ignore the pak. The pak comes last, so a failure before leaves no half translation."""
        if os.path.isfile(long_path(os.path.join(os.path.dirname(target), "global.utoc"))):
            toc, cas = iostore.empty_container(iostore.container_id(os.path.basename(target)))
            atomic_write_bytes(target[:-4] + ".ucas", cas)
            atomic_write_bytes(target[:-4] + ".utoc", toc)
        atomic_write_bytes(target, write_pak(files, f"../../../{project}/Content/"))


def _cell(row, column: int) -> str:
    return row.name if len(row.texts) == 1 else f"{row.name}/{column}"
