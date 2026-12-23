"""Godot 4 plugin: games that use Godot's own translation system (``tr()``, CSV imported as
``.translation`` resources), with Dialogic 2 timelines recognised for keys, speakers and order.

The game's resource pack (``<game>.pck`` or embedded in the executable) is read without running game
code. The texts come from the translation files of one locale the game ships (the source language,
English when present). The build writes copies of those files with Lokingual's translation – same
locale, so the game's language menu keeps working – into ``lokingual/`` next to the game and an
``override.cfg`` next to the executable that replaces the project's translation list (Godot reads it
at start). In the game the user chooses the source language. The game's own files are not changed.

OptimizedTranslation (Godot's default for imported CSV) stores only hashes of the message keys. The
copies keep the hash tables, so every key works without knowing it. Keys are recovered from the
game's scripts, scenes and Dialogic files only for context (speaker, order, reference language).
"""
from __future__ import annotations

import itertools
import os
import re
import shutil
import time
from dataclasses import dataclass, field

from ...core.fsutil import atomic_write_bytes, atomic_write_text, long_path
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit, is_translatable as _core_is_translatable
from ..base import BuildResult, GameInstall, GamePlugin, free_path, inside
from . import dialogic
from .gdres import TranslationTable, read_translation, signed_hash, write_optimized
from .keys import KeyMatcher, candidates_from_binary, candidates_from_text
from .pck import GodotFormatError, Pck, find_pck_start
from .projectsettings import (is_lokingual_override, override_cfg, read_project_binary,
                              translation_paths)

__all__ = ["GodotPlugin", "LANGUAGES", "OUTPUT_DIR", "OVERRIDE_NAME", "decode", "encode", "is_translatable"]

OUTPUT_DIR = "lokingual"
OVERRIDE_NAME = "override.cfg"
README_NAME = "README.txt"
MARKER = "Written by Lokingual"
_SAFE_CODE_RE = re.compile(r"[A-Za-z0-9_-]+")
_SCAN_SKIP_DIRS = frozenset({"node_modules", "__pycache__"})
_EXE_EXTS = (".exe", ".x86_64", ".x86_32", ".arm64", ".arm32", ".64", ".32", "")
_MIN_EXE_SIZE = 1024 * 1024
_TEXT_EXTS = frozenset({"gd", "tscn", "tres", "json", "cfg", "dch", "dtl", "txt", "csv", "ini", "xml", "yaml"})
_BINARY_EXTS = frozenset({"scn", "res", "gdc"})
_MAX_CANDIDATE_FILE = 20 * 1024 * 1024

# Lokingual language code -> English name (target languages; the translation replaces the texts of the
# source locale, so it uses that locale's fonts).
LANGUAGES: dict[str, str] = {
    "de": "German",
    "en": "English",
    "fr": "French",
    "es": "Spanish",
    "it": "Italian",
    "pl": "Polish",
    "pt-br": "Brazilian Portuguese",
    "nl": "Dutch",
    "cs": "Czech",
    "tr": "Turkish",
    "sv": "Swedish",
}

# Godot locale (also the non-standard codes games use) -> English name.
_LOCALE_NAMES = {
    "en": "English", "ko": "Korean", "kr": "Korean", "ja": "Japanese", "jp": "Japanese",
    "zh": "Chinese", "zh_CN": "Simplified Chinese", "zh_TW": "Traditional Chinese", "cn": "Simplified Chinese",
    "tw": "Traditional Chinese", "de": "German", "fr": "French", "es": "Spanish", "it": "Italian",
    "pt": "Portuguese", "pt_BR": "Brazilian Portuguese", "ru": "Russian", "pl": "Polish", "uk": "Ukrainian",
    "tr": "Turkish", "nl": "Dutch", "cs": "Czech", "sv": "Swedish", "vi": "Vietnamese", "th": "Thai",
    "id": "Indonesian", "ar": "Arabic",
}


