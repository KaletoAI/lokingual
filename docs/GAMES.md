# Game plugins in detail

How to add each game, where the translation goes and what to keep in mind.
Status and tested games: see the [README](../README.md#plugins).

## Adding a game

Press "Add game…" (or "New …" in the game list) and choose the game's folder; Lokingual finds the matching plugin. A
folder with several games works too. On the command line: `lokingual game add /path/to/game`. To choose the plugin
yourself, pick it in the dialog or name it: `lokingual game add renpy /path/to/game`. RimWorld and Conan Exiles are
found in Steam without a folder when you choose their plugin.

## RimWorld

Found automatically (Steam). Translates the game and the active mods; the build writes a translation mod
and backs up the previous one.

## RPG Maker MV/MZ

- Games that use SRD_TranslationEngine get the translation as a new language in the game's options menu;
  other games get their data files replaced (including map popup names from `displayName`). Every changed file
  is kept in `lokingual_original/` inside the game; when a game update replaces a file, the previous backup is
  kept in `lokingual_original/.previous/`, and live files without a manifest entry that differ from the backup
  are saved to `lokingual_original/.unknown/` before being replaced. The manifest has a copy (`.manifest-copy.json`),
  so a game update is also recognised when `manifest.json` was lost or damaged.
- Line breaks: Lokingual breaks message lines itself at the width of the game's own lines (less room next
  to a face portrait) and splits messages that get too long for the window. Settings → game → Word wrap can
  leave this to the game's word-wrap plugin (YEP_MessageCore `<WordWrap>`) or turn it off.
- Texts the game puts into variables by script and shows with `\V[n]` (status screens, name boxes, quest
  titles) are translated too, unless a script reads the variable.
- Text that is part of a picture cannot be translated.

## Ren'Py

- The texts are read from the compiled scripts (`.rpyc`, also inside `.rpa` archives) without running game code.
  A game that has only `.rpy` files must be started once, so that Ren'Py compiles them.
- The build writes `game/tl/<language>/lokingual.rpy`. The game uses it from its next start; **Shift+L** in the
  game cycles through the original and all installed Lokingual languages.
- Translations the game ships itself (`game/tl/…`) can be chosen as the source language.

## ANToolkit (Unity games by Anduo Games)

There are two kinds of ANToolkit games.

### Games that ship a translation file (Third Crisis)

- The texts come from a translation file the game ships
  (`<Game>_Data/StreamingAssets/Languages/translated_*_translation.json`, which holds the English original too).
- The build writes `customtranslated_Custom.json` next to it; in the game choose Settings → Game → Language →
  **Custom Custom**. The game reads the file only at start: restart it after each build.
- The build fixes a game bug that stops dialogues at some choices (shops, repairs) while a translation is active.
  It patches one method in `<Game>_Data/Managed/Assembly-CSharp.dll` and keeps the original as
  `Assembly-CSharp.dll.lokingual_original` (copy it back to undo, only onto the same game version; after a game
  update, build again). The English game runs unchanged code.
- The same patch makes item lists in dialogues show the translated item names (the game reads the English
  names there).
- Switch the game back to English before deleting `customtranslated_Custom.json`, or its language settings
  do not start.
- Interface texts the game fills in itself (item menus, names, values) stay as the game sets them. Items that
  share one id keep their English name. Translated button labels longer than the original get a smaller font.

### Games with fixed languages only (Third Crisis: Neon Nights)

- These games know only their four own language files (Spanish, Japanese, Russian, Chinese) and ship none of
  them. Lokingual reads the English texts from the game's Unity files (a scan takes about half a minute).
- The build writes `<Game>_Data/StreamingAssets/Languages/es_translation.tjson`, the file of the Spanish slot, and
  renames that entry in the game's menu, e.g. to **Deutsch (Lokingual)**. For the name it changes one text in
  `<Game>_Data/Managed/Assembly-CSharp.dll` and keeps the original as `Assembly-CSharp.dll.lokingual_original`.
- In the game choose Settings → Game → Language → *<language> (Lokingual)*. Restart a running game after each build.
- To undo: delete `es_translation.tjson` and copy `Assembly-CSharp.dll.lokingual_original` back over
  `Assembly-CSharp.dll` (only onto the same game version). After a game update, build again.
- The build also fixes the item popup (the window when you receive an item) and the item notifications, which
  the game fills with the English item names and descriptions even when a translation is active.
- Speech bubbles outside of dialogues ("barks") have no translation in the game at all. Lokingual reads them
  from the scenes and adds them to the file, and the build changes the method that shows them so that it looks
  the text up there. Words fixed in the game's code (e.g. "obtained") stay English.
- Texts missing from the file stay English. Text drawn into pictures cannot be translated.

## Conan Exiles Enhanced

Translates the Workshop mods in `ConanSandbox/Mods/modlist.txt`.

- The build writes `ConanSandbox/Content/Paks/Lokingual_<language>_P.pak` (with `.utoc`/`.ucas`). It replaces one
  of the game's text tables (`Exiles_EARhino_DLC`) with a copy that also holds the mod texts, so **build again
  after every game update**.
- Only the client needs the files. Texts a mod draws without Unreal's localization (some dropdown entries)
  stay in English.

## Godot 4

Choose the folder with the game's executable or `.pck`.
For games that use Godot's own translation system – they ship several languages and switch them in the game's
options. Games without translation files are not found.

- The texts come from the game's resource pack (`<game>.pck`, or embedded in the executable), read without
  running game code. Godot 3 games and encrypted packs are not supported.
