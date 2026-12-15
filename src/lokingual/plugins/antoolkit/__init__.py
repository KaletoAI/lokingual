"""ANToolkit plugin: Unity games built on Anduo Games' ANToolkit (e.g. Third Crisis).

These games load translations from ``<Game>_Data/StreamingAssets/Languages``. Next to the
translations they ship (``translated_<code>_translation.json``) the game also loads every
``customtranslated_<name>.json`` and offers it in Settings → Game → Language as "Custom <name>".

A shipped translation file lists every text of the game together with its English original
(``originalText``), so it serves as the template: the scan reads the originals from it, and the
build writes a copy with Lokingual's translations in place of the shipped ones. Texts without a
translation get their English original – the game shows an empty text (or fails) when an entry is
missing or empty.

The file is called ``customtranslated_Custom.json`` on purpose: parts of the game's interface
convert the language name to the game's ``Language`` enum on every frame, and only ``Custom`` is
a member of it. Any other name throws an exception per frame and component.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time

from ...core.fsutil import atomic_write_bytes, atomic_write_text, long_path
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit, is_translatable as _core_is_translatable
from ..base import BuildResult, GameInstall, GamePlugin, free_path, inside
from ..renpy import isolate
from . import barkfix, historyfix, itemfix, menuname, unityassets

__all__ = [
    "ANToolkitPlugin",
    "FIXED_OUTPUT_NAME",
    "LANGUAGES",
    "LANGUAGE_NAMES",
    "OUTPUT_NAME",
    "decode",
    "encode",
    "is_translatable",
]

LANGUAGES_DIR = ("StreamingAssets", "Languages")
OUTPUT_NAME = "customtranslated_Custom.json"
FIXED_OUTPUT_NAME = "es_translation.tjson"
MODE_CUSTOM, MODE_FIXED = "custom", "fixed"
MENU_NAME = "Custom Custom"                  # how the game lists OUTPUT_NAME ("Custom " + name)
MARKER = "Lokingual"                         # top-level key of our file (the game ignores unknown keys)
MAX_TEMPLATE_BYTES = 256 * 1024 * 1024
TYPES_MEMORY_LIMIT = 6 * 1024 ** 3           # TypeTreeGenerator's native code reserves ~2.3 GB address space
_TEMPLATE_RE = re.compile(r"translated_([A-Za-z0-9_-]+)_translation\.json")
_CODE_MARKER_UTF16 = "customtranslated_".encode("utf-16-le")
_CODE_MARKER_UTF8 = b"customtranslated_"
_FIXED_MARKER_UTF16 = FIXED_OUTPUT_NAME.encode("utf-16-le")
_SAFE_CODE_RE = re.compile(r"[A-Za-z0-9_-]+")
_SCAN_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "MonoBleedingEdge"})
_CORE_FIXED_TREES = ("Asuna.Dialogues.Dialogue", "ANToolkit.Localization.UILocalization")

# Lokingual language code -> English name (the game itself knows only "Custom"). Latin script only:
# the game switches to its Cyrillic/CJK fonts only for its own Russian/Chinese/Japanese, never for
# a custom language.
LANGUAGES: dict[str, str] = {
    "de": "German",
    "en": "English",
    "fr": "French",
    "es": "Spanish",
    "it": "Italian",
    "pl": "Polish",
    "pt-br": "Brazilian Portuguese",
    "nl": "Dutch",
    "cs": "Czech",
    "tr": "Turkish",
    "sv": "Swedish",
}

LANGUAGE_NAMES: dict[str, str] = {
    "de": "Deutsch",
    "en": "English",
    "fr": "Français",
    "es": "Español",
    "it": "Italiano",
    "pl": "Polski",
    "pt-br": "Português (Brasil)",
    "nl": "Nederlands",
    "cs": "Čeština",
    "tr": "Türkçe",
    "sv": "Svenska",
}

# ------------------------------------------------------------------ text codes
# The dialogue parser replaces ``#Name#`` (dialogue variables, ``#SaveKey_x#``, ``#Syn_Word#``,
# ``#Syn_Word<nocap>#``). They become ``{#Name}`` placeholders, which the core protects.
_CODE = r"[A-Za-z_][A-Za-z0-9_]*(?:=[^#{}<>\r\n]*)?(?:<[A-Za-z]+>)?"   # Name, SaveKey_k=v, Syn_X<nocap>
_VAR_RE = re.compile(r"#(" + _CODE + r")#")
_TOKEN_RE = re.compile(r"\{#(" + _CODE + r")\}")
_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:=[^<>]*)?>")      # rich-text tags, not "<:: text ::>"


def _encodable(original: str) -> bool:
    return bool(original) and "#" in original and "{#" not in original


def encode(text: str) -> str:
    """``#Name#`` -> ``{#Name}``. A text that already contains ``{#`` stays as it is."""
    if not _encodable(text):
        return text
    return _VAR_RE.sub(lambda m: "{#" + m.group(1) + "}", text)