def locale_name(code: str) -> str:
    return _LOCALE_NAMES.get(code) or _LOCALE_NAMES.get(code.split("_")[0]) or code


# ------------------------------------------------------------------ text codes
# printf-style codes the game fills in with ``"..." % value`` become ``{%d}`` placeholders,
# which the core protects.
_PRINTF_RE = re.compile(r"%(?:%|[-+0]*\d*(?:\.\d+)?[sdifxXoceEgG])")
_TOKEN_RE = re.compile(r"\{(%(?:%|[-+0]*\d*(?:\.\d+)?[sdifxXoceEgG]))\}")


def _encodable(original: str) -> bool:
    return bool(original) and "%" in original and "{%" not in original


def encode(text: str) -> str:
    """``%d`` -> ``{%d}``. A text that already contains ``{%`` stays as it is."""
    if not _encodable(text):
        return text
    return _PRINTF_RE.sub(lambda m: "{" + m.group(0) + "}", text)


def decode(text: str, original: str) -> str:
    """Inverse of :func:`encode`; ``decode(encode(s), s) == s``."""
    if not text or "{%" not in text or not _encodable(original):
        return text
    return _TOKEN_RE.sub(lambda m: m.group(1), text)


def is_translatable(source: str) -> bool:
    return bool(source) and _core_is_translatable(_TOKEN_RE.sub(" ", source))


# ------------------------------------------------------------------ game data
@dataclass
class _Group:
    """One translation (usually one imported CSV): its file per locale."""
    gid: str                                   # package id
    stem: str                                  # path without ".<locale>.translation"
    paths: dict[str, str] = field(default_factory=dict)            # locale -> res:// path
    tables: dict[str, TranslationTable] = field(default_factory=dict)


@dataclass
class _GameData:
    signature: tuple
    pck_path: str
    title: str
    settings: dict
    groups: dict[str, _Group]                  # gid -> group, in project order
    skipped: list[str]                         # translation paths Lokingual cannot read
    keys: dict[str, dict[int, str]]            # "gid|locale" -> entry index -> recovered key
    lines: dict[str, dialogic.DialogicLine]    # dialogic key -> line
    characters: dict[str, str]                 # dialogic character identifier -> translation id
    engine: tuple[int, int, int] = (4, 0, 0)   # Godot version the game runs on


