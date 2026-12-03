"""First-run core and CLI behaviour: single-instance games are listed only when added,
existing setups migrate to ``added: True``, removing keeps settings and data, and CLI
commands guide new users."""
from __future__ import annotations

import json
import os

import pytest

import lokingual.cli as cli_mod
from lokingual.core.config import (Config, add_single_game, game_data_dir, game_ids, is_game_added, remove_game)
from lokingual.core.games import migrate_single_instance_games
from lokingual.core.workspace import Workspace, WorkspaceError
from lokingual.plugins import load_plugins
from lokingual.plugins.base import GameInstall
from lokingual.plugins.rimworld import RimWorldPlugin


def _make_rimworld(root):
    game = root / "RimWorld"
    m = game / "Mods" / "alpha"
    (m / "About").mkdir(parents=True)
    (m / "Defs").mkdir()
    (game / "Version.txt").write_text("1.6.4871 rev600", encoding="utf-8")
    (m / "About" / "About.xml").write_text(
        "<ModMetaData><name>Alpha Mod</name><packageId>test.alpha</packageId></ModMetaData>",
        encoding="utf-8",
    )
    (m / "Defs" / "d.xml").write_text(
        "<Defs><ThoughtDef><defName>T_a</defName><stages><li><label>happy alpha</label>"
        "</li></stages></ThoughtDef></Defs>",
        encoding="utf-8",
    )
    return game


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path


# ------------------------------------------------------------------ config & game_ids
def test_empty_config_has_no_games(env):
    cfg = Config()
    plugins = load_plugins()
    assert game_ids(cfg, plugins) == []
    assert cfg.game_ids(plugins) == []
    assert not is_game_added(cfg, "rimworld")
    # Strict boolean check: only True counts as added
    for non_true in (False, None, 1, "true", "yes", {}):
        cfg["games"]["rimworld"] = {"added": non_true}
        assert not is_game_added(cfg, "rimworld")
        assert game_ids(cfg, plugins) == []
    cfg["games"]["rimworld"] = {"added": True}
    assert is_game_added(cfg, "rimworld")
    assert game_ids(cfg, plugins) == ["rimworld"]


def test_workspace_rejects_unadded_single_instance_with_hint(env):
    cfg = Config()
    with pytest.raises(WorkspaceError) as exc:
        Workspace(cfg, "rimworld")
    assert str(exc.value) == "RimWorld is not added yet: lokingual game add rimworld [path]"


# ------------------------------------------------------------------ migration
def test_empty_setup_does_not_migrate_or_create_config(env):
    cfg = Config()
    plugins = load_plugins()
    # Even an empty rimworld directory without files does not count as existing data
    os.makedirs(game_data_dir("rimworld"), exist_ok=True)
    assert migrate_single_instance_games(cfg, plugins) == []
    assert not is_game_added(cfg, "rimworld")
    assert not os.path.exists(cfg.path)


def test_migration_marks_added_from_existing_settings_and_is_idempotent(env, tmp_path):
    cfg = Config()
    cfg["games"]["rimworld"] = {"game_path": str(tmp_path / "RW"), "export_dir": "/tmp/exports"}
    cfg.save()
    plugins = load_plugins()

    notes = migrate_single_instance_games(cfg, plugins)
    assert len(notes) == 1 and "RimWorld" in notes[0]
    assert cfg["games"]["rimworld"] == {
        "game_path": str(tmp_path / "RW"),
        "export_dir": "/tmp/exports",
        "added": True,
    }
    reloaded = Config()
    assert reloaded["games"]["rimworld"]["added"] is True
    assert game_ids(reloaded, plugins) == ["rimworld"]

    snapshot = json.dumps(reloaded, sort_keys=True)
    assert migrate_single_instance_games(reloaded, plugins) == []
    assert json.dumps(reloaded, sort_keys=True) == snapshot


def test_migration_marks_added_from_existing_data_folder_only(env):
    folder = game_data_dir("rimworld")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "scan.json"), "w", encoding="utf-8") as f:
        f.write("{}")

    cfg = Config()
    plugins = load_plugins()
    assert "rimworld" not in cfg["games"]

    notes = migrate_single_instance_games(cfg, plugins)
    assert len(notes) == 1 and "RimWorld" in notes[0]
    assert cfg["games"]["rimworld"] == {"added": True}
    assert Config()["games"]["rimworld"] == {"added": True}
    assert game_ids(cfg, plugins) == ["rimworld"]
    assert migrate_single_instance_games(cfg, plugins) == []


