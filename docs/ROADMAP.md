# Roadmap

## Principles

- **Token-efficient:** each source string is sent once, a translation memory prevents re-sending, placeholders are shortened, the format is compact.
- **Nothing silent:** every string has a status. Refusals, failures and stale translations stay visible and can be retried.
- **Repo contains only the tool.** No mod texts, translation memories or keys. Those belong to the mod authors or the user.
- **English UI**, built so it can be localized later.
- **Linux first, Windows supported.**

## String status model

| Status | Meaning |
|---|---|
| `open` | not translated yet |
| `translated` | translated by an LLM, not reviewed |
| `reviewed` | checked/edited by a human – never overwritten automatically |
| `refused` | the model refused or returned a non-translation; the refusing model is recorded, so the next attempt uses a fallback model |
| `failed` | broken output (placeholders lost, wrong format); retried |
| `stale` | source text changed since translation; the old translation is kept as a suggestion |

## M1 – Core and CLI (done)

- [x] Package layout, `pyproject`, license (MIT, GPL-3.0-or-later since the Conan Exiles plugin)
- [x] Core: string units with source hashes, translation memory with status, stale detection
- [x] LLM client (OpenAI-compatible), batching, placeholder masking, rule-string splitting
- [x] Refusal detection (per batch and per line) and fallback model chain
- [x] Key storage in the OS keyring (Secret Service/KWallet, Windows Credential Manager)
- [x] Plugin API and RimWorld plugin (discover, extract, build/deploy with backup)
- [x] CLI: `games`, `scan`, `status`, `translate`, `build`, `key`, `import-legacy`
- [x] Tests

## M2 – GUI (PySide6) (done, needs real-world testing)

- [x] Main window: game → package list with progress, unique-string totals and cost estimate
- [x] Translate dialog: provider, primary model + fallback chain, live log, progress, stop, token budget, deploy option
- [x] Review window: filter by status/package/text, edit, save as reviewed, reset to open, suggestions, placeholder check, unsaved-edit protection
- [x] Settings: providers, models, price, keys in the keyring, game folders, target language, batch size
- [x] Long tasks in worker threads; closing waits safely; build swaps in atomically
- [x] Translation memory merges concurrent saves (CLI + GUI)
- [ ] Test with the real LLM endpoint and a large mod list
- [ ] Manual copy/paste mode (export/import batches) for web UIs

## M3 – Quality

- [x] Context per string (label, description, dialogue, rule, speaker) in the prompt
- [x] Glossary per game and for all games (required terms, names to keep, characters)
- [ ] Gendered languages: strategy for rule-based text (e.g. German articles depending on the inserted word)
- [ ] QA checks: length ratio, untranslated lines, XML validity, report
- [ ] Multiple target languages

## M4 – Providers and cost

- [x] Anthropic API besides OpenAI-compatible endpoints (OpenRouter works as OpenAI-compatible)
- [x] Parallel requests, requests-per-minute limit per host, rate-limit handling
- [ ] Cost tracking per mod from real usage, price table per model

## M5 – Packaging and release

- [ ] GitHub Actions: tests on Linux and Windows
- [ ] AppImage (Linux) and .exe (Windows) via PyInstaller (Windows .exe done, v0.1.0)
- [x] Settings in platform locations (`~/.config`, `%APPDATA%`)
- [ ] Encrypted file fallback for keys where no keyring exists (master password)

## M6 – Export (nothing is ever published automatically)

- [ ] Export per selected package (mod), user chooses the format:
  - **Translation folder for the original mod** (e.g. `Languages/German (Deutsch)/…` in the mod's own structure) – ready to send to the mod author so they can include it
  - **Standalone translation mod** (folder or ZIP) for that package only
  - **Lokingual translation file** (portable, importable by other Lokingual users)
- [ ] Export dialog shows per package: author, link, license/permission notes found in About.xml, and a free-text permission note the user can record (asked / allowed / denied / unknown) – informational only, never blocks
- [ ] Credits/README text generated for the export (original mod, author, link, "machine translated with Lokingual, reviewed: x %")
- [ ] Warning on export when the selection contains content that may be illegal to distribute in some countries (e.g. sexual content involving animals; in Germany § 184a StGB) – the user decides
- [ ] Nothing is uploaded or sent by Lokingual; the user decides whom to send files to
- [ ] TM export/import (PO, TMX)

## Later

- **Text in graphics:** find textures/UI images that contain text (OCR over the game's/mods' image
  folders), translate the text, and let an image model redraw the image with the translated text
  (same style, font size and layout); review side by side before deploying. Notes: needs a per-game
  way to ship replaced images (RimWorld has no per-language textures – a translation mod overriding
  the texture path affects all languages); keep originals, show cost per image beforehand.
  Proof of concept (2026-12-02): the user's hub translated a screenshot in place with
  qwen-image-3-0-pro (text2img with a reference image, ~$0.18 per image, result OK). To do: hub
  image API endpoint, cost per image in estimates, try enable_thinking=false, prompt with the
  already translated strings so wording matches the rest of the translation.

- Engine plugins for games without mods: Ren'Py, RPG Maker MV/MZ, Godot 4 (built-in translations), Unity (done: ANToolkit games, I2 Localization, Unity's Localization package, SiNiSistar 2; open: XUnity.AutoTranslator text files), Unreal Engine (done: language tables, localization files and widget texts in paks; open: assets in IoStore containers)
- More game plugins (e.g. Kenshi)
- Mod manager integration
- Localized UI
