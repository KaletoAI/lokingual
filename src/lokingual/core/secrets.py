"""API keys: stored in the OS keyring, never in config files or logs.

Linux: Secret Service (GNOME Keyring / KWallet), Windows: Credential Manager.
Fallback for headless use: environment variable LOKINGUAL_KEY_<PROVIDER>.
"""
from __future__ import annotations

import os
import re

SERVICE = "lokingual"


def _env_name(provider: str) -> str:
    return "LOKINGUAL_KEY_" + re.sub(r"[^A-Z0-9]", "_", provider.upper())


def get_key(provider: str) -> str:
    env = os.environ.get(_env_name(provider))
    if env:
        return env
    try:
        import keyring
        return keyring.get_password(SERVICE, provider) or ""
    except Exception:
        return ""


def set_key(provider: str, key: str) -> None:
    import keyring
    keyring.set_password(SERVICE, provider, key)


def delete_key(provider: str) -> None:
    import keyring
    try:
        keyring.delete_password(SERVICE, provider)
    except keyring.errors.PasswordDeleteError:
        pass


def backend_name() -> str:
    try:
        import keyring
        return type(keyring.get_keyring()).__module__.rsplit(".", 1)[-1]
    except Exception as e:
        return f"unavailable ({e})"
