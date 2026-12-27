"""Unity games that keep their texts in I2 Localization (a widely used Unity asset).

The language table is one object in ``<Game>_Data/resources.assets`` (or another asset file) with a
text per term and language. The scan reads one language the game ships. The build puts the translation
in the place of a language the game ships (:meth:`UnityI2Plugin._slot`), because most language menus
have a fixed list, and keeps the original file next to it as ``<file>.lokingual_original``. Mono and
IL2CPP games work alike: no game code is read or changed.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
from dataclasses import dataclass

from ...core.fsutil import long_path
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit, is_translatable as _core_is_translatable
from ..base import BuildResult, GameInstall, GamePlugin, inside
from .assetfile import MONO_BEHAVIOUR, AssetFile, AssetFormatError, AssetObject, is_patched, patch_file
from .i2table import TEXT_TERM, I2FormatError, I2Table, Language, looks_like_table, parse_table

__all__ = ["BACKUP_SUFFIX", "LANGUAGES", "UnityI2Plugin", "decode", "encode", "is_translatable"]

BACKUP_SUFFIX = ".lokingual_original"
LANG_DISABLED = 1                        # language flag: not offered by the game
SLOT_ADD = "add"                         # setting "language_slot": add a language instead of replacing one
SLOT_ORDER = ("fr", "es", "it", "pt", "pt-br", "pl", "tr")     # replaced by default, the first the game has
MIN_PACKAGE = 20                         # smaller categories go into one package "Other"
_HEAD_BYTES = 2048
_SCAN_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "MonoBleedingEdge"})
_ASSET_NAME_RE = re.compile(r"(?:resources|sharedassets\d+|globalgamemanagers)\.assets|level\d+")

# code -> (English name for I2's list, the language's own name)
_NAMES: dict[str, tuple[str, str]] = {
    "de": ("German", "Deutsch"), "en": ("English", "English"), "fr": ("French", "Français"),
    "es": ("Spanish", "Español"), "it": ("Italian", "Italiano"), "pl": ("Polish", "Polski"),
    "pt-br": ("Portuguese (Brazil)", "Português"), "nl": ("Dutch", "Nederlands"),
    "cs": ("Czech", "Čeština"), "tr": ("Turkish", "Türkçe"), "sv": ("Swedish", "Svenska"),
    "ja": ("Japanese", "日本語"), "ko": ("Korean", "한국어"), "ru": ("Russian", "Русский"),
    "pt": ("Portuguese", "Português"), "uk": ("Ukrainian", "Українська"), "th": ("Thai", "ไทย"),
}
# Latin script only: the game's fonts have to contain the characters
LANGUAGES: dict[str, str] = {c: _NAMES[c][0] for c in
                             ("de", "en", "fr", "es", "it", "pl", "pt-br", "nl", "cs", "tr", "sv")}

# TextMeshPro tags the core does not protect itself (it knows b, i, color, size) -> {<tag>}
_TAG = (r"</?(?:align|allcaps|alpha|cspace|font|font-weight|gradient|indent|line-height|line-indent|link|"
        r"lowercase|margin|mark|material|mspace|nobr|noparse|page|pos|quad|rotate|s|smallcaps|space|sprite|"
        r"style|sub|sup|u|uppercase|voffset|width)(?:[ =][^<>{}]*)?/?>")
_TAG_RE = re.compile(_TAG, re.IGNORECASE)
_TOKEN_RE = re.compile(r"\{(" + _TAG + r")\}", re.IGNORECASE)


def encode(text: str) -> str:
    return text if "{<" in text else _TAG_RE.sub(lambda m: "{" + m.group(0) + "}", text)


def decode(text: str, original: str) -> str:
    """Inverse of :func:`encode`; ``decode(encode(s), s) == s``."""
    return text if "{<" in original else _TOKEN_RE.sub(lambda m: m.group(1), text)


def is_translatable(source: str) -> bool:
    return bool(source) and _core_is_translatable(_TOKEN_RE.sub(" ", source))


@dataclass
class _Game:
    signature: tuple
    live: str                            # the file the game loads
    base: str                            # the game's own version of it (live or our backup)
    asset: AssetFile
    obj: AssetObject
    table: I2Table


def _data_dir(folder: str) -> str | None:
    """The ``<Game>_Data`` folder of a Unity game in ``folder`` (or ``folder`` itself)."""
    try:
        names = [""] if folder.endswith("_Data") else sorted(
            n for n in os.listdir(long_path(folder)) if n.endswith("_Data"))
    except OSError:
        return None
    for n in names:
        d = os.path.join(folder, n) if n else folder
        if os.path.isfile(long_path(os.path.join(d, "globalgamemanagers"))):
            return d
    return None


def _asset_paths(data_dir: str) -> list[str]:
    names = [n for n in os.listdir(long_path(data_dir)) if _ASSET_NAME_RE.fullmatch(n)]
    names.sort(key=lambda n: (n != "resources.assets", n))
    return [p for n in names if not os.path.islink(long_path(p := os.path.join(data_dir, n)))]


def _find_table(asset: AssetFile) -> tuple[AssetObject, I2Table] | None:
    """The largest language table of the file (small ones belong to examples or plugins)."""
    best = None
    with open(long_path(asset.path), "rb") as f:
        hits = [o for o in asset.objects if o.class_id == MONO_BEHAVIOUR and o.size > 64
                and looks_like_table(asset.read(o, _HEAD_BYTES, f), asset.endian)]
        for o in sorted(hits, key=lambda o: -o.size):
            try:
                best = o, parse_table(asset.read(o, None, f), asset.endian)
                break
            except I2FormatError:
                continue
    return best


def _signature(path: str) -> tuple:
    try:
        st = os.stat(long_path(path))
        return path, st.st_size, st.st_mtime_ns
    except OSError:
        return (path,)


def _norm_code(code: str) -> str:
    return code.strip().lower().replace("_", "-")


def _find_language(table: I2Table, code: str) -> int | None:
    """Index of the game's language for a Lokingual code ("de" also finds "de-DE", "pt-br" only itself)."""
    codes = [_norm_code(x.code) for x in table.languages]
    code = _norm_code(code)
    if code in codes:
        return codes.index(code)
    if "-" not in code:
        return next((i for i, c in enumerate(codes) if c.split("-")[0] == code), None)
    return None


