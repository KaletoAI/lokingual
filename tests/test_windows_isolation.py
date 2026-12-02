"""The Windows profile mirror (tests/_winenv.py) works on any platform."""
import os

from _winenv import install_windows_env_mirror


def test_xdg_settings_are_mirrored_to_windows_variables(tmp_path, monkeypatch):
    install_windows_env_mirror(monkeypatch, str(tmp_path / "roaming"), str(tmp_path / "local"))
    assert os.environ["APPDATA"] == str(tmp_path / "roaming")
    assert os.environ["LOCALAPPDATA"] == str(tmp_path / "local")

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    assert os.environ["LOCALAPPDATA"] == str(tmp_path / "data")
    assert os.environ["APPDATA"] == str(tmp_path / "config")

    monkeypatch.delenv("XDG_DATA_HOME")
    assert os.environ["LOCALAPPDATA"] == str(tmp_path / "local")
    assert os.environ["APPDATA"] == str(tmp_path / "config")

    monkeypatch.setenv("LOKINGUAL_UNRELATED", "x")
    assert os.environ["APPDATA"] == str(tmp_path / "config")
    assert os.environ["LOCALAPPDATA"] == str(tmp_path / "local")
