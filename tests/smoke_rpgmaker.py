"""Read-only smoke script for the RPG Maker MV/MZ plugin.

Usage:
    .venv/bin/python tests/smoke_rpgmaker.py <game_path> [source_language]
    .venv/bin/python tests/smoke_rpgmaker.py --find <folder>
"""
from __future__ import annotations

import os
import sys
from collections import Counter

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from lokingual.plugins.rpgmaker import RpgMakerPlugin, source_languages  # noqa: E402


def _preview(text: str, limit: int = 90) -> str:
    flat = text.replace("\n", "\\n")
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _find(folder: str) -> int:
    plugin = RpgMakerPlugin()
    installs = plugin.find_installs(folder)
    if not installs:
        print(f"No RPG Maker games found below: {folder}", file=sys.stderr)
        return 1
    print(f"Found {len(installs)} game(s) below {folder}:")
    for inst in installs:
        print(f"  {inst.extra.get('title', '')}  |  {inst.version}  |  {inst.path}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "--find":
        if len(argv) < 3:
            print("Usage: python tests/smoke_rpgmaker.py --find <folder>", file=sys.stderr)
            return 2
        return _find(argv[2])
    if len(argv) < 2:
        print("Usage: python tests/smoke_rpgmaker.py <game_path> [source_language]", file=sys.stderr)
        print("       python tests/smoke_rpgmaker.py --find <folder>", file=sys.stderr)
        return 2
    game_path = argv[1]
    src_lang = argv[2] if len(argv) > 2 else ""
    settings = {"game_path": game_path}
    if src_lang:
        settings["source_language"] = src_lang

    plugin = RpgMakerPlugin()
    installs = plugin.detect(settings)
    if not installs:
        print(f"No RPG Maker installation detected at: {game_path}", file=sys.stderr)
        return 1

    inst = installs[0]
    langs = source_languages(inst)
    print(f"Detected: {plugin.name} ({inst.version})")
    print(f"Title:    {inst.extra.get('title', '')}")
    print(f"Root:     {inst.path}")
    print(f"Extra:    {inst.extra}")
    print(f"Source languages: {langs}")
    try:
        src_en = plugin.source_language(inst, settings)
    except ValueError as exc:
        src_en = f"<error: {exc}>"
    print(f"Source language (English name): {src_en}")
    print(f"Word wrap plugin: {plugin.word_wrap_info(inst) or '-'}")
    print()

    mods = plugin.list_mods(inst, settings)
    plugin.begin_scan(inst, settings)

    all_units = []
    by_kind_samples: dict[str, list] = {}

    for mod in mods:
        units = plugin.extract(inst, mod)
        all_units.extend(units)
        kind_total = Counter(u.kind for u in units)
        kind_trans = Counter(u.kind for u in units if u.translatable)
        trans_count = sum(1 for u in units if u.translatable)
        unique_sources = len({u.source for u in units})
        unique_trans_sources = len({u.source for u in units if u.translatable})
        print(f"Package [{mod.mod_id}] {mod.name}:")
        print(f"  Total units:        {len(units)}")
        print(f"  Translatable units: {trans_count}")
        print(f"  Unique sources:     {unique_sources} ({unique_trans_sources} translatable)")
        for kind, cnt in sorted(kind_total.items()):
            print(f"    kind={kind:12s} total={cnt:6d}  translatable={kind_trans[kind]:6d}")
        for u in units:
            bucket = by_kind_samples.setdefault(u.kind, [])
            if len(bucket) < 5:
                bucket.append(u)
        print()

    total_trans = sum(1 for u in all_units if u.translatable)
    total_unique = len({u.source for u in all_units})
    total_unique_trans = len({u.source for u in all_units if u.translatable})
    print(
        f"Overall: {len(all_units)} units, {total_trans} translatable, "
        f"{total_unique} unique sources ({total_unique_trans} translatable)"
    )
    print()

    for kind in sorted(by_kind_samples):
        print(f"First {len(by_kind_samples[kind])} units for kind='{kind}':")
        for u in by_kind_samples[kind]:
            flag = "T" if u.translatable else "-"
            slang = u.extra.get("source_lang", "")
            print(f"  [{flag}] ({slang}) {u.key}: {_preview(u.source)}")
            if u.prefix:
                print(f"        prefix={_preview(u.prefix)}")
            ctx = u.extra.get("context")
            if ctx:
                print(f"        context={_preview(ctx)}")
        print()

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
