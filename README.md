# Lokingual

Translate games and game mods with LLMs. It is token-efficient, plugin-based and
keeps a translation memory.

> Named after Loki, the silver-tongued shapeshifter: it turns text into another language.

## Features

- **Token-efficient.** Each unique string is sent once. A translation memory makes sure nothing is ever
  sent twice. Placeholders are shortened (`[INITIATOR_nameDef]` → `[A_nameDef]`) and the batch format
  is compact.
- **Every string has a status:** `open`, `translated`, `reviewed`, `refused`, `failed` or `stale`.
  - When a model refuses or answers with something that isn't a translation, the string is marked
    `refused` instead of saving the refusal text. The next model in the fallback chain picks it up.
  - When a mod changes a string, the old translation becomes a suggestion and only that string is
    translated again.
- **Any OpenAI-compatible endpoint:** LiteLLM proxy, OpenAI, Ollama, LM Studio, koboldcpp, vLLM and others,
  and the Anthropic API.
  - Per provider: parallel requests (1–32) and a limit of requests per minute (`--rpm`, for providers such
    as infermatic.ai that allow only so many). The limit is shared by every provider entry on the same host;
    requests wait for their turn, and the log says how long.
- **Quality tools:** a glossary per game (required terms, names to keep, characters with their gender), the
  speaker of a line in the prompt, length limits that keep translations fitting the game's UI, a font check
  (can the game's fonts show the translation?), and search & replace over the translations with preview and undo.
- **API keys live in the system keyring:** Secret Service/KWallet on Linux, Credential Manager on Windows.
  They are never stored in config files.
- **Game plugins** find the game, extract its texts and deploy the translation.
  - Included: **RimWorld**, **RPG Maker MV/MZ**, **Ren'Py**, **ANToolkit** (Unity games such as Third Crisis)
    and **Conan Exiles Enhanced**.
  - RPG Maker: set the game folder with `lokingual set-path rpgmaker /path/to/game`. Games that use
    SRD_TranslationEngine get the translation as a new language in the game's options menu; other games
    get their data files replaced. Every changed file is kept in `lokingual_original/` inside the game.
    - Line breaks: by default Lokingual breaks message lines itself at the width of the game's own lines
      (messages with a face portrait get less room) and splits a message that gets longer than the message
      window into several messages, so no line runs off the window. Settings → game → Word wrap can leave this
      to the game's word-wrap plugin (YEP_MessageCore `<WordWrap>`) or turn it off.
    - Texts the game puts into variables by script and shows with `\V[n]` (status screens, name boxes, quest
      titles) are translated too, unless a script reads the variable (it might compare the text).
    - Text that is part of a picture (status screens drawn as images) cannot be translated.
  - Ren'Py: add a game with `lokingual game add renpy /path/to/game` (or "New …" in the GUI). The texts are
    read from the compiled scripts (`.rpyc`, also inside `.rpa` archives) without running any game code. The
    build writes one file, `game/tl/<language>/lokingual.rpy`. The game switches to the translation on its next
    start, and **Shift+L** in the game switches between the translation and the original. Translations the game
    ships itself (`game/tl/…`) can be chosen as the source language. A game that has only `.rpy` files must be
    started once, so that Ren'Py compiles them.
  - ANToolkit (Unity games by Anduo Games, e.g. Third Crisis): add a game with
    `lokingual game add antoolkit /path/to/game`. The texts are read from a translation file the game ships
    (`<Game>_Data/StreamingAssets/Languages/translated_*_translation.json`, which also holds the English
    original). The build writes `customtranslated_Custom.json` next to it; in the game choose Settings → Game →
    Language → **Custom Custom**. The game reads the file only when it starts, so restart a running game
    after each build. The build also fixes a bug of the game that stops dialogues at some choices (shops,
    repairs) while any translation is active: it patches one method in `<Game>_Data/Managed/Assembly-CSharp.dll`
    and keeps the unpatched file next to it as `Assembly-CSharp.dll.lokingual_original` (copy it back to undo
    the fix, but only onto the same game version; a game update replaces the patched file, build again then).
    The English game runs the same code as before. Switch the game back to English before
    deleting `customtranslated_Custom.json`: the game does not start its language settings when the chosen file is missing.
    Interface texts that the game fills in itself (item menus, names, values) keep the game's text. Items that
    share one id in the game's file keep their English name, because the game would show the same name for
    all of them. Translated button labels that are longer than the original are set in a smaller font.
  - Conan Exiles Enhanced: translates the texts of the Workshop mods in `ConanSandbox/Mods/modlist.txt`. The
    build writes `ConanSandbox/Content/Paks/Lokingual_<language>_P.pak` (with `.utoc`/`.ucas`). It replaces one of
    the game's own text tables (`Exiles_EARhino_DLC`) with a copy that also holds the mod texts, so **build again
    after every game update**. Only the client needs the files; texts a mod draws without Unreal's localization
    (for example some dropdown entries) stay in English.
  - Want another game? See [docs/PLUGINS.md](docs/PLUGINS.md).

## Install (from source)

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
