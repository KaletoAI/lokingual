"""SiNiSistar 2 – uses the game's own interface for translations.

The game reads extra languages from ``Mod/Localize/<name>/``: four JSON files with one list of texts each
(the position is the text's id) and an optional ``TextSetting.json`` with the font. It lists every folder
that holds all four files in its language menu, except its own samples ``Sample_EN``, ``Sample_JP``, …,
which contain the shipped texts. The scan reads one of these samples, the build writes one new folder;
no file of the game is changed.
"""
from __future__ import annotations

import json
import os
import re
import shutil

from ...core.fsutil import atomic_write_text, long_path
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit, is_translatable
from ..base import BuildResult, GameInstall, GamePlugin, inside

__all__ = ["LANGUAGES", "SiNiSistar2Plugin", "join_letters", "space_letters"]

FILES = {                                # file -> (package id, label, kind of text)
    "LocalizeTable.json": ("texts", "Menus and descriptions", "text"),
    "LocalizeTableChoice.json": ("choices", "Choices", "choice"),
    "LocalizeTableEvent.json": ("dialogue", "Dialogue", "dialogue"),
    "LocalizeTableNameText.json": ("names", "Speaker names", "name"),
}
FONT_FILE = "TextSetting.json"
MARKER = "lokingual.json"                # marks a folder written by this plugin
SAMPLES = {"Sample_EN": "English", "Sample_JP": "Japanese", "Sample_KR": "Korean",
           "Sample_ZH_CN": "Chinese (Simplified)", "Sample_ZH_TW": "Chinese (Traditional)"}
# how each sample writes its own name; the build puts the new language's name there
_OWN_NAME = {"Sample_EN": "English", "Sample_JP": "日本語"}
_DEFAULT_FONT = {"OneCharWaitTime": 0.01, "WINDOWS_FontSetting": {"FontName": "Arial", "FontSize": 14},
                 "MAC_FontSetting": {"FontName": "Osaka", "FontSize": 14}}
_NATIVE = {
    "de": "Deutsch", "fr": "Français", "es": "Español", "it": "Italiano", "pl": "Polski",
    "pt": "Português", "pt-br": "Português (Brasil)", "nl": "Nederlands", "cs": "Čeština", "tr": "Türkçe",
    "sv": "Svenska", "ru": "Русский", "uk": "Українська",
}
LANGUAGES: dict[str, str] = dict(_NATIVE)
_SCAN_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "BepInEx", "dotnet"})
_TEST_TEXT = re.compile(r"ID_\w+ : No English Text")


# ------------------------------------------------------------------ "S e t t i n g"
def _letters(text: str) -> list[tuple[str, int]] | None:
    """(character, spaces before it) of a text written with a space after every letter, else None."""
    if "\n" in text or not re.fullmatch(r"\s*\S(?: +\S)+\s*", text):
        return None
    out = [(m.group(2), len(m.group(1))) for m in re.finditer(r"( *)(\S)", text.strip())]
    if sum(c.isalpha() for c, _n in out) < 2 or not any(c.islower() for c, _n in out):
        return None                      # "H P", "B G M" are abbreviations, "9 / 1 0" a number
    return out


def join_letters(text: str) -> str:
    """"S h o o t   M a g i c" -> "Shoot Magic"; any other text unchanged."""
    letters = _letters(text)
    if letters is None:
        return text
    gap = min(n for _c, n in letters[1:])
    out = letters[0][0]
    for (prev, _), (c, n) in zip(letters, letters[1:]):
        out += (" " if n > gap or (c.isupper() and prev.islower()) else "") + c
    return out


def space_letters(text: str, original: str) -> str:
    """Writes the translation like the original; without the extra spaces where it would get longer."""
    letters = _letters(original)
    if letters is None:
        return text
    gap = " " * min(n for _c, n in letters[1:])
    wide = (gap + "  ").join(gap.join(word) for word in text.split())
    left = original[:len(original) - len(original.lstrip())]
    right = original[len(original.rstrip()):]      # "D e m o   " stands in front of the version number
    return left + (wide if len(wide) <= len(original.strip()) else text) + right


