# Writing a game plugin

A plugin teaches Lokingual one game or engine: where it is installed, how to read its texts and
how to write the translation back. Everything else – the translation memory, the LLM calls,
refusal handling, the review window, the GUI and the CLI – comes from the core.

Complete plugins that serve as reference:

- **RimWorld** (`src/lokingual/plugins/rimworld/`): one game with many mods, XML files, a separate
  translation mod.
- **RPG Maker MV/MZ** (`src/lokingual/plugins/rpgmaker/`): one engine, many games (each added by
  the user), JSON data files, control codes, a selectable source language, word wrap. Start here
  for another engine.
- **Ren'Py** (`src/lokingual/plugins/renpy/`): reads pickled compiled scripts safely (restricted
  unpickler in `rpyc.py`), uses the engine's own dialogue identifiers and writes the translation to
  the engine's translation folder (`game/tl/<language>/`).
- **ANToolkit** (`src/lokingual/plugins/antoolkit/`): a Unity game that loads translation files itself;
  a shipped translation file serves as the template for scan and build.
- **Conan Exiles Enhanced** (`src/lokingual/plugins/conan/`): binary Unreal Engine 5 formats (pak,
  IoStore, locres); scans cooked packages for `FText` entries and ships the translation as an
  extra pak that extends one of the game's localization tables.
- **Godot 4** (`src/lokingual/plugins/godot/`): reads the resource pack (PCK) and Godot's binary
  translation resources, recovers hashed message keys from the game's scripts and Dialogic timelines, and
  points the game at rewritten translation files through `override.cfg`.
- **Unity (I2 Localization)** (`src/lokingual/plugins/unityi2/`): finds one object in a Unity asset file without
  type information, rewrites it and leaves every other byte of the file as it was.
- **Unity (Localization package)** (`src/lokingual/plugins/unityloc/`): reads string tables from asset bundles and texts
  per language from the game's own classes, exchanges only the texts and keeps the bundles' checksums, so the game's
  catalog stays as it is; builds on the I2 and ANToolkit plugins' asset code.
- **SiNiSistar 2** (`src/lokingual/plugins/sinisistar2/`): the simplest case, a game with its own interface for
  translations; reads the shipped samples and writes a new language folder.
- **Unreal Engine** (`src/lokingual/plugins/unreal/`): finds language tables, localization files and widget texts in
  a game's paks by their format and ships the translation as an extra pak; uses the pak and locres code of the
  Conan plugin.

## What a plugin does

| Step | Method | Called by |
|---|---|---|
| Find installations | `detect(settings)` | `lokingual games`, game list in the GUI |
| List translatable packages (mods, or the game itself) | `list_mods(install, settings)` | scan |
| Read the strings of one package | `extract(install, mod)` | scan |
| Write the translation into the game | `build(install, units, mods, memory, lang, settings, backup_dir)` | `lokingual build`, Build in the GUI |
| Export for sharing (optional) | `export(...)` | Export in the GUI |

## Minimal plugin

```python
# src/lokingual/plugins/mygame/__init__.py
from __future__ import annotations

import os

from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit, is_translatable
from ..base import BuildResult, GameInstall, GamePlugin, inside


class MyGamePlugin(GamePlugin):
    id = "mygame"                     # used on the command line: lokingual scan mygame
    name = "My Game"                  # shown in the GUI
    languages = {"de": "german", "fr": "french"}   # language code -> name the game uses

    def detect(self, settings: dict) -> list[GameInstall]:
        candidates = [settings["game_path"]] if settings.get("game_path") else []
        candidates += [os.path.expanduser("~/.steam/steam/steamapps/common/My Game")]
        return [GameInstall(self.id, p) for p in candidates if os.path.isdir(os.path.join(p, "game"))]

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        # A game without mods has one package: the game itself.
        return [ModInfo(mod_id="base", name=self.name, path=install.path)]

    def extract(self, install: GameInstall, mod: ModInfo) -> list[TextUnit]:
        units = []
        for key, text in read_texts_somehow(mod.path):        # your parser
            units.append(TextUnit(mod.mod_id, kind="dialogue", key=key, source=text,
                                  context="dialogue", translatable=is_translatable(text)))
        return units

    def build(self, install, units, mods, memory: TranslationMemory, lang, settings, backup_dir) -> BuildResult:
        folder = self.languages.get(lang)
        if not folder:
            raise ValueError(f"{self.name} has no language '{lang}'")
        target = os.path.join(install.path, "game", "tl", folder)
        if not inside(target, install.path):
            raise ValueError(f"Refusing to write outside the game folder: {target}")
        written = []
        for mod_id, mod_units in units.items():
            entries = 0
            for u in mod_units:
                dst = memory.translation(u.source) if u.translatable else None
                # write dst (or u.source when there is no translation yet) for key u.key
                entries += dst is not None
            written.append((mods[mod_id].name, entries))
        # ... write the files, back up what was there before into backup_dir ...
        return BuildResult(target, sum(n for _, n in written), written)
```

### Register the plugin

Add it to the entry points in `pyproject.toml`, then reinstall (`uv pip install -e ".[gui,dev]"`,
or delete `.venv` and start `./run.sh` again):

