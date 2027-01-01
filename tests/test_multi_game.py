"""Game instances: plugins that serve several games (RPG Maker) get one game per folder."""
from __future__ import annotations

import json
import os
import sqlite3

import pytest

import lokingual.cli as cli_mod
import lokingual.core.workspace as ws_mod
from lokingual.core.config import (Config, data_dir, game_data_dir, game_display_name, game_ids, game_plugin_id,
                                   game_slug, new_instance_id)
from lokingual.core.games import (add_detected, add_installs, detect_games, find_game_installs,
                                  migrate_single_instance_games, probe_game)
from lokingual.core.memory import TRANSLATED, TranslationMemory
from lokingual.core.units import ModInfo, TextUnit
from lokingual.core.workspace import Workspace, WorkspaceError
from lokingual.plugins.base import BuildResult, GameInstall, GamePlugin
from lokingual.plugins.rimworld import RimWorldPlugin


# ------------------------------------------------------------------ fake plugins
def _read_game(path):
    with open(os.path.join(path, "game.txt"), encoding="utf-8") as f:
        return f.read().splitlines()


class FakeMulti(GamePlugin):
    """A game = a folder with game.txt (first line: title, then one string per line)."""
    id = "fakemulti"
    name = "Fake Multi"
    multi_instance = True

    def detect(self, settings):
        inst = self.probe(settings.get("game_path") or "")
        return [inst] if inst else []

    def probe(self, path):
        if not path or not os.path.isfile(os.path.join(path, "game.txt")):
            return None
        return GameInstall(self.id, os.path.realpath(path), "1.0", {"title": _read_game(path)[0]})

    def find_installs(self, folder, max_depth=3):
        found = []
        for dirpath, dirs, files in os.walk(folder):
            if "game.txt" in files:
                found.append(self.probe(dirpath))
                dirs[:] = []
            elif os.path.relpath(dirpath, folder).count(os.sep) + 1 >= max_depth:
                dirs[:] = []
        return sorted(found, key=lambda i: i.extra["title"])

    def list_mods(self, install, settings):
        return [ModInfo("main", f"{install.extra['title']} – Main", install.path)]

    def extract(self, install, mod):
        return [TextUnit("main", "line", str(i), s) for i, s in enumerate(_read_game(install.path)[1:])]

    def build(self, install, units, mods, memory, lang, settings, backup_dir):
        return BuildResult("", 0, [])


class FakeBare(FakeMulti):
    """multi_instance without probe/find_installs: the getattr fallbacks are used."""
    id = "fakebare"
    name = "Fake Bare"
    probe = None
    find_installs = None

    def detect(self, settings):
        inst = FakeMulti.probe(self, settings.get("game_path") or "")
        return [inst] if inst else []


def fake_plugins():
    return {"rimworld": RimWorldPlugin(), "fakemulti": FakeMulti()}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(ws_mod, "load_plugins", fake_plugins)
    monkeypatch.setattr(cli_mod, "load_plugins", fake_plugins)
    return tmp_path


def make_game(folder, title, lines=("Hello", "Goodbye")):
    folder.mkdir(parents=True)
    (folder / "game.txt").write_text("\n".join([title, *lines]), encoding="utf-8")
    return folder


def add(cfg, folder):
    plugin = FakeMulti()
    return cfg.add_game_instance(plugin, plugin.probe(str(folder)))


# ------------------------------------------------------------------ ids
def test_slug_rules():
    assert game_slug("Dilmur") == "dilmur"
    assert game_slug("Crystal Vale: Part II!") == "crystal-vale-part-ii"
    assert game_slug("  Café  Été ") == "cafe-ete"
    assert game_slug("Мир") == "game"
    assert game_slug("") == "game"
    long = game_slug("a" * 39 + " b" + "c" * 50)
    assert len(long) <= 40 and not long.endswith("-")
    assert set(game_slug("Ä/ö\\x:y?z")) <= set("abcdefghijklmnopqrstuvwxyz0123456789-")


def test_slug_collisions_get_numbers(env, tmp_path):
    cfg = Config()
    a = add(cfg, make_game(tmp_path / "g1", "Dilmur"))
    b = add(cfg, make_game(tmp_path / "g2", "Dilmur"))
    c = add(cfg, make_game(tmp_path / "g3", "dilmur!"))
    assert (a, b, c) == ("fakemulti:dilmur", "fakemulti:dilmur-2", "fakemulti:dilmur-3")
    assert new_instance_id(cfg, "fakemulti", "Dilmur") == "fakemulti:dilmur-4"
    assert game_plugin_id(b) == "fakemulti" and game_plugin_id("rimworld") == "rimworld"


