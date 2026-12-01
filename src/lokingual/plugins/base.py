"""Plugin interface. A plugin knows one game (or engine): where it is installed,
how to read its texts and how to deploy and package translations."""
from __future__ import annotations

import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable

from ..core.memory import TranslationMemory
from ..core.units import ModInfo, TextUnit


@dataclass
class GameInstall:
    plugin_id: str
    path: str
    version: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class BuildResult:
    output_path: str
    entries: int
    mods: list[tuple[str, int]]            # (mod name, entries)
    backup_path: str = ""
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)   # e.g. "the translation mod is not active in the game"


# Export formats (see GamePlugin.export)
AUTHOR_FOLDER, STANDALONE_MOD, LOKINGUAL_FILE = "author_folder", "standalone_mod", "lokingual_file"
EXPORT_FORMATS = (AUTHOR_FOLDER, STANDALONE_MOD, LOKINGUAL_FILE)
_PERMISSION_WORDS = re.compile(r"licen[sc]e|permission|translat|re-?upload|redistribut|all rights reserved|"
                               r"copyright|creative commons|\bcc[- ]by|\bmit\b|\bgpl", re.I)


def safe_name(name: str, limit: int = 80) -> str:
    """A folder/file name that is valid on Windows and Linux."""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip().rstrip(". ")
    return s[:limit].rstrip(". ") or "package"


def export_base_name(mod: ModInfo, mods: dict[str, ModInfo], name: str | None = None) -> str:
    """``safe_name(name or mod.name)``; when another package of ``mods`` has the same display name
    (a local copy and the Workshop copy, say) the package id – or, if that is shared too, the
    folder name – is added, so their exports never overwrite each other."""
    base = safe_name(name or mod.name)
    twins = [m for m in mods.values() if m.mod_id != mod.mod_id and safe_name(m.name) == safe_name(mod.name)]
    if not twins:
        return base
    pid = mod.package_id or ""
    tag = pid if pid and all((m.package_id or "") != pid for m in twins) else mod.mod_id
    return safe_name(f"{name or mod.name} [{tag}]", 120)


def inside(path: str, folder: str) -> bool:
    """``path`` is ``folder`` or somewhere below it (real paths)."""
    if not path or not folder:
        return False
    p, f = os.path.realpath(path), os.path.realpath(folder)
    try:
        return os.path.commonpath([p, f]) == f
    except ValueError:                       # different drives (Windows)
        return False


def dest_problem(dest: str, install: GameInstall | None, mods: dict[str, ModInfo]) -> tuple[str, str]:
    """("error"|"warning"|"", message) for an export destination. Inside a package folder is an
    error (the export would mix with – or replace – the package's own files); inside the game
    folder (e.g. its Mods folder) only a warning."""
    for m in mods.values():
        if m.path and inside(dest, m.path):
            return "error", (f"The destination is inside the folder of the package '{m.name}'. "
                             "Choose a folder outside the game and its mods.")
    if install is not None and inside(dest, install.path):
        return "warning", ("The destination is inside the game folder. Exports are meant to be shared; "
                           "a separate folder is safer.")
    return "", ""


def free_file(path: str, is_ours: Callable[[str], bool]) -> str:
    """``path`` if it is free or ``is_ours(path)`` (an earlier export), else ``name (2).ext`` …
    The extension is everything from the first dot of the file name (``x.de.lokingual.json``)."""
    if not os.path.exists(path) or (os.path.isfile(path) and is_ours(path)):
        return path
    folder, name = os.path.split(path)
    stem, dot, ext = name.partition(".")
    n = 2
    while True:
        cand = os.path.join(folder, f"{stem} ({n}){dot}{ext}")
        if not os.path.exists(cand) or (os.path.isfile(cand) and is_ours(cand)):
            return cand
        n += 1