def decode(text: str, original: str) -> str:
    """Inverse of :func:`encode` for ``text`` (the encoded original or its translation);
    ``original`` is the game's text, so ``decode(encode(s), s) == s`` for every string."""
    if not text or "{#" not in text or not _encodable(original):
        return text
    return _TOKEN_RE.sub(lambda m: "#" + m.group(1) + "#", text)


def is_translatable(source: str) -> bool:
    """Natural language left after removing rich-text tags and ``{#…}`` codes."""
    if not source:
        return False
    rest = _TAG_RE.sub(" ", _TOKEN_RE.sub(" ", source))
    return _core_is_translatable(rest)


# ------------------------------------------------------------------ the template
# section -> (id field, [(source field, translation field)], kind)
_RECORDS = {
    "Missions": ("Id", [("Name", "TranslatedName"), ("Description", "TranslatedDescription")], "mission"),
    "JournalEntries": ("Id", [("Name", "TranslatedName"), ("Contents", "TranslatedContents")], "journal"),
    "Items": ("Id", [("Name", "TranslatedName"), ("Description", "TranslatedDescription")], "item"),
    "SceneNames": ("Id", [("Name", "TranslatedName")], "scene"),
    "Abilities": ("Id", [("Name", "TranslatedName"), ("Tooltip", "TranslatedToolTip")], "ability"),
}
_TASKS = ("Tasks", "Id", "DisplayName", "TranslatedDisplayName")
_SECTIONS = ("Dialogues", "UILocalizations", "LocalizedStrings", *_RECORDS)

MOD_DIALOGUE, MOD_INTERFACE, MOD_CONTENT = "dialogue", "interface", "content"


def _str(v) -> str:
    return v if isinstance(v, str) else ""


def _list(v) -> list:
    return v if isinstance(v, list) else []


def _dicts(v) -> list[dict]:
    return [x for x in _list(v) if isinstance(x, dict)]


def _data_dirs(root: str) -> list[str]:
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [os.path.join(root, n) for n in names
            if n.endswith("_Data") and os.path.isdir(os.path.join(root, n))]


def _languages_dir(data_dir: str) -> str:
    return os.path.join(data_dir, *LANGUAGES_DIR)


def _templates(lang_dir: str) -> list[str]:
    """Shipped translation files, sorted by name (``translated_es_…`` before ``translated_ja_…``)."""
    try:
        names = sorted(os.listdir(lang_dir))
    except OSError:
        return []
    out = []
    for n in names:
        p = os.path.join(lang_dir, n)
        if _TEMPLATE_RE.fullmatch(n) and os.path.isfile(p) and not os.path.islink(p):
            out.append(p)
    return out


def _dll_markers(data_dir: str) -> tuple[bool, bool]:
    """(knows ``customtranslated_*.json``, knows ``es_translation.tjson``) from at most one DLL read."""
    custom = fixed = False
    dll = os.path.join(data_dir, "Managed", "Assembly-CSharp.dll")
    try:
        if os.path.getsize(long_path(dll)) <= 512 * 1024 * 1024:
            with open(long_path(dll), "rb") as f:
                raw = f.read()
            custom = _CODE_MARKER_UTF16 in raw
            fixed = _FIXED_MARKER_UTF16 in raw
    except OSError:
        pass
    if not custom:
        meta = os.path.join(data_dir, "il2cpp_data", "Metadata", "global-metadata.dat")
        try:
            if os.path.getsize(long_path(meta)) <= 512 * 1024 * 1024:
                with open(long_path(meta), "rb") as f:
                    custom = _CODE_MARKER_UTF8 in f.read()
        except OSError:
            pass
    return custom, fixed


def _find(root: str) -> tuple[str, str, str] | None:
    """(data folder, languages folder, mode) of the ANToolkit game in ``root``."""
    for data_dir in _data_dirs(root):
        lang_dir = _languages_dir(data_dir)
        has_templates = bool(_templates(lang_dir))
        has_streaming = os.path.isdir(long_path(os.path.join(data_dir, "StreamingAssets")))
        if not has_templates and not has_streaming:
            continue
        custom, fixed = _dll_markers(data_dir)
        if has_templates and custom:
            return data_dir, lang_dir, MODE_CUSTOM
        if has_streaming and fixed:
            return data_dir, lang_dir, MODE_FIXED
    return None


def _isolated_task(task: str, *args):
    """Runs in the reader process (``renpy/isolate.py``)."""
    if task == "types":
        return unityassets.type_trees(args[0])
    if task == "texts":
        return unityassets.read_texts(args[0], *args[1:])
    raise ValueError(f"unknown task {task!r}")


def _read_json(path: str):
    if os.path.getsize(path) > MAX_TEMPLATE_BYTES:
        raise ValueError(f"{path} is larger than {MAX_TEMPLATE_BYTES // (1024 * 1024)} MB")
    with open(long_path(path), encoding="utf-8-sig") as f:
        return json.load(f)


