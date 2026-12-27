"""RPG Maker MV and MZ plugin: extracts dialogue, database entries, system terms,
SRD custom interface strings, TextStore.js entries and JEF quests, and builds translations
either via SRD_TranslationEngine + Lokingual JS overlay or in-place in data/*.json."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
import re
import tempfile
from typing import Iterator

from ...core import fonts
from ...core.fsutil import atomic_write_json
from ...core.memory import TranslationMemory
from ...core.units import ModInfo, TextUnit
from ..base import BuildResult, GameInstall, GamePlugin, free_path, inside
from .codes import (
    context_line,
    decode,
    encode,
    find_name_window_speaker,
    fix_typed_breaks,
    is_translatable,
    looks_like_script,
    render_name_window,
    split_conditions,
    split_name_window,
    strip_translated_conditions,
    wrap_message,
)
from .srd import (
    SrdConfig,
    active_plugins,
    notetag_fields,
    parse_notetags,
    read_srd_config,
    render_overlay_js,
    update_plugins_js,
)
from .textstore import js_unescape, parse_textstore
from .wrap import DEFAULT_ROWS, face_width, line_width, pages, wrap_lines

__all__ = [
    "LANGUAGES",
    "RpgMakerPlugin",
    "decode",
    "encode",
    "is_translatable",
    "render_name_window",
    "source_languages",
    "split_name_window",
    "word_wrap_plugin",
    "wrap_message",
]

LANGUAGES: dict[str, str] = {
    "de": "Deutsch",
    "en": "English",
    "fr": "Français",
    "es": "Español",
    "it": "Italiano",
    "pl": "Polski",
    "ru": "Русский",
    "pt-br": "Português (Brasil)",
    "ja": "日本語",
    "ko": "한국어",
    "zh": "简体中文",
    "nl": "Nederlands",
    "cs": "Čeština",
    "tr": "Türkçe",
    "uk": "Українська",
    "sv": "Svenska",
}

# Native and English language names -> English name (keys are casefolded).
_ENGLISH_LANGUAGE_NAMES: dict[str, str] = {
    k.casefold(): v
    for k, v in {
        "Русский": "Russian", "Russian": "Russian",
        "English": "English",
        "Deutsch": "German", "German": "German",
        "Français": "French", "French": "French",
        "Español": "Spanish", "Spanish": "Spanish",
        "Italiano": "Italian", "Italian": "Italian",
        "Polski": "Polish", "Polish": "Polish",
        "Português": "Portuguese", "Português (Brasil)": "Portuguese", "Portuguese": "Portuguese",
        "日本語": "Japanese", "Japanese": "Japanese",
        "한국어": "Korean", "Korean": "Korean",
        "中文": "Chinese", "简体中文": "Chinese", "繁體中文": "Chinese", "Chinese": "Chinese",
        "Українська": "Ukrainian", "Ukrainian": "Ukrainian",
        "Türkçe": "Turkish", "Turkish": "Turkish",
        "Čeština": "Czech", "Czech": "Czech",
        "Nederlands": "Dutch", "Dutch": "Dutch",
        "Svenska": "Swedish", "Swedish": "Swedish",
        "Tiếng Việt": "Vietnamese", "Vietnamese": "Vietnamese",
        "ไทย": "Thai", "Thai": "Thai",
        "Bahasa Indonesia": "Indonesian", "Indonesia": "Indonesian", "Indonesian": "Indonesian",
    }.items()
}
_SCRIPT_SAMPLE_MESSAGES = 200

ORIG_DIR_NAME = "lokingual_original"
MANIFEST_NAME = "manifest.json"
MANIFEST_COPY_NAME = ".manifest-copy.json"      # used when manifest.json is missing or damaged

DB_FILES: tuple[str, ...] = (
    "Actors.json",
    "Classes.json",
    "Skills.json",
    "Items.json",
    "Weapons.json",
    "Armors.json",
    "Enemies.json",
    "States.json",
)
DB_GLOBALS: dict[str, str] = {
    "Actors.json": "$dataActors",
    "Classes.json": "$dataClasses",
    "Skills.json": "$dataSkills",
    "Items.json": "$dataItems",
    "Weapons.json": "$dataWeapons",
    "Armors.json": "$dataArmors",
    "Enemies.json": "$dataEnemies",
    "States.json": "$dataStates",
}
DB_FIELDS: tuple[str, ...] = (
    "name",
    "nickname",
    "profile",
    "description",
    "message1",
    "message2",
    "message3",
    "message4",
)
SYSTEM_LIST_FIELDS: tuple[str, ...] = (
    "elements",
    "skillTypes",
    "weaponTypes",
    "armorTypes",
    "equipTypes",
)

_SAFE_CODE_RE = re.compile(r"[A-Za-z0-9_-]+")
_MAP_FILE_RE = re.compile(r"^Map(\d+)\.json$")
_MV_VER_RE = re.compile(r"rpg_core\.js\s+v([0-9]+(?:\.[0-9A-Za-z._-]+)*)")
_MZ_VER_RE = re.compile(r"rmmz_core\.js\s+v([0-9]+(?:\.[0-9A-Za-z._-]+)*)")
_SLASH_REGEX_RE = re.compile(r"^/.+/[gimsuy]*\Z")
_REGEX_META = frozenset(r"\^$.|?*+()[]{}")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_PCT_DIGIT_RE = re.compile(r"%[0-9]")
_MANIFEST_RESERVED = frozenset({"created", "pending"})


def _clean_surrogates(text: str) -> str:
    return _SURROGATE_RE.sub("\ufffd", text) if _SURROGATE_RE.search(text) else text


def _compact_json_bytes(payload) -> bytes:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")


# --------------------------------------------------------- original backup I/O
def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(path: str, data: bytes) -> None:
    parent = os.path.dirname(path) or "."
    basename = os.path.basename(path)
    os.makedirs(parent, exist_ok=True)
    fd = tempfile.NamedTemporaryFile("wb", dir=parent, prefix="." + basename + ".", suffix=".tmp", delete=False)
    tmp = fd.name
    try:
        try:
            fd.write(data)
            fd.flush()
            os.fsync(fd.fileno())
        finally:
            fd.close()
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _norm_rel(rel: str) -> str:
    s = (rel or "").replace("\\", "/").strip("/")
    parts = s.split("/") if s else []
    if not parts or any(p in ("", ".", "..") for p in parts) or parts[0] == ORIG_DIR_NAME:
        raise ValueError(f"Invalid relative game path: {rel!r}")
    return "/".join(parts)


def _checked_paths(root: str, rel: str) -> tuple[str, str, str]:
    """Return ``(norm_rel, game_path, orig_path)`` after verifying containment inside ``root``."""
    norm = _norm_rel(rel)
    parts = norm.split("/")
    game_path = os.path.join(root, *parts)
    orig_root = os.path.join(root, ORIG_DIR_NAME)
    orig_path = os.path.join(orig_root, *parts)
    if not inside(game_path, root) or os.path.realpath(game_path) == os.path.realpath(root):
        raise ValueError(f"Path escapes game root: {game_path}")
    if os.path.lexists(orig_root) and os.path.islink(orig_root):
        raise ValueError(f"Backup folder must not be a symlink: {orig_root}")
    if not inside(orig_path, orig_root) or os.path.realpath(orig_path) == os.path.realpath(orig_root):
        raise ValueError(f"Backup path escapes backup folder: {orig_path}")
    return norm, game_path, orig_path


def _sub_backup_path(root: str, sub: str, norm: str) -> tuple[str, str]:
    orig_root = os.path.join(root, ORIG_DIR_NAME)
    if os.path.lexists(orig_root) and os.path.islink(orig_root):
        raise ValueError(f"Backup folder must not be a symlink: {orig_root}")
    sub_root = os.path.join(orig_root, sub)
    if os.path.lexists(sub_root) and os.path.islink(sub_root):
        raise ValueError(f"Backup subfolder must not be a symlink: {sub_root}")
    target = os.path.join(sub_root, *norm.split("/"))
    if not inside(target, sub_root) or os.path.realpath(target) == os.path.realpath(sub_root):
        raise ValueError(f"Backup path escapes {sub}: {target}")
    if os.path.lexists(target) and os.path.islink(target):
        raise ValueError(f"Refusing to write symlink in {sub}: {target}")
    return sub_root, target


def _save_previous_backup(root: str, norm: str, orig_bytes: bytes) -> None:
    _, target = _sub_backup_path(root, ".previous", norm)
    _atomic_write_bytes(target, orig_bytes)


def _save_unknown_live(root: str, norm: str, live_bytes: bytes) -> str:
    sub_root, base_target = _sub_backup_path(root, ".unknown", norm)
    target = free_path(base_target, lambda _p: False)
    if not inside(target, sub_root) or (os.path.lexists(target) and os.path.islink(target)):
        raise ValueError(f"Backup path escapes .unknown: {target}")
    _atomic_write_bytes(target, live_bytes)
    return os.path.relpath(target, root).replace(os.sep, "/")


def _manifest_path(root: str) -> str:
    orig_root = os.path.join(root, ORIG_DIR_NAME)
    mp = os.path.join(orig_root, MANIFEST_NAME)
    if os.path.lexists(orig_root) and os.path.islink(orig_root):
        raise ValueError(f"Backup folder must not be a symlink: {orig_root}")
    if not inside(mp, orig_root):
        raise ValueError(f"Manifest path escapes backup folder: {mp}")
    return mp


def _manifest_copy_path(manifest_path: str) -> str:
    return os.path.join(os.path.dirname(manifest_path), MANIFEST_COPY_NAME)


def _read_manifest(path: str) -> dict | None:
    if not os.path.isfile(path) or os.path.islink(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _load_manifest_state(root: str) -> tuple[dict[str, str], set[str], dict[str, str]]:
    """Return ``(files_sha_map, created_set, pending_sha_map)`` from ``lokingual_original/manifest.json``."""
    mp = _manifest_path(root)
    data = _read_manifest(mp) or _read_manifest(_manifest_copy_path(mp))
    if not data:
        return {}, set(), {}
    raw_created = data.get("created")
    created = (
        {x for x in raw_created if isinstance(x, str) and x not in _MANIFEST_RESERVED}
        if isinstance(raw_created, list)
        else set()
    )
    raw_pending = data.get("pending")
    pending = (
        {
            k: v
            for k, v in raw_pending.items()
            if isinstance(k, str) and isinstance(v, str) and k not in _MANIFEST_RESERVED
        }
        if isinstance(raw_pending, dict)
        else {}
    )
    if isinstance(data.get("files"), dict):
        files = {
            k: v
            for k, v in data["files"].items()
            if isinstance(k, str) and isinstance(v, str) and k not in _MANIFEST_RESERVED
        }
    else:
        files = {
            k: v
            for k, v in data.items()
            if k not in _MANIFEST_RESERVED and isinstance(k, str) and isinstance(v, str)
        }
    return files, created, pending


def _known_shas(norm: str, files: dict[str, str], pending: dict[str, str]) -> set[str]:
    out: set[str] = set()
    for d in (files, pending):
        v = d.get(norm)
        if isinstance(v, str):
            out.add(v)
    return out


def _prune_empty_dirs(start_dir: str, stop_root: str) -> None:
    cur = start_dir
    stop_real = os.path.realpath(stop_root)
    while cur and inside(cur, stop_root):
        try:
            os.rmdir(cur)
        except OSError:
            break
        if os.path.realpath(cur) == stop_real:
            break
        cur = os.path.dirname(cur)


def _save_manifest_state(
    root: str,
    files: dict[str, str],
    created: set[str],
    pending: dict[str, str] | None = None,
) -> None:
    mp = _manifest_path(root)
    orig_root = os.path.join(root, ORIG_DIR_NAME)
    if os.path.lexists(mp) and os.path.islink(mp):
        raise ValueError(f"Refusing to overwrite symlink manifest: {mp}")
    copy = _manifest_copy_path(mp)
    if os.path.islink(copy):
        raise ValueError(f"Refusing to overwrite symlink manifest: {copy}")
    clean_files = {k: v for k, v in files.items() if k not in _MANIFEST_RESERVED}
    clean_created = sorted(x for x in created if x not in _MANIFEST_RESERVED)
    clean_pending = {k: v for k, v in (pending or {}).items() if k not in _MANIFEST_RESERVED}
    if not clean_files and not clean_created and not clean_pending:
        for path in (copy, mp):
            if os.path.isfile(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        _prune_empty_dirs(orig_root, orig_root)
        return
    payload: dict = dict(clean_files)
    if clean_created:
        payload["created"] = clean_created
    if clean_pending:
        payload["pending"] = clean_pending
    # the copy first: an older copy would not know the newest files and take them for a game update
    atomic_write_json(copy, payload, indent=2)
    atomic_write_json(mp, payload, indent=2)


def _read(root: str, rel: str) -> bytes:
    """Read ``rel`` under ``root`` from ``lokingual_original/`` if backed up.

    When ``manifest.json`` has an entry for ``rel`` and the live game file matches neither the
    entry nor ``pending`` (a real game update), the current game file is adopted as the new
    original while keeping the previous backup in ``lokingual_original/.previous/``. When no
    entry exists (missing/damaged manifest) while a backup exists, the backup is returned and
    never overwritten.
    """
    norm, game_path, orig_path = _checked_paths(root, rel)
    orig_root = os.path.join(root, ORIG_DIR_NAME)
    if os.path.isdir(orig_root):
        files, created, pending = _load_manifest_state(root)
        known = _known_shas(norm, files, pending)
        if norm in created:
            if os.path.isfile(game_path) and not os.path.islink(game_path):
                with open(game_path, "rb") as f:
                    game_bytes = f.read()
                cur_sha = _sha256_bytes(game_bytes)
                if cur_sha in known or not known:
                    raise FileNotFoundError(game_path)
                # Replaced externally -> becomes a real original
                created.discard(norm)
                _atomic_write_bytes(orig_path, game_bytes)
                files[norm] = cur_sha
                pending.pop(norm, None)
                _save_manifest_state(root, files, created, pending)
                return game_bytes
            raise FileNotFoundError(game_path)

        if os.path.lexists(orig_path):
            if os.path.islink(orig_path):
                raise ValueError(f"Refusing to read symlink in backup folder: {orig_path}")
            if os.path.isfile(orig_path):
                with open(orig_path, "rb") as f:
                    orig_bytes = f.read()
                if os.path.isfile(game_path) and not os.path.islink(game_path) and known:
                    with open(game_path, "rb") as f:
                        game_bytes = f.read()
                    cur_sha = _sha256_bytes(game_bytes)
                    if cur_sha not in known:
                        _save_previous_backup(root, norm, orig_bytes)
                        _atomic_write_bytes(orig_path, game_bytes)
                        files[norm] = cur_sha
                        pending.pop(norm, None)
                        _save_manifest_state(root, files, created, pending)
                        return game_bytes
                return orig_bytes

    with open(game_path, "rb") as f:
        return f.read()


def _read_json(root: str, rel: str):
    return json.loads(_read(root, rel).decode("utf-8-sig"))


def _ensure_backup(
    root: str,
    norm: str,
    game_path: str,
    orig_path: str,
    files: dict[str, str],
    created: set[str],
    pending: dict[str, str],
    unknown_saved: list[tuple[str, str]],
) -> None:
    if os.path.lexists(game_path) and os.path.islink(game_path):
        raise ValueError(f"Refusing to modify symlink game file: {game_path}")
    if os.path.lexists(orig_path) and os.path.islink(orig_path):
        raise ValueError(f"Refusing to write symlink backup file: {orig_path}")
    known = _known_shas(norm, files, pending)
    if norm in created:
        if os.path.isfile(game_path):
            with open(game_path, "rb") as f:
                cur_bytes = f.read()
            cur_sha = _sha256_bytes(cur_bytes)
            if cur_sha in known:
                files[norm] = cur_sha
            elif known:
                created.discard(norm)
                _atomic_write_bytes(orig_path, cur_bytes)
                files[norm] = cur_sha
            else:
                saved = _save_unknown_live(root, norm, cur_bytes)
                unknown_saved.append((norm, saved))
        return
    if not os.path.isfile(orig_path):
        if os.path.isfile(game_path):
            with open(game_path, "rb") as f:
                _atomic_write_bytes(orig_path, f.read())
        else:
            created.add(norm)
    elif os.path.isfile(game_path):
        with open(orig_path, "rb") as f:
            orig_bytes = f.read()
        with open(game_path, "rb") as f:
            cur_bytes = f.read()
        cur_sha = _sha256_bytes(cur_bytes)
        if cur_sha in known:
            files[norm] = cur_sha
        elif not known:
            if cur_bytes != orig_bytes:
                saved = _save_unknown_live(root, norm, cur_bytes)
                unknown_saved.append((norm, saved))
        else:
            _save_previous_backup(root, norm, orig_bytes)
            _atomic_write_bytes(orig_path, cur_bytes)
            files[norm] = cur_sha


def _orphaned_backups(root: str) -> set[str]:
    orig_root = os.path.join(root, ORIG_DIR_NAME)
    if not os.path.isdir(orig_root) or os.path.islink(orig_root):
        return set()
    out: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(orig_root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        rel_dir = os.path.relpath(dirpath, orig_root).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        for fn in filenames:
            if fn.startswith("."):
                continue
            rel = f"{rel_dir}/{fn}" if rel_dir else fn
            if rel == MANIFEST_NAME or rel in _MANIFEST_RESERVED:
                continue
            out.add(rel)
    return out


def _cleanup_unwritten_manifest_files(
    root: str,
    files: dict[str, str],
    created: set[str],
    pending: dict[str, str],
    written_rels: set[str],
    unknown_saved: list[tuple[str, str]],
) -> bool:
    """Restore backed-up files (and delete newly created files) that were in the manifest
    (or orphaned in ``lokingual_original/``) but not written during the current build."""
    orig_root = os.path.join(root, ORIG_DIR_NAME)
    tracked = sorted(set(files) | set(created) | set(pending) | _orphaned_backups(root))
    changed = False
    for rel in tracked:
        if rel in written_rels:
            continue
        norm, game_path, orig_path = _checked_paths(root, rel)
        known = _known_shas(norm, files, pending)
        if norm in created:
            if os.path.lexists(game_path):
                if os.path.islink(game_path):
                    raise ValueError(f"Refusing to delete symlink game file: {game_path}")
                if os.path.isfile(game_path):
                    with open(game_path, "rb") as f:
                        cur_bytes = f.read()
                    cur_sha = _sha256_bytes(cur_bytes)
                    if cur_sha in known:
                        os.unlink(game_path)
                    elif not known:
                        saved = _save_unknown_live(root, norm, cur_bytes)
                        unknown_saved.append((norm, saved))
                        os.unlink(game_path)
            created.discard(norm)
            files.pop(norm, None)
            pending.pop(norm, None)
            changed = True
            continue

        files.pop(norm, None)
        pending.pop(norm, None)
        changed = True
        if os.path.lexists(orig_path):
            if os.path.islink(orig_path):
                raise ValueError(f"Refusing to read symlink backup file: {orig_path}")
            if os.path.isfile(orig_path):
                with open(orig_path, "rb") as f:
                    orig_bytes = f.read()
                restore = True
                if os.path.isfile(game_path) and not os.path.islink(game_path):
                    with open(game_path, "rb") as f:
                        cur_bytes = f.read()
                    cur_sha = _sha256_bytes(cur_bytes)
                    if known:
                        if cur_sha not in known:
                            restore = False
                            _save_previous_backup(root, norm, orig_bytes)
                    elif cur_bytes != orig_bytes:
                        saved = _save_unknown_live(root, norm, cur_bytes)
                        unknown_saved.append((norm, saved))
                if restore:
                    if os.path.lexists(game_path) and os.path.islink(game_path):
                        raise ValueError(f"Refusing to overwrite symlink game file: {game_path}")
                    _atomic_write_bytes(game_path, orig_bytes)
                os.unlink(orig_path)
                _prune_empty_dirs(os.path.dirname(orig_path), orig_root)

    return changed


def _commit_staged_files(root: str, staged: dict[str, bytes], warnings: list[str]) -> None:
    files, created, pending = _load_manifest_state(root)
    had_pending = bool(pending)
    unknown_saved: list[tuple[str, str]] = []
    written_rels: set[str] = set()
    ordered = sorted(staged.items())
    if ordered:
        checked: list[tuple[str, str, bytes]] = []
        for rel_file, data in ordered:
            norm, game_path, orig_path = _checked_paths(root, rel_file)
            _ensure_backup(root, norm, game_path, orig_path, files, created, pending, unknown_saved)
            pending[norm] = _sha256_bytes(data)
            checked.append((norm, game_path, data))
        _save_manifest_state(root, files, created, pending)
        for norm, game_path, data in checked:
            _atomic_write_bytes(game_path, data)
            files[norm] = pending.pop(norm)
            written_rels.add(norm)
    cleaned = _cleanup_unwritten_manifest_files(root, files, created, pending, written_rels, unknown_saved)
    if unknown_saved:
        details = ", ".join(f"{rel} -> {saved}" for rel, saved in unknown_saved)
        warnings.append(
            f"Unknown live file(s) without manifest entry differed from the backup and were copied to "
            f"{ORIG_DIR_NAME}/.unknown/: {details}"
        )
    if ordered or cleaned or had_pending:
        _save_manifest_state(root, files, created, pending)


# --------------------------------------------------------- engine & SRD helpers
def _read_optional(root: str, rel: str) -> bytes | None:
    try:
        return _read(root, rel)
    except (OSError, ValueError):
        return None


def _peek(root: str, rel: str) -> bytes:
    """Side-effect-free variant of :func:`_read`: returns the same bytes but never writes
    (no backup refresh, no manifest update)."""
    norm, game_path, orig_path = _checked_paths(root, rel)
    orig_root = os.path.join(root, ORIG_DIR_NAME)
    if os.path.isdir(orig_root):
        files, created, pending = _load_manifest_state(root)
        known = _known_shas(norm, files, pending)
        game_bytes: bytes | None = None
        if os.path.isfile(game_path) and not os.path.islink(game_path):
            with open(game_path, "rb") as f:
                game_bytes = f.read()
        if norm in created:
            if game_bytes is not None and known and _sha256_bytes(game_bytes) not in known:
                return game_bytes
            raise FileNotFoundError(game_path)
        if os.path.lexists(orig_path):
            if os.path.islink(orig_path):
                raise ValueError(f"Refusing to read symlink in backup folder: {orig_path}")
            if os.path.isfile(orig_path):
                if game_bytes is not None and known and _sha256_bytes(game_bytes) not in known:
                    return game_bytes
                with open(orig_path, "rb") as f:
                    return f.read()
    with open(game_path, "rb") as f:
        return f.read()


def _peek_optional(root: str, rel: str) -> bytes | None:
    try:
        return _peek(root, rel)
    except (OSError, ValueError):
        return None


def _srd_config(install: GameInstall) -> SrdConfig:
    if "srd" in install.extra and not install.extra["srd"]:
        return SrdConfig(active=False, source_language="Original", languages=[])
    cfg = read_srd_config(_read_optional(install.path, "js/plugins.js"))
    if not cfg.active:
        return SrdConfig(active=False, source_language="Original", languages=[])
    return cfg


WORD_WRAP_PLUGINS: tuple[str, ...] = ("YEP_MessageCore", "VisuMZ_1_MessageCore")
_NO_WRAP_PLUGIN_WARNING = (
    "Word wrap by the game's plugin requested, but no word-wrap plugin "
    "(YEP_MessageCore / VisuMZ_1_MessageCore) is active; Lokingual breaks the lines itself."
)


def word_wrap_plugin(root: str | os.PathLike[str]) -> str:
    """Active word-wrap plugin name in ``<root>/js/plugins.js``, or ``""``."""
    try:
        root_str = os.fspath(root)
    except TypeError:
        return ""
    if not isinstance(root_str, str) or not root_str:
        return ""
    active = active_plugins(_peek_optional(root_str, "js/plugins.js"))
    for name in WORD_WRAP_PLUGINS:
        if name in active:
            return name
    return ""


def _resolve_word_wrap(root: str, settings: dict) -> tuple[str, list[str]]:
    """How messages get their line breaks: "lokingual" (default: the deploy breaks them to the
    game's line width), "plugin" (``<WordWrap>`` for the game's message plugin) or "off"."""
    mode = settings.get("word_wrap", "auto")
    warnings: list[str] = []
    if mode == "off":
        return "off", warnings
    if mode == "auto":
        return "lokingual", warnings
    if mode == "wordwrap":
        if word_wrap_plugin(root):
            return "plugin", warnings
        warnings.append(_NO_WRAP_PLUGIN_WARNING)
        return "lokingual", warnings
    warnings.append(f"Unknown word_wrap setting {mode!r}; using 'auto'.")
    return "lokingual", warnings


def _message_rows(root: str) -> int:
    """Lines a message window shows: YEP_MessageCore's "Message Rows", else RPG Maker's 4."""
    obj = active_plugins(_peek_optional(root, "js/plugins.js")).get("YEP_MessageCore")
    params = obj.get("parameters") if isinstance(obj, dict) else None
    try:
        rows = int(str((params or {}).get("Message Rows", "")).strip())
    except ValueError:
        return DEFAULT_ROWS
    return rows if 1 <= rows <= 20 else DEFAULT_ROWS


def _screen_width(root: str) -> int:
    """Screen width in pixels: MZ System.json ``advanced``, YEP_CoreEngine "Screen Width", else 816."""
    try:
        system = json.loads((_peek_optional(root, "data/System.json") or b"{}").decode("utf-8-sig"))
    except ValueError:
        system = {}
    adv = system.get("advanced") if isinstance(system, dict) else None
    candidates = []
    if isinstance(adv, dict):
        candidates += [adv.get("uiAreaWidth"), adv.get("screenWidth")]
    obj = active_plugins(_peek_optional(root, "js/plugins.js")).get("YEP_CoreEngine")
    params = obj.get("parameters") if isinstance(obj, dict) else None
    if isinstance(params, dict):
        candidates.append(params.get("Screen Width"))
    for c in candidates:
        try:
            n = int(str(c).strip())
        except (TypeError, ValueError):
            continue
        if 200 <= n <= 8000:
            return n
    return 816


def _actor_names(root: str, memory: TranslationMemory | None = None) -> dict[int, str]:
    """Actor id -> the name the deployed game shows (the translation when there is one)."""
    try:
        actors = json.loads((_peek_optional(root, "data/Actors.json") or b"[]").decode("utf-8-sig"))
    except ValueError:
        return {}
    out: dict[int, str] = {}
    for a in actors if isinstance(actors, list) else []:
        if isinstance(a, dict) and isinstance(a.get("id"), int) and isinstance(a.get("name"), str):
            name = a["name"]
            dst = memory.translation(encode(name)) if (memory is not None and name) else None
            out[a["id"]] = decode(dst) if dst else name
    return out


class _Wrapper:
    """Line breaks of translated messages for one deploy (see ``_resolve_word_wrap``)."""

    def __init__(self, mode: str, width: int | None = None, rows: int = DEFAULT_ROWS,
                 names: dict[int, str] | None = None, face: int | None = None):
        self.mode, self.width, self.rows, self.names = mode, width, rows, names or {}
        self.face = face or width

    @classmethod
    def for_game(cls, root: str, settings: dict, units: dict[str, list[TextUnit]],
                 memory: TranslationMemory | None = None) -> tuple[_Wrapper, list[str]]:
        mode, warnings = _resolve_word_wrap(root, settings)
        if mode != "lokingual":
            return cls(mode), warnings
        names = _actor_names(root, memory)
        msgs = [u for us in units.values() for u in us if u.kind == "message"]
        width = line_width((decode(u.source) for u in msgs if not u.extra.get("face")), names) \
            or line_width((decode(u.source) for u in msgs), names)
        if width is None:                    # too few messages to measure: keep the translation's breaks
            return cls("off"), warnings
        face = line_width((decode(u.source) for u in msgs if u.extra.get("face")), names)
        if face is None or face > width:
            face = face_width(width, _screen_width(root))
        return cls(mode, width, _message_rows(root), names, face), warnings

    def messages(self, dst: str, face: bool = False) -> list[list[str]]:
        """The 401 lines of each message that shows ``dst`` (more than one when it is too long)."""
        if self.mode == "plugin":
            return [[wrap_message(dst)]]
        if self.mode == "lokingual" and self.width:
            return pages(wrap_lines(dst, self.face if face else self.width, self.names), self.rows)
        return [dst.split("\n")]

    def text(self, dst: str, face: bool = False) -> str:
        """``dst`` as one string (SRD translation file: a message cannot be split there)."""
        if self.mode == "plugin":
            return wrap_message(dst)
        if self.mode == "lokingual" and self.width:
            return "\n".join(wrap_lines(dst, self.face if face else self.width, self.names))
        return dst


_JS_STRING_RE = re.compile(r"""^\s*(?:"((?:[^"\\\r\n]|\\.)*)"|'((?:[^'\\\r\n]|\\.)*)')\s*;?\s*$""")
_SHOWN_VAR_RE = re.compile(r"\\+[Vv]\[(\d+)\]")
# a plugin parameter that is nothing but the variable's value (TMMenuLabel and the like): shown
_PARAM_VALUE_RE = re.compile(r'"\s*\$gameVariables\s*\.\s*value\s*\(\s*(\d+)\s*\)\s*;?\s*(?://[^"\\]*)?"')
# a script that reads a variable: $gameVariables.value(n), $gameVariables._data[n], v[n] (formulas)
_READ_VAR_RE = re.compile(r"\$gameVariables\s*\.\s*(?:value\s*\(|_data\s*\[)\s*(\d+)\s*[)\]]|(?<![\\\w$.])v\s*\[\s*(\d+)\s*\]")


