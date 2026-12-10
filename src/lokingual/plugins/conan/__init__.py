"""Conan Exiles Enhanced (Unreal Engine 5) – translates the texts of Steam Workshop mods.

Reading: each active mod (``ConanSandbox/Mods/modlist.txt``) is a pak that contains the mod's
client pak with its IoStore container; the cooked packages in there are scanned for ``FText``
entries (namespace, key, English source).

Writing: mod texts are looked up through the game's localization tables, so the build writes a
localization file that contains them. The game only reads the localization targets listed in its
config, so one of the game's own (small) tables is replaced by an extended copy: all original
entries of ``Exiles_EARhino_DLC`` plus the translated mod entries. It ships as
``Content/Paks/Lokingual_<culture>_P.pak`` (+ an empty IoStore container, without which the game
does not mount a pak). After a game update the build must run again, so that the copy follows the
game's current table."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time

from ...core.fsutil import long_path
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit
from ..base import BuildResult, GameInstall, GamePlugin, free_path, inside, permission_lines
from ..renpy import isolate
from . import iostore, texts
from .locres import LocEntry, read_locres, source_hash, write_locres
from .pak import PakFile, write_pak

APP_ID = "440900"
GAME_FOLDER = "Conan Exiles"
TARGET = "Exiles_EARhino_DLC"           # the game's localization table that carries the mod texts
OUTPUT_MOUNT = "../../../ConanSandbox/Content/"
WORKSHOP_URL = "https://steamcommunity.com/sharedfiles/filedetails/?id="

LANGUAGES = {
    "de": "de", "fr": "fr", "es": "es", "it": "it", "ru": "ru", "pl": "pl", "pt": "pt-BR",
    "ja": "ja", "ko": "ko", "zh": "zh-Hans",
}

_MODLIST_ENTRY = re.compile(r"(?:^|/)" + APP_ID + r"/(\d+)/([^/]+\.pak)$", re.I)
_SAFE_CULTURE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


def _steam_roots() -> list[str]:
    h = os.path.expanduser
    if sys.platform == "win32":
        pf = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        return [os.path.join(pf, "Steam")]
    return [h("~/.local/share/Steam"), h("~/.steam/steam"), h("~/snap/steam/common/.local/share/Steam"),
            h("~/.var/app/com.valvesoftware.Steam/.local/share/Steam")]


def _libraries(root: str) -> list[str]:
    libs = [root]
    vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
    try:
        with open(vdf, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return libs
    for m in re.finditer(r'"path"\s+"([^"]+)"', text):
        libs.append(m.group(1).replace("\\\\", "\\"))
    return libs


def _paks_dir(root: str) -> str:
    return os.path.join(root, "ConanSandbox", "Content", "Paks")


def is_game_folder(root: str) -> bool:
    """Conan Exiles Enhanced: the UE5 build has an IoStore global container (Legacy has none)."""
    paks = _paks_dir(root)
    return (os.path.isfile(os.path.join(paks, "pakchunk0-Windows.pak"))
            and os.path.isfile(os.path.join(paks, "global.utoc")))


def _workshop_dirs(root: str, libraries: list[str]) -> list[str]:
    out = []
    steamapps = os.path.dirname(os.path.dirname(os.path.abspath(root)))   # …/steamapps/common/<game>
    for base in [steamapps] + [os.path.join(lib, "steamapps") for lib in libraries]:
        d = os.path.join(base, "workshop", "content", APP_ID)
        if os.path.isdir(d) and all(os.path.realpath(d) != os.path.realpath(o) for o in out):
            out.append(d)
    return out


def parse_modlist(text: str) -> list[str]:
    """The pak paths of ``modlist.txt`` (a leading ``*`` and blank lines dropped)."""
    out = []
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip().lstrip("*").strip()
        if line and not line.startswith(("#", ";")):
            out.append(line)
    return out


def _file_in(folder: str, name: str) -> str | None:
    """``folder/name``, matching the file name case-insensitively (Windows paths in the mod list)."""
    p = os.path.join(folder, name)
    if os.path.isfile(p):
        return p
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    for n in names:
        if n.lower() == name.lower() and os.path.isfile(os.path.join(folder, n)):
            return os.path.join(folder, n)
    return None


def resolve_mod(entry: str, root: str, workshop_dirs: list[str]) -> str | None:
    """Local path of one modlist entry: Workshop id + file name in a local Workshop folder, the
    path itself, or the file in ``ConanSandbox/Mods``."""
    norm = entry.replace("\\", "/")
    m = _MODLIST_ENTRY.search(norm)
    if m:
        for d in workshop_dirs:
            p = _file_in(os.path.join(d, m.group(1)), m.group(2))
            if p:
                return p
    if entry.lower().endswith(".pak") and os.path.isfile(entry):
        return entry
    name = norm.rsplit("/", 1)[-1]
    if name.lower().endswith(".pak"):
        return _file_in(os.path.join(root, "ConanSandbox", "Mods"), name)
    return None


def _workshop_id(path: str) -> str:
    parent = os.path.basename(os.path.dirname(path))
    grand = os.path.basename(os.path.dirname(os.path.dirname(path)))
    return parent if parent.isdigit() and grand == APP_ID else ""


def _client_parts(pak: PakFile):
    """(utoc entry, ucas entry) pairs of the mod's Windows client data inside a Workshop pak."""
    by_stem: dict[str, dict[str, object]] = {}
    for path, e in pak.entries.items():
        low = path.lower()
        for ext in ("utoc", "ucas"):
            if low.endswith("-windows." + ext):
                by_stem.setdefault(low[:-len(ext) - 1], {})[ext] = e
    return [(v["utoc"], v["ucas"]) for _, v in sorted(by_stem.items()) if "utoc" in v and "ucas" in v]


