"""Game-independent pieces of exporting translations: the ``.lokingual.json`` exchange file
(write + import), the credits text and a content warning heuristic.

Nothing here publishes or sends anything; files are only written where the caller says.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from typing import Iterable

from .memory import DONE, HUMAN, LEGACY, REVIEWED, TRANSLATED, TranslationMemory
from .units import ModInfo, TextUnit

FORMAT = "lokingual-translations"
VERSION = 1


# ------------------------------------------------------------------ entries
def done_entries(units: Iterable[TextUnit], memory: TranslationMemory) -> list[dict]:
    """Unique translated/reviewed strings of ``units`` (in unit order):
    ``[{source, translation, status, model}]``. Non-translatable units are skipped."""
    out, seen = [], set()
    for u in units:
        if not u.translatable or u.source in seen:
            continue
        seen.add(u.source)
        e = memory.get(u.source)
        if e and e.get("status") in DONE and e.get("dst"):
            out.append({"source": u.source, "translation": e["dst"], "status": e["status"],
                        "model": e.get("model") or ""})
    return out


def credit_stats(entries: list[dict]) -> tuple[list[str], float]:
    """(models used, sorted by use; "unknown" for entries without a recorded model,
    reviewed-by-hand entries are not a model) and the share of reviewed entries in percent."""
    models: Counter = Counter()
    reviewed = 0
    for e in entries:
        if e["status"] == REVIEWED:
            reviewed += 1
        m = e.get("model") or ""
        if m == HUMAN:
            continue
        models["unknown" if m in ("", LEGACY) else m] += 1
    pct = 100.0 * reviewed / len(entries) if entries else 0.0
    return [m for m, _ in models.most_common()], pct


def credits_text(mod: ModInfo, lang_name: str, entries: list[dict], date: str | None = None) -> str:
    """Content of CREDITS.txt for one exported package."""
    models, pct = credit_stats(entries)
    date = date or time.strftime("%Y-%m-%d")
    lines = [
        f"{lang_name} translation of \"{mod.name}\"",
        "",
        f"Original mod:  {mod.name}",
        f"Author:        {mod.author or 'unknown'}",
        f"Link:          {mod.url or 'unknown'}",
        f"Package id:    {mod.package_id or 'unknown'}",
        "",
        f"Machine translated with Lokingual (models: {', '.join(models) or 'none recorded'}), "
        f"reviewed by a human: {pct:.0f} %",
        f"Strings: {len(entries)}",
        f"Date: {date}",
        "",
        "All rights to the original texts remain with the original author.",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------- exchange file
def exchange_payload(game: str, lang: str, mod: ModInfo, entries: list[dict]) -> dict:
    return {"format": FORMAT, "version": VERSION, "game": game, "lang": lang,
            "package": {"id": mod.mod_id, "name": mod.name, "author": mod.author, "url": mod.url,
                        "package_id": mod.package_id},
            "exported": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "entries": [dict(e) for e in entries]}


def write_exchange_file(path: str, payload: dict) -> str:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return path


def read_exchange_file(path: str) -> dict:
    """The validated payload; ValueError if the file is not a Lokingual translation file."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"Cannot read {path}: {e}") from None
    except json.JSONDecodeError:
        raise ValueError(f"{path} is not valid JSON") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError(f"{path} is not a Lokingual translation file")
    if data.get("version") != VERSION:
        raise ValueError(f"{path}: unsupported version {data.get('version')!r} (supported: {VERSION})")
    if not isinstance(data.get("entries"), list):
        raise ValueError(f"{path}: 'entries' is missing")
    return data


def import_translations(memory: TranslationMemory, path: str) -> int:
    """Import a ``.lokingual.json`` file into ``memory`` (does not save; call memory.save()).

    Only fills strings that have no translation yet (open/failed/stale/refused): existing
    translations and human reviews are never replaced. Imported strings get the status
    "translated" (a review made elsewhere is a suggestion here, not a local review) and keep
    the model named in the file (provider "import"). Raises ValueError for a wrong file or a
    file for another language. Returns the number of imported strings."""
    data = read_exchange_file(path)
    if (data.get("lang") or "").lower() != memory.lang.lower():
        raise ValueError(f"The file is for language '{data.get('lang')}', the memory for '{memory.lang}'.")
    n = 0
    for e in data["entries"]:
        if not isinstance(e, dict):
            continue
        src, dst = e.get("source"), e.get("translation")
        if not isinstance(src, str) or not isinstance(dst, str) or not src.strip() or not dst.strip():
            continue
        if e.get("status") not in DONE or memory.status(src) in DONE:
            continue
        model = e.get("model") if isinstance(e.get("model"), str) and e.get("model") else LEGACY
        memory.set(src, dst, TRANSLATED, model, "import")
        n += 1
    return n


# ------------------------------------------------------------- content check
# generic words plus species that games (RimWorld first) commonly name; adjectives such as
# "bestial" are left out (they describe rage, not animals)
_ANIMAL = (r"(?:animals?|beasts?|creatures?|dogs?|bitch|horses?|mares?|stallions?|ponies|pony|donkeys?|"
           r"cows?|bulls?|pigs?|boars?|sows?|sheep|goats?|wolf|wolves|cats?|husk(?:y|ies)|labradors?|"
           r"warg|wargs|bears?|deer|elks?|alpacas?|camels?|dromedar(?:y|ies)|muffalos?|thrumbos?|"
           r"chickens?|monkeys?|apes?)")
# no "penetration" (armor penetration), "breed with" (husbandry) or "sexual maturity" (age)
_SEX = (r"(?:sex|sexual(?:ly|ity)?(?!\s+(?:matur|dimorph|reproduc))|intercourse|fuck\w*|rap(?:e|es|ed|ing)|orgasm\w*|lovin['g]?|"
        r"cum(?:s|ming|med)?)")
_DIRECT = re.compile(r"\b(?:bestiality|zoophil\w*|zoosex\w*)\b"
                     r"|\bsex\s+with\s+(?:an?\s+|the\s+|your\s+)?(?:animals?|beasts?)\b", re.I)
_PAIR = re.compile(rf"\b{_ANIMAL}\b.{{0,80}}\b{_SEX}\b|\b{_SEX}\b.{{0,80}}\b{_ANIMAL}\b", re.I | re.S)
_SEX_STRONG = re.compile(rf"\b{_SEX}\b", re.I)


def animal_sex_hits(name: str, sources: Iterable[str], limit: int = 3) -> list[str]:
    """Heuristic: up to ``limit`` reasons/examples suggesting sexual content involving animals
    (English source texts and the package name). Empty if nothing was found. False positives
    are possible; this only feeds a warning, never a decision."""
    hits: list[str] = []
    if re.search(r"bestiality|zoophil", name or "", re.I):
        hits.append(f"package name: {name}")
    for s in sources:
        if len(hits) >= limit:
            break
        if _DIRECT.search(s) or (_PAIR.search(s) and _sex_meant(s)):
            hits.append(s if len(s) <= 120 else s[:117] + "…")
    return hits


def _sex_meant(s: str) -> bool:
    """"sex" alone often means gender in games ("animal sex: male"): require another sexual
    term then."""
    terms = {m.group(0).lower() for m in _SEX_STRONG.finditer(s)}
    return bool(terms - {"sex"})