def test_config_shape_ids_and_display_names(env, tmp_path):
    cfg = Config()
    root = make_game(tmp_path / "Zeta", "Zeta Quest")
    gid = add(cfg, root)
    add(cfg, make_game(tmp_path / "Alpha", "Alpha Saga"))
    assert cfg["games"][gid] == {"plugin": "fakemulti", "title": "Zeta Quest", "game_path": str(root)}
    plugins = fake_plugins()
    assert game_display_name(cfg, plugins, gid) == "Fake Multi – Zeta Quest"
    assert game_display_name(cfg, plugins, "rimworld") == "RimWorld"
    cfg.game("rimworld")["added"] = True
    # added single-instance plugins + instances, sorted by display name; the multi plugin itself is no game
    assert cfg.game_ids(plugins) == ["fakemulti:alpha-saga", "fakemulti:zeta-quest", "rimworld"]
    # instances of plugins that are not loaded are not offered
    assert game_ids(cfg, {"rimworld": RimWorldPlugin()}) == ["rimworld"]


def test_remove_keeps_data(env, tmp_path):
    cfg = Config()
    gid = add(cfg, make_game(tmp_path / "g", "Dilmur"))
    folder = game_data_dir(gid)
    os.makedirs(folder)
    (open(os.path.join(folder, "scan.json"), "w")).close()
    removed = cfg.remove_game(gid)
    assert removed["title"] == "Dilmur" and gid not in cfg["games"]
    assert os.path.isfile(os.path.join(folder, "scan.json"))
    with pytest.raises(KeyError):
        cfg.remove_game(gid)
    with pytest.raises(KeyError):
        cfg.remove_game("rimworld")


# ------------------------------------------------------------------ workspace
def test_workspace_paths_per_instance(env, tmp_path):
    cfg = Config()
    gid = add(cfg, make_game(tmp_path / "g", "Dilmur"))
    ws = Workspace(cfg, gid)
    try:
        expected = os.path.join(str(env / "data"), "lokingual", "fakemulti", "games", "dilmur")
        assert ws.dir == expected == game_data_dir(gid)
        assert ws.game_id == gid and ws.plugin.id == "fakemulti"
        assert ws.name == "Fake Multi – Dilmur"
        assert ws.memory.path == os.path.join(expected, "memory-de.sqlite")
        assert ws.memory.game == gid
        assert ws.scan_path == os.path.join(expected, "scan.json")
        ws.scan()
        assert os.path.isfile(os.path.join(expected, "scan.json"))
        assert ws.build().entries == 0
    finally:
        ws.close()
    # single-instance plugins keep their folder
    assert game_data_dir("rimworld") == os.path.join(data_dir(), "rimworld")
    assert not os.path.exists(os.path.join(data_dir(), "fakemulti", "scan.json"))


def test_instances_never_share_a_memory(env, tmp_path):
    cfg = Config()
    a = add(cfg, make_game(tmp_path / "a", "Game A"))
    b = add(cfg, make_game(tmp_path / "b", "Game B"))
    wa, wb = Workspace(cfg, a), Workspace(cfg, b)
    try:
        wa.scan()
        wb.scan()
        wa.memory.set("Hello", "Hallo A", TRANSLATED)
        wa.memory.save()
        assert wa.memory.translation("Hello") == "Hallo A"
        assert wb.memory.translation("Hello") is None
        assert wa.memory.path != wb.memory.path
    finally:
        wa.close()
        wb.close()
    again = Workspace(cfg, b)
    try:
        assert again.memory.translation("Hello") is None
    finally:
        again.close()
    again = Workspace(cfg, a)
    try:
        assert again.memory.translation("Hello") == "Hallo A"
    finally:
        again.close()


def test_unknown_game_lists_ids(env, tmp_path):
    cfg = Config()
    cfg.game("rimworld")["added"] = True
    gid = add(cfg, make_game(tmp_path / "g", "Dilmur"))
    with pytest.raises(WorkspaceError) as e:
        Workspace(cfg, "nope")
    assert gid in str(e.value) and "rimworld" in str(e.value)
    with pytest.raises(WorkspaceError) as e:
        Workspace(cfg, "fakemulti")
    assert "game add fakemulti" in str(e.value) and gid in str(e.value)
    with pytest.raises(WorkspaceError):
        Workspace(cfg, "fakemulti:missing")