def read_modinfo(pak: PakFile, oodle: bool = False) -> dict | None:
    """The mod's ``modinfo.json``; None when it is Oodle-compressed and ``oodle`` is False (Oodle on
    downloaded data runs only in the reader process)."""
    for path, e in pak.entries.items():
        if path.rsplit("/", 1)[-1].lower() == "modinfo.json" and e.usize <= 4 << 20:
            if e.method and e.method.lower() not in ("zlib", "gzip") and not oodle:
                return None
            try:
                data = json.loads(pak.read(e).decode("utf-8-sig"))
            except (ValueError, UnicodeDecodeError, RecursionError):
                return {}
            return data if isinstance(data, dict) else {}
    return {}


def _text(info: dict, field: str) -> str:
    v = info.get(field)
    return v.strip() if isinstance(v, str) else ""


def _context(asset: str) -> str:
    a = asset.lower()
    name = a.rsplit("/", 1)[-1]
    if "/ui/" in a or "/widget" in a or name.startswith(("w_", "wbp_", "ui_")):
        return "menu"
    if "datatable" in a or "/items/" in a or name.startswith(("dt_", "itemtable")):
        return "item"
    return "text"


def mod_texts(path: str) -> list[tuple[str, str, str, str]]:
    """(namespace, key, source, asset path) of every FText in a Workshop mod pak; each (namespace,
    key) once. Runs Oodle on data from the internet: call it through ``_isolated_task``."""
    out: dict[tuple[str, str], tuple[str, str, str, str]] = {}
    with PakFile(path) as pak:
        for utoc, ucas in _client_parts(pak):
            toc = iostore.Toc(pak.read(utoc), what=utoc.path)
            if ucas.method:
                raise ValueError(f"{path}: compressed container data is not supported")
            base, size = pak.region(ucas)
            cas = iostore.Container(toc, pak.handle, base, size, what=ucas.path)
            for name, chunk in sorted(toc.files.items(), key=lambda kv: toc.chunks[kv[1]][0]):
                if not name.lower().endswith((".uasset", ".umap")):
                    continue
                asset = name.split("/Content/", 1)[-1]
                for ns, key, src in texts.scan_texts(cas.chunk(chunk)):
                    out.setdefault((ns, key), (ns, key, src, asset))
    return list(out.values())


