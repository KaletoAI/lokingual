# Lokingual

Translate games and game mods with LLMs. It is token-efficient, plugin-based and
keeps a translation memory.

> Named after Loki, the silver-tongued shapeshifter: it turns text into another language.

## Features

- **Choose the game folder, done:** the matching plugin is found automatically.
- **Token-efficient:** every unique string is sent once; a translation memory keeps it from being sent again.
- **Every string has a status** (`open`, `translated`, `reviewed`, `refused`, `failed`, `stale`); refusals go to
  the next model of the fallback chain, changed source texts are translated again.
- **Any OpenAI-compatible endpoint and the Anthropic API**, with parallel requests and a requests-per-minute limit.
- **Quality tools:** glossary and characters per game, length limits for the game's UI, font check, search & replace.
- **API keys in the system keyring**, never in config files.

## Plugins

| Plugin | Status | Tested with | Translation goes to |
|---|---|---|---|
| RimWorld | stable | RimWorld with Workshop mods | a translation mod |
| RPG Maker MV/MZ | stable (MV tested, MZ untested) | Dilmur, Defenestration 0.5k, Ambrosia 1.07 and more | the game's data files (originals kept), or a new language with SRD_TranslationEngine |
| Ren'Py | stable | Inside Jennifer | `game/tl/<language>/lokingual.rpy` |
| ANToolkit (Unity, Anduo Games) | in test | Third Crisis 1.1.0, Third Crisis: Neon Nights 0.5.8 | Third Crisis: `customtranslated_Custom.json` + a fix in the game's DLL; Neon Nights: `es_translation.tjson` + the menu name in the game's DLL |
| Conan Exiles Enhanced | in test | Conan Exiles Enhanced with Workshop mods | a pak in `ConanSandbox/Content/Paks` |
| Godot 4 | in test | Train45 1.0.6.4 | `lokingual/` + `override.cfg` next to the game; the game's own files stay unchanged |
| Unity (I2 Localization) | in test | Swarm Bunker: Lust Defense 2.0.1 | the game's `resources.assets` in place of one of its languages (original kept) |
| Unity (Localization package) | in test | CyanBrain 1.1.4 | the game's own files in place of one of its languages (originals kept) |
| SiNiSistar 2 | stable | SiNiSistar 2 1.3.1 | a new language in the game's own folder `Mod/Localize` |
| Unreal Engine 4.26 – 5 | stable (language tables and menu texts tested, games with their own localization files untested) | Silicon Lust 0.6b | an extra pak next to the game's, in place of one of its languages |

The games were translated for personal use only; no translation is published.
How to add each game and what to keep in mind: [docs/GAMES.md](docs/GAMES.md).
Another game: [docs/PLUGINS.md](docs/PLUGINS.md).

## Install

**Windows (10/11, x64):** download the zip from the
[latest release](https://github.com/KaletoAI/lokingual/releases/latest), unpack it and start `Lokingual.exe`.
Python is not needed. Keep `lokingual-cli.exe` in the same folder. The programs are not code-signed, so Windows
SmartScreen may warn at the first start: *More info* → *Run anyway*.

### From source

**Linux:** clone the repository and start `./run.sh`. The first start creates the virtual environment
(about 700 MB, one time only).

```bash
git clone https://github.com/KaletoAI/lokingual.git
cd lokingual
./run.sh
```

**Manually (Linux and Windows):**

```bash
uv venv
uv pip install -e ".[gui]"        # add ",dev" for the tests: ".[gui,dev]"
uv run lokingual-gui              # the GUI
uv run lokingual --help           # the command line tool
```

Without uv: `python -m venv .venv`, activate it, then `pip install -e ".[gui]"`. Python 3.10 or newer.

On Linux, starting the GUI with `./run.sh` also installs a launcher entry and icon (`${XDG_DATA_HOME:-~/.local/share}/applications/lokingual.desktop` and `${XDG_DATA_HOME:-~/.local/share}/icons/hicolor/scalable/apps/lokingual.svg`). Delete those two files to remove them.

## Quick start

```bash
lokingual games                                   # detected games
lokingual provider add hub http://192.168.1.10:4000/v1
lokingual key set hub                             # prompts for the key, stores it in the keyring
lokingual scan rimworld
lokingual status rimworld
lokingual translate rimworld --model MODEL --fallback OTHER_MODEL --mods "Vanilla Expanded Framework" --max 1
lokingual build rimworld                          # writes the translation mod, backs up the old one
```

## Data locations

| | Linux | Windows |
|---|---|---|
| Settings | `~/.config/lokingual/config.json` | `%APPDATA%\lokingual` |
| Scans and translation memory | `~/.local/share/lokingual/<game>/` | `%LOCALAPPDATA%\lokingual` |

The repository contains only the tool. Never commit mod texts, translation memories or keys.

## Roadmap

See [docs/ROADMAP.md](docs/ROADMAP.md).

## License

GPL-3.0-or-later (see [LICENSE](LICENSE)). The Conan Exiles plugin reads Oodle-compressed game files
with [pyooz](https://pypi.org/project/pyooz/), which is licensed under the GPL-3.0.
