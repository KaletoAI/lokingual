"""Settings and data locations (Linux: XDG, Windows: %APPDATA%)."""
from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import sys
import unicodedata
from urllib.parse import urlsplit

from .errors import CREDENTIALS_IN_URL_MSG, LokingualError
from .length import DEFAULT_TIERS, tiers_to_config

APP = "lokingual"
_LANG_RE = re.compile(r"\A[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*\Z")


def has_url_credentials(url: str) -> bool:
    """True if ``url`` embeds userinfo (``user:pass@`` or ``token@``)."""
    s = (url or "").strip()
    if not s:
        return False
    try:
        parts = urlsplit(s)
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            return True
    except ValueError:
        pass
    rest = s.split("://", 1)[1] if "://" in s else (s[2:] if s.startswith("//") else s)
    return "@" in rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]


def config_dir() -> str:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA", os.path.expanduser("~"))
    else:
        base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(base, APP)


def data_dir() -> str:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    else:
        base = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    return os.path.join(base, APP)


DEFAULTS = {
    "target_language": "de",
    "batch_tokens": 2000,
    "length_limit": True,       # send max translation length per string (by source-length tier)
    "length_tiers": tiers_to_config(DEFAULT_TIERS),
    "theme": "system",
    # name -> {"url": str, "model": str, "price": {"in": float, "out": float} (USD per 1M tokens, optional),
    #          "context": int (optional)}. One provider = one model; the API key lives in the keyring
    #          under the provider name.
    "providers": {},
    "default_provider": "",
    # game id -> settings. Single-instance plugins: game id = plugin id ({"added": True, ...}).
    # Game instances of a multi-instance plugin: "<plugin id>:<slug>" -> {"plugin", "title", "game_path", ...}
    "games": {},
}

GAME_ID_SEP = ":"
SLUG_MAX = 40


def game_plugin_id(game_id: str) -> str:
    """Plugin id of a game id (the part before ":"; the id itself for single-instance plugins)."""
    return str(game_id or "").split(GAME_ID_SEP, 1)[0]


def is_instance_id(game_id: str) -> bool:
    return GAME_ID_SEP in str(game_id or "")


def is_multi_instance(plugin) -> bool:
    return bool(getattr(plugin, "multi_instance", False))


def game_slug(title: str) -> str:
    """Lowercase ASCII slug of a game title: [a-z0-9-], other characters -> "-", at most 40
    characters, "game" when nothing is left."""
    s = unicodedata.normalize("NFKD", str(title or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9-]+", "-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    s = s[:SLUG_MAX].strip("-")
    return s or "game"


def game_data_dir(game_id: str) -> str:
    """Folder with all files of a game (memory, scan, backups): ``data_dir()/<plugin id>`` for
    single-instance plugins, ``data_dir()/<plugin id>/games/<slug>`` for game instances."""
    pid = game_plugin_id(game_id)
    if is_instance_id(game_id):
        return os.path.join(data_dir(), pid, "games", str(game_id).split(GAME_ID_SEP, 1)[1])
    return os.path.join(data_dir(), pid)


def norm_path(path: str) -> str:
    """Comparable form of a folder path (absolute, real, case-normalised on Windows)."""
    try:
        return os.path.normcase(os.path.realpath(os.path.expanduser(str(path or "").strip())))
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(str(path or "")))


def _games_of(cfg: dict) -> dict:
    games = cfg.get("games")
    if not isinstance(games, dict):
        games = cfg["games"] = {}
    return games


def instance_ids(cfg: dict, plugins: dict) -> list[str]:
    """Ids of the configured game instances whose plugin is loaded (unsorted)."""
    games = cfg.get("games") if isinstance(cfg.get("games"), dict) else {}
    return [gid for gid, entry in games.items()
            if is_instance_id(gid) and isinstance(entry, dict) and game_plugin_id(gid) in plugins]