def _show(lang: Language) -> str:
    """The language as the game's menu most likely names it."""
    c = _norm_code(lang.code)
    n = _NAMES.get(c) or _NAMES.get(c.split("-")[0])
    return n[1] if n else lang.name


def _own_name_terms(table: I2Table) -> set[int]:
    """Terms that hold each language's own name ("English", "Français", …), as language menus show it."""
    known = []
    for i, lang in enumerate(table.languages):
        c = _norm_code(lang.code)
        n = _NAMES.get(c) or _NAMES.get(c.split("-")[0])
        if n:
            known.append((i, n[1].casefold()))
    if len({n for _i, n in known}) < 2:
        return set()
    return {k for k, t in enumerate(table.terms) if t.type == TEXT_TERM
            and all(t.text(i).strip().casefold().startswith(n) for i, n in known)}


class UnityI2Plugin(GamePlugin):
    id = "unityi2"
    name = "Unity (I2 Localization)"
    languages = LANGUAGES
    multi_instance = True

    def __init__(self) -> None:
        self._cache: dict[str, _Game] = {}
        self._settings: dict = {}

    # ------------------------------------------------------------- the game's table
    def _game(self, path: str) -> _Game | None:
        key = os.path.normpath(path)
        hit = self._cache.get(key)
        if hit is not None and hit.signature == (_signature(hit.live), _signature(hit.base)):
            return hit
        self._cache.pop(key, None)
        data_dir = _data_dir(path)
        if data_dir is None:
            return None
        for live in _asset_paths(data_dir):
            backup = live + BACKUP_SUFFIX
            base = backup if is_patched(live) and os.path.isfile(long_path(backup)) else live
            try:
                asset = AssetFile(base)
                found = _find_table(asset)
            except (AssetFormatError, OSError):
                continue
            if found is not None:
                game = _Game((_signature(live), _signature(base)), live, base, asset, *found)
                self._cache[key] = game
                return game
        return None

    def _need(self, install: GameInstall) -> _Game:
        game = self._game(install.path)
        if game is None:
            raise ValueError(f"No I2 Localization texts found in {install.path}")
        return game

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
        if base.endswith("_Data"):
            base = os.path.dirname(base)
        if not os.path.isdir(base) or self._game(base) is None:
            return None
        return GameInstall(self.id, base, "", {"title": self._read_title(base)})

    @staticmethod
    def _read_title(base: str) -> str:
        data_dir = _data_dir(base) or ""
        try:
            with open(long_path(os.path.join(data_dir, "app.info")), encoding="utf-8", errors="replace") as f:
                lines = f.read(1000).splitlines()
            if len(lines) > 1 and lines[1].strip():
                return lines[1].strip()
        except OSError:
            pass
        return os.path.basename(data_dir).removesuffix("_Data") or os.path.basename(base)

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
        return sorted(found.values(), key=lambda i: (str(i.extra.get("title", "")).casefold(), i.path))

    # ------------------------------------------------------------- source language
    @staticmethod
    def _source_index(table: I2Table, settings: dict | None) -> int:
        names = [x.name for x in table.languages]
        req = str((settings or {}).get("source_language") or "").strip()
        if req:
            if req not in names:
                raise ValueError(f"Unknown source_language {req!r}. Valid values: {', '.join(names)}")
            return names.index(req)
        return _find_language(table, "en") or 0

    def source_languages(self, install: GameInstall) -> list[str]:
        """The languages of the game, the default first (the settings dialog preselects it)."""
        table = self._need(install).table
        names = [x.name for x in table.languages]
        default = names[self._source_index(table, {})]
        return [default] + [n for n in names if n != default]

    def source_language(self, install: GameInstall, settings: dict | None) -> str:
        table = self._need(install).table
        lang = table.languages[self._source_index(table, settings)]
        return lang.name.split(" (")[0] if _norm_code(lang.code).startswith("en") else lang.name

    @staticmethod
    def _slot(table: I2Table, src: int, lang: str, settings: dict | None) -> int | None:
        """The language whose texts the translation replaces; None: add a new one. The setting
        ``language_slot`` comes first, then the game's own version of the target language, then SLOT_ORDER."""
        names = [x.name for x in table.languages]
        own = _find_language(table, lang)
        if own == src:
            raise ValueError(f"The target language is the source language ({names[src]}).")
        req = str((settings or {}).get("language_slot") or "").strip()
        if req and req != SLOT_ADD:
            if req not in names or names.index(req) == src:
                valid = [SLOT_ADD, *(n for i, n in enumerate(names) if i != src)]
                raise ValueError(f"Invalid language_slot {req!r}. Valid values: {', '.join(valid)}")
            return names.index(req)
        if own is not None or req == SLOT_ADD:
            return own
        found = (_find_language(table, c) for c in SLOT_ORDER)
        return next((i for i in found if i is not None and i != src
                     and not table.languages[i].flags & LANG_DISABLED), None)

    # ------------------------------------------------------------- scan
    @staticmethod
    def _packages(table: I2Table) -> dict[str, str]:
        """category (first part of a term) -> package id; small ones share "other"."""
        sizes: dict[str, int] = {}
        for t in table.terms:
            cat = t.name.split("/")[0] if "/" in t.name else ""
            sizes[cat] = sizes.get(cat, 0) + 1
        return {c: "c" + hashlib.sha1(c.encode("utf-8", "surrogateescape")).hexdigest()[:10]
                if c and n >= MIN_PACKAGE else "other" for c, n in sizes.items()}

    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        self._source_index(self._need(install).table, self._settings)

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        title = str(install.extra.get("title") or self.name)
        out: dict[str, ModInfo] = {}
        for cat, pid in self._packages(self._need(install).table).items():
            label = "Other" if pid == "other" else cat.encode("utf-8", "replace").decode()
            out.setdefault(pid, ModInfo(pid, f"{title} – {label}", install.path))
        return list(out.values())

    def _units(self, table: I2Table, settings: dict | None) -> list[TextUnit]:
        src = self._source_index(table, settings)
        packages = self._packages(table)
        own_names = _own_name_terms(table)
        seen: dict[str, int] = {}
        last: dict[str, str] = {}                  # numbered scene -> its previous line
        out = []
        for i, t in enumerate(table.terms):
            seen[t.name] = seen.get(t.name, 0) + 1
            text = t.text(src)
            if t.type != TEXT_TERM or not text.strip():
                continue
            parent, _, leaf = t.name.rpartition("/")
            raw_ok = not re.search("[\ud800-\udfff]", t.name + text)
            key = t.name if seen[t.name] == 1 else f"{t.name}#{seen[t.name]}"
            extra: dict = {"locale": table.languages[src].name}
            line = parent and leaf.isdigit()
            if line and parent in last:
                extra["context"] = last[parent]
            if line and raw_ok:
                last[parent] = " ".join(text.split())
            source = encode(text) if raw_ok else text.encode("utf-8", "replace").decode()
            out.append(TextUnit(
                packages[t.name.split("/")[0] if "/" in t.name else ""], "dialogue" if line else "text",
                key.encode("utf-8", "replace").decode(), source, context="dialogue" if line else "text",
                extra=extra, translatable=raw_ok and i not in own_names and is_translatable(source)))
        return out

    def extract(self, install: GameInstall, mod: ModInfo, settings: dict | None = None) -> list[TextUnit]:
        table = self._need(install).table
        return [u for u in self._units(table, self._settings if settings is None else settings)
                if u.mod_id == mod.mod_id]

    # ------------------------------------------------------------- build
    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str = "") -> BuildResult:
        if lang not in self.languages:
            raise ValueError(f"{self.name} has no language {lang!r}")
        self._cache.pop(os.path.normpath(install.path), None)      # the table is changed below: a fresh one
        game = self._need(install)
        self._cache.pop(os.path.normpath(install.path), None)
        table = game.table
        backup, tmp = game.live + BACKUP_SUFFIX, game.live + ".lokingual_tmp"
        for p in (game.live, backup, tmp):
            if not inside(p, install.path) or os.path.islink(long_path(p)):
                raise ValueError(f"Refusing to write outside the game folder: {p}")
        if is_patched(game.base):
            raise ValueError(f"The game's original file is missing ({os.path.basename(backup)}). Restore "
                             f"{os.path.basename(game.live)} (unpack the game again or let the store check its "
                             "files), then scan and build.")
        src = self._source_index(table, settings)
        locale = table.languages[src].name
        given = {(u.mod_id, u.key): u for us in units.values() for u in us}
        stale = {str(u.extra.get("locale")) for u in given.values()} - {locale}
        if stale:
            raise ValueError(f"The texts were scanned from another source language ({', '.join(sorted(stale))}) "
                             f"than the one set now ({locale}). Scan again, then build.")
        col = self._slot(table, src, lang, settings)
        current = self._units(table, settings)
        own_names = _own_name_terms(table)
        added, replaced = col is None, ""
        if col is not None and col != _find_language(table, lang):
            replaced = _show(table.languages[col])
            for t in table.terms:                  # what is not translated shows the source language
                if t.type == TEXT_TERM:
                    t.texts[col], t.flags[col] = t.texts[src], t.flags[src]
        if col is None:
            col = table.add_language(_NAMES[lang][0], "pt-BR" if lang == "pt-br" else lang, src)
        by_key: dict[str, int] = {}
        seen: dict[str, int] = {}
        for i, t in enumerate(table.terms):
            seen[t.name] = seen.get(t.name, 0) + 1
            key = t.name if seen[t.name] == 1 else f"{t.name}#{seen[t.name]}"
            by_key.setdefault(key.encode("utf-8", "replace").decode(), i)
        counts: dict[str, int] = {}
        changed = 0
        for u in current:
            old = given.get((u.mod_id, u.key))
            if old is None or old.source != u.source:
                changed += u.translatable
                continue
            dst = memory.translation(u.source) if u.translatable else None
            if dst is None:
                continue
            t = table.terms[by_key[u.key]]
            t.texts[col] = decode(dst, t.text(src)).encode("utf-8", "replace")
            t.flags[col] = 0
            counts[u.mod_id] = counts.get(u.mod_id, 0) + 1
        if not counts:
            raise ValueError("The scanned texts do not match the game (a game update?). Scan again, then build."
                             if changed else "Nothing is translated yet – nothing to build.")
        for i in own_names:
            table.terms[i].texts[col] = _NAMES[lang][1].encode("utf-8")
        table.languages[col].flags = 0             # enabled, and not reloaded from a file of its own
        table.stop_online_update()

        # a live file without our mark is the game's own (first build or a game update): keep it
        if game.base == game.live:
            self._keep_original(game.live, backup)
        try:
            shutil.copyfile(long_path(game.base), long_path(tmp))      # new file: writable
            patch_file(game.asset, game.obj, table.to_bytes(), tmp)
            check = _find_table(AssetFile(tmp))
            if check is None or [x.code for x in check[1].languages] != [x.code for x in table.languages]:
                raise ValueError("The written file could not be read back – the game was not changed.")
            mode = stat.S_IMODE(os.stat(long_path(game.live)).st_mode) | stat.S_IWUSR
            os.chmod(long_path(tmp), mode)
            if os.name == "nt":                    # Windows does not replace a write-protected file
                os.chmod(long_path(game.live), mode)
            os.replace(long_path(tmp), long_path(game.live))
        finally:
            if os.path.lexists(long_path(tmp)):
                os.remove(long_path(tmp))

        warnings = []
        if changed:
            warnings.append(f"{changed} texts are new or changed in the game since the last scan and stay in "
                            f"{locale}. Scan again to translate them.")
        own = _NAMES[lang][1]
        if replaced:
            where = f"{own} in the game's language menu" if own_names else f"{replaced} in the game's language menu"
            warnings.append(f"Choose {where}: the translation takes the place of {replaced}. "
                            "Restart a running game.")
        elif added:
            warnings.append(f"{own} was added to the game's languages. If its language menu does not offer it, "
                            "the menu has a fixed list: remove the setting language_slot.")
        else:
            warnings.append(f"Choose {own} in the game's language menu. Restart a running game.")
        return BuildResult(game.live, sum(counts.values()),
                           [(mods[m].name if m in mods else m, n) for m, n in counts.items()],
                           backup_path=backup, warnings=warnings)

    @staticmethod
    def _keep_original(live: str, backup: str) -> None:
        """``backup`` = the game's file. A hard link costs no space (the live file is replaced as a whole
        later, never written in place); where links do not work it is copied."""
        if os.path.exists(long_path(backup)) and os.path.samefile(long_path(live), long_path(backup)):
            return                                 # left by a build that failed
        part = backup + ".part"
        if os.path.lexists(long_path(part)):
            os.remove(long_path(part))
        try:
            os.link(long_path(live), long_path(part))
        except OSError:
            shutil.copyfile(long_path(live), long_path(part))
        os.replace(long_path(part), long_path(backup))
