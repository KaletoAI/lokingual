"""Unity games with Unity's own Localization package (``com.unity.localization``).

Two kinds of text are read: the package's string tables, in asset bundles below ``StreamingAssets/aa``,
and – for games that keep their dialogue elsewhere – the game's own classes with one text field per
language (``fields.py``; Mono games only, the class layout comes from ``Managed/*.dll``).

Such games have a fixed list of languages, so the translation takes the place of one of them
(:meth:`UnityLocalizationPlugin._slot`); a menu label with that language's own name is renamed. Only the
texts are exchanged (and the texture of fonts that add characters at run time is unlocked), everything
else in the files stays byte for byte the same. The original of every changed file is kept next to it as ``<file>.lokingual_original``; no game code is changed.
"""
from __future__ import annotations

import base64
import io
import os
import re
import shutil
import stat
import struct
import zlib
from dataclasses import dataclass, field

from ...core.fsutil import long_path
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit
from ..antoolkit.unityassets import _data_folder_files
from ..base import BuildResult, GameInstall, inside
from ..renpy import isolate
from ..unityi2 import (BACKUP_SUFFIX, LANGUAGES, UnityI2Plugin, _data_dir, _signature, decode, encode,
                       is_translatable)
from ..unityi2.assetfile import MARKER, MONO_BEHAVIOUR, AssetFile, is_patched, patch_objects, patch_stream
from . import bundle as _bundle, fields, tables
from .names import NAMES, OWN_NAMES, language_code

__all__ = ["UnityLocalizationPlugin"]

TYPES_MEMORY_LIMIT = 6 * 1024 ** 3           # TypeTreeGenerator reserves a lot of address space
SPARE = 16                                   # free bytes of a changed bundle for its checksum
# Replaced by default: the first of these the game has
SLOT_ORDER = ("fr", "es", "it", "pt", "pt-br", "pl", "tr", "cs", "nl", "sv", "uk", "th", "ru", "ko", "zh-hant",
              "ja", "zh-hans")
_BUNDLE_RE = re.compile(r"locali[sz]ation.*\.bundle", re.IGNORECASE)


@dataclass
class _Table:
    live: str
    path_id: int
    table: tables.StringTable


@dataclass
class _Field:
    """One text of a game class in all its languages."""
    live: str
    path_id: int
    cls: str
    key: str
    parent: str                              # object (and list) the text belongs to
    langs: dict[str, tuple[int, str]]        # code -> (offset, text)


@dataclass
class _Game:
    signature: tuple
    base: dict[str, str]                     # live file -> the game's own version of it (live or our backup)
    bundles: dict[str, _bundle.Bundle]
    tables: dict[str, dict[str, _Table]] = field(default_factory=dict)        # collection -> code -> table
    keys: dict[str, dict[int, str]] = field(default_factory=dict)             # collection -> entry id -> name
    fields: list[_Field] = field(default_factory=list)
    labels: list[tuple[str, int, int, str]] = field(default_factory=list)     # live, object, offset, text
    fonts: list[tuple[str, int, bytes]] = field(default_factory=list)         # live, texture, its changeable version
    errors: dict[str, int] = field(default_factory=dict)
    no_types: str = ""                       # why the game's own classes could not be read

    def codes(self) -> list[str]:
        """Languages of the game, those with most texts first."""
        n: dict[str, int] = {}
        for by_code in self.tables.values():
            for c, t in by_code.items():
                n[c] = n.get(c, 0) + len(t.table.entries)
        for f in self.fields:
            for c in f.langs:
                n[c] = n.get(c, 0) + 1
        return sorted(n, key=lambda c: -n[c])


def _name(code: str) -> str:
    return NAMES[code][0] if code in NAMES else code


def _natural(text: str) -> list:
    return [(0, int(p), "") if p.isdigit() else (1, 0, p.casefold()) for p in re.split(r"(\d+)", text) if p]


def _bundle_paths(data_dir: str) -> list[str]:
    out = []
    root = os.path.join(data_dir, "StreamingAssets", "aa")
    for cur, dirs, files in os.walk(long_path(root)):
        dirs.sort()
        rel = os.path.relpath(cur, long_path(root))
        folder = root if rel == "." else os.path.join(root, rel)
        out += [p for f in sorted(files) if _BUNDLE_RE.fullmatch(f)
                and not os.path.islink(long_path(p := os.path.join(folder, f)))]
    return out


def _tail(text: str) -> tuple[str, str]:
    """Text and the white space after it (a stray carriage return, say), which stays as it is."""
    body = text.rstrip()
    return body, text[len(body):]


