"""Windows test isolation: mirror the XDG variables the tests set onto %APPDATA% / %LOCALAPPDATA%.

The tests redirect config and data with ``monkeypatch.setenv("XDG_CONFIG_HOME"/"XDG_DATA_HOME", ...)``,
but on Windows ``lokingual.core.config`` reads ``APPDATA`` and ``LOCALAPPDATA`` instead. Without this
mirror the suite would write into the real user profile and tests would share state.
"""
from __future__ import annotations

MIRRORED = {"XDG_CONFIG_HOME": "APPDATA", "XDG_DATA_HOME": "LOCALAPPDATA"}


def install_windows_env_mirror(monkeypatch, appdata: str, localappdata: str) -> None:
    """Point APPDATA/LOCALAPPDATA at the given test folders and keep them in step with later
    ``monkeypatch.setenv``/``delenv`` calls on the XDG variables of the same test.

    Every fixture of a test gets the same ``monkeypatch`` instance, so wrapping its methods here
    also covers fixtures such as ``isolated`` that run later.
    """
    defaults = {"APPDATA": appdata, "LOCALAPPDATA": localappdata}
    original_setenv = monkeypatch.setenv
    original_delenv = monkeypatch.delenv

    def setenv(name, value, prepend=None):
        original_setenv(name, value, prepend)
        target = MIRRORED.get(name)
        if target:
            original_setenv(target, str(value))

    def delenv(name, raising=True):
        original_delenv(name, raising)
        target = MIRRORED.get(name)
        if target:
            original_setenv(target, defaults[target])

    original_setenv("APPDATA", appdata)
    original_setenv("LOCALAPPDATA", localappdata)
    monkeypatch.setenv = setenv
    monkeypatch.delenv = delenv
