"""Plugin registry. Plugins are found via the ``lokingual.plugins`` entry point."""
from __future__ import annotations

import sys
from importlib.metadata import entry_points

from .base import GameInstall, GamePlugin  # noqa: F401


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
    if "rimworld" not in found:                 # running from source without install
        from .rimworld import RimWorldPlugin
        found["rimworld"] = RimWorldPlugin()
    if "rpgmaker" not in found:
        from .rpgmaker import RpgMakerPlugin
        found["rpgmaker"] = RpgMakerPlugin()
    if "renpy" not in found:
        from .renpy import RenPyPlugin
        found["renpy"] = RenPyPlugin()
    if "antoolkit" not in found:
        from .antoolkit import ANToolkitPlugin
        found["antoolkit"] = ANToolkitPlugin()
    if "godot" not in found:
        from .godot import GodotPlugin
        found["godot"] = GodotPlugin()
    return found