# ------------------------------------------------------------------ hooks
def test_hook_fallbacks_without_probe_and_find_installs(tmp_path):
    game = make_game(tmp_path / "g", "Bare")
    plugin = FakeBare()
    inst = probe_game(plugin, str(game))
    assert inst is not None and inst.extra["title"] == "Bare"
    assert [i.path for i in find_game_installs(plugin, str(game))] == [inst.path]
    assert find_game_installs(plugin, str(tmp_path)) == []
    assert probe_game(plugin, "") is None


def test_add_installs_skips_known_folders(env, tmp_path):
    cfg = Config()
    make_game(tmp_path / "lib" / "one", "One")
    make_game(tmp_path / "lib" / "sub" / "two", "Two")
    plugin = FakeMulti()
    installs = find_game_installs(plugin, str(tmp_path / "lib"))
    added, notes = add_installs(cfg, plugin, installs)
    assert added == ["fakemulti:one", "fakemulti:two"] and notes == []
    added, notes = add_installs(cfg, plugin, installs)
    assert added == [] and len(notes) == 2 and "already configured" in notes[0]


def test_rename_game_moves_units(tmp_path):
    mem = TranslationMemory(str(tmp_path / "memory-de.sqlite"), "de", game="old")
    mem.sync([TextUnit("m", "k", "a", "Hello")])
    mem.save()
    assert mem.rename_game("old", "new") == 1
    assert mem.game == "new" and len(mem.units) == 1
    mem.close()
    conn = sqlite3.connect(str(tmp_path / "memory-de.sqlite"))
    assert conn.execute("SELECT DISTINCT game FROM units").fetchall() == [("new",)]
    conn.close()


# ------------------------------------------------------------------ legacy migration
def _legacy_setup(env, tmp_path):
    game = make_game(tmp_path / "DilmurFolder", "Dilmur")
    cfg = Config()
    cfg["games"]["fakemulti"] = {"game_path": str(game), "source_language": "English", "export_dir": "/x"}
    cfg.save()
    old = os.path.join(data_dir(), "fakemulti")
    mem = TranslationMemory(os.path.join(old, "memory-de.sqlite"), "de", game="fakemulti")
    mem.sync([TextUnit("main", "line", "0", "Hello")])
    mem.set("Hello", "Hallo", TRANSLATED)
    mem.save()
    mem.close()
    with open(os.path.join(old, "scan.json"), "w", encoding="utf-8") as f:
        json.dump({"install": "x"}, f)
    with open(os.path.join(old, "memory-de.json.migrated"), "w", encoding="utf-8") as f:
        f.write("{}")
    os.makedirs(os.path.join(old, "backups"))
    return cfg, game, old


def test_legacy_migration_moves_config_and_files(env, tmp_path):
    cfg, game, old = _legacy_setup(env, tmp_path)
    before = sorted(os.listdir(old))
    notes = migrate_single_instance_games(cfg, fake_plugins())
    gid = "fakemulti:dilmur"
    assert len(notes) == 1 and gid in notes[0] and "Moved to" in notes[0]
    assert cfg["games"][gid] == {"source_language": "English", "export_dir": "/x", "plugin": "fakemulti",
                                 "title": "Dilmur", "game_path": os.path.realpath(str(game))}
    assert "game_path" not in cfg["games"]["fakemulti"]
    new = game_data_dir(gid)
    for name in before:
        assert os.path.lexists(os.path.join(new, name)), name
        assert not os.path.lexists(os.path.join(old, name)), name
    assert os.listdir(old) == ["games"]
    conn = sqlite3.connect(os.path.join(new, "memory-de.sqlite"))
    assert conn.execute("SELECT DISTINCT game FROM units").fetchall() == [(gid,)]
    conn.close()
    assert gid in Config()["games"]                         # saved
    ws = Workspace(cfg, gid)
    try:
        assert ws.memory.translation("Hello") == "Hallo"
        assert len(ws.memory.units) == 1                    # units kept: nothing becomes stale
    finally:
        ws.close()
    # idempotent
    snapshot = json.dumps(cfg, sort_keys=True)
    assert migrate_single_instance_games(cfg, fake_plugins()) == []
    assert json.dumps(cfg, sort_keys=True) == snapshot


