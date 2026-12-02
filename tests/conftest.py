"""Safety net for the whole suite: the real system keyring, config and data are never touched in tests."""
import sys

import pytest

from _winenv import install_windows_env_mirror


@pytest.fixture(autouse=True)
def _isolate_windows_profile(tmp_path_factory, monkeypatch):
    """On Windows the app keeps config/data in %APPDATA%/%LOCALAPPDATA%, not in the XDG folders the
    tests redirect: send both to tmp and follow the tests' XDG settings."""
    if sys.platform != "win32":
        return
    profile = tmp_path_factory.mktemp("winprofile")   # not tmp_path: some tests list its contents
    appdata = profile / "appdata"
    localappdata = profile / "localappdata"
    appdata.mkdir()
    localappdata.mkdir()
    install_windows_env_mirror(monkeypatch, str(appdata), str(localappdata))


@pytest.fixture(autouse=True)
def _block_real_keyring(monkeypatch):
    try:
        import keyring
    except ImportError:
        return

    def blocked(*_a, **_k):
        raise RuntimeError("the real keyring is blocked in tests")
    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, blocked)