def _isolated_task(task: str, *args):
    """Runs in the reader process (``renpy/isolate.py``)."""
    if task == "types":
        return fields.type_trees(args[0])
    if task == "fields":
        return fields.read(args[0], args[1])
    if task == "bundles":
        return [_bundle.unpack(p) for p in args[0]]
    raise ValueError(f"unknown task {task!r}")


class UnityLocalizationPlugin(UnityI2Plugin):
    id = "unityloc"
    name = "Unity (Localization package)"
    languages = LANGUAGES
    generic = True                           # a plugin made for one game or a more special one goes first

    def __init__(self) -> None:
        self._cache: dict[str, _Game] = {}
        self._settings: dict = {}

    # ------------------------------------------------------------- reading
    def probe(self, path: str) -> GameInstall | None:
        if not isinstance(path, str) or not path.strip():
            return None
        base = os.path.realpath(os.path.expanduser(path.strip()))
        if os.path.isfile(base):
            base = os.path.dirname(base)
        if base.endswith("_Data"):
            base = os.path.dirname(base)
        data_dir = _data_dir(base) if os.path.isdir(base) else None
        if data_dir is None or not any("string-table" in os.path.basename(p).lower() for p in _bundle_paths(data_dir)):
            return None
        return GameInstall(self.id, base, "", {"title": self._read_title(base)})

    def _need(self, install: GameInstall) -> _Game:
        data_dir = _data_dir(install.path)
        if data_dir is None:
            raise ValueError(f"No Unity game found in {install.path}")
        bundles = _bundle_paths(data_dir)
        assets = [p for p in _data_folder_files(data_dir) if BACKUP_SUFFIX not in p and ".lokingual_" not in p]
        base = {}
        for live in bundles + assets:
            backup = live + BACKUP_SUFFIX
            base[live] = backup if is_patched(live) and os.path.isfile(long_path(backup)) else live
        signature = tuple(_signature(p) for pair in base.items() for p in pair)
        key = os.path.normpath(install.path)
        hit = self._cache.get(key)
        if hit is not None and hit.signature == signature:
            return hit
        self._cache.pop(key, None)
        raw = isolate.run("bundles", [base[p] for p in bundles], module=__name__, what="the game's asset bundles")
        game = _Game(signature, base, {p: _bundle.from_json(r) for p, r in zip(bundles, raw, strict=True)})
        self._read_tables(game)
        self._read_fields(game, data_dir, assets)
        if not game.codes():
            raise ValueError(f"No texts of Unity's Localization package found in {install.path}")
        self._cache[key] = game
        return game

    @staticmethod
    def _read_tables(game: _Game) -> None:
        found: list[_Table] = []
        shared: dict[str, dict[int, str]] = {}
        for live, b in game.bundles.items():
            try:
                asset = AssetFile(live, b.part(b.asset_node))
            except ValueError as e:
                game.errors[f"{os.path.basename(live)}: {e}"] = 1
                continue
            if asset.endian != "<":
                continue
            for o in asset.objects:
                if o.class_id != MONO_BEHAVIOUR:
                    continue
                data = asset.read(o)
                if (t := tables.string_table(data)) is not None:
                    found.append(_Table(live, o.path_id, t))
                elif (s := tables.shared_table(data)) is not None:
                    shared[s.name] = s.keys
        for t in found:
            # "UI Text_ko-KR" belongs to the collection "UI Text"; a renamed one is found by its entries
            name = t.table.name.removesuffix("_" + t.table.code)
            if name not in shared:
                ids = {e.id for e in t.table.entries}
                name = next((n for n, keys in shared.items() if ids and ids <= keys.keys()), name)
            code = language_code(t.table.code) or t.table.code.lower()
            game.tables.setdefault(name, {}).setdefault(code, t)
            game.keys.setdefault(name, shared.get(name, {}))

    @staticmethod
    def _read_fields(game: _Game, data_dir: str, assets: list[str]) -> None:
        if not os.path.isdir(long_path(os.path.join(data_dir, "Managed"))):
            game.no_types = "the game is compiled with IL2CPP"
            return
        try:
            trees = isolate.run("types", data_dir, module=__name__, memory_limit=TYPES_MEMORY_LIMIT,
                                what="the game's code")
            raw = isolate.run("fields", [game.base[p] for p in assets], trees, module=__name__,
                              what="the game's assets")
        except isolate.ScanError as e:             # the string tables are still there
            game.no_types = str(e)
            return
        live_of = {b: live for live, b in game.base.items()}
        game.labels = [(live_of[p], int(pid), int(off), text) for p, pid, off, text in raw["labels"]]
        game.fonts = [(live_of[p], int(pid), base64.b64decode(new)) for p, pid, new in raw["fonts"]]
        game.errors |= raw["errors"]
        texts = sorted(raw["texts"], key=lambda t: (t[2], _natural(t[3]), t[0], t[1]))      # by object name
        names: dict[str, set] = {}
        for path, pid, cls, name, parent, stem, langs in texts:
            owners = names.setdefault(f"{cls}/{name}", set())
            owners.add((path, pid))
            obj = name if len(owners) == 1 else f"{name}#{len(owners)}"
            owner = "/".join([obj, *(p for p in parent if not p.isdigit())])
            key = "/".join([obj, *parent, *([stem] if stem else [])])
            game.fields.append(_Field(live_of[path], int(pid), cls, key, owner,
                                      {c: (int(v[0]), v[1]) for c, v in langs.items()}))

    # ------------------------------------------------------------- languages
    @staticmethod
    def _source(game: _Game, settings: dict | None) -> str:
        codes = game.codes()
        req = str((settings or {}).get("source_language") or "").strip()
        if req:
            hit = next((c for c in codes if req in (_name(c), c)), None)
            if hit is None:
                raise ValueError(f"Unknown source_language {req!r}. Valid values: {', '.join(map(_name, codes))}")
            return hit
        return "en" if "en" in codes else codes[0]

    def source_languages(self, install: GameInstall) -> list[str]:
        game = self._need(install)
        default = self._source(game, {})
        return [_name(c) for c in sorted(game.codes(), key=lambda c: c != default)]

    def source_language(self, install: GameInstall, settings: dict | None) -> str:
        return _name(self._source(self._need(install), settings))

    @staticmethod
    def _slot(game: _Game, src: str, lang: str, settings: dict | None) -> str:       # type: ignore[override]
        """The language whose place the translation takes: the setting ``language_slot``, the game's own
        version of the target language, or the first of SLOT_ORDER."""
        codes = game.codes()
        if lang == src:
            raise ValueError(f"The target language is the source language ({_name(src)}).")
        others = [c for c in codes if c != src]
        req = str((settings or {}).get("language_slot") or "").strip()
        if req:
            hit = next((c for c in others if req in (_name(c), c)), None)
            if hit is None:
                raise ValueError(f"Invalid language_slot {req!r}. Valid values: {', '.join(map(_name, others))}")
            return hit
        if lang in others:
            return lang
        hit = next((c for c in SLOT_ORDER if c in others), others[-1] if others else None)
        if hit is None:
            raise ValueError("The game has only one language – there is none the translation could replace.")
        return hit

    # ------------------------------------------------------------- scan
    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        self._source(self._need(install), self._settings)

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        game = self._need(install)
        title = str(install.extra.get("title") or self.name)
        out = [ModInfo(f"class:{c}", f"{title} – {c.rsplit('.', 1)[-1]}", install.path)
               for c in dict.fromkeys(f.cls for f in game.fields)]
        return out + [ModInfo(f"table:{n}", f"{title} – {n}", install.path) for n in sorted(game.tables)]

    def _units(self, game: _Game, settings: dict | None) -> list[TextUnit]:  # type: ignore[override]
        src = self._source(game, settings)
        locale = _name(src)
        out: list[TextUnit] = []

        def add(pid: str, kind: str, key: str, text: str, extra: dict | None = None) -> None:
            source = encode(_tail(text)[0])
            if source.strip():
                out.append(TextUnit(pid, kind, key, source, context=kind, extra={"locale": locale, **(extra or {})},
                                    translatable=is_translatable(source)
                                    and source.strip().casefold() not in OWN_NAMES))
        last: dict[str, str] = {}
        for f in game.fields:
            if src in f.langs:
                text = f.langs[src][1]
                add(f"class:{f.cls}", "dialogue", f.key, text, {"context": last[f.parent]} if f.parent in last else None)
                if text.strip():
                    last[f.parent] = " ".join(text.split())
        for name, by_code in sorted(game.tables.items()):
            if src in by_code:
                for e in by_code[src].table.entries:
                    add(f"table:{name}", "text", game.keys[name].get(e.id) or str(e.id), e.text)
        return out

    def extract(self, install: GameInstall, mod: ModInfo, settings: dict | None = None) -> list[TextUnit]:
        game = self._need(install)
        return [u for u in self._units(game, self._settings if settings is None else settings)
                if u.mod_id == mod.mod_id]

    # ------------------------------------------------------------- build
    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str = "") -> BuildResult:
        if lang not in self.languages:
            raise ValueError(f"{self.name} has no language {lang!r}")
        game = self._need(install)
        src = self._source(game, settings)
        slot = self._slot(game, src, lang, settings)
        given = {(u.mod_id, u.key): u for us in units.values() for u in us}
        stale = {str(u.extra.get("locale")) for u in given.values()} - {_name(src)}
        if stale:
            raise ValueError(f"The texts were scanned from another source language ({', '.join(sorted(stale))}) "
                             f"than the one set now ({_name(src)}). Scan again, then build.")
        counts: dict[str, int] = {}
        done: dict[tuple[str, str], str] = {}
        changed = 0
        for u in self._units(game, settings):
            old = given.get((u.mod_id, u.key))
            if old is None or old.source != u.source:
                changed += u.translatable
                continue
            dst = memory.translation(u.source) if u.translatable else None
            if dst is not None:
                done[u.mod_id, u.key] = decode(dst, u.source)
                counts[u.mod_id] = counts.get(u.mod_id, 0) + 1
        if not counts:
            raise ValueError("The scanned texts do not match the game (a game update?). Scan again, then build."
                             if changed else "Nothing is translated yet – nothing to build.")

        edits: dict[str, dict[int, dict[int, str | bytes]]] = {}     # live file -> object -> offset -> text (bytes: whole object)
        inserts: dict[tuple[str, int], list[tuple[int, str]]] = {}
        no_slot = renamed = 0

        def new_text(pid: str, key: str, text: str) -> str:  # what is not translated shows the source language
            return done[pid, key] + _tail(text)[1] if (pid, key) in done else text

        for f in game.fields:
            if src not in f.langs:
                continue
            if slot not in f.langs:
                no_slot += 1
                continue
            edits.setdefault(f.live, {}).setdefault(f.path_id, {})[f.langs[slot][0]] = \
                new_text(f"class:{f.cls}", f.key, f.langs[src][1])
        for name, by_code in game.tables.items():
            if src not in by_code:
                continue
            if slot not in by_code:
                no_slot += len(by_code[src].table.entries)
                continue
            t = by_code[slot]
            have = {e.id: e for e in t.table.entries}
            per_object = edits.setdefault(t.live, {}).setdefault(t.path_id, {})
            for e in by_code[src].table.entries:
                text = new_text(f"table:{name}", game.keys[name].get(e.id) or str(e.id), e.text)
                if e.id in have:
                    per_object[have[e.id].offset] = text
                else:
                    inserts.setdefault((t.live, t.path_id), []).append((e.id, text))
        if slot != lang:
            for live, pid, off, text in game.labels:
                if OWN_NAMES.get(text.strip().casefold()) == slot:
                    edits.setdefault(live, {}).setdefault(pid, {})[off] = NAMES[lang][1]
                    renamed += 1

        for live, pid, new in game.fonts:          # the font may add the letters its texture lacks
            edits.setdefault(live, {})[pid] = {0: new}

        backups = self._write(install, game, edits, inserts)
        self._cache.pop(os.path.normpath(install.path), None)
        own = NAMES[lang][1]
        shown = own if renamed or slot == lang else NAMES.get(slot, (slot, slot))[1]
        warnings = [f"Choose {shown} in the game's language menu"
                    + (f": the translation takes the place of {_name(slot)}." if slot != lang else ".")
                    + " Restart a running game."]
        if changed:
            warnings.append(f"{changed} texts are new or changed in the game since the last scan and stay in "
                            f"{_name(src)}. Scan again to translate them.")
        if no_slot:
            warnings.append(f"{no_slot} texts have no version in {_name(slot)} and could not be replaced.")
        if game.no_types:
            warnings.append(f"Only the string tables were read, not the game's own text classes ({game.no_types}).")
        if game.errors:
            warnings.append(f"{sum(game.errors.values())} objects could not be read: " + "; ".join(list(game.errors)[:3]))
        return BuildResult(_data_dir(install.path) or install.path, sum(counts.values()),
                           [(mods[m].name if m in mods else m, n) for m, n in counts.items()],
                           backup_path=backups[0] if backups else "", warnings=warnings)

    def _write(self, install: GameInstall, game: _Game, edits: dict, inserts: dict) -> list[str]:
        """Write all changed files next to the originals first, then put them in place. Files of an earlier
        build that need no change now (another ``language_slot``) become the game's own again."""
        edits = {live: objs for live, objs in edits.items() if any(objs.values()) or any(k[0] == live for k in inserts)}
        old = [live for live, base in game.base.items() if base != live and live not in edits]
        for live in [*edits, *old]:
            for p in (live, live + BACKUP_SUFFIX, live + ".lokingual_tmp"):
                if not inside(p, install.path) or os.path.islink(long_path(p)):
                    raise ValueError(f"Refusing to write outside the game folder: {p}")
            if is_patched(game.base[live]):
                raise ValueError(f"The game's original file is missing ({os.path.basename(live)}{BACKUP_SUFFIX}). "
                                 "Restore the game's files (unpack the game again or let the store check them), "
                                 "then scan and build.")
        try:
            for live, objs in edits.items():
                tmp = long_path(live + ".lokingual_tmp")
                more = {pid: new for (p, pid), new in inserts.items() if p == live}
                if live in game.bundles:
                    data = self._new_bundle(live, game.bundles[live], objs, more)
                    with open(tmp, "wb") as f:
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())
                else:
                    asset = AssetFile(game.base[live])
                    changes = self._changes(asset, objs, more)
                    shutil.copyfile(long_path(game.base[live]), tmp)
                    patch_objects(asset, changes, live + ".lokingual_tmp")
                    self._check(AssetFile(live + ".lokingual_tmp"), changes)
            for live in old:
                shutil.copyfile(long_path(live + BACKUP_SUFFIX), long_path(live + ".lokingual_tmp"))
            for live in [*edits, *old]:
                if game.base[live] == live:        # the game's own file (first build or a game update): keep it
                    self._keep_original(live, live + BACKUP_SUFFIX)
                mode = stat.S_IMODE(os.stat(long_path(live)).st_mode) | stat.S_IWUSR
                os.chmod(long_path(live + ".lokingual_tmp"), mode)
                if os.name == "nt":                # Windows does not replace a write-protected file
                    os.chmod(long_path(live), mode)
                os.replace(long_path(live + ".lokingual_tmp"), long_path(live))
        finally:
            for live in [*edits, *old]:
                if os.path.lexists(long_path(live + ".lokingual_tmp")):
                    os.remove(long_path(live + ".lokingual_tmp"))
        return [live + BACKUP_SUFFIX for live in edits]

    @staticmethod
    def _changes(asset: AssetFile, objs: dict[int, dict[int, str | bytes]], more: dict[int, list[tuple[int, str]]]) -> list:
        out = []
        for o in asset.objects:
            texts, new = objs.get(o.path_id) or {}, more.get(o.path_id)
            if not texts and not new:
                continue
            raw = asset.read(o)
            if isinstance(whole := texts.get(0), bytes):
                out.append((o, whole))
                continue
            if not new:
                out.append((o, tables.splice(raw, texts)))
                continue
            t = tables.string_table(raw)
            if t is None:
                raise ValueError("A string table could not be read again – the game was not changed.")
            rows = b"".join(struct.pack("<q", i) + tables.pack_text(s) + struct.pack("<i", 0) for i, s in new)
            data = tables.splice(raw, texts, insert=(t.end, rows))
            out.append((o, data[:t.count_offset] + struct.pack("<i", len(t.entries) + len(new))
                        + data[t.count_offset + 4:]))
        return out

    @staticmethod
    def _check(asset: AssetFile, changes: list) -> None:
        now = {o.path_id: o for o in asset.objects}
        if any(asset.read(now[o.path_id]) != data for o, data in changes):
            raise ValueError("The written file could not be read back – the game was not changed.")

    def _new_bundle(self, live: str, b: _bundle.Bundle, objs: dict, more: dict) -> bytes:
        i = b.asset_node
        if i != len(b.nodes) - 1:
            raise ValueError(f"{os.path.basename(live)}: unexpected order of the bundle's files")
        content = b.part(i)
        asset = AssetFile(live, content)
        changes = self._changes(asset, objs, more)
        f = io.BytesIO(content)
        patch_stream(asset, changes, f, spare=SPARE)
        new = f.getvalue()
        self._check(AssetFile(live, new), changes)
        data = b.data[:len(b.data) - len(content)] + new
        data = _bundle.keep_crc(data, len(data) - len(MARKER) - SPARE, zlib.crc32(b.data))
        nodes = [*b.nodes[:i], (b.nodes[i][0], b.nodes[i][1], len(new))]
        return _bundle.Bundle(b.version, b.player, b.engine, b.flags, nodes, data).to_bytes()
