"""API keys: stored in the OS keyring, never in config files or logs.

Linux: Secret Service (GNOME Keyring / KWallet), Windows: Credential Manager.
Fallback for headless use: environment variable LOKINGUAL_KEY_<PROVIDER>.
"""
from __future__ import annotations

import os
import re

from .errors import LokingualError

SERVICE = "lokingual"
last_error: str | None = None


class SecretsError(LokingualError):
    """The system keyring is not available or refused the operation."""


def env_name(provider: str) -> str:
    return "LOKINGUAL_KEY_" + re.sub(r"[^A-Z0-9]", "_", provider.upper())


_env_name = env_name


def has_env_key(provider: str) -> bool:
    """True if an API key for ``provider`` is set via its LOKINGUAL_KEY_<PROVIDER> env var."""
    return bool(os.environ.get(_env_name(provider)))


def get_key(provider: str) -> str:
    global last_error
    last_error = None
    env = os.environ.get(_env_name(provider))
    if env:
        return env
    try:
        return _keyring_key(provider)
    except SecretsError as e:
        last_error = str(e)
        return ""


def _keyring_key(provider: str) -> str:
    """The key stored in the keyring only (no environment fallback). Raises SecretsError on failure."""
    try:
        import keyring
        return keyring.get_password(SERVICE, provider) or ""
    except SecretsError:
        raise
    except Exception as e:
        raise SecretsError(f"Could not read the key from the system keyring ({backend_name()}): {e}") from None


def set_key(provider: str, key: str) -> None:
    try:
        import keyring
        keyring.set_password(SERVICE, provider, key)
    except Exception as e:
        raise SecretsError(f"Could not store the key in the system keyring ({backend_name()}): {e}. "
                           f"Alternative: set the environment variable {_env_name(provider)}.") from None


def delete_key(provider: str) -> None:
    try:
        import keyring
        keyring.delete_password(SERVICE, provider)
    except Exception as e:
        if type(e).__name__ == "PasswordDeleteError":     # nothing stored – fine
            return
        raise SecretsError(f"Could not remove the key from the system keyring: {e}") from None


def copy_key(source: str, target: str) -> bool:
    """Copy the API key of provider ``source`` to provider ``target`` (keyring).
    Returns False if ``source`` has no key in the keyring – a key that only lives in the
    LOKINGUAL_KEY_* environment variable is never written to the keyring. Raises SecretsError
    if the keyring refuses."""
    key = _keyring_key(source)
    if not key:
        return False
    set_key(target, key)
    return True


def backend_name() -> str:
    try:
        import keyring
        return type(keyring.get_keyring()).__module__.rsplit(".", 1)[-1]
    except Exception as e:
        return f"unavailable ({e})"