def _load_template(lang_dir: str) -> tuple[dict, str]:
    """The first shipped translation file that parses: (data, path)."""
    errors = []
    for p in _templates(lang_dir):
        try:
            data = _read_json(p)
        except (OSError, ValueError, RecursionError) as e:
            errors.append(f"{os.path.basename(p)}: {e}")
            continue
        if isinstance(data, dict) and isinstance(data.get("Dialogues"), list):
            return data, p
        errors.append(f"{os.path.basename(p)}: not a translation file")
    detail = ("; ".join(errors[:3])) if errors else "no translated_*_translation.json"
    raise ValueError(f"No usable translation file in {lang_dir} ({detail}).")


def _is_ours(path: str) -> bool:
    try:
        data = _read_json(path)
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(data, dict) and isinstance(data.get(MARKER), dict)


def _check_fixed_output_slot(lang_dir: str) -> None:
    out = os.path.join(lang_dir, FIXED_OUTPUT_NAME)
    if os.path.exists(long_path(out)) and not _is_ours(out):
        raise ValueError(f"{out} exists and was not written by Lokingual – not overwriting it.")


def _plain(text: str, limit: int = 160) -> str:
    t = " ".join(_TAG_RE.sub("", text).split())
    return t if len(t) <= limit else t[:limit - 1] + "…"


# ------------------------------------------------------------------ units
def _unit(mod: str, kind: str, key: str, raw: str, context: str, extra: dict | None = None) -> TextUnit:
    src = encode(raw)
    return TextUnit(mod, kind, key, src, context=context, extra=dict(extra or {}),
                    translatable=is_translatable(src))


def _ambiguous_choices(line: dict) -> set[str]:
    """Choice ids of a line that several choices with different texts share. The game looks a
    translation up by id and takes the first match; for these the build writes an empty text, so
    each choice shows its own English text."""
    texts: dict[str, set[str]] = {}
    for ch in _dicts(line.get("Choices")):
        texts.setdefault(_str(ch.get("choiceId")), set()).add(_str(ch.get("originalText")))
    return {cid for cid, t in texts.items() if len(t) > 1}


_RUNTIME_PLACEHOLDER_RE = re.compile(r"\s*(?:Lorem ipsum\b|CharacterName\s*$|New Text\s*$)", re.I)


_KNOWN_UI_FILE = os.path.join(os.path.dirname(__file__), "known_ui.json")
_known_ui_cache: tuple[frozenset[str], frozenset[str]] | None = None
FIT_MAX_CHARS = 25                           # interface texts up to this length are shrunk to fit
FIT_MIN_PERCENT = 70