def test_legacy_migration_never_overwrites(env, tmp_path):
    cfg, game, old = _legacy_setup(env, tmp_path)
    target = game_data_dir("fakemulti:dilmur")
    os.makedirs(target)
    with open(os.path.join(target, "scan.json"), "w", encoding="utf-8") as f:
        f.write("OLD")
    snapshot = json.dumps(cfg, sort_keys=True)
    notes = migrate_single_instance_games(cfg, fake_plugins())
    assert len(notes) == 1 and "scan.json" in notes[0] and "Nothing was moved" in notes[0]
    with open(os.path.join(target, "scan.json"), encoding="utf-8") as f:
        assert f.read() == "OLD"
    assert os.path.isfile(os.path.join(old, "scan.json"))
    assert os.path.isfile(os.path.join(old, "memory-de.sqlite"))
    assert json.dumps(cfg, sort_keys=True) == snapshot      # config untouched: tried again next start


def test_legacy_migration_without_data_and_unrecognised_folder(env, tmp_path):
    cfg = Config()
    cfg["games"]["fakemulti"] = {"game_path": str(tmp_path / "Gone Game")}
    notes = migrate_single_instance_games(cfg, fake_plugins())
    assert "fakemulti:gone-game" in cfg["games"] and "not recognised" in notes[0]
    assert cfg["games"]["fakemulti:gone-game"]["title"] == "Gone Game"


def test_games_of_a_renamed_plugin_move_to_the_new_one(env, tmp_path, monkeypatch):
    import lokingual.core.games as games_mod
    monkeypatch.setattr(games_mod, "RENAMED_PLUGINS", {"oldfake": "fakemulti"})
    game = make_game(tmp_path / "g", "Dilmur")
    cfg = Config()
    cfg["games"]["oldfake:dilmur"] = {"plugin": "oldfake", "title": "Dilmur", "game_path": str(game), "x": 1}
    folder = game_data_dir("oldfake:dilmur")
    os.makedirs(folder)
    with open(os.path.join(folder, "scan.json"), "w") as f:
        f.write("{}")
    mem = TranslationMemory(os.path.join(folder, "memory-de.sqlite"), "de", game="oldfake:dilmur")
    mem.set("Hello", "Hallo", TRANSLATED)
    mem.save()
    mem.close()
    os.makedirs(game_data_dir("fakemulti:dilmur"))              # somebody else's data: never touched
    notes = migrate_single_instance_games(cfg, fake_plugins())
    assert "Scan it again" in notes[0] and len(notes) == 1
    saved = Config()["games"]
    assert "oldfake:dilmur" not in saved
    assert saved["fakemulti:dilmur-2"] == {"plugin": "fakemulti", "title": "Dilmur", "game_path": str(game), "x": 1}
    new = game_data_dir("fakemulti:dilmur-2")
    assert not os.path.exists(folder) and sorted(os.listdir(new))[-1] == "scan.json.old"
    assert migrate_single_instance_games(cfg, fake_plugins()) == []
    ws = Workspace(Config(), "fakemulti:dilmur-2")
    ws.scan()
    assert ws.memory.translation("Hello") == "Hallo"


def test_cli_main_runs_migration(env, tmp_path, capsys):
    cfg, game, old = _legacy_setup(env, tmp_path)
    cli_mod.main(["games"])
    out, err = capsys.readouterr()
    assert "fakemulti:dilmur" in err and "fakemulti:dilmur" in out
    assert "Fake Multi – Dilmur" in out


# ------------------------------------------------------------------ CLI
def test_cli_game_add_list_remove(env, tmp_path, capsys):
    one = make_game(tmp_path / "lib" / "one", "One")
    make_game(tmp_path / "lib" / "two", "Two")
    cli_mod.main(["game", "add", "fakemulti", str(one)])
    out = capsys.readouterr().out
    assert "fakemulti:one" in out
    cli_mod.main(["game", "add", "fakemulti", str(tmp_path / "lib")])
    out = capsys.readouterr().out
    assert "fakemulti:two" in out and "already configured" in out
    cli_mod.main(["game", "list"])
    out = capsys.readouterr().out
    assert "fakemulti:one\tFake Multi – One\t" in out and "fakemulti:two" in out
    cli_mod.main(["scan", "fakemulti:two"])
    capsys.readouterr()
    folder = game_data_dir("fakemulti:two")
    assert os.path.isfile(os.path.join(folder, "scan.json"))
    cli_mod.main(["game", "remove", "fakemulti:two"])
    out = capsys.readouterr().out
    assert "stay on disk" in out and folder in out
    assert os.path.isfile(os.path.join(folder, "scan.json"))
    assert "fakemulti:two" not in Config()["games"]
    with pytest.raises(SystemExit):
        cli_mod.main(["game", "remove", "rimworld"])
    with pytest.raises(SystemExit):
        cli_mod.main(["game", "add", "fakemulti", str(tmp_path / "nothing-here")])
    with pytest.raises(SystemExit):
        cli_mod.main(["game", "add", "rimworld", str(one)])