# ------------------------------------------------------------------ files
def _localize_dir(root: str) -> str:
    return os.path.join(root, "Mod", "Localize")


def _read_list(path: str) -> list[str]:
    try:
        with open(long_path(path), encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError) as e:
        raise ValueError(f"{path} cannot be read: {e}") from e
    rows = data.get("m_Array") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(x, str) for x in rows):
        raise ValueError(f"{path} is not a text file of the game")
    return rows


def _has_files(folder: str) -> bool:
    return all(os.path.isfile(long_path(os.path.join(folder, n))) for n in FILES)


def _is_ours(folder: str) -> bool:
    return os.path.isfile(long_path(os.path.join(folder, MARKER)))


class SiNiSistar2Plugin(GamePlugin):
    id = "sinisistar2"
    name = "SiNiSistar 2"
    languages = LANGUAGES
    multi_instance = True

    def __init__(self) -> None:
        self._settings: dict = {}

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
        if os.path.isfile(base) or base.endswith("_Data"):
            base = os.path.dirname(base)
        if not any(_has_files(os.path.join(_localize_dir(base), s)) for s in SAMPLES):
            return None
        return GameInstall(self.id, base, "", {"title": self.name})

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

    # ------------------------------------------------------------- source language
    @staticmethod
    def _available(root: str) -> dict[str, str]:
        """language name -> sample folder the game ships."""
        return {name: s for s, name in SAMPLES.items() if _has_files(os.path.join(_localize_dir(root), s))}

    def _sample(self, install: GameInstall, settings: dict | None) -> tuple[str, str]:
        """(language name, sample folder) of the source language: the setting, else English."""
        have = self._available(install.path)
        if not have:
            raise ValueError(f"No text files of the game found in {_localize_dir(install.path)}")
        req = str((settings or {}).get("source_language") or "").strip()
        if req and req not in have:
            raise ValueError(f"Unknown source_language {req!r}. Valid values: {', '.join(have)}")
        name = req or next(iter(have))
        return name, have[name]

    def source_languages(self, install: GameInstall) -> list[str]:
        return list(self._available(install.path))

    def source_language(self, install: GameInstall, settings: dict | None) -> str:
        return self._sample(install, settings)[0]

    # ------------------------------------------------------------- scan
    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        self._sample(install, self._settings)

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        return [ModInfo(pid, f"{self.name} – {label}", install.path) for pid, label, _kind in FILES.values()]

    def _units(self, install: GameInstall, file: str, settings: dict | None) -> list[TextUnit]:
        language, sample = self._sample(install, settings)
        pid, _label, kind = FILES[file]
        folder = _localize_dir(install.path)
        rows = _read_list(os.path.join(folder, sample, file))
        reference: list[str] = []
        if sample != "Sample_JP":                  # the original language helps with short or vague texts
            try:
                reference = _read_list(os.path.join(folder, "Sample_JP", file))
            except ValueError:
                pass
        out, last = [], ""
        for i, text in enumerate(rows):
            if not text.strip():
                last = ""
                continue
            extra: dict = {"locale": language}
            if kind == "dialogue":
                if last:
                    extra["context"] = last
                last = " ".join(text.split())
            if i < len(reference) and reference[i].strip() and reference[i] != text:
                extra["reference"] = {"Japanese": reference[i]}
            source = join_letters(text)
            out.append(TextUnit(pid, kind, f"{file.removesuffix('.json')}/{i:04d}", source, context=kind,
                                extra=extra, translatable=text != _OWN_NAME.get(sample)
                                and not _TEST_TEXT.fullmatch(text) and is_translatable(source)))
        return out

    def extract(self, install: GameInstall, mod: ModInfo, settings: dict | None = None) -> list[TextUnit]:
        file = next((f for f, (pid, _l, _k) in FILES.items() if pid == mod.mod_id), None)
        if file is None:
            return []
        return self._units(install, file, self._settings if settings is None else settings)

    # ------------------------------------------------------------- build
    @staticmethod
    def _target(install: GameInstall, lang: str) -> str:
        """The folder of the translation; a folder of that name made by someone else is left alone."""
        parent = _localize_dir(install.path)
        name = _NATIVE[lang]
        for cand in (name, f"{name} (Lokingual)"):
            path = os.path.join(parent, cand)
            if os.path.islink(long_path(path)) or not inside(path, parent):
                continue
            if not os.path.lexists(long_path(path)) or _is_ours(path):
                return path
        raise ValueError(f"{os.path.join(parent, name)} exists and was not written by Lokingual. "
                         "Rename or remove it, then build again.")

    @staticmethod
    def _font(install: GameInstall) -> dict:
        try:
            with open(long_path(os.path.join(_localize_dir(install.path), "BaseMod", FONT_FILE)),
                      encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict) and "WINDOWS_FontSetting" in data:
                return data
        except (OSError, ValueError, RecursionError):
            pass
        return _DEFAULT_FONT

    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str = "") -> BuildResult:
        if lang not in self.languages:
            raise ValueError(f"{self.name} has no language {lang!r}")
        language, sample = self._sample(install, settings)
        given = {(u.mod_id, u.key): u for us in units.values() for u in us}
        stale = {str(u.extra.get("locale")) for u in given.values()} - {language}
        if stale:
            raise ValueError(f"The texts were scanned from another source language ({', '.join(sorted(stale))}) "
                             f"than the one set now ({language}). Scan again, then build.")
        counts: dict[str, int] = {}
        changed = 0
        output: dict[str, list[str]] = {}
        for file in FILES:
            rows = list(_read_list(os.path.join(_localize_dir(install.path), sample, file)))
            for u in self._units(install, file, settings):
                i = int(u.key.rpartition("/")[2])
                if rows[i] == _OWN_NAME.get(sample):
                    rows[i] = _NATIVE[lang]
                if not u.translatable:
                    continue
                old = given.get((u.mod_id, u.key))
                if old is None or old.source != u.source:
                    changed += 1
                    continue
                dst = memory.translation(u.source)
                if dst is None:
                    continue
                rows[i] = space_letters(dst, rows[i])
                counts[u.mod_id] = counts.get(u.mod_id, 0) + 1
            output[file] = rows
        if not counts:
            raise ValueError("The scanned texts do not match the game (a game update?). Scan again, then build."
                             if changed else "Nothing is translated yet – nothing to build.")

        target = self._target(install, lang)
        fresh = not os.path.lexists(long_path(target))
        os.makedirs(long_path(target), exist_ok=True)
        try:
            # the marker first: a build that stops halfway leaves a folder the next one recognises
            files = {MARKER: {"language": lang, "source": language}, FONT_FILE: self._font(install),
                     **{f: {"m_Array": rows} for f, rows in output.items()}}
            for name, data in files.items():
                if name == FONT_FILE and os.path.isfile(long_path(os.path.join(target, name))):
                    continue                       # the player may have chosen another font
                atomic_write_text(os.path.join(target, name),
                                  json.dumps(data, ensure_ascii=False, indent=4) + "\n")
        except OSError:
            if fresh:
                shutil.rmtree(long_path(target), ignore_errors=True)
            raise
        name = os.path.basename(target)
        warnings = [f"Choose “{name}” in the game: Setting → Language. Restart a running game."]
        if changed:
            warnings.insert(0, f"{changed} texts are new or changed in the game since the last scan and stay in "
                               f"{language}. Scan again to translate them.")
        return BuildResult(target, sum(counts.values()),
                           [(mods[m].name if m in mods else m, n) for m, n in counts.items()], warnings=warnings)