# ------------------------------------------------------------------ remove
def test_remove_single_instance_sets_added_false_keeps_settings_and_data_and_stays_removed(env, tmp_path):
    cfg = Config()
    add_single_game(cfg, "rimworld", str(tmp_path / "RW"))
    cfg["games"]["rimworld"]["export_dir"] = "/tmp/out"
    cfg.save()
    folder = game_data_dir("rimworld")
    os.makedirs(folder, exist_ok=True)
    scan_file = os.path.join(folder, "scan.json")
    with open(scan_file, "w", encoding="utf-8") as f:
        f.write('{"install": "x"}')

    plugins = load_plugins()
    assert game_ids(cfg, plugins) == ["rimworld"]

    entry = remove_game(cfg, "rimworld")
    assert entry["added"] is False
    assert cfg["games"]["rimworld"] == {
        "added": False,
        "game_path": str(tmp_path / "RW"),
        "export_dir": "/tmp/out",
    }
    assert os.path.isfile(scan_file)
    assert game_ids(cfg, plugins) == []

    cfg.save()
    # Migration on next start must not re-add an explicitly removed game
    assert migrate_single_instance_games(cfg, plugins) == []
    assert not is_game_added(cfg, "rimworld")

    with pytest.raises(KeyError):
        remove_game(cfg, "rimworld")


# ------------------------------------------------------------------ CLI
def test_cli_not_added_commands_give_add_hint(env, monkeypatch, capsys):
    monkeypatch.setattr(RimWorldPlugin, "detect", lambda self, settings: [])
    for argv in (
        ["scan", "rimworld"],
        ["status", "rimworld"],
        ["translate", "rimworld"],
        ["deploy", "rimworld"],
        ["set-path", "rimworld", "/some/path"],
        ["set-option", "rimworld", "use_reference", "on"],
        ["memory", "backup", "rimworld"],
        ["game", "remove", "rimworld"],
    ):
        with pytest.raises(SystemExit) as exc:
            cli_mod.main(argv)
        assert str(exc.value) == "RimWorld is not added yet: lokingual game add rimworld [path]"


def test_cli_game_add_list_remove_and_games_for_single_instance(env, tmp_path, monkeypatch, capsys):
    game_dir = _make_rimworld(tmp_path)

    # Empty state: game list shows nothing; games shows plugins as not added
    monkeypatch.setattr(RimWorldPlugin, "detect", lambda self, settings: [])
    cli_mod.main(["game", "list"])
    assert "No games added" in capsys.readouterr().out

    cli_mod.main(["games"])
    out = capsys.readouterr().out
    assert "rimworld" in out and "not added" in out and "rpgmaker" in out

    # Auto-detect fails when nothing is found
    with pytest.raises(SystemExit) as exc:
        cli_mod.main(["game", "add", "rimworld"])
    assert "not found" in str(exc.value).lower() and "lokingual game add rimworld" in str(exc.value)

    # Auto-detect succeeds when RimWorld is installed (no game_path stored)
    monkeypatch.setattr(
        RimWorldPlugin,
        "detect",
        lambda self, settings: [GameInstall("rimworld", str(game_dir), "1.6.4871 rev600")],
    )
    cli_mod.main(["game", "add", "rimworld"])
    out = capsys.readouterr().out
    assert f"rimworld\tRimWorld\t{game_dir}" in out
    saved = Config()
    assert saved["games"]["rimworld"] == {"added": True}
    assert "game_path" not in saved["games"]["rimworld"]

    cli_mod.main(["game", "list"])
    out = capsys.readouterr().out
    assert f"rimworld\tRimWorld\t{game_dir}" in out

    cli_mod.main(["games"])
    out = capsys.readouterr().out
    assert "rimworld" in out and "[added]" in out

    # Scan creates data on disk, then remove sets added: False and keeps data
    cli_mod.main(["scan", "rimworld"])
    capsys.readouterr()
    data_folder = game_data_dir("rimworld")
    assert os.path.isfile(os.path.join(data_folder, "scan.json"))

    cli_mod.main(["game", "remove", "rimworld"])
    out = capsys.readouterr().out
    assert f"Removed 'RimWorld' (rimworld) from Lokingual." in out
    assert f"stay on disk in {data_folder}; the game folder is not touched." in out
    assert Config()["games"]["rimworld"]["added"] is False
    assert os.path.isfile(os.path.join(data_folder, "scan.json"))

    cli_mod.main(["game", "list"])
    assert "No games added" in capsys.readouterr().out


def test_cli_game_add_single_instance_with_explicit_path(env, tmp_path, monkeypatch, capsys):
    game_dir = _make_rimworld(tmp_path)
    empty_dir = tmp_path / "not_a_game"
    empty_dir.mkdir()

    with pytest.raises(SystemExit) as exc:
        cli_mod.main(["game", "add", "rimworld", str(empty_dir)])
    assert "No RimWorld game found" in str(exc.value)

    cli_mod.main(["game", "add", "rimworld", str(game_dir)])
    out = capsys.readouterr().out
    assert "rimworld\tRimWorld\t" in out
    saved = Config()["games"]["rimworld"]
    assert saved["added"] is True
    assert os.path.realpath(saved["game_path"]) == os.path.realpath(str(game_dir))