```toml
[project.entry-points."lokingual.plugins"]
rimworld = "lokingual.plugins.rimworld:RimWorldPlugin"
mygame = "lokingual.plugins.mygame:MyGamePlugin"
```

A plugin can also live in its own package: any installed package that declares a
`lokingual.plugins` entry point is loaded.

## The data types

**`GameInstall(plugin_id, path, version="", extra={})`**: one installation. Put anything
`list_mods`/`extract`/`build` need later (save folder, engine version …) into `extra`.

**`ModInfo(mod_id, name, path, package_id="", author="", url="")`**: one translatable package.
`mod_id` must be stable between scans: it is how scan results and translation progress are
matched. `author` and `url` are shown in the export dialog when asking for permission.

**`TextUnit(mod_id, kind, key, source, prefix="", context="", extra={}, translatable=True)`**: one
string.

- `key`: where the string lives inside the package, unique per `kind`. `build` uses it to put
  the translation back.
- `source`: only the part that is translated. Keep markup that must not change in `prefix`
  (written back verbatim) where possible.
- `context`: a short hint such as `label`, `description`, `dialogue`, `menu`.
- `translatable=False`: the string is kept only so `build` can write complete files. Use
  `is_translatable(text)` to skip numbers, identifiers and placeholder-only strings.

The translation memory is keyed by the **source text**: identical strings are translated once,
across all packages. In `build`, `memory.translation(source)` returns the translation or `None`.

**`BuildResult(output_path, entries, mods, backup_path="", errors=[], warnings=[])`**:
`mods` is a list of `(package name, number of entries)`. `warnings` are shown to the user (for
example "the translation mod is not enabled in the game").

## Settings

`settings` is the plugin's own section of the config file (`games.<game id>`). The GUI sets
`game_path` when the user picks a game folder by hand – always honour it in `detect`.

When the user adds a game, all plugins are asked about the chosen folder (`probe`, then `find_installs`; see
`detect_games` in `src/lokingual/core/games.py`). So `probe` must be quick, must not trust a common file name alone and
must return `None` for other games.

## Optional hooks

The core looks for these with `getattr`, so a plugin only implements what it needs
(see `src/lokingual/core/games.py`):

| Hook | Purpose |
|---|---|
| `multi_instance = True` | An engine plugin: the user adds each game separately (`lokingual game add rpgmaker PATH`, or "New …" in the GUI). Each game gets the id `<plugin id>:<slug>`, its own settings section and its **own translation memory**. |
| `probe(path) -> GameInstall \| None` | Is there a game in exactly this folder? No side effects. |
| `find_installs(folder, max_depth=3) -> list[GameInstall]` | Search a folder for games. |
| `generic = True` | A plugin for a whole engine: gives way when a plugin made for the game also knows it. |
| `explain(path) -> str` | Why a game of this engine cannot be translated (e.g. encrypted), shown when nothing is found. |
| `source_languages(install) -> list[str]` | Languages the game ships with; the user picks one to translate from (default: the original). |
| `source_language(install, settings) -> str` | English name of the chosen source language (e.g. `"Russian"`), used in the prompt. |
| `word_wrap_info(install) -> str` | Name of the game's word-wrap plugin (`""` if none); enables the per-game word-wrap setting `auto` (the plugin breaks the lines itself, see `rpgmaker/wrap.py`) / `wordwrap` (leave it to the game's plugin) / `off`. |

## Placeholders

The core protects placeholders when it talks to the model and rejects translations that lose one
(the string is marked `failed` and retried). It knows `[...]`, `{...}`, `\n` and the
`<color>`, `<b>`, `<i>`, `<size>` tags (`src/lokingual/core/masking.py`).

If your engine uses other syntax (for example `\V[1]`, `%s`, `%1`), convert it to `{...}` in
`extract` and back in `build`, losslessly (`decode(encode(s)) == s`). The RPG Maker plugin does
this for its control codes in `rpgmaker/codes.py`.

## Rules

- **Never write outside the game folder or the backup folder.** Check every output path with
  `inside()`, like the RimWorld plugin does. Mod files come from the internet.
- **Never change the original game or mod files.** Write the translation to the place the game
  reads translations from (a language folder, a separate translation mod, a `tl/` folder …).
- **Back up before overwriting** an earlier translation (`backup_dir`), and write to a temporary
  folder first, swapping it in at the end, so a failed build leaves the old translation working.
- **Parse untrusted files safely** (no XML entity expansion, no `eval`, no plain `pickle.load`). When
  a format is a pickle (Ren'Py), use an unpickler whose `find_class` returns only plain containers and
  inert stand-in classes, never a function – see `renpy/rpyc.py`.
- **Do not commit game or mod texts** – also not as test data. Write tiny made-up test files instead.

## Tests

Put tests in `tests/test_<plugin id>.py`. Build a small fake installation in `tmp_path` and
check that `detect`, `list_mods`, `extract` and `build` work on it; `tests/test_rimworld.py`
and the RPG Maker tests show how. Run them with `uv run pytest`.

## Export (optional)

The base class already exports the portable Lokingual file (`*.lokingual.json`). To offer more
formats (a translation folder for the mod author, a standalone translation mod), set
`export_formats` and override `export()` and `export_hints()` – see the RimWorld plugin.