# ------------------------------------------------------------------ automatic plugin detection
class FakeEngine(FakeMulti):
    id, name, generic = "fakeengine", "Fake Engine", True

    def explain(self, path):
        return "An engine game, but encrypted." if os.path.isfile(os.path.join(path, "locked.txt")) else ""


class FakeBroken(FakeMulti):
    id, name = "fakebroken", "Fake Broken"

    def probe(self, path):
        raise RuntimeError("boom")

    find_installs = None


def _rimworld(folder, version="1.6.4871 rev600"):
    folder.mkdir(parents=True)
    (folder / "Version.txt").write_text(version)
    return folder


def _ids(found):
    return [p.id for p, _i in found.games]


def test_detect_games(env, tmp_path):
    one = make_game(tmp_path / "lib" / "one", "One")
    _rimworld(tmp_path / "lib" / "RimWorld")
    _rimworld(tmp_path / "lib" / "other", "2.0 beta")          # another game's Version.txt
    engine, multi, rim = FakeEngine(), FakeMulti(), RimWorldPlugin()
    plugins = {"fakeengine": engine, "fakebroken": FakeBroken(), "fakemulti": multi, "rimworld": rim}
    found = detect_games(plugins, str(one))
    assert _ids(found) == ["fakemulti"]                         # the generic plugin gives way
    assert "Fake Broken" in found.notes[0] and "boom" in found.notes[0]
    assert _ids(detect_games({"fakeengine": engine}, str(one))) == ["fakeengine"]
    found = detect_games(plugins, str(tmp_path / "lib"))
    assert sorted(_ids(found)) == ["fakemulti", "rimworld"]
    cfg = Config()
    added, notes = add_detected(cfg, found.games)
    assert sorted(added) == ["fakemulti:one", "rimworld"] and not notes
    assert cfg["games"]["rimworld"]["game_path"] == os.path.realpath(tmp_path / "lib" / "RimWorld")
    added, notes = add_detected(cfg, found.games)
    assert not added and len(notes) == 2
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "locked.txt").write_text("")
    found = detect_games({"fakeengine": engine}, str(empty))
    assert not found.games and found.notes == ["An engine game, but encrypted."]


def test_cli_game_add_without_plugin(env, tmp_path, capsys, monkeypatch):
    one = make_game(tmp_path / "lib" / "one", "One")
    make_game(tmp_path / "lib" / "two", "Two")
    cli_mod.main(["game", "add", str(one / "game.txt")])
    assert "fakemulti:one" in capsys.readouterr().out
    cli_mod.main(["game", "add", str(tmp_path / "lib")])
    out = capsys.readouterr().out
    assert "fakemulti:two" in out and "already configured" in out and "fakemulti:two" in Config()["games"]
    (tmp_path / "none").mkdir()
    for target, msg in ((tmp_path / "none", "No supported game"), (tmp_path / "missing", "is not a folder"),
                        ("klingon", "Unknown plugin 'klingon'")):
        with pytest.raises(SystemExit) as e:
            cli_mod.main(["game", "add", str(target)])
        assert msg in str(e.value)

    class Second(FakeMulti):
        id, name = "second", "Second"
    monkeypatch.setattr(cli_mod, "load_plugins", lambda: {**fake_plugins(), "second": Second()})
    three = make_game(tmp_path / "three", "Three")
    cli_mod.main(["game", "add", str(three)])
    out = capsys.readouterr().out
    assert "Choose one" in out and "game add second" in out and "No new game added" in out