def permission_lines(text: str, limit: int = 8) -> list[str]:
    """Lines of a description that mention licence/permission/translation."""
    out = []
    for line in re.split(r"[\r\n]+", text or ""):
        line = line.strip()
        if line and _PERMISSION_WORDS.search(line):
            out.append(line if len(line) <= 300 else line[:297] + "…")
            if len(out) >= limit:
                break
    return out


def license_files(path: str) -> list[str]:
    """Licence files in a package folder (LICENSE*, LICENCE*, COPYING*; case-insensitive)."""
    found = set()
    if path and os.path.isdir(path):
        for f in os.listdir(path):
            if re.match(r"(licen[sc]e|copying)", f, re.I) and os.path.isfile(os.path.join(path, f)):
                found.add(f)
    return sorted(found)


def check_dest(dest: str, install: GameInstall | None, mods: dict[str, ModInfo]) -> None:
    """ValueError when ``dest`` must not receive an export (inside a package folder)."""
    level, msg = dest_problem(dest, install, mods)
    if level == "error":
        raise ValueError(msg)


class GamePlugin(ABC):
    id: str = ""
    name: str = ""
    languages: dict[str, str] = {}          # language code -> game specific name

    @abstractmethod
    def detect(self, settings: dict) -> list[GameInstall]:
        """Find installations (settings may contain manual paths)."""

    @abstractmethod
    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        """All translatable packages. For games without mods: one entry for the game itself."""

    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        """Called once before the extract calls of a scan (e.g. to drop caches)."""

    @abstractmethod
    def extract(self, install: GameInstall, mod: ModInfo) -> list[TextUnit]:
        """Read the source strings of one package."""

    @abstractmethod
    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str) -> BuildResult:
        """Write the translation into the game's structure (deployment)."""

    # ---------------------------------------------------------------- export
    export_formats: tuple[str, ...] = (LOKINGUAL_FILE,)

    def export_hints(self, mod: ModInfo) -> dict:
        """Hints for asking the author for permission: {"author", "url", "license_files",
        "license_lines"} (lines of the package description mentioning licence/permission/translation).
        Plugins override this to read their metadata files."""
        return {"author": mod.author, "url": mod.url, "license_files": license_files(mod.path),
                "license_lines": []}

    def export(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
               memory: TranslationMemory, lang: str, packages: list[str], fmt: str, dest_dir: str,
               zip: bool = False, log: Callable[[str], None] | None = None) -> list[str]:
        """Write the translations of ``packages`` (mod ids) to ``dest_dir`` in format ``fmt``
        (see EXPORT_FORMATS) and return the written paths. Only translated/reviewed strings are
        exported; packages without any are skipped (reported via ``log``). Never writes outside
        ``dest_dir`` and never publishes anything. The base class supports LOKINGUAL_FILE only."""
        if fmt != LOKINGUAL_FILE:
            raise ValueError(f"{self.name}: export format '{fmt}' is not supported")
        from ..core.exchange import done_entries, exchange_payload, read_exchange_file, write_exchange_file
        log = log or (lambda _m: None)
        for mid in packages:
            if mid not in mods or mid not in units:
                raise ValueError(f"Unknown package '{mid}'")
        check_dest(dest_dir, install, mods)

        def ours(path: str, mid: str) -> bool:        # an earlier export of the same package
            try:
                return (read_exchange_file(path).get("package") or {}).get("id") == mid
            except ValueError:
                return False

        out = []
        for mid in packages:
            entries = done_entries(units[mid], memory)
            if not entries:
                log(f"{mods[mid].name}: nothing translated – skipped")
                continue
            path = os.path.join(dest_dir, f"{export_base_name(mods[mid], mods)}.{lang}.lokingual.json")
            path = free_file(path, lambda p, mid=mid: ours(p, mid))
            out.append(write_exchange_file(path, exchange_payload(self.id, lang, mods[mid], entries)))
            log(f"{mods[mid].name}: {len(entries)} strings -> {path}")
        return out
