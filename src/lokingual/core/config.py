"""Settings and data locations (Linux: XDG, Windows: %APPDATA%)."""
from __future__ import annotations

import json
import os
import sys

APP = "lokingual"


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
    "providers": {},            # name -> {"url": ..., "models": [...]}  (keys live in the keyring)
    "default_provider": "",
    "games": {},                # plugin id -> plugin specific settings
}


class Config(dict):
    def __init__(self, path: str | None = None):
        super().__init__(json.loads(json.dumps(DEFAULTS)))
        self.path = path or os.path.join(config_dir(), "config.json")
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.update(json.load(f))

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(dict(self), f, ensure_ascii=False, indent=2)

    def game(self, plugin_id: str) -> dict:
        return self.setdefault("games", {}).setdefault(plugin_id, {})
