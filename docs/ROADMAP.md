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

- [x] Package layout, `pyproject`, MIT license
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

- [ ] Context per string (label, description, dialogue, rule) in the prompt
- [ ] Glossary per game and target language
- [ ] Gendered languages: strategy for rule-based text (e.g. German articles depending on the inserted word)
- [ ] QA checks: length ratio, untranslated lines, XML validity, report
- [ ] Multiple target languages

## M4 – Providers and cost

- [ ] Additional providers (Anthropic, OpenRouter) besides OpenAI-compatible
- [ ] Parallel requests, rate-limit handling
- [ ] Cost tracking per mod from real usage, price table per model

## M5 – Packaging and release

- [ ] GitHub Actions: tests on Linux and Windows
- [ ] AppImage (Linux) and .exe (Windows) via PyInstaller
- [ ] Settings in platform locations (`~/.config`, `%APPDATA%`)
- [ ] Encrypted file fallback for keys where no keyring exists (master password)

## M6 – Publishing

- [ ] Per mod: permission status (allowed / asked / denied / unknown), author, link
- [ ] Release package per plugin: ZIP, description (BBCode/Markdown), changelog, credits
- [ ] GitHub Releases: automated
- [ ] LoversLab / Nexus: no upload API → the tool prepares the package and text, the user uploads manually
- [ ] TM export/import (PO, TMX)

## Later

- Engine plugins for games without mods: Ren'Py, RPG Maker MV/MZ, Unity (I2 Localization, XUnity.AutoTranslator text files)
- More game plugins (e.g. Kenshi)
- Mod manager integration
- Localized UI