- Source language: one of the languages the game ships, English when there is one (Settings → game → source
  language). Dialogic dialogue gets its speaker and the game's original language (if Dialogic names one) as
  reference for the model.
- The build writes the translation into the folder `lokingual/` next to the game and an `override.cfg` next to the
  executable. In the game choose the **source language** (e.g. English): it then shows the translation. The game
  reads it at start: restart it after each build. `override.cfg` names the files by their absolute path (for a
  Windows game on Linux also as drive `Z:`, for Wine/Proton) and relative to the game folder; if none of them
  loads, the game shows its own texts. Build again after moving or updating the game. To undo, delete `override.cfg`
  and `lokingual/`.
- A game that already has its own `override.cfg` is not changed (the build stops with a message).
- Texts that are part of pictures (title logos, tutorial images) and texts a game writes into its scenes without
  Godot's translation stay in the original.

## Unity (I2 Localization)

Choose the folder with the game's executable.
For Unity games (Mono or IL2CPP) that keep their texts in I2 Localization, a widely used Unity asset.

- Source language: one of the languages the game ships, English when there is one (Settings → game → source
  language).
- **The translation takes the place of a language the game ships**, by default French (then Spanish, Italian,
  Portuguese …; if the game already has the target language, that one). Most language menus have a fixed list, so
  an added language could not be chosen there. Where the menu takes its names from the texts, the entry is
  called e.g. "Deutsch", otherwise it keeps its old name. Pictures with text (such as a title logo) stay in the
  replaced language.
- To replace another language, set `"language_slot"` in the game's section of `config.json` to its name in the
  game's list (e.g. `"Spanish"`); `"add"` adds a language, for games whose menu lists all languages by itself.
- Texts without a translation show the source language.
- The build rewrites the asset file with the texts (usually `<Game>_Data/resources.assets`) and keeps the
  original next to it as `resources.assets.lokingual_original`. To undo, put that file back under the old
  name. After a game update, scan and build again; the new original is then kept.
- Close the game before building and restart it afterwards.
- Swarm Bunker: Lust Defense: choose "Deutsch" in Options → Language (in the place of "Français").

## Unity (Localization package)

Choose the folder with the game's executable.
For Unity games that use Unity's own Localization package (string tables in `<Game>_Data/StreamingAssets/aa`).

- Besides the string tables, dialogue in the game's own classes is found when they have one text field per
  language (`enSentence`, `jpSentence` …, at least three languages). This works for Mono games only; for IL2CPP
  games the string tables are translated and the build says so.
- **The translation takes the place of a language the game ships**: the target language if the game has it, else
  French, Spanish, Italian … and, for games with Asian languages only, Korean. To replace another one, set
  `"language_slot"` in the game's section of `config.json` to its English name (e.g. `"Japanese"`). Where the
  language menu is a list of names, the entry is called e.g. "Deutsch", otherwise it keeps its old name.
- Fonts that load missing letters while the game runs are unlocked, so that umlauts look like the other letters.
- Texts without a translation show the source language. Texts a game writes into its scenes or pictures stay in the
  original.
- The original of every changed file is kept next to it as `<file>.lokingual_original`. To undo, put these files back
  under their old names. After a game update, scan and build again.
- Close the game before building and restart it afterwards.
- CyanBrain: choose "Deutsch" in Option → Language (in the place of Korean). "STAFF" and "SPECIAL THANKS" stay
  English.

## SiNiSistar 2

Choose the folder with `SiNiSistar2.exe`. The text format is the game's own, so this plugin knows one game only.

- Source language: English (default), Japanese, Korean or Chinese. The Japanese text goes along as a reference.
- The game can load extra languages itself. The build writes one new folder, e.g. `Mod/Localize/Deutsch`; no file
  of the game is changed. To undo, delete that folder. A folder of that name from someone else is left alone
  (the translation then goes to `Deutsch (Lokingual)`).
- Start the game again and choose "Deutsch" under Setting → Language.
- Font and text speed are in `TextSetting.json` in that folder (Arial by default). Your changes there are kept.
- Headings the game writes as "S e t t i n g" are translated as normal words and spaced out again where the
  result is not wider than the original.

## Unreal Engine (UE 4.26 – 5.x)

Choose the folder with the game's executable (it has a folder `<Project>/Content/Paks`).

- Read are three kinds of texts: data tables with one version per language (e.g. `TalkENG`, `TalkFRA`; columns must
  be strings), Unreal's localization files (`Game.locres`), and texts inside widgets and other assets.
  "Other texts" can contain names of purchased asset packs that the game never shows; look at them before you
  translate that package.
- Source language: every language the game ships, English by default.
- **The translation takes the place of a language the game ships**: the game's own version of the target language if
  there is one, else e.g. Turkish. To replace another one, set e.g. `"language_slot": "French"` in the game's section
  of `config.json`. In the game choose the replaced language. A game with one language shows the translation in
  its place.
- The build writes one extra file, `<Project>/Content/Paks/Lokingual_P.pak` (games with IoStore containers also get
  a small `.utoc` and `.ucas`); the game's own files are not changed. To undo, delete the extra files.
- Texts without a translation show the source language. Scan and build again after a game update.
- Not supported: encrypted or signed paks (Lokingual says so), and assets in IoStore containers. Of such games only
  the localization files are read.
- Silicon Lust: choose the Turkish flag, not the German one (the game has no texts behind it). If the game crashes with
  weak or integrated graphics, start `OST_Game/Binaries/Win64/OST_Game-Win64-Shipping.exe` with `OST_Game -dx11`. Labels of menus exist in English only; their translation follows the language
  of the system, not the flag.