def game_keys(root: str) -> list[tuple[str, str]]:
    """(namespace, key) of every text the game localizes itself (its English tables in
    ``pakchunk0``): mods that copy game widgets carry them, and the game translates them already."""
    keys: set[tuple[str, str]] = set()
    with PakFile(os.path.join(_paks_dir(root), "pakchunk0-Windows.pak")) as pak:
        for path, e in pak.entries.items():
            low = path.lower()
            if low.startswith("conansandbox/content/localization/") and "/en/" in low and low.endswith(".locres"):
                keys.update((x.namespace, x.key) for x in read_locres(pak.read(e), what=path))
    return sorted(keys)


def _isolated_task(task: str, *args):
    """Runs in the reader process (``renpy/isolate.py``): Oodle decompression of downloaded mod data
    in C can crash; there it only ends that process."""
    if task == "texts":
        return [list(t) for t in mod_texts(args[0])]
    if task == "game_keys":
        return [list(k) for k in game_keys(args[0])]
    if task == "modinfo":
        with PakFile(args[0]) as pak:
            return read_modinfo(pak, oodle=True) or {}
    raise ValueError(f"unknown task {task!r}")


def _strings(row, n: int) -> bool:
    return isinstance(row, list) and len(row) == n and all(isinstance(x, str) for x in row)