def game_display_name(cfg: dict, plugins: dict, game_id: str) -> str:
    """"<plugin name> – <title>" for game instances, the plugin name otherwise."""
    plugin = plugins.get(game_plugin_id(game_id))
    pname = (getattr(plugin, "name", "") or game_plugin_id(game_id)) if plugin is not None else str(game_id)
    if not is_instance_id(game_id):
        return pname
    games = cfg.get("games") if isinstance(cfg.get("games"), dict) else {}
    entry = games.get(game_id) if isinstance(games.get(game_id), dict) else {}
    title = entry.get("title") if isinstance(entry.get("title"), str) and entry.get("title").strip() else \
        str(game_id).split(GAME_ID_SEP, 1)[1]
    return f"{pname} – {title.strip()}"


def is_game_added(cfg: dict, plugin_id: str) -> bool:
    """True when the single-instance plugin ``plugin_id`` was added (``games[pid]["added"] is True``)."""
    games = cfg.get("games") if isinstance(cfg.get("games"), dict) else {}
    entry = games.get(plugin_id)
    return isinstance(entry, dict) and entry.get("added") is True


def game_ids(cfg: dict, plugins: dict) -> list[str]:
    """Selectable games: the ids of the added single-instance plugins and of the game instances
    whose plugin is loaded, sorted by display name."""
    single = [pid for pid, p in plugins.items() if not is_multi_instance(p) and is_game_added(cfg, pid)]
    ids = single + instance_ids(cfg, plugins)
    return sorted(ids, key=lambda g: (game_display_name(cfg, plugins, g).casefold(), g))


def find_game_by_path(cfg: dict, plugin_id: str, path: str) -> str | None:
    """Id of the game instance of ``plugin_id`` whose folder is ``path`` (normalised), or None."""
    want = norm_path(path)
    games = cfg.get("games") if isinstance(cfg.get("games"), dict) else {}
    for gid, entry in games.items():
        if is_instance_id(gid) and game_plugin_id(gid) == plugin_id and isinstance(entry, dict) \
                and isinstance(entry.get("game_path"), str) and norm_path(entry["game_path"]) == want:
            return gid
    return None