def test_cli_commands_accept_instance_ids(env, tmp_path, capsys):
    one = make_game(tmp_path / "one", "One")
    cli_mod.main(["game", "add", "fakemulti", str(one)])
    cli_mod.main(["scan", "fakemulti:one"])
    cli_mod.main(["status", "fakemulti:one"])
    dest = tmp_path / "backup.sqlite"
    cli_mod.main(["memory", "backup", "fakemulti:one", str(dest)])
    out = capsys.readouterr().out
    assert "Fake Multi" in out and str(dest) in out and dest.is_file()
    moved = make_game(tmp_path / "moved", "One moved")
    cli_mod.main(["set-path", "fakemulti:one", str(moved)])
    assert Config()["games"]["fakemulti:one"]["game_path"] == os.path.realpath(str(moved))
    with pytest.raises(SystemExit):
        cli_mod.main(["set-path", "fakemulti", str(moved)])


# ------------------------------------------------------------------ real RPG Maker plugin
def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_mz(folder, title):
    _write(folder / "data" / "System.json", json.dumps({"gameTitle": title, "terms": {}}))
    _write(folder / "js" / "rmmz_core.js", "// rmmz_core.js v1.8.0\n")
    return folder


def make_mv(exe_dir, title):
    root = exe_dir / "www"
    _write(root / "data" / "System.json", json.dumps({"gameTitle": title, "terms": {}}))
    _write(root / "js" / "rpg_core.js", "// rpg_core.js v1.6.0\n")
    (exe_dir / "Game.exe").write_bytes(b"MZ")
    return root


def test_real_rpgmaker_instances(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    from lokingual.plugins import load_plugins
    from lokingual.plugins.rpgmaker import RpgMakerPlugin
    if not getattr(RpgMakerPlugin, "multi_instance", False):
        pytest.skip("RpgMakerPlugin has no multi_instance yet")
    lib = tmp_path / "Games"
    mz = make_mz(lib / "DilmurMZ", "Dilmur")
    mv_root = make_mv(lib / "Crystal", "Crystal Vale")
    plugin = RpgMakerPlugin()
    inst = probe_game(plugin, str(lib / "Crystal"))                # the exe folder
    assert inst.path == os.path.realpath(str(mv_root))
    cfg = Config()
    assert probe_game(plugin, str(lib)) is None
    added, notes = add_installs(cfg, plugin, find_game_installs(plugin, str(lib)))
    assert added == ["rpgmaker:crystal-vale", "rpgmaker:dilmur"] and notes == []
    assert cfg["games"]["rpgmaker:dilmur"]["game_path"] == os.path.realpath(str(mz))
    plugins = load_plugins()
    cfg.game("rimworld")["added"] = True
    assert "rpgmaker" not in cfg.game_ids(plugins)
    assert {"rpgmaker:crystal-vale", "rpgmaker:dilmur", "rimworld"} <= set(cfg.game_ids(plugins))
    assert game_display_name(cfg, plugins, "rpgmaker:dilmur") == "RPG Maker MV/MZ – Dilmur"
    ws = Workspace(cfg, "rpgmaker:crystal-vale")
    try:
        assert ws.install.path == os.path.realpath(str(mv_root))
        assert ws.dir == os.path.join(data_dir(), "rpgmaker", "games", "crystal-vale")
        assert ws.memory.game == "rpgmaker:crystal-vale"
    finally:
        ws.close()


def test_real_rpgmaker_cli_add_and_migration(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    from lokingual.plugins.rpgmaker import RpgMakerPlugin
    if not getattr(RpgMakerPlugin, "multi_instance", False):
        pytest.skip("RpgMakerPlugin has no multi_instance yet")
    mv_root = make_mv(tmp_path / "Crystal", "Crystal Vale")
    cfg = Config()
    cfg["games"]["rpgmaker"] = {"game_path": str(tmp_path / "Crystal")}
    cfg.save()
    old = os.path.join(data_dir(), "rpgmaker")
    os.makedirs(old)
    with open(os.path.join(old, "scan.json"), "w", encoding="utf-8") as f:
        f.write("{}")
    cli_mod.main(["game", "list"])
    out, err = capsys.readouterr()
    assert "rpgmaker:crystal-vale\tRPG Maker MV/MZ – Crystal Vale\t" + os.path.realpath(str(mv_root)) in out
    assert os.path.isfile(os.path.join(old, "games", "crystal-vale", "scan.json"))
    mz = make_mz(tmp_path / "Other", "Dilmur")
    cli_mod.main(["game", "add", "rpgmaker", str(mz)])
    assert "rpgmaker:dilmur" in capsys.readouterr().out