def _open_game_pck(folder: str) -> Pck | None:
    """Opened resource pack of the game in ``folder``: ``<name>.pck`` or an executable with an
    embedded pack."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    pcks, exes = [], []
    for n in names:
        p = os.path.join(folder, n)
        try:
            if not os.path.isfile(p):                  # a symlinked pack is fine: it is only read
                continue
        except OSError:
            continue
        low = n.lower()
        if low.endswith(".pck"):
            pcks.append(p)
        elif os.path.splitext(low)[1] in _EXE_EXTS:
            try:
                if os.path.getsize(p) >= _MIN_EXE_SIZE:
                    exes.append(p)
            except OSError:
                continue
    # Godot's order: the pack embedded in the executable, then <executable>.pck; other packs (DLC,
    # patches) only when no main pack was found. The main pack holds project.binary.
    bases = {os.path.splitext(os.path.basename(e))[0].lower() for e in exes}
    bases |= {os.path.basename(e).lower() for e in exes}
    pcks.sort(key=lambda p: (os.path.basename(p)[:-4].lower() not in bases, p))
    for p in exes + pcks:
        if find_pck_start(p) is None:
            continue
        try:
            pck = Pck.open(p)
            if "project.binary" in pck.entries:
                return pck
        except GodotFormatError:
            continue
    return None


def _game_pck(folder: str) -> str | None:
    """The file holding the game's resource pack in ``folder``: ``<name>.pck`` or an executable with
    an embedded pack."""
    pck = _open_game_pck(folder)
    return pck.path if pck is not None else None


def _signature(path: str) -> tuple:
    try:
        st = os.stat(long_path(path))
        return (path, st.st_size, st.st_mtime_ns)
    except OSError:
        return (path,)


def _gid(stem: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", stem.rsplit("/", 1)[-1].lower()).strip("_") or "texts"
    gid, n = base, 2
    while gid in taken:
        gid = f"{base}_{n}"
        n += 1
    taken.add(gid)
    return gid


def _read_game(pck_path: str, pck: Pck | None = None) -> _GameData:
    pck = pck or Pck.open(pck_path)
    if pck.godot_version[0] != 4:
        raise GodotFormatError(f"Godot {pck.godot_version[0]} games are not supported (Godot 4 only)")
    if "project.binary" not in pck.entries:
        raise GodotFormatError("the resource pack has no project.binary")
    settings = read_project_binary(pck.read("project.binary"))
    title = settings.get("application/config/name")
    title = title.strip() if isinstance(title, str) and title.strip() else \
        os.path.splitext(os.path.basename(pck_path))[0]
    groups: dict[str, _Group] = {}
    by_stem: dict[str, _Group] = {}
    taken: set[str] = set()
    skipped: list[str] = []
    for path in translation_paths(settings):
        rel = path[len("res://"):] if path.startswith("res://") else path
        if not path.endswith(".translation") or rel not in pck.entries:
            skipped.append(path)
            continue
        try:
            table = read_translation(pck.read(rel))
        except GodotFormatError:
            skipped.append(path)
            continue
        suffix = f".{table.locale}.translation"
        stem = path[:-len(suffix)] if path.endswith(suffix) else path[:-len(".translation")]
        grp = by_stem.get(stem)
        if grp is None:
            grp = by_stem[stem] = _Group(_gid(stem, taken), stem)
            groups[grp.gid] = grp
        if table.locale in grp.tables:                 # two files of one locale: keep the first (as Godot)
            skipped.append(path)
            continue
        grp.paths[table.locale] = path
        grp.tables[table.locale] = table

    # Dialogic timelines and characters (for line context, speaker names and order).
    lines: dict[str, dialogic.DialogicLine] = {}
    characters: dict[str, str] = {}
    for rel, entry in sorted(pck.entries.items()):
        ext = rel.rsplit(".", 1)[-1].lower() if "." in rel.rsplit("/", 1)[-1] else ""
        if entry.encrypted or entry.size > _MAX_CANDIDATE_FILE or ext not in ("dtl", "dch"):
            continue
        try:
            text = pck.read(rel).decode("utf-8", errors="replace")
        except GodotFormatError:
            continue
        if ext == "dtl":
            name = rel.rsplit("/", 1)[-1][:-4]
            for line in dialogic.parse_timeline(name, text):
                for k in line.keys:
                    lines.setdefault(k, line)
        else:
            ck = dialogic.character_keys(text)
            if ck:
                characters[rel.rsplit("/", 1)[-1][:-4]] = ck[0]
    return _GameData(_signature(pck_path), pck_path, title, settings, groups, skipped, {}, lines, characters,
                     pck.godot_version)


def _collect_candidates(pck_path: str) -> set[str]:
    """Candidate keys from scripts, scenes and data files of ``pck_path``."""
    pck = Pck.open(pck_path)
    generic: set[str] = set()
    for rel, entry in sorted(pck.entries.items()):
        ext = rel.rsplit(".", 1)[-1].lower() if "." in rel.rsplit("/", 1)[-1] else ""
        if entry.encrypted or entry.size > _MAX_CANDIDATE_FILE or (ext not in _TEXT_EXTS and ext not in _BINARY_EXTS):
            continue
        try:
            data = pck.read(rel)
        except GodotFormatError:
            continue
        if ext in _BINARY_EXTS:
            generic |= candidates_from_binary(data)
        else:
            generic |= candidates_from_text(data.decode("utf-8", errors="replace"))
    return generic


def _same_keys(a: TranslationTable, b: TranslationTable) -> bool:
    return (a.kind == b.kind == "optimized"
            and len(a.entries) == len(b.entries)
            and a.hash_table == b.hash_table
            and signed_hash(a.version) == signed_hash(b.version)
            and all(x.bucket == y.bucket and x.key_hash == y.key_hash
                    and a.bucket_table[x.bucket + 1] == b.bucket_table[y.bucket + 1]
                    for x, y in zip(a.entries, b.entries)))


def _recover_keys(data: _GameData, grp: _Group, loc: str) -> dict[int, str]:
    """Entry index -> recovered key for ``(grp, loc)``, computed on first use and cached in ``data``."""
    cache_key = f"{grp.gid}|{loc}"
    cached = data.keys.get(cache_key)
    if cached is not None:
        return cached
    table = grp.tables.get(loc)
    if table is None:
        return {}
    if table.kind == "plain" or not table.entries:
        found = {i: e.key for i, e in enumerate(table.entries) if e.key} if table.kind == "plain" else {}
        data.keys[cache_key] = found
        return found
    char_keys = [f"Character/{tid}/{prop}" for tid in data.characters.values() for prop in ("name", "nicknames")]
    generic = _collect_candidates(data.pck_path)
    done: list[tuple[TranslationTable, dict[int, str]]] = []
    targets = list(data.groups.values()) if grp.gid in data.groups else [*data.groups.values(), grp]
    for g in targets:
        t = g.tables.get(loc)
        if t is None or t.kind != "optimized" or f"{g.gid}|{loc}" in data.keys:
            continue
        if not t.entries:
            data.keys[f"{g.gid}|{loc}"] = {}
            continue
        prev = next((res for seen_t, res in done if _same_keys(seen_t, t)), None)
        if prev is not None:
            data.keys[f"{g.gid}|{loc}"] = dict(prev)
            continue
        res = KeyMatcher(t).recover(itertools.chain(data.lines, char_keys, generic))
        data.keys[f"{g.gid}|{loc}"] = res
        done.append((t, res))
        for g2 in targets:
            for loc2, t2 in g2.tables.items():
                k2 = f"{g2.gid}|{loc2}"
                if k2 not in data.keys and _same_keys(t, t2):
                    data.keys[k2] = dict(res)
    return data.keys[cache_key]


def _is_ours_dir(folder: str) -> bool:
    try:
        with open(long_path(os.path.join(folder, README_NAME)), encoding="utf-8") as f:
            return MARKER in f.readline()
    except (OSError, UnicodeDecodeError):
        return False


def _is_ours_override(path: str) -> bool:
    try:
        with open(long_path(path), encoding="utf-8") as f:
            return is_lokingual_override(f.read(4096), MARKER)
    except (OSError, UnicodeDecodeError):
        return False


def _cfg_paths(path: str, game_dir: str, windows_game: bool) -> list[str]:
    """Ways to name our file ``path`` in override.cfg, best first. Godot takes the first translation
    that loads and only logs the others: the absolute path; for a Windows game on another system
    (Wine, Proton) the same path on drive Z:, because Windows Godot cannot open ``/home/...``; and the
    path relative to the game folder, which works when the game starts there (also after moving it)."""
    absolute = os.path.abspath(path).replace("\\", "/")
    out = [absolute]
    if windows_game and os.name != "nt" and absolute.startswith("/"):
        out.append("Z:" + absolute)
    out.append(os.path.relpath(path, game_dir).replace("\\", "/"))
    return out


def _slot(table: TranslationTable, i: int) -> str:
    """Position of entry ``i`` that does not depend on key recovery: bucket and key hash (or the key of
    a plain translation)."""
    e = table.entries[i]
    return f"{e.bucket}:{e.key_hash:08x}" if table.kind == "optimized" else f"key:{e.key}"


# ------------------------------------------------------------------ plugin
class GodotPlugin(GamePlugin):
    id = "godot"
    name = "Godot 4"
    languages = LANGUAGES
    multi_instance = True

    def __init__(self) -> None:
        self._cache: dict[str, _GameData] = {}
        self._pck_paths: dict[str, str] = {}
        self._settings: dict = {}

    def _game(self, install: GameInstall) -> _GameData:
        inst_key = os.path.normpath(install.path)
        cached_pck = self._pck_paths.get(inst_key)
        if cached_pck is not None:
            hit = self._cache.get(cached_pck)
            sig = _signature(cached_pck)
            if hit is not None and len(sig) == 3 and hit.signature == sig:
                return hit
        pck = _open_game_pck(install.path)
        if pck is None:
            self._pck_paths.pop(inst_key, None)
            raise ValueError(f"No Godot game (resource pack) in {install.path}")
        pck_path = pck.path
        hit = self._cache.get(pck_path)
        sig = _signature(pck_path)
        if hit is not None and len(sig) == 3 and hit.signature == sig:
            self._pck_paths[inst_key] = pck_path
            return hit
        try:
            data = _read_game(pck_path, pck)
        except GodotFormatError as e:
            raise ValueError(f"{os.path.basename(pck_path)}: {e}") from e
        self._cache[pck_path] = data
        self._pck_paths[inst_key] = pck_path
        return data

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
        try:
            base = os.path.realpath(os.path.expanduser(path.strip()))
            if os.path.isfile(base):
                base = os.path.dirname(base)
            if not os.path.isdir(base):
                return None
            pck = _open_game_pck(base)
            if pck is None or pck.godot_version[0] != 4:
                return None
            settings = read_project_binary(pck.read("project.binary"))
        except (OSError, ValueError):
            return None
        if not any(p.endswith(".translation") for p in translation_paths(settings)):
            return None
        title = settings.get("application/config/name")
        version = settings.get("application/config/version")
        title = title.strip() if isinstance(title, str) and title.strip() else os.path.basename(base)
        return GameInstall(self.id, base, version if isinstance(version, str) else "", {"title": title})

    def find_installs(self, folder: str, max_depth: int = 3) -> list[GameInstall]:
        if not isinstance(folder, str) or not folder.strip():
            return []
        start = os.path.realpath(os.path.expanduser(folder.strip()))
        if not os.path.isdir(start):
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
                entries = sorted(os.scandir(path), key=lambda e: e.name)
            except OSError:
                return
            for e in entries:
                if e.name.startswith(".") or e.name in _SCAN_SKIP_DIRS:
                    continue
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                walk(e.path, depth + 1)

        walk(start, 0)
        return sorted(found.values(), key=lambda i: (str(i.extra.get("title", "")).casefold(), i.path))

    # ------------------------------------------------------------- source language
    @staticmethod
    def _locales(data: _GameData) -> list[str]:
        return sorted({loc for g in data.groups.values() for loc in g.tables})

    def source_languages(self, install: GameInstall) -> list[str]:
        """Locales the game ships, the default first (the settings dialog preselects the first one)."""
        data = self._game(install)
        locales = self._locales(data)
        if not locales:
            return []
        default = self._source_locale(install, {}, data)
        return [default] + [loc for loc in locales if loc != default]

    def _source_locale(self, install: GameInstall, settings: dict | None, data: _GameData | None = None) -> str:
        data = data or self._game(install)
        locales = self._locales(data)
        if not locales:
            raise ValueError("The game ships no translation files Lokingual can read.")
        req = str((settings or {}).get("source_language") or "").strip()
        if req:
            if req not in locales:
                raise ValueError(f"Unknown source_language {req!r}. Valid values: {', '.join(locales)}")
            return req
        if "en" in locales:
            return "en"
        return max(locales, key=lambda loc: sum(len(g.tables[loc].entries) for g in data.groups.values()
                                                if loc in g.tables))

    def source_language(self, install: GameInstall, settings: dict | None) -> str:
        return locale_name(self._source_locale(install, settings))

    # ------------------------------------------------------------- scan
    def _title(self, install: GameInstall, data: _GameData) -> str:
        return str(install.extra.get("title") or "") or data.title or self.name

    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        self._source_locale(install, self._settings)

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        data = self._game(install)
        src = self._source_locale(install, self._settings, data)
        title = self._title(install, data)
        out = []
        for grp in data.groups.values():
            if src not in grp.tables:
                continue
            keys = _recover_keys(data, grp, src)
            label = grp.stem.rsplit("/", 1)[-1]
            if any(k.startswith(("Text/", "Choice/")) for k in keys.values()):
                label = f"Dialogue ({label})"
            elif any(k.startswith("Character/") for k in keys.values()):
                label = f"Character names ({label})"
            out.append(ModInfo(grp.gid, f"{title} – {label}", install.path))
        return out

    def extract(self, install: GameInstall, mod: ModInfo, settings: dict | None = None) -> list[TextUnit]:
        data = self._game(install)
        src = self._source_locale(install, self._settings if settings is None else settings, data)
        grp = data.groups.get(mod.mod_id)
        if grp is None or src not in grp.tables:
            return []
        table = grp.tables[src]
        names = self._speaker_names(data, src)
        ref_loc, ref = self._reference(data, grp, src)
        units: list[tuple[tuple, TextUnit]] = []
        for i, (e, key) in enumerate(zip(table.entries, self._entry_keys(data, grp, src))):
            kind, extra, order = "text", {}, (2, key)
            line = data.lines.get(key)
            if line is not None:
                kind = "dialogue" if line.event == "Text" else "choice"
                extra = {"timeline": line.timeline, "line": line.line}
                if line.speaker:
                    extra["speaker"] = names.get(line.speaker, line.speaker)
                order = (0, line.timeline, line.line, key)
            elif key.startswith("Character/"):
                kind = "nickname" if key.endswith("/nicknames") else "name"
                order = (1, key)
            if ref is not None:
                r = ref(i, key)
                if r:
                    extra["reference"] = {locale_name(ref_loc): r}
            extra["slot"] = _slot(table, i)
            extra["locale"] = src
            source = encode(e.text)
            ok = kind != "nickname" and is_translatable(source)
            units.append((order, TextUnit(grp.gid, kind, key, source, context=kind, extra=extra,
                                          translatable=ok)))
        units.sort(key=lambda x: x[0])
        return [u for _o, u in units]

    @staticmethod
    def _speaker_names(data: _GameData, src: str) -> dict[str, str]:
        """Dialogic character identifier -> its name in the source language."""
        out: dict[str, str] = {}
        for grp in data.groups.values():
            table = grp.tables.get(src)
            if table is None:
                continue
            keys = _recover_keys(data, grp, src)
            by_key = {k: table.entries[i].text for i, k in keys.items()}
            for ident, tid in data.characters.items():
                name = by_key.get(f"Character/{tid}/name")
                if name:
                    out.setdefault(ident, name)
        return out

    @staticmethod
    def _reference(data: _GameData, grp: _Group, src: str):
        """(locale, lookup(entry index, key) -> text) of the game's original language
        (Dialogic's original locale) when it differs from the source; else ("", None)."""
        ref_loc = data.settings.get("dialogic/translation/original_locale")
        if not isinstance(ref_loc, str) or ref_loc == src or ref_loc not in grp.tables:
            return "", None
        ref, table = grp.tables[ref_loc], grp.tables[src]
        if (ref.kind == table.kind == "optimized" and ref.hash_table == table.hash_table
                and len(ref.entries) == len(table.entries)):
            by_slot = {(e.bucket, e.key_hash): e.text for e in ref.entries}
            return ref_loc, lambda i, _k: by_slot.get((table.entries[i].bucket, table.entries[i].key_hash), "")
        if ref.kind == "optimized":
            km = KeyMatcher(ref)

            def lookup(_i: int, key: str) -> str:
                j = km.match(key) if not key.startswith("#") else None
                return ref.entries[j].text if j is not None else ""
            return ref_loc, lookup
        by_key = {e.key: e.text for e in ref.entries}
        return ref_loc, lambda _i, key: by_key.get(key, "")

    # ------------------------------------------------------------- build
    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str = "") -> BuildResult:
        if not isinstance(lang, str) or not _SAFE_CODE_RE.fullmatch(lang):
            raise ValueError(f"Invalid language code: {lang!r}")
        if lang not in self.languages:
            raise ValueError(f"{self.name} has no language {lang!r}")
        data = self._game(install)
        src = self._source_locale(install, settings, data)
        game_dir = os.path.dirname(os.path.abspath(data.pck_path))
        out_dir = os.path.join(game_dir, OUTPUT_DIR)
        override = os.path.join(game_dir, OVERRIDE_NAME)
        for p in (out_dir, override):
            if not inside(p, install.path) or os.path.islink(p):
                raise ValueError(f"Refusing to write outside the game folder: {p}")
        if os.path.exists(long_path(out_dir)) and not _is_ours_dir(out_dir):
            raise ValueError(f"{out_dir} exists and was not made by Lokingual – not writing into it.")
        if os.path.exists(long_path(override)) and not _is_ours_override(override):
            raise ValueError(f"The game already has an {OVERRIDE_NAME} ({override}). Lokingual does not "
                             "change it; move it away to build.")
        if data.settings.get("application/config/disable_project_settings_override") is True:
            raise ValueError(f"This game ignores {OVERRIDE_NAME} (a Godot 4.6 project setting), so Lokingual "
                             "cannot point it at a translation.")

        stale = {u.extra.get("locale") for us in units.values() for u in us
                 if isinstance(u.extra, dict) and u.extra.get("locale")} - {src}
        if stale:
            raise ValueError(f"The texts were scanned from another source language ({', '.join(sorted(stale))}) "
                             f"than the one set now ({src}). Scan again, then build.")
        written: dict[str, tuple[str, str]] = {}         # res:// path -> our file, its late copy
        files: dict[str, bytes] = {}
        counts: dict[str, int] = {}
        matched = given = 0
        for gid, mod_units in units.items():
            grp = data.groups.get(gid)
            if grp is None or src not in grp.tables:
                continue
            table = grp.tables[src]
            by_slot = {u.extra.get("slot"): u for u in mod_units if isinstance(u.extra, dict) and u.extra.get("slot")}
            by_key = {u.key: u for u in mod_units}
            given += sum(1 for u in mod_units if u.source)
            texts, n = [], 0
            for i, (e, key) in enumerate(zip(table.entries, self._entry_keys(data, grp, src))):
                u = by_slot.get(_slot(table, i)) or by_key.get(key)
                if u is None or u.source != encode(e.text):          # another text there: not ours
                    texts.append(e.text)
                    continue
                matched += bool(e.text)
                dst = memory.translation(u.source) if u.translatable else None
                if dst is not None:
                    texts.append(decode(dst, e.text))
                    n += 1
                else:
                    texts.append(e.text)
            if not n:
                continue
            name = os.path.basename(grp.paths[src].replace("\\", "/"))
            taken = {f.casefold() for f in files}
            if not name.endswith(".translation") or name.casefold() in taken or \
                    name[:-len(".translation")].casefold() + ".late.translation" in taken:
                name = f"{gid}.{src}.translation"
            late = name[:-len(".translation")] + ".late.translation"
            blob = write_optimized(table, texts, src, signed=signed_hash(data.engine))
            files[name] = files[late] = blob
            written[grp.paths[src]] = (os.path.join(out_dir, name), os.path.join(out_dir, late))
            counts[gid] = n

        warnings: list[str] = []
        if data.skipped:
            warnings.append(f"{len(data.skipped)} translation files of the game could not be read and stay "
                            f"unchanged: {', '.join(data.skipped[:3])}")
        if given and not matched:
            raise ValueError(f"The scanned texts do not match the game's {locale_name(src)} texts (another "
                             "source language or a game update?). Scan again, then build.")
        if not files:
            raise ValueError("Nothing is translated yet – nothing to build.")
        for name in (README_NAME, *files):
            target = os.path.join(out_dir, name)
            if (not name or "/" in name or "\\" in name or os.path.islink(target)
                    or not inside(target, out_dir)
                    or os.path.realpath(target) == os.path.realpath(out_dir)):
                raise ValueError(f"Refusing to write outside {out_dir}: {target}")

        os.makedirs(long_path(out_dir), exist_ok=True)
        if not os.path.exists(long_path(os.path.join(out_dir, README_NAME))):
            atomic_write_text(os.path.join(out_dir, README_NAME),
                              f"{MARKER}. These are translation files for the game; {OVERRIDE_NAME} next to the "
                              "game's executable points the game at them.\nTo undo, delete this folder and "
                              f"{OVERRIDE_NAME}.\n")
        for name, blob in files.items():
            atomic_write_bytes(os.path.join(out_dir, name), blob)
        for old in os.listdir(long_path(out_dir)):          # files of an earlier build that are not used now
            if old.endswith(".translation") and old not in files:
                try:
                    os.remove(long_path(os.path.join(out_dir, old)))
                except OSError:
                    pass

        # Ours first (Godot takes the first translation that has the text), the game's file last: should
        # none of ours load (game moved, odd launcher), the game shows its own texts instead of keys.
        # Godot stops at the first translation for an exact locale match ("en") but takes the last one for
        # a partial match ("en_US" against "en"), so a second copy of ours comes after the game's file.
        windows_game = data.pck_path.lower().endswith(".exe") or any(
            f.lower().endswith(".exe") for f in os.listdir(long_path(game_dir)))
        paths: list[str] = []
        for p in translation_paths(data.settings):
            if p in written:
                paths += _cfg_paths(written[p][0], game_dir, windows_game)
            paths.append(p)
            if p in written:
                paths += _cfg_paths(written[p][1], game_dir, windows_game)
        backup_path = ""
        if os.path.exists(long_path(override)) and backup_dir:
            os.makedirs(long_path(backup_dir), exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup_path = free_path(os.path.join(backup_dir, f"{stamp}-{OVERRIDE_NAME}"), lambda _p: False)
            shutil.copy2(long_path(override), long_path(backup_path))
        header = (f"{MARKER} ({LANGUAGES[lang]} translation, {time.strftime('%Y-%m-%d %H:%M:%S')}).\n"
                  f"It makes the game load the translation in the folder '{OUTPUT_DIR}' instead of its "
                  f"{locale_name(src)} texts.\nTo undo, delete this file and the folder '{OUTPUT_DIR}'.")
        atomic_write_text(override, override_cfg(paths, header))

        warnings.append(
            f"In the game choose the language {locale_name(src)} – it now shows the {LANGUAGES[lang]} "
            f"translation. The game reads the translation only when it starts: restart it after each build. "
            f"Build again after moving or updating the game. To undo, delete {OVERRIDE_NAME} and the folder '{OUTPUT_DIR}' next to the game."
        )
        total = sum(counts.values())
        result_mods = [(mods[m].name if m in mods else m, n) for m, n in counts.items()]
        return BuildResult(override, total, result_mods, backup_path=backup_path, warnings=warnings)

    @staticmethod
    def _entry_keys(data: _GameData, grp: _Group, src: str) -> list[str]:
        """Unit key of every entry of the source table (as in :meth:`extract`)."""
        table = grp.tables[src]
        keys = _recover_keys(data, grp, src)
        out, seen = [], set()
        for i, e in enumerate(table.entries):
            key = keys.get(i) or f"#{e.key_hash:08x}"
            if key in seen:
                key = f"{key}@{e.bucket}"
            seen.add(key)
            out.append(key)
        return out