def _scan_install(game_id: str) -> str | None:
    """Game folder recorded in ``game_data_dir(game_id)/scan.json``, or None when absent/unreadable."""
    from .fsutil import long_path
    scan_path = long_path(os.path.join(game_data_dir(game_id), "scan.json"))
    try:
        with open(scan_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    install = data.get("install") if isinstance(data, dict) else None
    return install if isinstance(install, str) and install.strip() else None


def new_instance_id(cfg: dict, plugin_id: str, title: str, path: str | os.PathLike[str] = "") -> str:
    """"<plugin id>:<slug>" not used by any configured game or another game's data folder
    ("-2", "-3" … appended)."""
    taken = set(cfg.get("games") or {}) if isinstance(cfg.get("games"), dict) else set()
    raw_path = os.fspath(path) if isinstance(path, os.PathLike) else path
    want = norm_path(raw_path) if isinstance(raw_path, str) and raw_path.strip() else ""

    def is_taken(gid: str) -> bool:
        if gid in taken:
            return True
        if not want:
            return False
        # Removed games keep their data folder on disk; only the same game folder may reuse it.
        other = _scan_install(gid)
        return other is not None and norm_path(other) != want

    base = game_slug(title)
    gid, n = f"{plugin_id}{GAME_ID_SEP}{base}", 1
    while is_taken(gid):
        n += 1
        gid = f"{plugin_id}{GAME_ID_SEP}{base}-{n}"
    return gid


def install_title(install, path: str = "") -> str:
    """Display title of a found game: ``install.extra["title"]``, else the folder name."""
    extra = getattr(install, "extra", None) or {}
    title = extra.get("title") if isinstance(extra, dict) else None
    if isinstance(title, str) and title.strip():
        return title.strip()
    folder = getattr(install, "path", "") or path
    return os.path.basename(os.path.normpath(folder)) if folder else "game"


def add_game_instance(cfg: dict, plugin, install, settings: dict | None = None) -> str:
    """Create the config entry of a new game instance of ``plugin`` (``install.path`` = game root)
    and return its id. ``settings`` are copied into the entry first (e.g. migrated ones)."""
    pid = plugin.id
    title = install_title(install)
    gid = new_instance_id(cfg, pid, title, getattr(install, "path", "") or "")
    entry = dict(settings or {})
    entry.update({"plugin": pid, "title": title, "game_path": install.path})
    _games_of(cfg)[gid] = entry
    return gid


def add_single_game(cfg: dict, plugin_id: str, game_path: str | None = None) -> str:
    """Mark the single-instance plugin ``plugin_id`` as added (keeps its other settings).
    Stores ``game_path`` only when given (otherwise clears any manual ``game_path``)."""
    games = _games_of(cfg)
    old = games.get(plugin_id)
    entry = dict(old) if isinstance(old, dict) else {}
    entry["added"] = True
    if game_path:
        entry["game_path"] = game_path
    else:
        entry.pop("game_path", None)
    games[plugin_id] = entry
    return plugin_id


def remove_game(cfg: dict, game_id: str) -> dict:
    """Remove an added game (its data folder is not touched). Game instances are dropped from
    ``games``; single-instance games get ``added: False`` (their other settings stay).
    Raises KeyError if the game is not added."""
    games = _games_of(cfg)
    if is_instance_id(game_id):
        if game_id not in games:
            raise KeyError(game_id)
        return games.pop(game_id)
    entry = games.get(game_id)
    if not isinstance(entry, dict) or entry.get("added") is not True:
        raise KeyError(game_id)
    entry["added"] = False
    return entry


_UNSET = object()
API_TYPES = ("openai", "anthropic")
PARALLEL_MIN, PARALLEL_MAX = 1, 32
RPM_MAX = 100000                 # requests per minute (provider limit); absent = no limit
PROVIDER_KEYS = ("url", "model", "price", "context", "temperature", "api", "parallel", "rpm")
LEGACY_KEYS = ("models", "prices", "price_per_1k")


def clean_price(value) -> dict | None:
    """{"in": float, "out": float} (USD per 1M tokens, finite, >= 0) or None."""
    if not isinstance(value, dict):
        return None
    out = {}
    for k in ("in", "out"):
        v = value.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            return None
        try:
            x = float(v)
        except ValueError:
            return None
        if not math.isfinite(x) or x < 0:
            return None
        out[k] = x
    return out


def clean_context(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


def clean_temperature(value):
    """Cleaned stored temperature: ``None`` (server default), ``float`` in ``0.0..2.0``, or ``_UNSET``."""
    if value is _UNSET:
        return _UNSET
    if value is None:
        return None
    if isinstance(value, bool):
        return _UNSET
    if isinstance(value, (int, float)):
        x = float(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            return _UNSET
        try:
            x = float(s)
        except ValueError:
            return _UNSET
    else:
        return _UNSET
    if not math.isfinite(x):
        return _UNSET
    return max(0.0, min(2.0, x))


def clean_api(value):
    """Cleaned stored API type: ``'openai'``, ``'anthropic'``, or ``_UNSET`` (absent/invalid)."""
    if isinstance(value, str) and value.strip().lower() in API_TYPES:
        return value.strip().lower()
    return _UNSET


def _to_int(value) -> int | None:
    """A whole number from an int, an integral float or a numeric string; None otherwise."""
    if value is _UNSET or value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def clean_parallel(value, default=_UNSET):
    """Cleaned parallel request count: ``int`` in ``1..32``, or ``default`` when absent/invalid."""
    n = _to_int(value)
    if n is None:
        return default
    return max(PARALLEL_MIN, min(PARALLEL_MAX, n))


def clean_rpm(value, default=_UNSET):
    """Cleaned requests-per-minute limit: ``int`` in ``1..RPM_MAX``, or ``default`` when absent,
    invalid or 0 (no limit)."""
    n = _to_int(value)
    if n is None or n <= 0:
        return default
    return min(RPM_MAX, n)


def short_model(model: str) -> str:
    """Last path segment of a model id: "anthropic/claude-x:free" -> "claude-x:free"."""
    m = (model or "").strip().rstrip("/")
    return m.rsplit("/", 1)[-1] or m


def make_provider(url: str, model: str = "", price=None, context=None, temperature=_UNSET,
                  api=_UNSET, parallel=_UNSET, rpm=_UNSET, **extra) -> dict:
    """A provider entry in the current schema (invalid price/context/temperature/api/parallel/rpm are dropped)."""
    clean_url = (url or "").strip()
    if has_url_credentials(clean_url):
        raise ValueError(CREDENTIALS_IN_URL_MSG)
    p = dict(extra)
    p["url"] = clean_url
    p["model"] = (model or "").strip()
    price, context = clean_price(price), clean_context(context)
    if price is not None:
        p["price"] = price
    if context is not None:
        p["context"] = context
    temp = clean_temperature(temperature)
    if temp is not _UNSET:
        p["temperature"] = temp
    clean_a = clean_api(api)
    if clean_a is not _UNSET:
        p["api"] = clean_a
    clean_p = clean_parallel(parallel)
    if clean_p is not _UNSET:
        p["parallel"] = clean_p
    clean_r = clean_rpm(rpm)
    if clean_r is not _UNSET:
        p["rpm"] = clean_r
    return p


def is_legacy_provider(data) -> bool:
    return isinstance(data, dict) and ("model" not in data or any(k in data for k in LEGACY_KEYS))


def unique_name(base: str, taken) -> str:
    """``base``, or ``base (2)``, ``base (3)`` … if that name is taken."""
    taken = set(taken)
    if base not in taken:
        return base
    n = 2
    while f"{base} ({n})" in taken:
        n += 1
    return f"{base} ({n})"


def duplicate_name(base: str, model: str, taken=()) -> str:
    """Suggested name for a copy of provider ``base`` using ``model``: "<base> · <short model>"."""
    short = short_model(model)
    return unique_name(f"{base} · {short}" if short else f"{base} (copy)", taken)


def split_legacy_provider(name: str, data: dict, taken) -> list[tuple[str, dict]]:
    """Old entry {url, models:[...], prices:{m: {in,out}}, context:{m: n}, price_per_1k} ->
    [(name, provider)] with one provider per model. The first model keeps ``name``."""
    if not isinstance(data, dict):
        return [(name, make_provider(""))]
    extra = {k: v for k, v in data.items() if k not in PROVIDER_KEYS and k not in LEGACY_KEYS}
    url = data.get("url") if isinstance(data.get("url"), str) else ""
    models = data.get("models")
    models = [m.strip() for m in models if isinstance(m, str) and m.strip()] if isinstance(models, list) else []
    if isinstance(data.get("model"), str) and data["model"].strip() and data["model"].strip() not in models:
        models.insert(0, data["model"].strip())
    models = list(dict.fromkeys(models)) or [""]
    prices = data.get("prices") if isinstance(data.get("prices"), dict) else {}
    contexts = data.get("context") if isinstance(data.get("context"), dict) else {}
    flat = None
    try:
        if data.get("price_per_1k") is not None and not isinstance(data.get("price_per_1k"), bool):
            x = float(data["price_per_1k"]) * 1000          # old: USD per 1k tokens (in and out alike)
            flat = {"in": x, "out": x} if math.isfinite(x) and x >= 0 else None
    except (TypeError, ValueError):
        flat = None
    single_price = data.get("price") if "price" in data else None
    single_ctx = data.get("context") if not isinstance(data.get("context"), dict) else None
    single_temp = data["temperature"] if "temperature" in data else _UNSET
    single_api = data["api"] if "api" in data else _UNSET
    single_parallel = data["parallel"] if "parallel" in data else _UNSET
    single_rpm = data["rpm"] if "rpm" in data else _UNSET
    out, taken = [], set(taken) - {name}
    for i, m in enumerate(models):
        price = clean_price(prices.get(m)) or (clean_price(single_price) if i == 0 else None) or flat
        ctx = clean_context(contexts.get(m)) or (clean_context(single_ctx) if i == 0 else None)
        new = name if i == 0 else duplicate_name(name, m, taken)
        taken.add(new)
        out.append((new, make_provider(url, m, price, ctx, temperature=single_temp, api=single_api,
                                       parallel=single_parallel, rpm=single_rpm, **extra)))
    return out


def backup_path(path: str) -> str:
    """``path`` if it does not exist yet, else ``path.2``, ``path.3`` … (never overwrite an older backup)."""
    candidate, n = path, 1
    while os.path.exists(candidate):
        n += 1
        candidate = f"{path}.{n}"
    return candidate


class Config(dict):
    """Settings. Old provider entries (several models per provider) are migrated on load to one
    provider per model; see ``migrated`` and ``keys_to_reenter`` afterwards."""

    def __init__(self, path: str | None = None):
        super().__init__(copy.deepcopy(DEFAULTS))
        self.path = path or os.path.join(config_dir(), "config.json")
        self.migrated: list[str] = []          # providers created by the last migration
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    loaded = json.load(f)
            except (OSError, UnicodeDecodeError) as e:
                raise LokingualError(f"cannot read config file {self.path}: {e}") from None
            except json.JSONDecodeError:
                raise LokingualError(f"config file {self.path} is not valid JSON – fix or delete it") from None
            if not isinstance(loaded, dict):
                raise LokingualError(f"config file {self.path} is not valid JSON – fix or delete it")
            self.update(loaded)
            lang = self.get("target_language")
            if not isinstance(lang, str) or not _LANG_RE.match(lang):
                print(f"Warning: invalid target_language {lang!r} in {self.path}; "
                      f"falling back to '{DEFAULTS['target_language']}'.", file=sys.stderr)
                self["target_language"] = DEFAULTS["target_language"]
            if self.migrate():
                try:
                    shutil.copy2(self.path, backup_path(self.path + ".before-migration"))
                    self.save()
                except OSError:
                    pass                       # read-only config: migrated again on the next load

    # ------------------------------------------------------------ migration
    def migrate(self) -> bool:
        """Convert old provider entries to one-provider-per-model. Copies the API key of the
        original provider to every new provider name; names whose key could not be copied are
        added to ``self["keys_to_reenter"]``. Idempotent. Returns True if anything changed."""
        from . import secrets
        providers = self.get("providers")
        if not isinstance(providers, dict):
            self["providers"] = {}
            return True
        if not any(is_legacy_provider(p) or not isinstance(p, dict) for p in providers.values()):
            return False
        new: dict[str, dict] = {}
        taken = set(providers)
        for name, data in providers.items():
            if isinstance(data, dict) and not is_legacy_provider(data):
                new[name] = data
                continue
            try:
                split = split_legacy_provider(name, data, taken | set(new))
            except ValueError:
                raise LokingualError(f"Provider '{name}': {CREDENTIALS_IN_URL_MSG}") from None
            for i, (pname, pdata) in enumerate(split):
                new[pname] = pdata
                taken.add(pname)
                if i == 0:
                    continue
                self.migrated.append(pname)
                try:
                    if not secrets.copy_key(name, pname) and secrets.get_key(name):
                        self.mark_key_missing(pname)   # key only in the environment: not persisted
                except secrets.SecretsError:
                    self.mark_key_missing(pname)
        self["providers"] = new
        return True

    def mark_key_missing(self, name: str) -> None:
        lst = self.setdefault("keys_to_reenter", [])
        if name not in lst:
            lst.append(name)

    def key_entered(self, name: str) -> None:
        """The user stored a key for ``name``: drop it from ``keys_to_reenter``."""
        lst = self.get("keys_to_reenter") or []
        if name in lst:
            lst.remove(name)
        if not lst:
            self.pop("keys_to_reenter", None)

    # ------------------------------------------------------------ providers
    def provider_names(self) -> list[str]:
        p = self.get("providers")
        return list(p) if isinstance(p, dict) else []

    def provider(self, name: str) -> dict:
        """The provider ``name`` in the current schema (a normalised copy; legacy entries that
        were put into memory without migration resolve to their first model). KeyError if unknown."""
        data = (self.get("providers") or {})[name]
        try:
            if is_legacy_provider(data) or not isinstance(data, dict):
                return split_legacy_provider(name, data, ())[0][1]
            temp = data["temperature"] if "temperature" in data else _UNSET
            api = data["api"] if "api" in data else _UNSET
            parallel = data["parallel"] if "parallel" in data else _UNSET
            rpm = data["rpm"] if "rpm" in data else _UNSET
            return make_provider(data.get("url", ""), data.get("model", ""), data.get("price"), data.get("context"),
                                 temperature=temp, api=api, parallel=parallel, rpm=rpm,
                                 **{k: v for k, v in data.items() if k not in PROVIDER_KEYS})
        except ValueError:
            # Surface hand-edited URL credentials without a traceback or leaking the URL.
            raise LokingualError(f"Provider '{name}': {CREDENTIALS_IN_URL_MSG}") from None

    def set_provider(self, name: str, url: str, model: str, price=None, context=None,
                     temperature=_UNSET, api=_UNSET, parallel=_UNSET, rpm=_UNSET) -> dict:
        """Add or replace a provider (does not save). Becomes default if there is none."""
        name = (name or "").strip()
        if not name:
            raise ValueError("provider name is empty")
        old = (self.get("providers") or {}).get(name)
        extra = {k: v for k, v in old.items() if k not in PROVIDER_KEYS and k not in LEGACY_KEYS} \
            if isinstance(old, dict) else {}
        p = make_provider(url, model, price, context, temperature=temperature, api=api, parallel=parallel, rpm=rpm,
                          **extra)
        self.setdefault("providers", {})[name] = p
        if not self.get("default_provider") or self.get("default_provider") not in self["providers"]:
            self["default_provider"] = name
        return p

    def duplicate_provider(self, source: str, new_name: str | None = None, model: str | None = None,
                           price=None, context=None, temperature=_UNSET, api=_UNSET,
                           parallel=_UNSET, rpm=_UNSET) -> tuple[str, bool]:
        """Copy provider ``source`` (url + API key in the keyring) as ``new_name`` (default:
        "<source> · <short model>", made unique), optionally with another model/price/context.
        Price and context are only kept when the model stays the same; temperature, api, parallel and rpm are copied.
        Does not save. Returns (new name, key_copied). If the keyring refused, the name is added to
        ``keys_to_reenter`` and key_copied is False."""
        from . import secrets
        src = self.provider(source)
        model = src["model"] if model is None else model.strip()
        same = model == src["model"]
        name = (new_name or "").strip() or duplicate_name(source, model, self.provider_names())
        if name in self.provider_names():
            raise ValueError(f"a provider named '{name}' already exists")
        if temperature is _UNSET and "temperature" in src:
            temperature = src["temperature"]
        if api is _UNSET and "api" in src:
            api = src["api"]
        if parallel is _UNSET and "parallel" in src:
            parallel = src["parallel"]
        if rpm is _UNSET and "rpm" in src:
            rpm = src["rpm"]
        self.set_provider(name, src["url"], model,
                          price if price is not None else (src.get("price") if same else None),
                          context if context is not None else (src.get("context") if same else None),
                          temperature=temperature, api=api, parallel=parallel, rpm=rpm)
        try:
            copied = secrets.copy_key(source, name)
            if not copied and secrets.get_key(source):
                self.mark_key_missing(name)            # key only in the environment: not persisted
        except secrets.SecretsError:
            self.mark_key_missing(name)
            copied = False
        return name, copied

    # ------------------------------------------------------------------ io
    def save(self) -> None:
        from .fsutil import atomic_write_json
        atomic_write_json(self.path, dict(self), indent=2)

    def game(self, plugin_id: str) -> dict:
        games = self.get("games")
        if not isinstance(games, dict):
            games = self["games"] = {}
        entry = games.get(plugin_id)
        if not isinstance(entry, dict):
            entry = games[plugin_id] = {}
        return entry

    # ------------------------------------------------------------ game instances
    def game_ids(self, plugins: dict) -> list[str]:
        return game_ids(self, plugins)

    def add_game_instance(self, plugin, install, settings: dict | None = None) -> str:
        return add_game_instance(self, plugin, install, settings)

    def remove_game(self, game_id: str) -> dict:
        return remove_game(self, game_id)
