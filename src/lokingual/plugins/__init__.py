"""Plugin registry. Plugins are found via the ``lokingual.plugins`` entry point."""
from __future__ import annotations

from importlib.metadata import entry_points

from .base import GameInstall, GamePlugin  # noqa: F401


def load_plugins() -> dict[str, GamePlugin]:
    found: dict[str, GamePlugin] = {}
    try:
        for ep in entry_points(group="lokingual.plugins"):
            cls = ep.load()
            found[cls.id] = cls()
    except Exception:
        pass
    if "rimworld" not in found:                 # running from source without install
        from .rimworld import RimWorldPlugin
        found["rimworld"] = RimWorldPlugin()
    return found