def _known_ui() -> tuple[frozenset[str], frozenset[str]]:
    """(ids of texts the game fills in at runtime, ids of TextMeshPro elements), read from the
    games' assets once and shipped with the plugin (known_ui.json; ids are random UUIDs, so they
    only ever match the game they were read from)."""
    global _known_ui_cache
    if _known_ui_cache is None:
        try:
            with open(_KNOWN_UI_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            _known_ui_cache = (frozenset(raw.get("runtime") or ()), frozenset(raw.get("textmeshpro") or ()))
        except (OSError, ValueError):
            _known_ui_cache = (frozenset(), frozenset())
    return _known_ui_cache


def fit_label(source: str, translation: str) -> str:
    """A translation of a short TextMeshPro label that is longer than the original gets a smaller
    font (``<size=NN%>``), so it fits the space the original was laid out for."""
    if "<size" in translation or "\n" in source.strip() or "\n" in translation.strip():
        return translation
    n_src = len(_TAG_RE.sub("", source).strip())
    n_dst = len(_TAG_RE.sub("", translation).strip())
    if not n_src or n_src > FIT_MAX_CHARS or n_dst <= n_src:
        return translation
    percent = max(FIT_MIN_PERCENT, (100 * n_src) // n_dst)
    return f"<size={percent}%>{translation}"


def _shared_record_ids(section: str, records) -> set[str]:
    """Record ids that the game's file gives to several different records (Third Crisis: 19 outfits
    share one item id). The game keeps the last of them, so every one of those items would show the
    same name. Such records are left out of the file: for a missing record the game looks the id up
    safely and shows the record's own English texts."""
    id_field, fields, _kind = _RECORDS[section]
    seen: dict[str, set[str]] = {}
    for x in _dicts(records):
        rid = _str(x.get(id_field))
        src = [_str(x.get(f)) for f, _dst in fields]
        if section == "Missions":
            src += [(_str(t.get(_TASKS[1])), _str(t.get(_TASKS[2]))) for t in _dicts(x.get(_TASKS[0]))]
        seen.setdefault(rid, set()).add(json.dumps(src))
    return {rid for rid, v in seen.items() if len(v) > 1}


def _skipped_ui_guids(data: dict) -> set[str]:
    """Interface entries the build leaves out of the file.

    The game sets the text of every element with an interface id from the file whenever the
    element appears. Some ids belong to texts the game fills in at runtime (the dialogue text box
    holds "Lorem ipsum", name tags "CharacterName"), and some ids are shared by elements with
    different texts (the Auto and History buttons). Writing them would replace the dialogue line or
    label each time (the item menu showed "Use" on every entry). For a missing id the game keeps the
    element's own text and only logs an error: Unity catches it in OnEnable, so the code that showed
    the element goes on (checked in the game's log). Only while the language is switched in the
    options does such an error stop the switch for the elements after it - so only these ids are left
    out (values without words keep their original, as in the game's own translations), and the game
    should be restarted after choosing the language.

    Writing every id instead was tried: it does not prevent the game's own hang after some dialogue
    choices (DialogueHistory reads choice.Owner.Parent, which is null for choices the game builds at
    runtime, whenever a translation is active), and it brings the wrong labels back."""
    texts: dict[str, set[str]] = {}
    for x in _dicts(data.get("UILocalizations")):
        texts.setdefault(_str(x.get("guid")), set()).add(_str(x.get("originalText")))
    runtime, _tmp = _known_ui()
    return {g for g, t in texts.items()
            if g and (g in runtime or len(t) > 1 or any(_RUNTIME_PLACEHOLDER_RE.match(v) for v in t))}


def units_from_template(data: dict) -> dict[str, list[TextUnit]]:
    """All texts of a translation file, grouped into the three packages."""
    found: dict[str, dict[tuple[str, str], TextUnit]] = {MOD_DIALOGUE: {}, MOD_INTERFACE: {}, MOD_CONTENT: {}}

    def add(mod: str, u: TextUnit) -> None:
        # The game fills dictionaries in file order, so of several entries with one id the last one counts.
        k = (u.kind, u.key)
        if u.source:
            found[mod][k] = u                   # keeps the position of the first entry
        else:
            found[mod].pop(k, None)

    for dlg in _dicts(data.get("Dialogues")):
        guid = _str(dlg.get("guid"))
        if not guid:
            continue
        name = _str(dlg.get("name"))
        prev = ""
        for line in _dicts(dlg.get("Lines")):
            lid = _str(line.get("LineId"))
            text = _str(line.get("originalText"))
            if not lid:
                continue
            extra = {"dialogue": name}
            if prev:
                extra["context"] = prev
            add(MOD_DIALOGUE, _unit(MOD_DIALOGUE, "line", f"{guid}/{lid}", text, "dialogue", extra))
            ambiguous = _ambiguous_choices(line)
            for ch in _dicts(line.get("Choices")):
                cid = _str(ch.get("choiceId"))
                ctext = _str(ch.get("originalText"))
                if cid in ambiguous:
                    continue
                cextra = {"dialogue": name}
                if text.strip():
                    cextra["context"] = _plain(text)
                add(MOD_DIALOGUE, _unit(MOD_DIALOGUE, "choice", f"{guid}/{lid}/{cid}", ctext, "choice", cextra))
            if text.strip():
                prev = _plain(text)

    skipped_ui = _skipped_ui_guids(data)
    for x in _dicts(data.get("UILocalizations")):
        guid = _str(x.get("guid"))
        if guid and guid not in skipped_ui:
            add(MOD_INTERFACE, _unit(MOD_INTERFACE, "ui", guid, _str(x.get("originalText")), "interface"))
    for x in _dicts(data.get("LocalizedStrings")):
        ident = _str(x.get("Identifier"))
        if ident and x.get(unityassets.BARK_KEY):
            add(MOD_DIALOGUE, _unit(MOD_DIALOGUE, "bark", ident, _str(x.get("originalText")), "speech bubble"))
        elif ident:
            add(MOD_INTERFACE, _unit(MOD_INTERFACE, "string", ident, _str(x.get("originalText")), "interface",
                                     {"id": ident}))

    for section, (id_field, fields, kind) in _RECORDS.items():
        shared = _shared_record_ids(section, data.get(section))
        for x in _dicts(data.get(section)):
            rid = _str(x.get(id_field))
            if not rid or rid in shared:
                continue
            name = _str(x.get("Name"))
            for src_field, _dst in fields:
                extra = {"id": rid}
                if src_field != "Name" and name.strip():
                    extra["context"] = _plain(name)
                ctx = f"{kind} {src_field.lower()}"
                add(MOD_CONTENT, _unit(MOD_CONTENT, f"{kind}.{src_field}", rid, _str(x.get(src_field)), ctx, extra))
            if section == "Missions":
                _key, tid_field, tsrc, _tdst = _TASKS
                for t in _dicts(x.get(_key)):
                    tid = _str(t.get(tid_field))
                    if tid:
                        extra = {"id": tid}
                        if name.strip():
                            extra["context"] = _plain(name)
                        add(MOD_CONTENT, _unit(MOD_CONTENT, "mission.Task", f"{rid}/{tid}", _str(t.get(tsrc)),
                                               "mission task", extra))
    return {mod: list(units.values()) for mod, units in found.items()}


def translate_template(data: dict, lookup,
                       textmeshpro: set[str] | frozenset[str] | None = None) -> tuple[dict, int]:
    """A copy of ``data`` with every translation field set to ``lookup(raw original)`` or, when that
    returns None, to the original. Returns (new data, number of translated texts)."""
    count = 0

    def tr(raw: str) -> str:
        nonlocal count
        if not raw:
            return raw
        dst = lookup(raw)
        if not dst:                               # the game shows an empty text as it is
            return raw
        count += 1
        return dst

    out = json.loads(json.dumps(data))           # deep copy, plain JSON types only
    for dlg in _dicts(out.get("Dialogues")):
        if not isinstance(dlg.get("Lines"), list):
            dlg["Lines"] = []
        for line in _dicts(dlg.get("Lines")):
            line["text"] = tr(_str(line.get("originalText")))
            if not isinstance(line.get("Choices"), list):
                line["Choices"] = []
            ambiguous = _ambiguous_choices(line)
            for ch in _dicts(line.get("Choices")):
                cid = _str(ch.get("choiceId"))
                ch["text"] = "" if cid in ambiguous else tr(_str(ch.get("originalText")))
    skipped_ui = _skipped_ui_guids(out)
    if isinstance(out.get("UILocalizations"), list):
        out["UILocalizations"] = [x for x in out["UILocalizations"]
                                  if not (isinstance(x, dict) and _str(x.get("guid")) in skipped_ui)]
    if textmeshpro is None:
        _runtime, textmeshpro = _known_ui()
    for x in _dicts(out.get("UILocalizations")):
        src = _str(x.get("originalText"))
        x["text"] = tr(src)
        if x["text"] != src and _str(x.get("guid")) in textmeshpro:
            x["text"] = fit_label(src, x["text"])
    for x in _dicts(out.get("LocalizedStrings")):
        x["text"] = tr(_str(x.get("originalText")))
        x.pop(unityassets.BARK_KEY, None)
    for section, (id_field, fields, _kind) in _RECORDS.items():
        shared = _shared_record_ids(section, out.get(section))
        if shared and isinstance(out.get(section), list):
            out[section] = [x for x in out[section] if not (isinstance(x, dict) and _str(x.get(id_field)) in shared)]
        for x in _dicts(out.get(section)):
            for src_field, dst_field in fields:
                x[dst_field] = tr(_str(x.get(src_field)))
            if section == "Missions":
                key, _tid, tsrc, tdst = _TASKS
                if not isinstance(x.get(key), list):
                    x[key] = []
                for t in _dicts(x.get(key)):
                    t[tdst] = tr(_str(t.get(tsrc)))
    for section in _SECTIONS:                     # the game iterates every list: never leave one out
        if not isinstance(out.get(section), list):
            out[section] = []
    return out, count


HISTORY_FIX_BACKUP = "Assembly-CSharp.dll.lokingual_original"


ITEM_FIX_FAILED = ("Some item names and speech bubbles stay English: the fixes in Assembly-CSharp.dll "
                   "were not applied")


STALE_BACKUP_NOTE = (f" {HISTORY_FIX_BACKUP} is from an earlier build of the game: do not copy it back over "
                     "this one.")
DLL_UNREADABLE = ("Assembly-CSharp.dll could not be read, so the game's code was not changed. Close the game "
                  "and build again.")


def _read_dll(dll: str) -> bytes | None:
    try:
        with open(long_path(dll), "rb") as f:
            return f.read()
    except OSError:
        return None


def _pristine(main_state: str, *extra_states: str) -> bool:
    """Whether the DLL read before this build is the game's own (and so belongs in the backup).
    The main fix (history or menu) decides; only when it does not know the code do the extra fixes
    (item texts, barks): one of them patched the original and none found an earlier patch."""
    if main_state == "patched":
        return True
    if main_state == "unknown":
        return "patched" in extra_states and not any(s in ("already", "updated") for s in extra_states)
    return False


def _stale_backup(main_state: str, extra_states: tuple[str, ...], has_backup: bool) -> bool:
    """A backup that no fix of this DLL can account for: from a build of the game before an update."""
    return (has_backup and main_state == "unknown"
            and not any(s in ("patched", "updated", "already") for s in extra_states))


def _write_dll(dll: str, backup: str, current: bytes, final: bytes, pristine: bool) -> None:
    """Write the patched DLL, and the backup first when ``current`` is the game's own. A backup
    written here is removed again when the DLL cannot be written. Raises OSError."""
    had_backup = os.path.isfile(long_path(backup))
    mode = os.stat(long_path(dll)).st_mode
    if pristine:
        atomic_write_bytes(backup, current)
    try:
        atomic_write_bytes(dll, final)
    except OSError:
        if pristine and not had_backup:
            try:
                os.unlink(long_path(backup))
            except OSError:
                pass
        raise
    try:
        os.chmod(long_path(dll), stat.S_IMODE(mode))
    except OSError:
        pass


def _apply_history_fix(data_dir: str, root: str) -> list[str]:
    """Patch the game's dialogue history so that choices made at runtime do not hang a translated
    game (see historyfix), and the item texts the game reads untranslated (see itemfix). The
    unpatched DLL is kept next to it as HISTORY_FIX_BACKUP. Never fails the build: problems come
    back as warnings."""
    managed = os.path.join(data_dir, "Managed")
    dll = os.path.join(managed, "Assembly-CSharp.dll")
    backup = os.path.join(managed, HISTORY_FIX_BACKUP)
    if not os.path.isfile(dll):
        return []                                  # IL2CPP build: no managed code to patch
    failed = "The fix for dialogues that stop at some choices while a translation is active was not applied"
    state = "unknown"
    warnings: list[str] = []
    try:
        if (not inside(dll, root) or os.path.islink(dll) or os.path.islink(managed)
                or os.path.islink(backup)):
            return [f"{failed}: {managed} is a link."]
        original = _read_dll(dll)
        if original is None:
            return [DLL_UNREADABLE]
        patched, state = historyfix.patch(original)
        final, item_state = itemfix.patch(patched)  # best effort: no warning when it does not fit
        if state == "unknown":
            warning = f"{failed}: this game's code differs from the version the fix was made for."
            if _stale_backup(state, (item_state,), os.path.isfile(backup)):
                warning += STALE_BACKUP_NOTE
            warnings.append(warning)
        if final != original:
            _write_dll(dll, backup, original, final, _pristine(state, item_state))
    except OSError as e:                           # Windows: the running game holds the DLL
        which = failed if state == "patched" else ITEM_FIX_FAILED
        return warnings + [f"{which} ({e}). Close the game and build again."]
    return warnings


def _apply_menu_name(data_dir: str, root: str, new_name: str) -> tuple[str, list[str], bool]:
    """Rename the Spanish language entry in ``Managed/Assembly-CSharp.dll`` to ``new_name`` and
    apply the item text and bark fixes (see itemfix, barkfix). Writes ``HISTORY_FIX_BACKUP`` only when patching the
    unmodified original. Returns ``(menu state, warnings, wrote the DLL)``; never fails the build."""
    managed = os.path.join(data_dir, "Managed")
    dll = os.path.join(managed, "Assembly-CSharp.dll")
    backup = os.path.join(managed, HISTORY_FIX_BACKUP)
    if not os.path.isfile(long_path(dll)):
        return "missing", [], False
    failed = f"The language name in the game's menu could not be changed to '{new_name}'"
    state = "unknown"
    warnings: list[str] = []
    try:
        if (not inside(dll, root) or not inside(backup, root)
                or os.path.islink(dll) or os.path.islink(managed) or os.path.islink(backup)):
            return "failed", [f"{failed}: {managed} is a link."], False
        current = _read_dll(dll)
        if current is None:
            return "failed", [DLL_UNREADABLE], False
        patched, state = menuname.patch(current, new_name)
        final, item_state = itemfix.patch(patched)  # best effort: no warning when they do not fit
        final, bark_state = barkfix.patch(final)
        extra = (item_state, bark_state)
        if state == "unknown":
            warning = f"{failed}: this game's code differs from the expected Spanish menu entry."
            if _stale_backup(state, extra, os.path.isfile(long_path(backup))):
                warning += STALE_BACKUP_NOTE
            warnings.append(warning)
        if bark_state == "unknown":
            warnings.append("Speech bubbles (barks) stay English: this game's code differs from the version "
                            "the bark fix was made for.")
        if final == current:
            return state, warnings, False
        _write_dll(dll, backup, current, final, _pristine(state, *extra))
        return state, warnings, True
    except OSError as e:                           # Windows: the running game holds the DLL
        if state in ("patched", "renamed"):
            return "failed", warnings + [f"{failed} ({e}). Close the game and build again."], False
        return state, warnings + [f"{ITEM_FIX_FAILED} ({e}). Close the game and build again."], False


# ------------------------------------------------------------------ plugin
class ANToolkitPlugin(GamePlugin):
    id = "antoolkit"
    name = "ANToolkit (Unity)"
    languages = LANGUAGES
    multi_instance = True

    def __init__(self) -> None:
        self._cache: dict[str, tuple[tuple, dict, str, frozenset[str] | None]] = {}
        self._errors: dict[str, dict[str, int]] = {}

    # ------------------------------------------------------------- template cache
    @staticmethod
    def _signature(lang_dir: str) -> tuple:
        sig = []
        for p in _templates(lang_dir):
            try:
                st = os.stat(p)
                sig.append((os.path.basename(p), st.st_size, st.st_mtime_ns))
            except OSError:
                continue
        return tuple(sig)

    @staticmethod
    def _fixed_signature(data_dir: str) -> tuple:
        paths = [os.path.join(data_dir, "Managed", "Assembly-CSharp.dll"), *unityassets.asset_files(data_dir)]
        sig = []
        for p in paths:
            try:
                st = os.stat(long_path(p))
                sig.append((os.path.relpath(p, data_dir), st.st_size, st.st_mtime_ns))
            except OSError:
                continue
        return tuple(sig)

    def _load_cached(self, install: GameInstall) -> tuple[dict, str, frozenset[str] | None]:
        found = _find(install.path)
        if found is None:
            raise ValueError(f"No ANToolkit game with translation files in {install.path}")
        data_dir, lang_dir, mode = found
        if mode == MODE_FIXED:
            _check_fixed_output_slot(lang_dir)
            sig = self._fixed_signature(data_dir)
            hit = self._cache.get(data_dir)
            if hit and hit[0] == sig:
                return hit[1], hit[2], hit[3]
            types_info = isolate.run("types", data_dir, module=__name__, memory_limit=TYPES_MEMORY_LIMIT,
                                     what="the game's code")
            raw_trees = (types_info.get("trees")
                         if isinstance(types_info, dict) and isinstance(types_info.get("trees"), dict)
                         else types_info)
            missing = [c for c in _CORE_FIXED_TREES if not isinstance(raw_trees, dict) or not raw_trees.get(c)]
            if missing:
                raise ValueError(f"Could not generate type trees for core game classes: {', '.join(missing)}.")
            texts = isolate.run("texts", data_dir, types_info, module=__name__, what="the game's assets")
            if not isinstance(texts, dict):
                raise ValueError("The asset reader returned an unexpected answer.")
            raw_errors = texts.get("errors") if isinstance(texts.get("errors"), dict) else {}
            errors = {str(k): int(v) for k, v in raw_errors.items()
                      if isinstance(v, int) and not isinstance(v, bool) and v > 0}
            for core_cls, section in (("Dialogue", "dialogues"), ("UILocalization", "ui")):
                cls_errs = [k for k in errors if k == core_cls or k.startswith(core_cls + ":")]
                if cls_errs and not texts.get(section):
                    raise ValueError(
                        f"Could not read any {core_cls} objects from the game's assets ({cls_errs[0]}). "
                        "A game update may have changed its data layout."
                    )
            data, tmp_guids = unityassets.template_from_texts(texts)
            tmp_frozen = frozenset(tmp_guids)
            path = "unity-assets"
            self._errors[data_dir] = errors
            self._cache[data_dir] = (sig, data, path, tmp_frozen)
            return data, path, tmp_frozen
        sig = self._signature(lang_dir)
        hit = self._cache.get(lang_dir)
        if hit and hit[0] == sig:
            return hit[1], hit[2], hit[3]
        data, path = _load_template(lang_dir)
        self._cache[lang_dir] = (sig, data, path, None)
        return data, path, None

    def _template(self, install: GameInstall) -> tuple[dict, str]:
        data, path, _tmp = self._load_cached(install)
        return data, path

    # ------------------------------------------------------------- detect
    def detect(self, settings: dict) -> list[GameInstall]:
        raw = settings.get("game_path") if isinstance(settings, dict) else ""
        inst = self.probe(raw) if isinstance(raw, str) else None
        return [inst] if inst is not None else []

    def probe(self, path: str) -> GameInstall | None:
        if not isinstance(path, str) or not path.strip():
            return None
        try:
            base = os.path.realpath(os.path.expanduser(path.strip()))
            if not os.path.isdir(base):
                return None
            root = base
            if base.endswith("_Data") and _find(base) is None:     # the user picked <Game>_Data itself
                root = os.path.dirname(base)
            found = _find(root)
        except (OSError, ValueError):
            return None
        if found is None:
            return None
        title = os.path.basename(found[0])[:-len("_Data")] or os.path.basename(root)
        return GameInstall(self.id, root, "", {"title": title})

    def find_installs(self, folder: str, max_depth: int = 3) -> list[GameInstall]:
        if not isinstance(folder, str) or not folder.strip():
            return []
        start = os.path.realpath(os.path.expanduser(folder.strip()))
        if not os.path.isdir(start):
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
                entries = sorted(os.scandir(path), key=lambda e: e.name)
            except OSError:
                return
            for e in entries:
                if e.name.startswith(".") or e.name in _SCAN_SKIP_DIRS or e.name.endswith("_Data"):
                    continue
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                walk(e.path, depth + 1)

        walk(start, 0)
        return sorted(found.values(), key=lambda i: (str(i.extra.get("title", "")).casefold(), i.path))

    def source_language(self, install: GameInstall, settings: dict | None) -> str:
        return "English"

    # ------------------------------------------------------------- scan
    def _title(self, install: GameInstall) -> str:
        return str(install.extra.get("title") or "") or os.path.basename(install.path) or self.name

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        data, _path = self._template(install)
        units = units_from_template(data)
        title = self._title(install)
        names = {MOD_DIALOGUE: "Dialogue", MOD_INTERFACE: "Interface",
                 MOD_CONTENT: "Missions, items, journal and abilities"}
        return [ModInfo(mid, f"{title} – {label}", install.path) for mid, label in names.items() if units[mid]]

    def extract(self, install: GameInstall, mod: ModInfo) -> list[TextUnit]:
        data, _path = self._template(install)
        return units_from_template(data).get(mod.mod_id, [])

    # ------------------------------------------------------------- build
    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str = "") -> BuildResult:
        if not isinstance(lang, str) or not _SAFE_CODE_RE.fullmatch(lang):
            raise ValueError(f"Invalid language code: {lang!r}")
        if lang not in self.languages:
            raise ValueError(f"{self.name} has no language {lang!r}")
        found = _find(install.path)
        if found is None:
            raise ValueError(f"No ANToolkit game with translation files in {install.path}")
        data_dir, lang_dir, mode = found
        data, template_path, textmeshpro = self._load_cached(install)

        # Only texts of the packages that were scanned (and selected) get a translation.
        wanted: dict[str, str] = {}                 # encoded source -> package id
        for mid, mod_units in units.items():
            for u in mod_units:
                if u.translatable:
                    wanted.setdefault(u.source, mid)
        cache: dict[str, str | None] = {}           # raw original -> translation (decoded)

        def lookup(raw: str) -> str | None:
            if raw not in cache:
                src = encode(raw)
                dst = memory.translation(src) if src in wanted else None
                cache[raw] = decode(dst, raw) if dst is not None else None
            return cache[raw]

        out_data, _entries = translate_template(data, lookup, textmeshpro=textmeshpro)
        counts: dict[str, int] = {}                 # package -> translated texts (each distinct text once)
        for raw, dst in cache.items():
            if dst is not None:
                mid = wanted[encode(raw)]
                counts[mid] = counts.get(mid, 0) + 1
        total = sum(counts.values())
        out_data[MARKER] = {"language": lang, "template": os.path.basename(template_path),
                            "built": time.strftime("%Y-%m-%d %H:%M:%S")}

        output_name = FIXED_OUTPUT_NAME if mode == MODE_FIXED else OUTPUT_NAME
        out = os.path.join(lang_dir, output_name)
        if mode == MODE_FIXED:
            streaming = os.path.dirname(lang_dir)
            if (not inside(lang_dir, install.path) or not inside(out, install.path)
                    or os.path.islink(streaming) or os.path.islink(lang_dir) or os.path.islink(out)):
                raise ValueError(f"Refusing to write outside the game folder: {out}")
            os.makedirs(long_path(lang_dir), exist_ok=True)
        else:
            if not inside(out, install.path) or os.path.islink(out):
                raise ValueError(f"Refusing to write outside the game folder: {out}")
        backup_path = ""
        if os.path.exists(long_path(out)):
            if not _is_ours(out):
                raise ValueError(f"{out} exists and was not written by Lokingual – not overwriting it.")
            if backup_dir:
                os.makedirs(long_path(backup_dir), exist_ok=True)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                backup_path = free_path(os.path.join(backup_dir, f"{stamp}-{output_name}"), lambda _p: False)
                shutil.copy2(long_path(out), long_path(backup_path))
        atomic_write_text(out, json.dumps(out_data, ensure_ascii=False, separators=(",", ":")))

        if mode == MODE_FIXED:
            warnings: list[str] = []
            scan_errors = self._errors.get(data_dir) or {}
            if scan_errors:
                n_failed = sum(scan_errors.values())
                preview = "; ".join(list(scan_errors)[:3])
                warnings.append(
                    f"{n_failed} objects of the game could not be read at the last scan "
                    f"(their texts stay English): {preview}"
                )
            menu_name = f"{LANGUAGE_NAMES.get(lang, LANGUAGES[lang])} (Lokingual)"
            menu_state, menu_warnings, wrote = _apply_menu_name(data_dir, install.path, menu_name)
            warnings.extend(menu_warnings)
            if wrote:
                hit = self._cache.get(data_dir)
                if hit is not None:
                    self._cache[data_dir] = (self._fixed_signature(data_dir), hit[1], hit[2], hit[3])
            if menu_state in ("patched", "renamed", "already"):
                backup_dll = os.path.join(data_dir, "Managed", HISTORY_FIX_BACKUP)
                undo = f"delete {FIXED_OUTPUT_NAME}"
                if os.path.isfile(long_path(backup_dll)):
                    undo += f" and copy {HISTORY_FIX_BACKUP} back over Assembly-CSharp.dll"
                warnings.append(
                    f"In the game choose Settings → Game → Language → '{menu_name}'. The game reads the file "
                    f"only when it starts: restart a running game after each build. To undo, {undo}."
                )
            else:
                warnings.append(
                    f"In the game choose Settings → Game → Language → '{menuname.ORIGINAL}' (or the name of "
                    "an earlier Lokingual build). The game reads the file only when it starts: restart a "
                    f"running game after each build. To undo, delete {FIXED_OUTPUT_NAME}"
                    + (f" and copy {HISTORY_FIX_BACKUP} back over Assembly-CSharp.dll."
                       if os.path.isfile(long_path(os.path.join(data_dir, "Managed", HISTORY_FIX_BACKUP)))
                       and not any(STALE_BACKUP_NOTE in w for w in menu_warnings)
                       else ".")
                )
        else:
            warnings = _apply_history_fix(data_dir, install.path)
            warnings += [f"In the game choose Settings → Game → Language → '{MENU_NAME}'. The game reads the file "
                         "only when it starts: restart a running game after each build. Switch the game back to "
                         f"English before you delete {OUTPUT_NAME}: the game does not start its language "
                         "settings when the chosen file is missing."]
        written = [(mods[m].name if m in mods else m, n) for m, n in counts.items()]
        return BuildResult(out, total, written, backup_path=backup_path, warnings=warnings)
