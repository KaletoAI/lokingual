"""Plugin registry. Plugins are found via the ``lokingual.plugins`` entry point."""
from __future__ import annotations

import importlib
import sys
from importlib.metadata import entry_points

from .base import GameInstall, GamePlugin  # noqa: F401

# Built-in fallback when running from source without installed entry points (matches pyproject.toml).
BUILTIN_PLUGINS = (
    ("rimworld", "lokingual.plugins.rimworld", "RimWorldPlugin"),
    ("rpgmaker", "lokingual.plugins.rpgmaker", "RpgMakerPlugin"),
    ("renpy", "lokingual.plugins.renpy", "RenPyPlugin"),
    ("antoolkit", "lokingual.plugins.antoolkit", "ANToolkitPlugin"),
    ("godot", "lokingual.plugins.godot", "GodotPlugin"),
    ("unityi2", "lokingual.plugins.unityi2", "UnityI2Plugin"),
    ("unityloc", "lokingual.plugins.unityloc", "UnityLocalizationPlugin"),
    ("sinisistar2", "lokingual.plugins.sinisistar2", "SiNiSistar2Plugin"),
    ("unreal", "lokingual.plugins.unreal", "UnrealPlugin"),
    ("conan", "lokingual.plugins.conan", "ConanPlugin"),
)


def load_plugins() -> dict[str, GamePlugin]:
    found: dict[str, GamePlugin] = {}
    try:
        eps = entry_points(group="lokingual.plugins")
    except Exception as e:
        msg = str(e).splitlines()[0] if str(e) else type(e).__name__
        print(f"Warning: failed to query plugin entry points: {type(e).__name__}: {msg}", file=sys.stderr)
        eps = ()
    for ep in eps:
        ep_name = getattr(ep, "name", None) or repr(ep)
        try:
            cls = ep.load()
            if not isinstance(cls, type) or not issubclass(cls, GamePlugin) or cls is GamePlugin:
                print(f"Warning: plugin entry point '{ep_name}' skipped: {cls!r} is not a GamePlugin subclass",
                      file=sys.stderr)
                continue
            plugin = cls()
            found[plugin.id] = plugin
        except Exception as e:
            msg = str(e).splitlines()[0] if str(e) else type(e).__name__
            print(f"Warning: plugin entry point '{ep_name}' failed: {type(e).__name__}: {msg}", file=sys.stderr)
    for pid, module, cls_name in BUILTIN_PLUGINS:
        if pid in found:
            continue
        try:
            cls = getattr(importlib.import_module(module), cls_name)
            plugin = cls()
            found[plugin.id] = plugin
        except Exception as e:
            msg = str(e).splitlines()[0] if str(e) else type(e).__name__
            print(f"Warning: built-in plugin '{pid}' failed: {type(e).__name__}: {msg}", file=sys.stderr)
    return found