def js_string_literal(script: str) -> str | None:
    """The text of a script that is nothing but one JavaScript string literal ("…" or '…'), else None."""
    m = _JS_STRING_RE.match(script) if isinstance(script, str) else None
    if m is None:
        return None
    text = js_unescape(m.group(1) if m.group(1) is not None else m.group(2))
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:               # a lone surrogate escape: not a usable text
        return None
    return text


def js_string(text: str) -> str:
    """``text`` as a JavaScript string literal (valid in pre-ES2019 engines too)."""
    return json.dumps(text, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _event_lists(root: str) -> Iterator[list]:
    for rel in [f"data/{f}" for f in _map_files(root)] + ["data/CommonEvents.json", "data/Troops.json"]:
        try:
            data = _read_json(root, rel)
        except (OSError, ValueError):
            continue
        stack = [data]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                if isinstance(o.get("list"), list):
                    yield o["list"]
                stack.extend(v for v in o.values() if isinstance(v, (dict, list)))
            elif isinstance(o, list):
                stack.extend(v for v in o if isinstance(v, (dict, list)))


def _shown_text_variables(root: str) -> set[int]:
    """Variables that hold a text to show: written as ``\\V[n]`` somewhere (messages, database,
    plugin parameters, plugin code) and read by no script ($gameVariables.value(n) …) – a script
    that reads it might compare the text, and a translation would break that."""
    shown: set[int] = set()
    read: set[int] = set()

    def scan(text: str) -> None:
        shown.update(int(n) for n in _SHOWN_VAR_RE.findall(text))
        for m in _READ_VAR_RE.finditer(text):
            read.add(int(m.group(1) or m.group(2)))

    data_dir = os.path.join(root, "data")
    try:
        names = sorted(f for f in os.listdir(data_dir) if f.lower().endswith(".json"))
    except OSError:
        names = []
    for name in names:
        try:
            scan(json.dumps(_read_json(root, f"data/{name}"), ensure_ascii=False))
        except (OSError, ValueError):
            pass
    for sub in ("js", os.path.join("js", "plugins")):
        try:
            files = sorted(os.listdir(os.path.join(root, sub)))
        except OSError:
            continue
        for name in files:
            if name.endswith(".js"):
                try:
                    with open(os.path.join(root, sub, name), encoding="utf-8", errors="replace") as f:
                        text = f.read()
                except OSError:
                    continue
                if sub == "js" and name == "plugins.js":
                    shown.update(int(n) for n in _PARAM_VALUE_RE.findall(text))
                    text = _PARAM_VALUE_RE.sub('""', text)
                scan(text)
    return shown - read


def source_languages(install: GameInstall) -> list[str]:
    """Available source languages for ``install``: Original name first, followed by SRD ``Languages``."""
    cfg = _srd_config(install)
    return [cfg.source_language, *cfg.languages]


def _resolve_source_language(install: GameInstall, settings: dict | None) -> tuple[str, str, bool]:
    """Return ``(orig_lang, chosen_lang, has_english_ref)`` or raise ``ValueError`` if invalid."""
    cfg = _srd_config(install)
    valid = [cfg.source_language, *cfg.languages]
    req = str((settings or {}).get("source_language") or "").strip()
    if not req or req == cfg.source_language:
        chosen = cfg.source_language
    elif req in cfg.languages:
        chosen = req
    else:
        raise ValueError(f"Unknown source_language {req!r}. Valid values: {', '.join(valid)}")
    has_en_ref = cfg.active and chosen == cfg.source_language and "English" in cfg.languages
    return cfg.source_language, chosen, has_en_ref


def _english_language_name(name: str) -> str:
    """English name for a native/English language name, ``""`` if unknown."""
    return _ENGLISH_LANGUAGE_NAMES.get(str(name or "").strip().casefold(), "")


def _sample_dialogue_texts(root: str, limit: int = _SCRIPT_SAMPLE_MESSAGES) -> list[str]:
    """Up to ``limit`` original message/scroll texts (401/405 lines joined) from maps and common events."""
    texts: list[str] = []

    def scan(cmd_list) -> None:
        if not isinstance(cmd_list, list):
            return
        n = len(cmd_list)
        ci = 0
        while ci < n and len(texts) < limit:
            cmd = cmd_list[ci]
            code = cmd.get("code") if isinstance(cmd, dict) else None
            if code in (101, 105):
                line_code = 401 if code == 101 else 405
                lines: list[str] = []
                ci += 1
                while ci < n and isinstance(cmd_list[ci], dict) and cmd_list[ci].get("code") == line_code:
                    p = cmd_list[ci].get("parameters")
                    if isinstance(p, list) and p and isinstance(p[0], str):
                        lines.append(p[0])
                    ci += 1
                joined = "\n".join(lines)
                if joined.strip():
                    texts.append(joined)
                continue
            ci += 1

    for fname in _map_files(root):
        if len(texts) >= limit:
            return texts
        try:
            data = _read_json(root, f"data/{fname}")
        except (OSError, ValueError):
            continue
        events = data.get("events") if isinstance(data, dict) else None
        for ev in events if isinstance(events, list) else []:
            pages = ev.get("pages") if isinstance(ev, dict) else None
            for page in pages if isinstance(pages, list) else []:
                if isinstance(page, dict):
                    scan(page.get("list"))
    if len(texts) < limit:
        try:
            ce_data = _read_json(root, "data/CommonEvents.json")
        except (OSError, ValueError):
            ce_data = None
        for ce in ce_data if isinstance(ce_data, list) else []:
            if isinstance(ce, dict):
                scan(ce.get("list"))
    return texts[:limit]


def _detect_script_language(texts: list[str]) -> str:
    """Guess the language from the writing system (Latin script is never guessed)."""
    letters = cyr = kana = hangul = han = 0
    for raw in texts:
        for ch in context_line(raw, limit=100000):
            if not ch.isalpha():
                continue
            letters += 1
            cp = ord(ch)
            if 0x0400 <= cp <= 0x052F:
                cyr += 1
            elif 0x3040 <= cp <= 0x30FF or 0x31F0 <= cp <= 0x31FF or 0xFF66 <= cp <= 0xFF9F:
                kana += 1
            elif 0xAC00 <= cp <= 0xD7AF or 0x1100 <= cp <= 0x11FF or 0x3130 <= cp <= 0x318F:
                hangul += 1
            elif 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0xF900 <= cp <= 0xFAFF:
                han += 1
    if not letters:
        return ""
    if cyr * 2 > letters:
        return "Russian"
    if (kana + hangul + han) * 2 > letters:
        if kana:
            return "Japanese"
        if hangul:
            return "Korean"
        if han:
            return "Chinese"
    return ""


def _load_srd_translations(root: str) -> dict[str, dict]:
    raw = _read_optional(root, "data/Translations.json")
    if not raw:
        return {"msg": {}, "cmd": {}, "terms": {}, "custom": {}}
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        return {"msg": {}, "cmd": {}, "terms": {}, "custom": {}}
    if not isinstance(data, dict):
        return {"msg": {}, "cmd": {}, "terms": {}, "custom": {}}
    return {
        "msg": data.get("msg") if isinstance(data.get("msg"), dict) else {},
        "cmd": data.get("cmd") if isinstance(data.get("cmd"), dict) else {},
        "terms": data.get("terms") if isinstance(data.get("terms"), dict) else {},
        "custom": data.get("custom") if isinstance(data.get("custom"), dict) else {},
    }


def _valid_custom_value(val) -> str:
    if isinstance(val, str) and val and not _SLASH_REGEX_RE.match(val):
        return val
    return ""


def _choice_lookup(srd_trans: dict, choice: str, lang: str) -> str:
    """A choice's text in SRD language ``lang``: the ``cmd`` table first, then the ``custom``
    table, which SRD also applies when the choice window draws the text."""
    entry = srd_trans.get("cmd", {}).get(choice)
    if isinstance(entry, dict):
        val = entry.get(lang)
        if isinstance(val, str) and val:
            return val
    custom = srd_trans.get("custom", {}).get(lang)
    return _valid_custom_value(custom.get(choice)) if isinstance(custom, dict) else ""


def _norm_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _detect_engine_and_version(root: str, sys_data: dict, reader=_read_optional) -> tuple[str, str]:
    mz_raw = reader(root, "js/rmmz_core.js")
    if mz_raw is not None:
        head = mz_raw[:4096].decode("utf-8-sig", errors="replace")
        m = _MZ_VER_RE.search(head)
        return "MZ", f"MZ {m.group(1)}" if m else "MZ"
    mv_raw = reader(root, "js/rpg_core.js")
    if mv_raw is not None:
        head = mv_raw[:4096].decode("utf-8-sig", errors="replace")
        m = _MV_VER_RE.search(head)
        return "MV", f"MV {m.group(1)}" if m else "MV"
    if os.path.basename(root).lower() == "www":
        return "MV", "MV"
    if "advanced" in sys_data or "effectSize" in sys_data:
        return "MZ", "MZ"
    return "MV", "MV"


_DEFAULT_PACKAGE_NAMES = frozenset({"kadokawa/rpgmv", "rmmz-game", "rmmv-game", ""})
_SCAN_SKIP_DIRS = frozenset({ORIG_DIR_NAME, "node_modules", "img", "audio", "movies", "fonts"})


def _package_name(pkg_path: str) -> str:
    """Return the non-default ``name`` from an NW.js ``package.json`` or ``""``."""
    try:
        if not os.path.isfile(pkg_path):
            return ""
        with open(pkg_path, "rb") as f:
            data = json.loads(f.read().decode("utf-8-sig"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    name = data.get("name")
    if not isinstance(name, str):
        return ""
    name = name.strip()
    if name.casefold() in _DEFAULT_PACKAGE_NAMES:
        return ""
    return name


def _game_title(root: str, sys_data: dict) -> str:
    """Display title: ``gameTitle`` -> ``package.json`` name -> folder name (never empty)."""
    raw = sys_data.get("gameTitle") if isinstance(sys_data, dict) else None
    if isinstance(raw, str) and raw.strip():
        return _clean_surrogates(raw.strip())
    is_www = os.path.basename(root).lower() == "www"
    parent = os.path.dirname(root)
    pkg_candidates = [os.path.join(root, "package.json")]
    if is_www:
        pkg_candidates.append(os.path.join(parent, "package.json"))
    for pkg in pkg_candidates:
        name = _package_name(pkg)
        if name:
            return _clean_surrogates(name)
    folder = parent if is_www else root
    return _clean_surrogates(os.path.basename(folder) or os.path.basename(root) or root or "RPG Maker")


def _map_files(root: str) -> list[str]:
    data_dir = os.path.join(root, "data")
    if not os.path.isdir(data_dir) or not inside(data_dir, root):
        return []
    try:
        names = os.listdir(data_dir)
    except OSError:
        return []
    matched: list[tuple[int, str]] = []
    for fn in names:
        m = _MAP_FILE_RE.match(fn)
        if not m:
            continue
        full = os.path.join(data_dir, fn)
        if inside(full, root) and os.path.isfile(full):
            matched.append((int(m.group(1)), fn))
    matched.sort()
    return [fn for _, fn in matched]


_IMAGE_EXTS = frozenset({".png", ".rpgmvp", ".png_"})
_ORIG_IMAGE_SUFFIX = "_[Original]"


def _image_fallbacks(
    root: str | os.PathLike[str],
    target_name: str,
    srd_languages: list[str],
) -> dict[str, str]:
    """Map ``<folder><base>_[Original]`` -> fallback language (or ``"Original"``)
    for ``_[Original]`` images under ``<root>/img/`` missing a ``_[<target_name>]`` variant."""
    root_str = os.fspath(root)
    img_root = os.path.join(root_str, "img")
    if os.path.islink(img_root) or not os.path.isdir(img_root) or not inside(img_root, root_str):
        return {}

    candidates = [lang for lang in srd_languages if isinstance(lang, str) and lang and lang != target_name]
    result: dict[str, str] = {}
    stack = [img_root]

    while stack:
        cur_dir = stack.pop()
        if not inside(cur_dir, root_str):
            continue
        try:
            with os.scandir(cur_dir) as it:
                entries = list(it)
        except OSError:
            continue

        present: set[tuple[str, str]] = set()
        orig_items: list[tuple[str, str]] = []
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    stem, ext = os.path.splitext(entry.name)
                    ext_cf = ext.casefold()
                    if ext_cf in _IMAGE_EXTS:
                        present.add((stem, ext_cf))
                        if stem.endswith(_ORIG_IMAGE_SUFFIX):
                            orig_items.append((stem[: -len(_ORIG_IMAGE_SUFFIX)], ext_cf))
            except OSError:
                continue

        if not orig_items:
            continue

        rel_dir = os.path.relpath(cur_dir, root_str).replace(os.sep, "/")
        folder = rel_dir + "/"
        for base, ext_cf in sorted(orig_items):
            if (f"{base}_[{target_name}]", ext_cf) in present:
                continue
            fallback = "Original"
            for lang in candidates:
                if (f"{base}_[{lang}]", ext_cf) in present:
                    fallback = lang
                    break
            result[f"{folder}{base}{_ORIG_IMAGE_SUFFIX}"] = fallback

    return dict(sorted(result.items()))


# ---------------------------------------------------------------------- plugin
def _listdir_safe(path: str) -> list[str]:
    try:
        return os.listdir(path)
    except OSError:
        return []


class RpgMakerPlugin(GamePlugin):
    id = "rpgmaker"
    name = "RPG Maker MV/MZ"
    languages = LANGUAGES
    multi_instance = True
    plain_brackets = True         # codes are {…} here; "[Fire]" in an item name is text
    font_check = True
    font_fallback = True          # MV/MZ draw text in a browser canvas: missing glyphs come from system fonts

    def __init__(self) -> None:
        self._settings: dict = {}
        self._source_language_cache: dict[tuple[str, str], str] = {}

    def font_sources(self, install: GameInstall):
        """The fonts in the game's ``fonts`` folder (MV: gamefont.css, MZ: System.json name them)."""
        out = []
        root = install.path
        for name in sorted(_listdir_safe(root)):
            folder = os.path.join(root, name)
            if name.lower() != "fonts" or not os.path.isdir(folder) or os.path.islink(folder):
                continue
            for rel in fonts.find_font_files(folder, max_depth=2):
                path = os.path.join(folder, rel)
                out.append((f"{name}/{rel.replace(os.sep, '/')}", lambda p=path: fonts.cmap_of_file(p)))
        return out

    def source_languages(self, install: GameInstall) -> list[str]:
        return source_languages(install)

    def word_wrap_info(self, install: GameInstall) -> str:
        """Active word-wrap plugin name for ``install`` (``""`` if none or unreadable)."""
        return word_wrap_plugin(install.path) if install and install.path else ""

    def source_language(self, install: GameInstall, settings: dict | None) -> str:
        """English name of the chosen source language (e.g. ``"Russian"``), ``""`` if unknown.

        Raises ``ValueError`` for an invalid ``source_language`` setting.
        """
        _orig_lang, chosen_lang, _ = _resolve_source_language(install, settings)
        cache_key = (install.path, chosen_lang)
        cached = self._source_language_cache.get(cache_key)
        if cached is not None:
            return cached
        result = _english_language_name(chosen_lang)
        if not result and chosen_lang == _orig_lang:
            # Only the original texts can be sampled; an unknown SRD target language stays "".
            result = _detect_script_language(_sample_dialogue_texts(install.path))
        self._source_language_cache[cache_key] = result
        return result

    # ------------------------------------------------------------------ detect
    def detect(self, settings: dict) -> list[GameInstall]:
        if isinstance(settings, dict):
            self._settings = dict(settings)
        raw_path = settings.get("game_path") if isinstance(settings, dict) else ""
        inst = self._probe_path(raw_path)
        return [inst] if inst is not None else []

    def probe(self, path: str) -> GameInstall | None:
        """Check a single folder (exe folder or ``www``) without side effects."""
        return self._probe_path(path)

    def _probe_path(self, raw_path) -> GameInstall | None:
        """Shared, read-only detection for one path. Never touches ``self._settings``."""
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None
        try:
            base = os.path.realpath(os.path.expanduser(raw_path.strip()))
        except (OSError, ValueError):
            return None
        if not os.path.isdir(base):
            return None
        for cand in (os.path.join(base, "www"), base):
            if not inside(cand, base) or not os.path.isdir(cand):
                continue
            root = os.path.realpath(cand)
            sys_file = os.path.join(root, "data", "System.json")
            if not inside(sys_file, root) or not os.path.isfile(sys_file):
                continue
            try:
                sys_data = json.loads(_peek(root, "data/System.json").decode("utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(sys_data, dict):
                continue
            engine, version = _detect_engine_and_version(root, sys_data, reader=_peek_optional)
            srd_cfg = read_srd_config(_peek_optional(root, "js/plugins.js"))
            return GameInstall(
                plugin_id=self.id,
                path=root,
                version=version,
                extra={"engine": engine, "title": _game_title(root, sys_data), "srd": srd_cfg.active},
            )
        return None

    def find_installs(self, folder: str, max_depth: int = 3) -> list[GameInstall]:
        """Find games below ``folder`` (up to ``max_depth`` levels deep). Read-only."""
        if not isinstance(folder, str) or not folder.strip():
            return []
        try:
            start = os.path.realpath(os.path.expanduser(folder.strip()))
        except (OSError, ValueError):
            return []
        if not os.path.isdir(start):
            return []
        found: dict[str, GameInstall] = {}

        def walk(path: str, depth: int) -> None:
            inst = self._probe_path(path)
            if inst is not None:
                found.setdefault(inst.path, inst)
                return
            if depth >= max_depth:
                return
            try:
                entries = sorted(os.scandir(path), key=lambda e: e.name)
            except OSError:
                return
            for entry in entries:
                name = entry.name
                if name.startswith(".") or name in _SCAN_SKIP_DIRS:
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                walk(entry.path, depth + 1)

        walk(start, 0)
        return sorted(
            found.values(),
            key=lambda i: (str(i.extra.get("title") or "").casefold(), i.path),
        )

    # --------------------------------------------------------------- list_mods
    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        _resolve_source_language(install, self._settings)

    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        self._settings = dict(settings) if isinstance(settings, dict) else {}
        _resolve_source_language(install, self._settings)
        raw_title = install.extra.get("title")
        if isinstance(raw_title, str) and raw_title.strip():
            title = raw_title.strip()
        else:
            folder = os.path.dirname(install.path) if os.path.basename(install.path).lower() == "www" else install.path
            title = os.path.basename(folder) or self.name

        mods: list[ModInfo] = []
        candidates = [
            ("dialogue", f"{title} – Dialogue", self._iter_dialogue),
            ("database", f"{title} – Database", self._iter_database),
        ]
        if install.extra.get("srd"):
            candidates.extend([
                ("interface", f"{title} – Interface", self._iter_interface),
                ("textstore", f"{title} – TextStore", self._iter_textstore),
                ("quests", f"{title} – Quests", self._iter_quests),
            ])
        for mod_id, mod_label, gen_fn in candidates:
            if any(u.translatable for u in gen_fn(install, self._settings, mod_id=mod_id)):
                mods.append(ModInfo(mod_id=mod_id, name=mod_label, path=install.path))
        return mods

    # ----------------------------------------------------------------- extract
    def extract(self, install: GameInstall, mod: ModInfo, settings: dict | None = None) -> list[TextUnit]:
        eff_settings = self._settings if settings is None else settings
        _resolve_source_language(install, eff_settings)
        if mod.mod_id == "dialogue":
            return list(self._iter_dialogue(install, eff_settings, mod_id=mod.mod_id))
        if mod.mod_id == "database":
            return list(self._iter_database(install, eff_settings, mod_id=mod.mod_id))
        if install.extra.get("srd"):
            if mod.mod_id == "interface":
                return list(self._iter_interface(install, eff_settings, mod_id=mod.mod_id))
            if mod.mod_id == "textstore":
                return list(self._iter_textstore(install, eff_settings, mod_id=mod.mod_id))
            if mod.mod_id == "quests":
                return list(self._iter_quests(install, eff_settings, mod_id=mod.mod_id))
        return []

    @staticmethod
    def _make_unit(
        mod_id: str,
        kind: str,
        key: str,
        orig_text: str,
        context: str,
        rel_file: str,
        orig_lang: str,
        chosen_lang: str,
        has_en_ref: bool,
        *,
        srd_key: str | None = None,
        srd_table: dict | None = None,
        notetag_map: dict[str, dict[str, str]] | None = None,
        notetag_field: str | None = None,
        alt_lookup=None,
        extra_fields: dict | None = None,
        max_lines: int | None = None,
        context_text: str = "",
    ) -> TextUnit | None:
        if not orig_text or not orig_text.strip():
            return None

        def lookup_lang(lang_name: str) -> str:
            if alt_lookup is not None:
                val = alt_lookup(lang_name)
                return val if isinstance(val, str) and val else ""
            if srd_table is not None and srd_key is not None:
                entry = srd_table.get(srd_key)
                if isinstance(entry, dict):
                    val = entry.get(lang_name)
                    if isinstance(val, str) and val:
                        return val
            elif notetag_map is not None and notetag_field is not None:
                entry = notetag_map.get(lang_name)
                if isinstance(entry, dict):
                    val = entry.get(notetag_field)
                    if isinstance(val, str) and val:
                        return val
            return ""

        if chosen_lang != orig_lang:
            alt = lookup_lang(chosen_lang)
            if alt:
                raw_source = alt
                actual_lang = chosen_lang
            else:
                raw_source = orig_text
                actual_lang = orig_lang
        else:
            raw_source = orig_text
            actual_lang = orig_lang

        extra: dict = {"file": rel_file, "source_lang": actual_lang}
        if srd_key is not None:
            extra["srd"] = srd_key
        if extra_fields:
            extra.update(extra_fields)
        if context_text:
            extra["context"] = context_text
        if max_lines is not None:
            extra["max_lines"] = max_lines
        if has_en_ref:
            en_val = lookup_lang("English")
            if en_val:
                extra["reference"] = {"English": en_val}

        prefix = ""
        text_for_unit = raw_source
        if kind in ("message", "textstore"):
            nw = split_name_window(raw_source)
            if nw is not None:
                prefix, name_plain, text_for_unit = nw
                extra["name_window"] = {"name": _clean_surrogates(name_plain)}
                extra["legacy_sources"] = [_clean_surrogates(encode(raw_source))]

        if context == "choice":
            text_for_unit, conditions = split_conditions(text_for_unit)
            if conditions:
                extra["conditions"] = _clean_surrogates(conditions)
                if kind == "choice":
                    extra["legacy_sources"] = [_clean_surrogates(encode(raw_source))]
        if kind in ("message", "scroll", "choice"):
            text_for_unit = fix_typed_breaks(text_for_unit, " " if kind == "choice" else "\n")

        encoded = encode(text_for_unit)
        source_has_surrogate = _SURROGATE_RE.search(encoded) is not None
        raw_has_surrogate = source_has_surrogate or (_SURROGATE_RE.search(raw_source) is not None)
        if source_has_surrogate:
            encoded = _SURROGATE_RE.sub("\ufffd", encoded)
        if prefix and _SURROGATE_RE.search(prefix):
            prefix = _SURROGATE_RE.sub("\ufffd", prefix)
        if _SURROGATE_RE.search(key):
            key = _SURROGATE_RE.sub("\ufffd", key)
        for ek in ("srd", "srd_custom", "context", "pattern", "name", "object"):
            ev = extra.get(ek)
            if isinstance(ev, str) and _SURROGATE_RE.search(ev):
                extra[ek] = _SURROGATE_RE.sub("\ufffd", ev)
        ref = extra.get("reference")
        if isinstance(ref, dict):
            for rk, rv in list(ref.items()):
                if isinstance(rv, str) and _SURROGATE_RE.search(rv):
                    ref[rk] = _SURROGATE_RE.sub("\ufffd", rv)
        if raw_has_surrogate:
            extra["surrogate"] = True

        return TextUnit(
            mod_id=mod_id,
            kind=kind,
            key=key,
            source=encoded,
            prefix=prefix,
            context=context,
            extra=extra,
            translatable=(
                not source_has_surrogate
                and not raw_has_surrogate
                and is_translatable(encoded)
                and not looks_like_script(text_for_unit)
            ),
        )

    @staticmethod
    def _with_speaker_names(mod_id: str, units_iter: Iterator[TextUnit]) -> Iterator[TextUnit]:
        speaker_legacy: dict[str, list[str]] = {}
        speaker_lang: dict[str, str] = {}
        for u in units_iter:
            yield u
            nw = u.extra.get("name_window") if isinstance(u.extra, dict) else None
            if isinstance(nw, dict):
                name_plain = nw.get("name")
                if isinstance(name_plain, str) and name_plain:
                    lst = speaker_legacy.setdefault(name_plain, [])
                    if name_plain not in speaker_lang:
                        sl = u.extra.get("source_lang")
                        if isinstance(sl, str) and sl:
                            speaker_lang[name_plain] = sl
                    leg = u.extra.get("legacy_sources")
                    if isinstance(leg, list):
                        for s in leg:
                            if isinstance(s, str) and s and len(lst) < 5 and s not in lst:
                                lst.append(s)
        for name_plain, legacy_sources in speaker_legacy.items():
            src = encode(name_plain)
            has_surr = _SURROGATE_RE.search(src) is not None
            if has_surr:
                src = _SURROGATE_RE.sub("\ufffd", src)
            extra: dict = {"legacy_sources": legacy_sources}
            if name_plain in speaker_lang:
                extra["source_lang"] = speaker_lang[name_plain]
            yield TextUnit(
                mod_id=mod_id,
                kind="speaker_name",
                key=f"names/{_clean_surrogates(name_plain)}",
                source=src,
                context="Speaker name shown in the message name box",
                extra=extra,
                translatable=not has_surr and is_translatable(src),
            )

    def _iter_event_list(
        self,
        cmd_list: list,
        mod_id: str,
        key_prefix: str,
        rel_file: str,
        is_mz: bool,
        srd_active: bool,
        orig_lang: str,
        chosen_lang: str,
        has_en_ref: bool,
        srd_trans: dict[str, dict],
        text_vars: set[int] | None = None,
    ) -> Iterator[TextUnit]:
        msg_table = srd_trans["msg"]
        cmd_table = srd_trans["cmd"]
        n = len(cmd_list)
        # Plain-text context lines (in the actual source language of the units):
        prev_msg_ctx = ""  # previous message/scroll, for the next message/scroll
        choice_ctx = ""    # last message/scroll since the previous 102, for choices
        ci = 0
        while ci < n:
            cmd = cmd_list[ci]
            if not isinstance(cmd, dict):
                ci += 1
                continue
            code = cmd.get("code")
            params = cmd.get("parameters")
            if not isinstance(params, list):
                params = []

            if code == 101:
                mz_speaker = params[4] if is_mz and len(params) > 4 and isinstance(params[4], str) else ""
                if is_mz and not srd_active and len(params) > 4 and isinstance(params[4], str):
                    u_spk = self._make_unit(
                        mod_id, "speaker", f"{key_prefix}/i{ci}/speaker", params[4], "name",
                        rel_file, orig_lang, chosen_lang, False,
                    )
                    if u_spk is not None:
                        yield u_spk
                lines: list[str] = []
                end_ci = ci + 1
                while end_ci < n and isinstance(cmd_list[end_ci], dict) and cmd_list[end_ci].get("code") == 401:
                    p401 = cmd_list[end_ci].get("parameters")
                    line = p401[0] if isinstance(p401, list) and p401 and isinstance(p401[0], str) else ""
                    lines.append(line)
                    end_ci += 1
                if lines:
                    joined = "\n".join(lines)
                    u_msg = self._make_unit(
                        mod_id, "message", f"{key_prefix}/i{ci}", joined, "dialogue",
                        rel_file, orig_lang, chosen_lang, has_en_ref,
                        srd_key=joined, srd_table=msg_table, max_lines=4,
                        context_text=prev_msg_ctx,
                    )
                    if u_msg is not None:
                        if params and isinstance(params[0], str) and params[0]:
                            u_msg.extra["face"] = True          # less room per line (deploy wraps)
                        clean_spk = _clean_surrogates(mz_speaker.strip())
                        if clean_spk:
                            u_msg.extra["speaker"] = clean_spk
                        prev_msg_ctx = choice_ctx = context_line(
                            u_msg.prefix + decode(u_msg.source), speaker=clean_spk
                        )
                        yield u_msg
                ci = end_ci
                continue

            if code == 105:
                lines = []
                end_ci = ci + 1
                while end_ci < n and isinstance(cmd_list[end_ci], dict) and cmd_list[end_ci].get("code") == 405:
                    p405 = cmd_list[end_ci].get("parameters")
                    line = p405[0] if isinstance(p405, list) and p405 and isinstance(p405[0], str) else ""
                    lines.append(line)
                    end_ci += 1
                if lines:
                    joined = "\n".join(lines)
                    u_scr = self._make_unit(
                        mod_id, "scroll", f"{key_prefix}/i{ci}", joined, "dialogue",
                        rel_file, orig_lang, chosen_lang, has_en_ref,
                        srd_key=joined, srd_table=msg_table,
                        context_text=prev_msg_ctx,
                    )
                    if u_scr is not None:
                        prev_msg_ctx = choice_ctx = context_line(decode(u_scr.source))
                        yield u_scr
                ci = end_ci
                continue

            if code == 122 and text_vars and not srd_active and len(params) > 4 and params[3] == 4:
                # "Control Variables" with a script that is only a string, into variables the game
                # shows through \V[n] (status screens, name boxes …) and no script reads
                literal = js_string_literal(params[4])
                ids = range(params[0], params[1] + 1) if isinstance(params[0], int) and isinstance(params[1], int) else ()
                if literal and re.search(r"[^\W\d_]", literal) and ids and all(i in text_vars for i in ids):
                    u_var = self._make_unit(
                        mod_id, "variable", f"{key_prefix}/i{ci}/var", literal,
                        "Text stored in a game variable and shown through \\V[n] (status screen, name box …)",
                        rel_file, orig_lang, chosen_lang, False,
                    )
                    if u_var is not None:
                        yield u_var
                ci += 1
                continue

            if code == 102:
                choices = params[0] if params and isinstance(params[0], list) else []
                for c_idx, ch in enumerate(choices):
                    if isinstance(ch, str):
                        u_ch = self._make_unit(
                            mod_id, "choice", f"{key_prefix}/i{ci}/c{c_idx}", ch, "choice",
                            rel_file, orig_lang, chosen_lang, has_en_ref,
                            srd_key=ch, srd_table=cmd_table,
                            alt_lookup=lambda lang, ch=ch: _choice_lookup(srd_trans, ch, lang),
                            context_text=choice_ctx,
                        )
                        if u_ch is not None:
                            yield u_ch
                choice_ctx = ""
                ci += 1
                continue

            ci += 1

    def _iter_dialogue(self, install: GameInstall, settings: dict | None, mod_id: str = "dialogue") -> Iterator[TextUnit]:
        return self._with_speaker_names(mod_id, self._iter_dialogue_units(install, settings, mod_id=mod_id))

    def _iter_dialogue_units(
        self, install: GameInstall, settings: dict | None, mod_id: str = "dialogue"
    ) -> Iterator[TextUnit]:
        root = install.path
        orig_lang, chosen_lang, has_en_ref = _resolve_source_language(install, settings)
        srd_active = bool(install.extra.get("srd"))
        is_mz = install.extra.get("engine") == "MZ"
        srd_trans = _load_srd_translations(root) if (srd_active and (chosen_lang != orig_lang or has_en_ref)) else {
            "msg": {}, "cmd": {}, "terms": {}, "custom": {}
        }
        text_vars = None if srd_active else _shown_text_variables(root)

        for fname in _map_files(root):
            rel = f"data/{fname}"
            try:
                data = _read_json(root, rel)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if not srd_active:
                disp = data.get("displayName")
                if isinstance(disp, str):
                    u_map = self._make_unit(
                        mod_id, "mapname", f"{fname}/displayName", disp, "map name",
                        rel, orig_lang, chosen_lang, False,
                    )
                    if u_map is not None:
                        yield u_map
            events = data.get("events")
            if not isinstance(events, list):
                continue
            for ei, ev in enumerate(events):
                if not isinstance(ev, dict):
                    continue
                pages = ev.get("pages")
                if not isinstance(pages, list):
                    continue
                for pi, page in enumerate(pages):
                    if not isinstance(page, dict):
                        continue
                    cmd_list = page.get("list")
                    if isinstance(cmd_list, list):
                        yield from self._iter_event_list(
                            cmd_list, mod_id, f"{fname}/e{ei}/p{pi}", rel,
                            is_mz, srd_active, orig_lang, chosen_lang, has_en_ref, srd_trans, text_vars,
                        )

        ce_rel = "data/CommonEvents.json"
        try:
            ce_data = _read_json(root, ce_rel)
        except (OSError, ValueError):
            ce_data = None
        if isinstance(ce_data, list):
            for ei, ce in enumerate(ce_data):
                if not isinstance(ce, dict):
                    continue
                cmd_list = ce.get("list")
                if isinstance(cmd_list, list):
                    yield from self._iter_event_list(
                        cmd_list, mod_id, f"CommonEvents.json/e{ei}", ce_rel,
                        is_mz, srd_active, orig_lang, chosen_lang, has_en_ref, srd_trans, text_vars,
                    )

        tr_rel = "data/Troops.json"
        try:
            tr_data = _read_json(root, tr_rel)
        except (OSError, ValueError):
            tr_data = None
        if isinstance(tr_data, list):
            for ei, troop in enumerate(tr_data):
                if not isinstance(troop, dict):
                    continue
                pages = troop.get("pages")
                if not isinstance(pages, list):
                    continue
                for pi, page in enumerate(pages):
                    if not isinstance(page, dict):
                        continue
                    cmd_list = page.get("list")
                    if isinstance(cmd_list, list):
                        yield from self._iter_event_list(
                            cmd_list, mod_id, f"Troops.json/e{ei}/p{pi}", tr_rel,
                            is_mz, srd_active, orig_lang, chosen_lang, has_en_ref, srd_trans, text_vars,
                        )

    def _iter_database(self, install: GameInstall, settings: dict | None, mod_id: str = "database") -> Iterator[TextUnit]:
        root = install.path
        orig_lang, chosen_lang, has_en_ref = _resolve_source_language(install, settings)
        srd_active = bool(install.extra.get("srd"))
        need_srd_lookup = srd_active and (chosen_lang != orig_lang or has_en_ref)
        srd_trans = _load_srd_translations(root) if need_srd_lookup else {"msg": {}, "cmd": {}, "terms": {}, "custom": {}}
        srd_terms = srd_trans["terms"]
        srd_custom = srd_trans["custom"]
        srd_cmd = srd_trans["cmd"]

        def custom_lookup_for(raw_text: str, *, allow_cmd: bool = False):
            if not need_srd_lookup:
                return None

            def _lookup(lang_name: str) -> str:
                lang_dict = srd_custom.get(lang_name)
                if isinstance(lang_dict, dict):
                    v = _valid_custom_value(lang_dict.get(raw_text))
                    if v:
                        return v
                if allow_cmd:
                    cmd_entry = srd_cmd.get(raw_text)
                    if isinstance(cmd_entry, dict):
                        v2 = cmd_entry.get(lang_name)
                        if isinstance(v2, str) and v2:
                            return v2
                return ""

            return _lookup

        # 1. Database JSON files
        for fname in DB_FILES:
            rel = f"data/{fname}"
            try:
                db_list = _read_json(root, rel)
            except (OSError, ValueError):
                continue
            if not isinstance(db_list, list):
                continue
            for idx, entry in enumerate(db_list):
                if not isinstance(entry, dict):
                    continue
                note_str = entry.get("note") if isinstance(entry.get("note"), str) else ""
                notes = parse_notetags(note_str) if need_srd_lookup and note_str else None
                name_ctx = ""
                for fld in DB_FIELDS:
                    val = entry.get(fld)
                    if not isinstance(val, str):
                        continue
                    if fld in ("name", "nickname"):
                        ctx = "name"
                    elif fld in ("description", "profile"):
                        ctx = "description"
                    else:
                        ctx = "dialogue"
                    u = self._make_unit(
                        mod_id, "db", f"{fname}/{idx}/{fld}", val, ctx,
                        rel, orig_lang, chosen_lang, has_en_ref,
                        notetag_map=notes, notetag_field=fld,
                        context_text="" if fld in ("name", "nickname") else name_ctx,
                    )
                    if u is not None:
                        if fld == "name":
                            name_ctx = context_line(decode(u.source))
                        yield u

        # 2. System.json
        sys_rel = "data/System.json"
        try:
            sys_data = _read_json(root, sys_rel)
        except (OSError, ValueError):
            sys_data = None
        if not isinstance(sys_data, dict):
            return

        for scalar_key, ctx in (("gameTitle", "name"), ("currencyUnit", "term")):
            val = sys_data.get(scalar_key)
            if isinstance(val, str):
                u = self._make_unit(
                    mod_id, "term", f"System.json/{scalar_key}", val, ctx,
                    sys_rel, orig_lang, chosen_lang, has_en_ref if srd_active else False,
                    alt_lookup=custom_lookup_for(val),
                    extra_fields={"srd_custom": val} if srd_active else None,
                )
                if u is not None:
                    yield u

        for arr_name in SYSTEM_LIST_FIELDS:
            arr = sys_data.get(arr_name)
            if isinstance(arr, list):
                for i, val in enumerate(arr):
                    if isinstance(val, str):
                        u = self._make_unit(
                            mod_id, "term", f"System.json/{arr_name}/{i}", val, "term",
                            sys_rel, orig_lang, chosen_lang, has_en_ref if srd_active else False,
                            alt_lookup=custom_lookup_for(val),
                            extra_fields={"srd_custom": val} if srd_active else None,
                        )
                        if u is not None:
                            yield u

        terms = sys_data.get("terms")
        if not isinstance(terms, dict):
            return

        basic = terms.get("basic")
        if isinstance(basic, list):
            for i, val in enumerate(basic):
                if isinstance(val, str):
                    u = self._make_unit(
                        mod_id, "term", f"System.json/terms.basic/{i}", val, "term",
                        sys_rel, orig_lang, chosen_lang, has_en_ref,
                        srd_key=f"basic-{i}", srd_table=srd_terms,
                    )
                    if u is not None:
                        yield u

        commands = terms.get("commands")
        if isinstance(commands, list):
            for i, val in enumerate(commands):
                if isinstance(val, str):
                    u = self._make_unit(
                        mod_id, "term", f"System.json/terms.commands/{i}", val, "term",
                        sys_rel, orig_lang, chosen_lang, has_en_ref if srd_active else False,
                        alt_lookup=custom_lookup_for(val, allow_cmd=True),
                        extra_fields={"srd_custom": val} if srd_active else None,
                    )
                    if u is not None:
                        yield u

        params = terms.get("params")
        if isinstance(params, list):
            for i, val in enumerate(params):
                if isinstance(val, str):
                    u = self._make_unit(
                        mod_id, "term", f"System.json/terms.params/{i}", val, "term",
                        sys_rel, orig_lang, chosen_lang, has_en_ref,
                        srd_key=f"param-{i}", srd_table=srd_terms,
                    )
                    if u is not None:
                        yield u

        messages = terms.get("messages")
        if isinstance(messages, dict):
            for mkey, val in messages.items():
                if isinstance(mkey, str) and isinstance(val, str):
                    u = self._make_unit(
                        mod_id, "term", f"System.json/terms.messages/{mkey}", val, "term",
                        sys_rel, orig_lang, chosen_lang, has_en_ref,
                        srd_key=f"message-{mkey}", srd_table=srd_terms,
                    )
                    if u is not None:
                        yield u

    def _iter_interface(self, install: GameInstall, settings: dict | None, mod_id: str = "interface") -> Iterator[TextUnit]:
        if not install.extra.get("srd"):
            return
        root = install.path
        orig_lang, chosen_lang, has_en_ref = _resolve_source_language(install, settings)
        custom = _load_srd_translations(root)["custom"]
        if not custom:
            return
        rel = "data/Translations.json"

        # 1. Union of literal custom keys across all language dicts in stable order (excluding "_regex")
        seen_keys: dict[str, None] = {}
        for lang_dict in custom.values():
            if isinstance(lang_dict, dict):
                for k in lang_dict:
                    if isinstance(k, str) and k != "_regex":
                        seen_keys.setdefault(k, None)

        for raw_key in seen_keys:
            def lookup_custom(lang_name: str, rk: str = raw_key) -> str:
                ld = custom.get(lang_name)
                return _valid_custom_value(ld.get(rk)) if isinstance(ld, dict) else ""

            u = self._make_unit(
                mod_id, "custom", f"custom/{raw_key}", raw_key, "term",
                rel, orig_lang, chosen_lang, has_en_ref,
                srd_key=raw_key, alt_lookup=lookup_custom,
            )
            if u is not None:
                yield u

        # 2. _regex entries whose pattern has a letter and NO regex metacharacters
        regex_lists = [
            ld["_regex"]
            for ld in custom.values()
            if isinstance(ld, dict) and isinstance(ld.get("_regex"), list)
        ]
        max_len = max((len(lst) for lst in regex_lists), default=0)
        for i in range(max_len):
            found_pat: str | None = None
            found_flags: str = ""
            for lst in regex_lists:
                if i < len(lst):
                    item = lst[i]
                    if (
                        isinstance(item, list)
                        and len(item) >= 3
                        and isinstance(item[0], str)
                        and isinstance(item[1], str)
                    ):
                        found_pat = item[0]
                        found_flags = item[1]
                        break
            if found_pat is None:
                continue
            if not any(c.isalpha() for c in found_pat) or any(c in _REGEX_META for c in found_pat):
                continue

            def lookup_regex(lang_name: str, idx: int = i) -> str:
                ld = custom.get(lang_name)
                if not isinstance(ld, dict):
                    return ""
                rl = ld.get("_regex")
                if not isinstance(rl, list) or idx >= len(rl):
                    return ""
                entry = rl[idx]
                if isinstance(entry, list) and len(entry) >= 3 and isinstance(entry[2], str) and entry[2]:
                    return entry[2]
                return ""

            u = self._make_unit(
                mod_id, "custom_regex", f"custom_regex/{i}", found_pat, "term",
                rel, orig_lang, chosen_lang, has_en_ref,
                alt_lookup=lookup_regex,
                extra_fields={"index": i, "pattern": found_pat, "flags": found_flags},
            )
            if u is not None:
                yield u

    def _iter_textstore(self, install: GameInstall, settings: dict | None, mod_id: str = "textstore") -> Iterator[TextUnit]:
        return self._with_speaker_names(mod_id, self._iter_textstore_units(install, settings, mod_id=mod_id))

    def _iter_textstore_units(
        self, install: GameInstall, settings: dict | None, mod_id: str = "textstore"
    ) -> Iterator[TextUnit]:
        if not install.extra.get("srd"):
            return
        root = install.path
        if "TextStore" not in active_plugins(_read_optional(root, "js/plugins.js")):
            return
        rel = "js/plugins/TextStore.js"
        raw_ts = _read_optional(root, rel)
        parsed = parse_textstore(raw_ts)
        if parsed is None:
            return
        orig_objs, en_objs = parsed
        orig_lang, chosen_lang, has_en_ref = _resolve_source_language(install, settings)

        for obj_name, entries in orig_objs.items():
            en_entries = en_objs.get(obj_name, {})
            ctx = "choice" if obj_name == "choice" else ("term" if obj_name == "system" else "dialogue")
            max_ln = 4 if obj_name == "text" else None
            prev_ts_ctx = ""
            for prop_key, orig_val in entries.items():
                def lookup_ts(lang_name: str, en_map: dict = en_entries, pk: str = prop_key) -> str:
                    if lang_name == "English":
                        v = en_map.get(pk)
                        if isinstance(v, str) and v.strip():
                            return v
                    return ""

                u = self._make_unit(
                    mod_id, "textstore", f"TextStore/{obj_name}/{prop_key}", orig_val, ctx,
                    rel, orig_lang, chosen_lang, has_en_ref,
                    alt_lookup=lookup_ts,
                    extra_fields={"object": obj_name, "name": prop_key},
                    max_lines=max_ln,
                    context_text=prev_ts_ctx,
                )
                if u is not None:
                    prev_ts_ctx = context_line(u.prefix + decode(u.source))
                    yield u

    def _iter_quests(self, install: GameInstall, settings: dict | None, mod_id: str = "quests") -> Iterator[TextUnit]:
        if not install.extra.get("srd"):
            return
        root = install.path
        if "JEF_QuestLocalization" not in active_plugins(_read_optional(root, "js/plugins.js")):
            return
        ru_rel = "data/Quests_ru.json"
        try:
            quests_ru = _read_json(root, ru_rel)
        except (OSError, ValueError):
            return
        if not isinstance(quests_ru, list) or not quests_ru:
            return

        orig_lang, chosen_lang, has_en_ref = _resolve_source_language(install, settings)
        need_en = chosen_lang == "English" or has_en_ref
        quests_en: list = []
        if need_en:
            try:
                loaded_en = _read_json(root, "data/Quests_en.json")
                if isinstance(loaded_en, list):
                    quests_en = loaded_en
            except (OSError, ValueError):
                quests_en = []

        cats_en = quests_en[0] if quests_en and isinstance(quests_en[0], list) else []
        en_by_id: dict = {}
        for qe in quests_en[1:]:
            if isinstance(qe, dict) and "id" in qe:
                en_by_id[qe["id"]] = qe

        # Categories at index 0
        if isinstance(quests_ru[0], list):
            for i, cat in enumerate(quests_ru[0]):
                if not isinstance(cat, str):
                    continue
                en_cat = cats_en[i] if i < len(cats_en) and isinstance(cats_en[i], str) else ""

                def lookup_cat(lang_name: str, ev: str = en_cat) -> str:
                    return _norm_newlines(ev) if lang_name == "English" and ev.strip() else ""

                u = self._make_unit(
                    mod_id, "quest", f"Quests/cat/{i}", _norm_newlines(cat), "name",
                    ru_rel, orig_lang, chosen_lang, has_en_ref,
                    alt_lookup=lookup_cat,
                )
                if u is not None:
                    yield u

        # Quest objects at indices 1..
        for q in quests_ru[1:]:
            if not isinstance(q, dict) or "id" not in q or q["id"] is None:
                continue
            qid = q["id"]
            en_q = en_by_id.get(qid)
            en_q_dict = en_q if isinstance(en_q, dict) else {}
            quest_name_ctx = ""

            for fld, ctx in (("name", "name"), ("desc", "description")):
                val = q.get(fld)
                if not isinstance(val, str):
                    continue
                en_val = en_q_dict.get(fld) if isinstance(en_q_dict.get(fld), str) else ""

                def lookup_qfld(lang_name: str, ev: str = en_val) -> str:
                    return _norm_newlines(ev) if lang_name == "English" and ev.strip() else ""

                u = self._make_unit(
                    mod_id, "quest", f"Quests/{qid}/{fld}", _norm_newlines(val), ctx,
                    ru_rel, orig_lang, chosen_lang, has_en_ref,
                    alt_lookup=lookup_qfld,
                    context_text=quest_name_ctx if fld == "desc" else "",
                )
                if u is not None:
                    if fld == "name":
                        quest_name_ctx = context_line(decode(u.source))
                    yield u

            steps = q.get("steps")
            en_steps = en_q_dict.get("steps") if isinstance(en_q_dict.get("steps"), list) else []
            if isinstance(steps, list):
                for j, step in enumerate(steps):
                    if not (isinstance(step, list) and step and isinstance(step[0], str)):
                        continue
                    en_step = (
                        en_steps[j][0]
                        if j < len(en_steps) and isinstance(en_steps[j], list) and en_steps[j] and isinstance(en_steps[j][0], str)
                        else ""
                    )

                    def lookup_qstep(lang_name: str, ev: str = en_step) -> str:
                        return _norm_newlines(ev) if lang_name == "English" and ev.strip() else ""

                    u = self._make_unit(
                        mod_id, "quest", f"Quests/{qid}/step{j}", _norm_newlines(step[0]), "dialogue",
                        ru_rel, orig_lang, chosen_lang, has_en_ref,
                        alt_lookup=lookup_qstep,
                        context_text=quest_name_ctx,
                    )
                    if u is not None:
                        yield u

    def migrate_translation(self, unit: TextUnit, legacy_source: str, legacy_dst: str) -> str | None:
        if unit is None or not isinstance(legacy_source, str) or not isinstance(legacy_dst, str):
            return None
        if not legacy_source or not legacy_dst:
            return None
        if unit.kind in ("message", "textstore") and unit.prefix:
            src_split = split_name_window(decode(legacy_source))
            if src_split is None or encode(src_split[2]) != unit.source:
                return None
            dst_split = split_name_window(decode(legacy_dst))
            res = encode(dst_split[2]) if dst_split is not None else legacy_dst
            return res if res and res.strip() else None
        if unit.kind == "choice" and unit.extra.get("conditions"):
            res = strip_translated_conditions(decode(legacy_dst), unit.extra["conditions"])
            return encode(res) if res and res.strip() else None
        if unit.kind == "speaker_name":
            if not unit.source:
                return None
            src_split = split_name_window(decode(legacy_source))
            if src_split is None or src_split[1] != decode(unit.source):
                return None
            dst_name = find_name_window_speaker(decode(legacy_dst))
            if not dst_name or dst_name == decode(unit.source):
                # Missing or left untranslated by the model: let the name be translated anew.
                return None
            res = encode(dst_name)
            return res if res and res.strip() else None
        return None

    @staticmethod
    def _resolve_unit_dst(u: TextUnit, memory: TranslationMemory) -> str | None:
        if u.kind == "speaker_name":
            return None
        if u.translatable:
            line = memory.translation(u.source)
            if line is None:
                return None
        elif u.prefix and not u.extra.get("surrogate") and not looks_like_script(decode(u.source)):
            # Nothing to translate in the line itself (e.g. only the name window): keep the line,
            # but still write the translated speaker name when there is one.
            line = u.source
        else:
            return None
        dst = decode(line)
        if u.prefix:
            nw_meta = u.extra.get("name_window") if isinstance(u.extra, dict) else None
            if isinstance(nw_meta, dict) and isinstance(nw_meta.get("name"), str):
                name_plain = nw_meta["name"]
            else:
                parsed_nw = split_name_window(u.prefix)
                name_plain = parsed_nw[1] if parsed_nw is not None else ""
            raw_name_dst = memory.translation(encode(name_plain)) if name_plain else None
            if not u.translatable and raw_name_dst is None:
                return None
            if name_plain:
                name_dst = decode(raw_name_dst) if raw_name_dst is not None else name_plain
                prefix_dst = render_name_window(u.prefix, name_plain, name_dst)
            else:
                prefix_dst = u.prefix
            dst = prefix_dst + dst
        return dst + u.extra.get("conditions", "")

    @staticmethod
    def _percent_placeholders_ok(u: TextUnit, dst: str, bad_examples: list[str]) -> bool:
        src_pct = Counter(_PCT_DIGIT_RE.findall(u.prefix + decode(u.source)))
        dst_pct = Counter(_PCT_DIGIT_RE.findall(dst))
        if src_pct == dst_pct:
            return True
        lost = list((src_pct - dst_pct).elements())
        added = list((dst_pct - src_pct).elements())
        parts: list[str] = []
        if lost:
            parts.append(f"the translation lost {', '.join(lost)}")
        if added:
            parts.append(f"unexpected {', '.join(added)}")
        bad_examples.append(f"{u.key} ({'; '.join(parts)})")
        return False

    # ------------------------------------------------------------------- build
    def build(
        self,
        install: GameInstall,
        units: dict[str, list[TextUnit]],
        mods: dict[str, ModInfo],
        memory: TranslationMemory,
        lang: str,
        settings: dict,
        backup_dir: str = "",
    ) -> BuildResult:
        if not isinstance(lang, str) or not _SAFE_CODE_RE.fullmatch(lang):
            raise ValueError(f"Invalid language code: {lang!r}")
        target_name = self.languages.get(lang)
        if not target_name:
            raise ValueError(f"{self.name} has no language for {lang!r}")
        root = install.path
        if not root or not os.path.isdir(root):
            raise ValueError(f"Game root does not exist: {root!r}")
        settings = settings if isinstance(settings, dict) else {}
        if install.extra.get("srd"):
            return self._build_srd(install, units, mods, memory, lang, target_name, settings)
        return self._build_inplace(install, units, mods, memory, settings)

    def _build_srd(
        self,
        install: GameInstall,
        units: dict[str, list[TextUnit]],
        mods: dict[str, ModInfo],
        memory: TranslationMemory,
        lang: str,
        target_name: str,
        settings: dict,
    ) -> BuildResult:
        root = install.path
        raw_plugins = _read(root, "js/plugins.js")
        srd_cfg = read_srd_config(raw_plugins)
        if not srd_cfg.active:
            raise ValueError("SRD_TranslationEngine is not active in js/plugins.js")
        if target_name == srd_cfg.source_language:
            raise ValueError(
                f"Target language {target_name!r} equals the game's original language {srd_cfg.source_language!r}"
            )
        overlay_stem = f"Lokingual_{lang}"
        if not _SAFE_CODE_RE.fullmatch(overlay_stem):
            raise ValueError(f"Invalid overlay filename stem: {overlay_stem!r}")

        try:
            raw_trans = _read(root, "data/Translations.json")
            trans_data = json.loads(raw_trans.decode("utf-8-sig"))
            if not isinstance(trans_data, dict):
                trans_data = {}
        except FileNotFoundError:
            trans_data = {}
        for section in ("msg", "cmd", "terms", "custom"):
            if not isinstance(trans_data.get(section), dict):
                trans_data[section] = {}

        wrapper, warnings = _Wrapper.for_game(root, settings, units, memory)
        srd_json_changed = False
        db_edits: dict[str, dict[int, dict[str, str]]] = {}
        ts_edits: dict[str, dict[str, str]] = {}
        quest_edits: list[tuple[str, TextUnit, str]] = []
        regex_edits: dict[int, tuple[str, str, str]] = {}
        seen_srd: set[tuple[str, str]] = set()
        counts_by_mod: dict[str, int] = {}
        bad_pct: list[str] = []

        def bump(mid: str) -> None:
            counts_by_mod[mid] = counts_by_mod.get(mid, 0) + 1

        for mod_id, mod_units in units.items():
            for u in mod_units:
                dst = self._resolve_unit_dst(u, memory)
                if dst is None:
                    continue
                if not self._percent_placeholders_ok(u, dst, bad_pct):
                    continue

                if u.kind in ("message", "scroll"):
                    srd_key = u.extra.get("srd")
                    if not isinstance(srd_key, str):
                        continue
                    entry = trans_data["msg"].setdefault(srd_key, {})
                    if isinstance(entry, dict):
                        entry[target_name] = wrapper.text(dst, bool(u.extra.get("face"))) if u.kind == "message" else dst
                        srd_json_changed = True
                        if ("msg", srd_key) not in seen_srd:
                            seen_srd.add(("msg", srd_key))
                            bump(mod_id)

                elif u.kind == "choice":
                    srd_key = u.extra.get("srd")
                    if not isinstance(srd_key, str):
                        continue
                    entry = trans_data["cmd"].setdefault(srd_key, {})
                    if isinstance(entry, dict):
                        entry[target_name] = dst
                        srd_json_changed = True
                        if ("cmd", srd_key) not in seen_srd:
                            seen_srd.add(("cmd", srd_key))
                            bump(mod_id)

                elif u.kind == "term":
                    srd_key = u.extra.get("srd")
                    if isinstance(srd_key, str):
                        entry = trans_data["terms"].setdefault(srd_key, {})
                        if isinstance(entry, dict):
                            entry[target_name] = dst
                            srd_json_changed = True
                            if ("terms", srd_key) not in seen_srd:
                                seen_srd.add(("terms", srd_key))
                                bump(mod_id)
                        continue
                    srd_cust = u.extra.get("srd_custom")
                    if isinstance(srd_cust, str):
                        cdict = trans_data["custom"].setdefault(target_name, {})
                        if isinstance(cdict, dict):
                            cdict[srd_cust] = dst
                            srd_json_changed = True
                            if ("custom", srd_cust) not in seen_srd:
                                seen_srd.add(("custom", srd_cust))
                                bump(mod_id)

                elif u.kind == "custom":
                    raw_key = u.extra.get("srd")
                    if not isinstance(raw_key, str) and u.key.startswith("custom/"):
                        raw_key = u.key[len("custom/") :]
                    if isinstance(raw_key, str):
                        cdict = trans_data["custom"].setdefault(target_name, {})
                        if isinstance(cdict, dict):
                            cdict[raw_key] = dst
                            srd_json_changed = True
                            if ("custom", raw_key) not in seen_srd:
                                seen_srd.add(("custom", raw_key))
                                bump(mod_id)

                elif u.kind == "custom_regex":
                    idx = self._parse_regex_index(u)
                    if idx is None:
                        continue
                    pat, flg = self._lookup_regex_meta(u, idx, trans_data["custom"])
                    if pat is None or flg is None:
                        continue
                    regex_edits[idx] = (pat, flg, dst)
                    srd_json_changed = True
                    if ("custom_regex", str(idx)) not in seen_srd:
                        seen_srd.add(("custom_regex", str(idx)))
                        bump(mod_id)

                elif u.kind == "db":
                    parsed = self._parse_db_key(u.key, u.extra.get("file"))
                    if parsed is None:
                        continue
                    rel_file, item_idx, fld = parsed
                    _checked_paths(root, rel_file)
                    db_edits.setdefault(rel_file, {}).setdefault(item_idx, {})[fld] = dst
                    bump(mod_id)

                elif u.kind == "textstore":
                    obj_name = u.extra.get("object")
                    prop_key = u.extra.get("name")
                    if not (isinstance(obj_name, str) and isinstance(prop_key, str)):
                        parts = u.key.split("/", 2)
                        if len(parts) == 3 and parts[0] == "TextStore":
                            obj_name, prop_key = parts[1], parts[2]
                    if isinstance(obj_name, str) and obj_name and isinstance(prop_key, str) and prop_key:
                        ts_edits.setdefault(obj_name, {})[prop_key] = dst.replace("\\", "\x1b")
                        bump(mod_id)

                elif u.kind == "quest":
                    quest_edits.append((mod_id, u, dst))

        if regex_edits:
            other_lens = [
                len(d["_regex"])
                for k, d in trans_data["custom"].items()
                if k != target_name and isinstance(d, dict) and isinstance(d.get("_regex"), list)
            ]
            max_len = max(other_lens + [max(regex_edits) + 1], default=0)
            cdict = trans_data["custom"].setdefault(target_name, {})
            if isinstance(cdict, dict):
                cdict["_regex"] = [
                    [regex_edits[i][0], regex_edits[i][1], regex_edits[i][2]] if i in regex_edits else None
                    for i in range(max_len)
                ]

        # Build DATA.db overlay structure (no DB files modified on disk)
        db_overlay: dict[str, dict[str, dict[str, str]]] = {}
        for rel_file, by_idx in sorted(db_edits.items()):
            fname = os.path.basename(rel_file)
            global_name = DB_GLOBALS.get(fname)
            if not global_name:
                continue
            try:
                db_list = _read_json(root, rel_file)
            except (OSError, ValueError):
                continue
            if not isinstance(db_list, list):
                continue
            for item_idx, tr_fields in sorted(by_idx.items()):
                if not (0 <= item_idx < len(db_list)) or not isinstance(db_list[item_idx], dict) or not tr_fields:
                    continue
                entry = db_list[item_idx]
                note_str = entry.get("note") if isinstance(entry.get("note"), str) else ""
                nt_flds = notetag_fields(note_str)
                out_fields: dict[str, str] = {}
                for fld in DB_FIELDS:
                    orig_val = entry.get(fld)
                    if isinstance(orig_val, str) and (fld in tr_fields or fld in nt_flds):
                        out_fields[fld] = tr_fields.get(fld, orig_val)
                if out_fields:
                    db_overlay.setdefault(global_name, {})[str(item_idx)] = out_fields

        if bad_pct:
            warnings.append(
                f"{len(bad_pct)} translation(s) skipped because %1/%2 placeholders differed "
                f"(original text kept): {'; '.join(bad_pct[:3])}"
            )

        staged: dict[str, bytes] = {}

        # Build Quests_<code>.json if any quest units were translated
        quests_rel: str | None = None
        if quest_edits:
            try:
                quests_data = _read_json(root, "data/Quests_ru.json")
            except (OSError, ValueError):
                quests_data = None
            if isinstance(quests_data, list) and quests_data:
                applied_q = self._apply_quests(quests_data, quest_edits, counts_by_mod)
                if applied_q > 0:
                    quests_rel = f"data/Quests_{lang}.json"
                    staged[quests_rel] = _compact_json_bytes(quests_data)

        # Assemble overlay data if needed
        overlay_data: dict = {}
        if db_overlay:
            overlay_data["db"] = db_overlay
        if ts_edits:
            overlay_data["textstore"] = ts_edits
        if quests_rel:
            overlay_data["quests"] = quests_rel
        need_overlay = srd_json_changed or bool(overlay_data)
        if need_overlay:
            img_fallbacks = _image_fallbacks(root, target_name, srd_cfg.languages)
            if img_fallbacks:
                overlay_data["images"] = img_fallbacks

        if srd_json_changed:
            staged["data/Translations.json"] = _compact_json_bytes(trans_data)

        if need_overlay:
            set_default = bool(settings.get("srd_set_default", True))
            new_plugins, lang_index = update_plugins_js(
                raw_plugins,
                target_name,
                set_default=set_default,
                overlay_name=overlay_stem,
            )
            overlay_rel = f"js/plugins/{overlay_stem}.js"
            overlay_js = render_overlay_js(target_name, lang_index, overlay_data)
            staged[overlay_rel] = overlay_js.encode("utf-8")
            staged["js/plugins.js"] = new_plugins

        _commit_staged_files(root, staged, warnings)

        summary: list[tuple[str, int]] = []
        total = 0
        for mod_id in units:
            n = counts_by_mod.get(mod_id, 0)
            if n:
                mod_name = mods[mod_id].name if mod_id in mods else mod_id
                summary.append((mod_name, n))
                total += n

        orig_dir = os.path.join(root, ORIG_DIR_NAME)
        return BuildResult(
            output_path=root,
            entries=total,
            mods=summary,
            backup_path=orig_dir if os.path.isdir(orig_dir) else "",
            warnings=warnings,
        )

    def _build_inplace(
        self,
        install: GameInstall,
        units: dict[str, list[TextUnit]],
        mods: dict[str, ModInfo],
        memory: TranslationMemory,
        settings: dict,
    ) -> BuildResult:
        root = install.path
        wrapper, warnings = _Wrapper.for_game(root, settings, units, memory)
        candidates: list[tuple[str, str, TextUnit, str]] = []

        for mod_id, mod_units in units.items():
            for u in mod_units:
                dst = self._resolve_unit_dst(u, memory)
                if dst is None:
                    continue
                rel_file = u.extra.get("file")
                if not isinstance(rel_file, str):
                    continue
                norm, _, _ = _checked_paths(root, rel_file)
                candidates.append((norm, mod_id, u, dst))

        per_file: dict[str, list[tuple[str, TextUnit, str]]] = {}
        bad_pct: list[str] = []
        if candidates:
            current_units: dict[tuple[str, str], tuple[str, str, str]] = {}
            for mid in ("dialogue", "database"):
                for cu in self.extract(install, ModInfo(mid, mid, root), settings):
                    current_units[(cu.kind, cu.key)] = (cu.source, cu.prefix, cu.extra.get("conditions", ""))
            stale_skipped = 0
            for norm, mod_id, u, dst in candidates:
                cur = current_units.get((u.kind, u.key))
                if cur is None or cur[0] != u.source or (u.prefix and cur[1] != u.prefix) \
                        or cur[2] != u.extra.get("conditions", ""):
                    stale_skipped += 1
                    continue
                if not self._percent_placeholders_ok(u, dst, bad_pct):
                    continue
                per_file.setdefault(norm, []).append((mod_id, u, dst))
            if stale_skipped:
                warnings.append(
                    f"{stale_skipped} texts do not match the game any more (game update?) – scan again"
                )
        if bad_pct:
            warnings.append(
                f"{len(bad_pct)} translation(s) skipped because %1/%2 placeholders differed "
                f"(original text kept): {'; '.join(bad_pct[:3])}"
            )

        staged: dict[str, bytes] = {}
        counts_by_mod: dict[str, int] = {}

        for rel_file in sorted(per_file):
            try:
                raw_orig = _peek(root, rel_file)
            except FileNotFoundError:
                continue
            data = json.loads(raw_orig.decode("utf-8-sig"))
            del raw_orig
            edits = per_file[rel_file]
            fname = os.path.basename(rel_file)
            before = sum(counts_by_mod.values())
            if fname == "System.json" and isinstance(data, dict):
                self._apply_inplace_system(data, edits, counts_by_mod)
            elif fname in DB_FILES and isinstance(data, list):
                self._apply_inplace_db(data, edits, counts_by_mod)
            else:
                self._apply_inplace_events(fname, data, edits, counts_by_mod, wrapper=wrapper)
            if sum(counts_by_mod.values()) > before:
                staged[rel_file] = _compact_json_bytes(data)
            del data

        _commit_staged_files(root, staged, warnings)

        summary: list[tuple[str, int]] = []
        total = 0
        for mod_id in units:
            n = counts_by_mod.get(mod_id, 0)
            if n:
                mod_name = mods[mod_id].name if mod_id in mods else mod_id
                summary.append((mod_name, n))
                total += n

        orig_dir = os.path.join(root, ORIG_DIR_NAME)
        return BuildResult(
            output_path=root,
            entries=total,
            mods=summary,
            backup_path=orig_dir if os.path.isdir(orig_dir) else "",
            warnings=warnings,
        )

    @staticmethod
    def _parse_regex_index(u: TextUnit) -> int | None:
        idx = u.extra.get("index")
        if isinstance(idx, int) and idx >= 0:
            return idx
        if u.key.startswith("custom_regex/"):
            try:
                val = int(u.key[len("custom_regex/") :])
                return val if val >= 0 else None
            except ValueError:
                return None
        return None

    @staticmethod
    def _lookup_regex_meta(u: TextUnit, idx: int, custom_section: dict) -> tuple[str | None, str | None]:
        pat = u.extra.get("pattern")
        flg = u.extra.get("flags")
        if isinstance(pat, str) and isinstance(flg, str):
            return pat, flg
        for ld in custom_section.values():
            if isinstance(ld, dict) and isinstance(ld.get("_regex"), list):
                rl = ld["_regex"]
                if idx < len(rl) and isinstance(rl[idx], list) and len(rl[idx]) >= 3:
                    p, f = rl[idx][0], rl[idx][1]
                    if isinstance(p, str) and isinstance(f, str):
                        return p, f
        return None, None

    @staticmethod
    def _apply_quests(quests_data: list, edits: list[tuple[str, TextUnit, str]], counts: dict[str, int]) -> int:
        by_id: dict[str, dict] = {}
        for q in quests_data[1:]:
            if isinstance(q, dict) and "id" in q and q["id"] is not None:
                by_id[str(q["id"])] = q

        applied = 0
        for mod_id, u, dst in edits:
            parts = u.key.split("/")
            if len(parts) != 3 or parts[0] != "Quests":
                continue
            if parts[1] == "cat":
                try:
                    c_idx = int(parts[2])
                except ValueError:
                    continue
                if isinstance(quests_data[0], list) and 0 <= c_idx < len(quests_data[0]):
                    quests_data[0][c_idx] = dst
                    counts[mod_id] = counts.get(mod_id, 0) + 1
                    applied += 1
                continue

            q = by_id.get(parts[1])
            if q is None:
                continue
            fld = parts[2]
            if fld in ("name", "desc") and isinstance(q.get(fld), str):
                q[fld] = dst
                counts[mod_id] = counts.get(mod_id, 0) + 1
                applied += 1
            elif fld.startswith("step"):
                try:
                    s_idx = int(fld[4:])
                except ValueError:
                    continue
                steps = q.get("steps")
                if (
                    isinstance(steps, list)
                    and 0 <= s_idx < len(steps)
                    and isinstance(steps[s_idx], list)
                    and steps[s_idx]
                ):
                    steps[s_idx][0] = dst
                    counts[mod_id] = counts.get(mod_id, 0) + 1
                    applied += 1
        return applied

    @staticmethod
    def _parse_db_key(key: str, rel_file: str | None) -> tuple[str, int, str] | None:
        parts = key.split("/")
        if len(parts) != 3:
            return None
        fname, idx_s, fld = parts
        if fname not in DB_FILES or fld not in DB_FIELDS:
            return None
        try:
            idx = int(idx_s)
        except ValueError:
            return None
        rel = rel_file if isinstance(rel_file, str) and rel_file else f"data/{fname}"
        if os.path.basename(rel) != fname:
            return None
        return rel, idx, fld

    @staticmethod
    def _apply_inplace_db(db_list: list, edits: list[tuple[str, TextUnit, str]], counts: dict[str, int]) -> None:
        for mod_id, u, dst in edits:
            if u.kind != "db":
                continue
            parts = u.key.split("/")
            if len(parts) != 3:
                continue
            try:
                idx = int(parts[1])
            except ValueError:
                continue
            fld = parts[2]
            if 0 <= idx < len(db_list) and isinstance(db_list[idx], dict) and fld in DB_FIELDS:
                db_list[idx][fld] = dst
                counts[mod_id] = counts.get(mod_id, 0) + 1

    @staticmethod
    def _apply_inplace_system(sys_data: dict, edits: list[tuple[str, TextUnit, str]], counts: dict[str, int]) -> None:
        for mod_id, u, dst in edits:
            if u.kind != "term" or not u.key.startswith("System.json/"):
                continue
            tail = u.key[len("System.json/") :]
            if tail in ("gameTitle", "currencyUnit"):
                sys_data[tail] = dst
                counts[mod_id] = counts.get(mod_id, 0) + 1
                continue
            head, sep, rest = tail.partition("/")
            if not sep:
                continue
            if head in SYSTEM_LIST_FIELDS:
                arr = sys_data.get(head)
                try:
                    idx = int(rest)
                except ValueError:
                    continue
                if isinstance(arr, list) and 0 <= idx < len(arr):
                    arr[idx] = dst
                    counts[mod_id] = counts.get(mod_id, 0) + 1
            elif head in ("terms.basic", "terms.commands", "terms.params"):
                sub = head.split(".", 1)[1]
                terms = sys_data.get("terms")
                arr = terms.get(sub) if isinstance(terms, dict) else None
                try:
                    idx = int(rest)
                except ValueError:
                    continue
                if isinstance(arr, list) and 0 <= idx < len(arr):
                    arr[idx] = dst
                    counts[mod_id] = counts.get(mod_id, 0) + 1
            elif head == "terms.messages" and rest:
                terms = sys_data.get("terms")
                msgs = terms.get("messages") if isinstance(terms, dict) else None
                if isinstance(msgs, dict) and rest in msgs:
                    msgs[rest] = dst
                    counts[mod_id] = counts.get(mod_id, 0) + 1

    @staticmethod
    def _apply_inplace_events(
        fname: str,
        data,
        edits: list[tuple[str, TextUnit, str]],
        counts: dict[str, int],
        *,
        wrapper: _Wrapper | None = None,
    ) -> None:
        grouped: dict[tuple, dict[int, list[tuple[str, TextUnit, str, str]]]] = {}
        for mod_id, u, dst in edits:
            if u.kind == "mapname" and u.key == f"{fname}/displayName":
                if isinstance(data, dict) and isinstance(data.get("displayName"), str):
                    data["displayName"] = dst
                    counts[mod_id] = counts.get(mod_id, 0) + 1
                continue
            parts = u.key.split("/")
            if not parts or parts[0] != fname:
                continue
            try:
                if fname == "CommonEvents.json":
                    if len(parts) < 3 or not parts[1].startswith("e") or not parts[2].startswith("i"):
                        continue
                    list_key = ("ce", int(parts[1][1:]))
                    ci = int(parts[2][1:])
                    sub = parts[3] if len(parts) > 3 else ""
                else:
                    if len(parts) < 4 or not parts[1].startswith("e") or not parts[2].startswith("p") or not parts[3].startswith("i"):
                        continue
                    list_key = ("tr" if fname == "Troops.json" else "map", int(parts[1][1:]), int(parts[2][1:]))
                    ci = int(parts[3][1:])
                    sub = parts[4] if len(parts) > 4 else ""
            except ValueError:
                continue
            grouped.setdefault(list_key, {}).setdefault(ci, []).append((mod_id, u, dst, sub))

        for list_key, by_ci in grouped.items():
            cmd_list = RpgMakerPlugin._resolve_cmd_list(data, list_key)
            if not isinstance(cmd_list, list):
                continue
            for ci in sorted(by_ci, reverse=True):
                if not (0 <= ci < len(cmd_list)) or not isinstance(cmd_list[ci], dict):
                    continue
                cmd = cmd_list[ci]
                code = cmd.get("code")
                for mod_id, u, dst, sub in by_ci[ci]:
                    if u.kind == "speaker" and sub == "speaker" and code == 101:
                        params = cmd.get("parameters")
                        if isinstance(params, list) and len(params) > 4:
                            params[4] = dst
                            counts[mod_id] = counts.get(mod_id, 0) + 1
                    elif u.kind in ("message", "scroll") and not sub and code in (101, 105):
                        line_code = 401 if code == 101 else 405
                        end_ci = ci + 1
                        while (
                            end_ci < len(cmd_list)
                            and isinstance(cmd_list[end_ci], dict)
                            and cmd_list[end_ci].get("code") == line_code
                        ):
                            end_ci += 1
                        indent = (
                            cmd_list[ci + 1].get("indent", 0)
                            if end_ci > ci + 1 and isinstance(cmd_list[ci + 1], dict)
                            else cmd.get("indent", 0)
                        )
                        if wrapper is not None and u.kind == "message" and code == 101:
                            p101 = cmd.get("parameters")
                            has_face = bool(isinstance(p101, list) and p101 and isinstance(p101[0], str) and p101[0])
                            msgs = wrapper.messages(dst, has_face)
                        else:
                            msgs = [dst.split("\n")]
                        new_cmds = [{"code": line_code, "indent": indent, "parameters": [line]} for line in msgs[0]]
                        for more in msgs[1:]:          # too long for one window: more messages, same settings
                            new_cmds.append({"code": 101, "indent": cmd.get("indent", 0),
                                             "parameters": cmd.get("parameters")})
                            new_cmds += [{"code": line_code, "indent": indent, "parameters": [line]} for line in more]
                        cmd_list[ci + 1 : end_ci] = new_cmds
                        counts[mod_id] = counts.get(mod_id, 0) + 1
                    elif u.kind == "variable" and sub == "var" and code == 122:
                        params = cmd.get("parameters")
                        if isinstance(params, list) and len(params) > 4 and params[3] == 4:
                            params[4] = js_string(dst)
                            counts[mod_id] = counts.get(mod_id, 0) + 1
                    elif u.kind == "choice" and sub.startswith("c") and code == 102:
                        try:
                            c_idx = int(sub[1:])
                        except ValueError:
                            continue
                        params = cmd.get("parameters")
                        choices = params[0] if isinstance(params, list) and params and isinstance(params[0], list) else None
                        if choices is None or not (0 <= c_idx < len(choices)):
                            continue
                        choices[c_idx] = dst
                        base_indent = cmd.get("indent", 0)
                        for k in range(ci + 1, len(cmd_list)):
                            ck = cmd_list[k]
                            if not isinstance(ck, dict):
                                continue
                            ind = ck.get("indent", 0)
                            if ind < base_indent:
                                break
                            if ind > base_indent:
                                continue
                            ck_code = ck.get("code")
                            if ck_code == 402:
                                pk = ck.get("parameters")
                                if isinstance(pk, list) and len(pk) >= 2 and pk[0] == c_idx:
                                    pk[1] = dst
                            elif ck_code == 403:
                                continue
                            else:
                                break
                        counts[mod_id] = counts.get(mod_id, 0) + 1

    @staticmethod
    def _resolve_cmd_list(data, list_key: tuple) -> list | None:
        kind = list_key[0]
        if kind == "ce":
            ei = list_key[1]
            if isinstance(data, list) and 0 <= ei < len(data) and isinstance(data[ei], dict):
                lst = data[ei].get("list")
                return lst if isinstance(lst, list) else None
            return None
        ei, pi = list_key[1], list_key[2]
        events = data.get("events") if kind == "map" and isinstance(data, dict) else (data if kind == "tr" else None)
        if not isinstance(events, list) or not (0 <= ei < len(events)) or not isinstance(events[ei], dict):
            return None
        pages = events[ei].get("pages")
        if not isinstance(pages, list) or not (0 <= pi < len(pages)) or not isinstance(pages[pi], dict):
            return None
        lst = pages[pi].get("list")
        return lst if isinstance(lst, list) else None