def _write_bytes(path: str, data: bytes) -> None:
    target = long_path(path)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix="." + os.path.basename(target) + ".",
                               suffix=".tmp")
    try:
        if os.name != "nt":
            umask = os.umask(0)
            os.umask(umask)
            os.chmod(tmp, 0o666 & ~umask)             # like a normal new file, not mkstemp's 0600
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class ConanPlugin(GamePlugin):
    id = "conan"
    name = "Conan Exiles Enhanced"
    languages = LANGUAGES

    def __init__(self) -> None:
        self._info: dict[str, dict] = {}            # pak path -> modinfo.json
        self._game_keys: dict[str, set[tuple[str, str]]] = {}   # game folder -> keys the game translates
        self._errors: dict[str, str] = {}           # mod name -> why it could not be read (last scan)

    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._info.clear()                           # mods may have been updated since
        self._game_keys.pop(install.path, None)
        self._errors.clear()

    def _official(self, install: GameInstall) -> set[tuple[str, str]]:
        if install.path not in self._game_keys:
            try:
                rows = isolate.run("game_keys", install.path, module=__name__, what="the game's text tables")
                self._game_keys[install.path] = {(r[0], r[1]) for r in rows if _strings(r, 2)}
            except ValueError as e:
                self._game_keys[install.path] = set()
                self._errors["The game's own text tables"] = (
                    f"{e} – texts the game translates itself are translated again")
        return self._game_keys[install.path]

    # ------------------------------------------------------------- detection
    def detect(self, settings: dict) -> list[GameInstall]:
        libraries = [lib for root in _steam_roots() for lib in _libraries(root)]
        candidates = []
        manual = (settings or {}).get("game_path")
        if manual:
            manual = os.path.expanduser(manual)
            if os.path.basename(os.path.normpath(manual)).lower() == "conansandbox":
                manual = os.path.dirname(os.path.normpath(manual))
            candidates.append(manual)
        candidates += [os.path.join(lib, "steamapps", "common", GAME_FOLDER) for lib in libraries]
        out, seen = [], set()
        for c in candidates:
            if not is_game_folder(c):
                continue
            real = os.path.realpath(c)
            if real in seen:
                continue
            seen.add(real)
            out.append(GameInstall(self.id, c, extra={
                "workshop_dirs": _workshop_dirs(c, libraries),
                "modlist": os.path.join(c, "ConanSandbox", "Mods", "modlist.txt"),
            }))
        return out

    # ------------------------------------------------------------- mods
    def _mod_paths(self, install: GameInstall) -> list[str]:
        workshop = list(install.extra.get("workshop_dirs") or _workshop_dirs(install.path, []))
        modlist = install.extra.get("modlist") or os.path.join(install.path, "ConanSandbox", "Mods", "modlist.txt")
        try:
            with open(modlist, encoding="utf-8-sig", errors="replace") as f:
                entries = parse_modlist(f.read())
        except OSError:
            entries = None
        if entries is None:                     # no mod list: everything subscribed
            paths = []
            for d in workshop:
                try:
                    items = sorted(os.listdir(d))
                except OSError:
                    continue
                for item in items:
                    folder = os.path.join(d, item)
                    try:
                        files = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
                    except OSError:
                        continue
                    paths += [os.path.join(folder, f) for f in files if f.lower().endswith(".pak")]
            return paths
        return [p for p in (resolve_mod(e, install.path, workshop) for e in entries) if p]

    def _modinfo(self, path: str) -> dict:
        if path not in self._info:
            try:
                with PakFile(path) as pak:
                    info = read_modinfo(pak)
                if info is None:
                    info = isolate.run("modinfo", path, module=__name__, what=os.path.basename(path))
                self._info[path] = info if isinstance(info, dict) else {}
            except (OSError, ValueError):
                self._info[path] = {}
        return self._info[path]

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        out, seen = [], set()
        paths = self._mod_paths(install)
        real = {_workshop_id(p) for p in paths} - {""}   # a local pak must not take a Workshop mod's id
        for path in paths:
            info = self._modinfo(path)
            stem = os.path.splitext(os.path.basename(path))[0]
            ids = info.get("steamWorkshopFileIds")
            claimed = str(ids.get("mainClient") or "") if isinstance(ids, dict) else ""
            wid = _workshop_id(path) or ("" if claimed in real else claimed)
            mod_id = wid if wid.isdigit() else stem
            if mod_id in seen:
                continue
            seen.add(mod_id)
            out.append(ModInfo(mod_id=mod_id, name=_text(info, "name") or stem, path=path,
                               package_id=_text(info, "folderName") or stem, author=_text(info, "author"),
                               url=WORKSHOP_URL + mod_id if mod_id.isdigit() else ""))
        return out

    def extract(self, install: GameInstall, mod: ModInfo) -> list[TextUnit]:
        """A mod that cannot be read gives no texts (and a warning at the next build) instead of
        stopping the whole scan."""
        try:
            rows = isolate.run("texts", mod.path, module=__name__, what=f"the mod '{mod.name}'")
        except ValueError as e:
            self._errors[mod.name] = str(e)
            return []
        official = self._official(install)
        units = []
        for row in rows if isinstance(rows, list) else []:
            if not _strings(row, 4):
                continue
            ns, key, src, asset = row
            source = texts.encode(src)
            asset_name = asset.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            units.append(TextUnit(mod.mod_id, kind="text", key=f"{ns}::{key}" if ns else key, source=source,
                                  context=_context(asset),
                                  extra={"namespace": ns, "key": key, "asset": asset,
                                         "context": f"{mod.name}: {asset_name}"},
                                  translatable=texts.is_text(src) and (ns, key) not in official))
        return units

    def export_hints(self, mod: ModInfo) -> dict:
        info = self._modinfo(mod.path) if mod.path else {}
        desc = _text(info, "description")
        return {"author": mod.author, "url": mod.url, "license_files": [],
                "license_lines": permission_lines(desc)}

    # ------------------------------------------------------------- build
    def _original_table(self, install: GameInstall, culture: str) -> list[LocEntry]:
        main = os.path.join(_paks_dir(install.path), "pakchunk0-Windows.pak")
        with PakFile(main) as pak:
            entry = pak.find(f"ConanSandbox/Content/Localization/{TARGET}/{culture}/{TARGET}.locres")
            if entry is None:
                prefix = f"conansandbox/content/localization/{TARGET.lower()}/"
                found = sorted({p[len(prefix):].split("/", 1)[0] for p in (k.lower() for k in pak.entries)
                                if p.startswith(prefix) and p.count("/") == prefix.count("/") + 1})
                raise ValueError(f"The game has no '{culture}' localization. Available: "
                                 f"{', '.join(found) or 'none found'}")
            return read_locres(pak.read(entry), what=entry.path)

    def output_paths(self, install: GameInstall, culture: str) -> list[str]:
        base = os.path.join(_paks_dir(install.path), f"Lokingual_{culture}_P")
        return [base + ".pak", base + ".utoc", base + ".ucas"]

    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str = "") -> BuildResult:
        culture = self.languages.get(lang)
        if not culture or not _SAFE_CULTURE.match(culture):
            raise ValueError(f"{self.name} has no language '{lang}'")
        if not is_game_folder(install.path):
            raise ValueError(f"Not a Conan Exiles Enhanced folder: {install.path!r}")
        paths = self.output_paths(install, culture)
        paks = _paks_dir(install.path)
        for p in paths:
            if not inside(p, paks) or os.path.islink(p) or os.path.isdir(long_path(p)):
                raise ValueError(f"Refusing to write {p}")

        original = self._original_table(install, culture)
        taken = {(e.namespace, e.key) for e in original}
        added: list[LocEntry] = []
        counts: dict[str, int] = {}
        for mod_id, mod_units in units.items():
            for u in mod_units:
                if not u.translatable or not isinstance(u.extra, dict):
                    continue
                ns, key = u.extra.get("namespace"), u.extra.get("key")
                if not isinstance(ns, str) or not isinstance(key, str) or not key or (ns, key) in taken:
                    continue
                dst = memory.translation(u.source)
                if not dst:
                    continue
                taken.add((ns, key))
                added.append(LocEntry(ns, key, source_hash(texts.decode(u.source)), texts.decode(dst)))
                counts[mod_id] = counts.get(mod_id, 0) + 1

        backup_path = self._backup(paths, backup_dir)
        warnings = [f"{name} could not be read at the last scan: {why}" for name, why in self._errors.items()]
        if not added:
            removed = False
            for p in paths:
                if os.path.isfile(long_path(p)):
                    os.remove(long_path(p))
                    removed = True
            warnings.append("Nothing is translated yet: no translation pak was written"
                            + (" (the previous one was removed)." if removed else "."))
            return BuildResult(paths[0], 0, [], backup_path=backup_path, warnings=warnings)

        locres = write_locres(original + added)
        rel = f"Localization/{TARGET}/{culture}/{TARGET}.locres"
        pak_data = write_pak([(rel, locres)], OUTPUT_MOUNT)
        toc, cas = iostore.empty_container(iostore.container_id(os.path.basename(paths[0])))
        os.makedirs(long_path(paks), exist_ok=True)
        fresh = [p for p in paths if not os.path.isfile(long_path(p))]
        try:
            _write_bytes(paths[2], cas)
            _write_bytes(paths[1], toc)
            _write_bytes(paths[0], pak_data)
        except OSError:
            for p in fresh:                          # no container files without their pak
                if os.path.isfile(long_path(p)):
                    os.remove(long_path(p))
            raise
        warnings.append(f"The translation replaces the game's {TARGET} text table. Build again after every "
                        "game update, otherwise new texts of that table stay missing.")
        written = [(mods[m].name if m in mods else m, n) for m, n in counts.items()]
        return BuildResult(paths[0], len(added), written, backup_path=backup_path, warnings=warnings)

    @staticmethod
    def _backup(paths: list[str], backup_dir: str) -> str:
        existing = [p for p in paths if os.path.isfile(long_path(p)) and not os.path.islink(p)]
        if not existing or not backup_dir:
            return ""
        folder = free_path(os.path.join(backup_dir, "conan-" + time.strftime("%Y%m%d-%H%M%S")),
                           lambda _p: False, folder=True)
        os.makedirs(long_path(folder), exist_ok=True)
        for p in existing:
            shutil.copy2(long_path(p), long_path(os.path.join(folder, os.path.basename(p))))
        return folder
