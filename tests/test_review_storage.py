"""Regression tests for review/storage merge rules, concurrent JSON migration, dirty max_chars
merging, built-in plugin table, run.sh venv lifecycle, removed-game ID collisions, CLI exit codes,
and config URL credential error handling."""
from __future__ import annotations

import importlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import lokingual.cli as cli
import lokingual.plugins as plugins_pkg
from lokingual.core import secrets
from lokingual.core.config import Config, add_game_instance, game_data_dir, make_provider, new_instance_id
from lokingual.core.errors import LokingualError
from lokingual.core.games import migrate_single_instance_games
from lokingual.core.llm import OpenAICompatible, Usage
from lokingual.core.memory import OPEN, REVIEWED, TRANSLATED, TranslationMemory
from lokingual.core.units import ModInfo, TextUnit, text_hash
from lokingual.core.workspace import Workspace
from lokingual.plugins import BUILTIN_PLUGINS, load_plugins
from lokingual.plugins.base import BuildResult, GameInstall, GamePlugin

REPO_ROOT = Path(__file__).resolve().parent.parent


def _parse_pyproject_plugin_eps(toml_text: str) -> dict[str, str]:
    try:
        import tomllib  # Python 3.11+
        return dict(tomllib.loads(toml_text)["project"]["entry-points"]["lokingual.plugins"])
    except ModuleNotFoundError:
        pass
    out: dict[str, str] = {}
    in_section = False
    for raw in toml_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_section = line == '[project.entry-points."lokingual.plugins"]'
            continue
        if in_section and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


# ------------------------------------------------------------------ 1. _merge_entry review reset/overwrite
def test_foreign_reset_and_overwrite_beat_clean_stale_review_while_unsaved_review_wins(tmp_path):
    db = str(tmp_path / "memory-de.sqlite")
    seed = TranslationMemory(db, "de", game="rimworld")
    seed.review("ToReset", "Alt geprüft 1")
    seed.review("ToOverwrite", "Alt geprüft 2")
    seed.set("LocalUnsavedReview", "Alt maschinell", TRANSLATED, "m0")
    seed.save()
    seed.close()

    time.sleep(0.01)
    a = TranslationMemory(db, "de", game="rimworld")
    b = TranslationMemory(db, "de", game="rimworld")
    try:
        # B makes an unsaved local review on one string and an unrelated edit, leaving the two old reviews clean.
        b.review("LocalUnsavedReview", "Frisch geprüft in B")
        b.set("Unrelated", "Unabhängig B", TRANSLATED, "mB")

        time.sleep(0.02)
        # A resets one saved review, overwrites the other with overwrite_reviewed, and translates B's target later.
        a.reset("ToReset")
        a.set("ToOverwrite", "Neu maschinell A", TRANSLATED, "mA", overwrite_reviewed=True)
        a.set("LocalUnsavedReview", "Später maschinell A", TRANSLATED, "mA")
        a.save()

        assert b.save() is True

        # B immediately reflects A's reset and overwrite_reviewed, while keeping its own unsaved review.
        assert b.status("ToReset") == OPEN
        assert b.get("ToReset")["suggestion"] == "Alt geprüft 1"
        assert b.status("ToOverwrite") == TRANSLATED
        assert b.translation("ToOverwrite") == "Neu maschinell A"
        assert b.status("LocalUnsavedReview") == REVIEWED
        assert b.translation("LocalUnsavedReview") == "Frisch geprüft in B"

        # Database keeps A's deliberate reset/overwrite and B's unsaved local review + unrelated edit.
        reloaded = TranslationMemory(db, "de", game="rimworld")
        try:
            assert reloaded.status("ToReset") == OPEN
            assert reloaded.get("ToReset")["suggestion"] == "Alt geprüft 1"
            assert reloaded.status("ToOverwrite") == TRANSLATED
            assert reloaded.translation("ToOverwrite") == "Neu maschinell A"
            assert reloaded.status("LocalUnsavedReview") == REVIEWED
            assert reloaded.translation("LocalUnsavedReview") == "Frisch geprüft in B"
            assert reloaded.translation("Unrelated") == "Unabhängig B"
        finally:
            reloaded.close()
    finally:
        a.close()
        b.close()


# ------------------------------------------------------------------ 2. _migrate_json races & error paths
def test_migrate_json_when_other_process_finishes_first_via_monkeypatch(tmp_path, monkeypatch):
    json_path = tmp_path / "memory-de.json"
    h1 = text_hash("Hello")
    payload = {
        "version": 2,
        "lang": "de",
        "entries": {h1: {"src": "Hello", "dst": "Hallo", "status": TRANSLATED, "ts": 1.0}},
        "units": {"mod:k:1": h1},
    }
    json_path.write_text(json.dumps(payload), encoding="utf-8")

    real_read_desc = TranslationMemory.__dict__["_read_json"]
    real_read = TranslationMemory._read_json
    winner_holder: list[TranslationMemory] = []

    def racing_read(path: str):
        res = real_read(path)
        monkeypatch.setattr(TranslationMemory, "_read_json", real_read_desc)
        winner = TranslationMemory(str(json_path), "de", game="g1")
        winner.set("FromWinner", "Vom Gewinner", TRANSLATED, "m1")
        winner.save()
        winner_holder.append(winner)
        return res

    monkeypatch.setattr(TranslationMemory, "_read_json", staticmethod(racing_read))
    second = TranslationMemory(str(json_path), "de", game="g1")
    try:
        assert len(winner_holder) == 1
        assert winner_holder[0].migrated == 1
        assert second.migrated == 0
        assert second.migrated_from is None
        assert second.translation("Hello") == "Hallo"
        assert second.translation("FromWinner") == "Vom Gewinner"
        assert dict(second.units) == {"mod:k:1": h1}
        assert (tmp_path / "memory-de.json.migrated").exists()
        assert not (tmp_path / "memory-de.json.migrated.2").exists()
    finally:
        second.close()
        for w in winner_holder:
            w.close()


def test_migrate_json_when_json_renamed_before_read_and_concurrent_threads(tmp_path, monkeypatch):
    # 1) JSON disappears right before _read_json opens it because the other process finished and renamed it.
    d1 = tmp_path / "race_gone"
    d1.mkdir()
    jp1 = d1 / "memory-de.json"
    h = text_hash("Alpha")
    jp1.write_text(json.dumps({
        "version": 2,
        "lang": "de",
        "entries": {h: {"src": "Alpha", "dst": "Alpha DE", "status": TRANSLATED, "ts": 2.0}},
        "units": {},
    }), encoding="utf-8")

    real_read_desc = TranslationMemory.__dict__["_read_json"]
    real_read = TranslationMemory._read_json

    def gone_before_read(path: str):
        monkeypatch.setattr(TranslationMemory, "_read_json", real_read_desc)
        other = TranslationMemory(path, "de", game="g")
        other.close()
        return real_read(path)  # raises FileNotFoundError because `other` already renamed `path`

    monkeypatch.setattr(TranslationMemory, "_read_json", staticmethod(gone_before_read))
    mem = TranslationMemory(str(jp1), "de", game="g")
    try:
        assert mem.migrated == 0
        assert mem.migrated_from is None
        assert mem.translation("Alpha") == "Alpha DE"
    finally:
        mem.close()

    # 2) Two threads migrating the same JSON file concurrently.
    d2 = tmp_path / "threads"
    d2.mkdir()
    jp2 = d2 / "memory-de.json"
    jp2.write_text(json.dumps({
        "version": 2,
        "lang": "de",
        "entries": {h: {"src": "Alpha", "dst": "Alpha DE", "status": REVIEWED, "ts": 3.0}},
        "units": {"m:k:0": h},
    }), encoding="utf-8")

    barrier = threading.Barrier(2)
    results: list[TranslationMemory] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker():
        try:
            barrier.wait(timeout=5)
            m = TranslationMemory(str(jp2), "de", game="g")
            with lock:
                results.append(m)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    try:
        assert errors == []
        assert len(results) == 2
        assert sorted(m.migrated for m in results) == [0, 1]
        for m in results:
            assert m.translation("Alpha") == "Alpha DE"
            assert dict(m.units) == {"m:k:0": h}
        assert (d2 / "memory-de.json.migrated").exists()
        assert not (d2 / "memory-de.json.migrated.2").exists()
    finally:
        for m in results:
            m.close()


def test_migrate_json_error_paths_preserve_foreign_db_and_clean_own_failed_db(tmp_path, monkeypatch):
    h = text_hash("Beta")
    raw_json = json.dumps({
        "version": 2,
        "lang": "de",
        "entries": {h: {"src": "Beta", "dst": "Beta DE", "status": TRANSLATED, "ts": 1.0}},
        "units": {},
    })

    # 1) If BEGIN IMMEDIATE itself fails (locked by another writer), nothing is deleted.
    d_lock = tmp_path / "begin_fails"
    d_lock.mkdir()
    existing = TranslationMemory(str(d_lock / "memory-de.sqlite"), "de", game="g")
    existing.set("KeepMe", "Behalten", TRANSLATED, "m")
    existing.save()
    existing.close()
    jp_lock = d_lock / "memory-de.json"
    jp_lock.write_text(raw_json, encoding="utf-8")

    blocker = sqlite3.connect(str(d_lock / "memory-de.sqlite"), isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    blocker.execute("INSERT INTO meta(key, value) VALUES ('_lock', 1)")
    try:
        real_connect = TranslationMemory._connect

        def fast_timeout_connect(self):
            c = sqlite3.connect(self.path, timeout=0.01, isolation_level=None, check_same_thread=False)
            c.execute("PRAGMA busy_timeout = 10")
            return c

        monkeypatch.setattr(TranslationMemory, "_connect", fast_timeout_connect)
        probe = TranslationMemory.__new__(TranslationMemory)
        probe.path = str(d_lock / "memory-de.sqlite")
        probe.lang = "de"
        probe.game = "g"
        probe._lock = threading.RLock()
        probe._dirty, probe._dirty_limits, probe._removed = set(), set(), set()
        probe._dirty_units, probe._removed_units = set(), set()
        probe._mutations = [0]
        probe._conn = None
        with pytest.raises(sqlite3.OperationalError):
            probe._migrate_json(str(jp_lock))
        monkeypatch.setattr(TranslationMemory, "_connect", real_connect)
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    assert (d_lock / "memory-de.sqlite").exists()
    check = TranslationMemory(str(d_lock / "memory-de.sqlite"), "de", game="g")
    try:
        assert check.translation("KeepMe") == "Behalten"
    finally:
        check.close()

    # 2) If another process wrote a non-zero incompatible user_version, raise ValueError and delete nothing.
    d_ver = tmp_path / "foreign_ver"
    d_ver.mkdir()
    foreign_db = d_ver / "memory-de.sqlite"
    c_ver = sqlite3.connect(str(foreign_db))
    c_ver.execute("PRAGMA user_version = 99")
    c_ver.close()
    jp_ver = d_ver / "memory-de.json"
    jp_ver.write_text(raw_json, encoding="utf-8")
    probe_ver = TranslationMemory.__new__(TranslationMemory)
    probe_ver.path = str(foreign_db)
    probe_ver.lang = "de"
    probe_ver.game = "g"
    probe_ver._lock = threading.RLock()
    probe_ver._dirty, probe_ver._dirty_limits, probe_ver._removed = set(), set(), set()
    probe_ver._dirty_units, probe_ver._removed_units = set(), set()
    probe_ver._mutations = [0]
    probe_ver._conn = None
    with pytest.raises(ValueError, match="version 99"):
        probe_ver._migrate_json(str(jp_ver))
    assert foreign_db.exists()

    # 3) If this call saw user_version == 0 and then failed during migration, incomplete DB files ARE deleted.
    d_own = tmp_path / "own_fail"
    d_own.mkdir()
    jp_own = d_own / "memory-de.json"
    jp_own.write_text(raw_json, encoding="utf-8")
    monkeypatch.setattr("lokingual.core.memory._SCHEMA_STATEMENTS", ("INVALID SQL STATEMENT",))
    with pytest.raises(sqlite3.OperationalError):
        TranslationMemory(str(jp_own), "de", game="g")
    assert not (d_own / "memory-de.sqlite").exists()
    assert jp_own.exists()


# ------------------------------------------------------------------ 3. _dirty_limits across foreign wins
def test_dirty_max_chars_set_and_cleared_survive_foreign_winner_in_merge(tmp_path):
    db = str(tmp_path / "limits.sqlite")
    seed = TranslationMemory(db, "de", game="g")
    seed.set("SetLimit", "Alt 1", TRANSLATED, "m0")
    seed.set("ClearLimit", "Alt 2", TRANSLATED, "m0")
    seed.set_max_chars("ClearLimit", 30)
    seed.set("ReviewWins", "Alt 3", TRANSLATED, "m0")
    seed.save()
    seed.close()

    time.sleep(0.01)
    a = TranslationMemory(db, "de", game="g")
    b = TranslationMemory(db, "de", game="g")
    try:
        # B changes limits locally (set_max_chars does not bump ts).
        b.set_max_chars("SetLimit", 18)
        b.set_max_chars("ClearLimit", None)
        b.set_max_chars("ReviewWins", 24)

        time.sleep(0.02)
        # A writes newer translations (and a review) that win _merge_entry on timestamp / review status.
        a.set("SetLimit", "Neu von A\r\nZwei", TRANSLATED, "mA")
        a.set("ClearLimit", "Auch neu von A", TRANSLATED, "mA")
        a.review("ReviewWins", "Geprüft von A")
        a.save()

        assert b.save() is True
        assert b._dirty == set()
        assert b._dirty_limits == set()

        for view in (b, TranslationMemory(db, "de", game="g")):
            try:
                e_set = view.get("SetLimit")
                assert e_set["dst"] == "Neu von A\r\nZwei"
                assert e_set["max_chars"] == 18
                assert e_set["dst_chars"] == 14  # CRLF normalised by _count

                e_clr = view.get("ClearLimit")
                assert e_clr["dst"] == "Auch neu von A"
                assert "max_chars" not in e_clr
                assert e_clr["dst_chars"] == len("Auch neu von A")

                e_rev = view.get("ReviewWins")
                assert e_rev["status"] == REVIEWED
                assert e_rev["dst"] == "Geprüft von A"
                assert e_rev["max_chars"] == 24
            finally:
                if view is not b:
                    view.close()

        # After save reduced _dirty_limits, a later foreign limit change is not overwritten by stale state.
        a2 = TranslationMemory(db, "de", game="g")
        try:
            time.sleep(0.01)
            a2.set_max_chars("SetLimit", 45)
            a2.set("SetLimit", "Drittes Update", TRANSLATED, "mA2")
            a2.save()
        finally:
            a2.close()
        b.set("Other", "Anders", TRANSLATED, "mB")
        b.save()
        assert b.get("SetLimit")["max_chars"] == 45
    finally:
        a.close()
        b.close()


# ------------------------------------------------------------------ 4. plugins/__init__.py BUILTIN_PLUGINS
def test_builtin_plugins_table_matches_pyproject_loads_all_and_warns_on_import_error(monkeypatch, capsys):
    toml_eps = _parse_pyproject_plugin_eps((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    table_eps = {pid: f"{mod}:{cls}" for pid, mod, cls in BUILTIN_PLUGINS}
    assert table_eps == toml_eps
    assert set(table_eps) == {"rimworld", "rpgmaker", "renpy", "antoolkit", "godot", "unityi2", "unityloc", "sinisistar2", "unreal", "conan"}

    # With empty entry points, all built-ins are loaded lazily.
    monkeypatch.setattr(plugins_pkg, "entry_points", lambda group: ())
    found = load_plugins()
    assert set(found) == set(table_eps)
    assert capsys.readouterr().err == ""

    # A built-in that fails to import prints a warning on stderr instead of raising.
    real_import = importlib.import_module

    def broken_conan(name: str, package=None):
        if name == "lokingual.plugins.conan":
            raise ImportError("missing test dependency")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", broken_conan)
    partial = load_plugins()
    err = capsys.readouterr().err
    assert set(partial) == {"rimworld", "rpgmaker", "renpy", "antoolkit", "godot", "unityi2", "unityloc", "sinisistar2", "unreal"}
    assert "Warning:" in err and "conan" in err and "ImportError" in err and "missing test dependency" in err


# ------------------------------------------------------------------ 5. run.sh venv lifecycle
def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _setup_run_sh_sandbox(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    app = tmp_path / "app"
    app.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "run.sh", app / "run.sh")
    (app / "run.sh").chmod(0o755)
    shutil.copy2(REPO_ROOT / "pyproject.toml", app / "pyproject.toml")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("bash", "env", "cat", "readlink", "dirname", "uname", "mktemp", "cp", "cmp", "mkdir", "chmod", "rm"):
        real = shutil.which(tool)
        if real:
            os.symlink(real, bin_dir / tool)

    home = tmp_path / "home"
    home.mkdir()
    log_file = tmp_path / "calls.log"
    env = {
        "PATH": str(bin_dir),
        "HOME": str(home),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "STUB_LOG": str(log_file),
    }
    return app, bin_dir, log_file, env


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX bash launcher")
def test_run_sh_interrupted_install_git_pull_update_pip_fallback_missing_pip_and_offline(tmp_path):
    # --- Part A: uv flow (interrupted first install, up-to-date skip, pyproject update, offline fallback) ---
    app, bin_dir, log_file, env = _setup_run_sh_sandbox(tmp_path / "uv_case")
    _write_exec(bin_dir / "uv", """#!/usr/bin/env bash
echo "uv $*" >> "$STUB_LOG"
if [[ "$1" == "venv" ]]; then
  mkdir -p .venv/bin
  printf '#!/usr/bin/env bash\\nexit 1\\n' > .venv/bin/python
  chmod +x .venv/bin/python
  exit 0
fi
if [[ "$1" == "pip" && "$2" == "install" ]]; then
  if [[ "${STUB_OFFLINE:-0}" == "1" ]]; then
    echo "network unreachable" >&2
    exit 1
  fi
  mkdir -p .venv/bin
  printf '#!/usr/bin/env bash\\necho "gui:$*" >> "$STUB_LOG"\\n' > .venv/bin/lokingual-gui
  printf '#!/usr/bin/env bash\\necho "cli:$*" >> "$STUB_LOG"\\n' > .venv/bin/lokingual
  chmod +x .venv/bin/lokingual-gui .venv/bin/lokingual
  exit 0
fi
exit 1
""")

    # Simulate interrupted first install: .venv/bin/python and extra user file exist, stamp & app missing.
    _write_exec(app / ".venv" / "bin" / "python", "#!/usr/bin/env bash\nexit 1\n")
    user_pkg = app / ".venv" / "user-extra.txt"
    user_pkg.write_text("keep me", encoding="utf-8")
    stamp = app / ".venv" / ".lokingual-installed"

    r1 = subprocess.run([str(app / "run.sh")], env=env, capture_output=True, text=True, check=False)
    assert r1.returncode == 0, r1.stderr
    assert stamp.is_file()
    assert user_pkg.read_text(encoding="utf-8") == "keep me"
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert not any(c.startswith("uv venv") for c in calls)
    assert any(c.startswith("uv pip install") for c in calls)
    assert "gui:" in calls

    # Up-to-date start does not re-run install.
    old_mtime = time.time() - 60
    os.utime(app / "pyproject.toml", (old_mtime, old_mtime))
    os.utime(stamp, (old_mtime + 10, old_mtime + 10))
    log_file.write_text("", encoding="utf-8")
    r2 = subprocess.run([str(app / "run.sh"), "--cli", "status"], env=env, capture_output=True, text=True, check=False)
    assert r2.returncode == 0
    assert log_file.read_text(encoding="utf-8").splitlines() == ["cli:status"]

    # Newer pyproject.toml triggers update without recreating .venv; offline failure warns and starts anyway.
    os.utime(app / "pyproject.toml", (old_mtime + 30, old_mtime + 30))
    log_file.write_text("", encoding="utf-8")
    offline_env = {**env, "STUB_OFFLINE": "1"}
    r_off = subprocess.run([str(app / "run.sh")], env=offline_env, capture_output=True, text=True, check=False)
    assert r_off.returncode == 0
    assert "Warning:" in r_off.stderr
    assert int(stamp.stat().st_mtime) == int(old_mtime + 10)  # stamp not bumped on failed update
    assert "gui:" in log_file.read_text(encoding="utf-8").splitlines()

    # Next online start retries update and bumps stamp.
    log_file.write_text("", encoding="utf-8")
    r_on = subprocess.run([str(app / "run.sh")], env=env, capture_output=True, text=True, check=False)
    assert r_on.returncode == 0
    assert stamp.stat().st_mtime >= (app / "pyproject.toml").stat().st_mtime
    assert user_pkg.read_text(encoding="utf-8") == "keep me"

    # --- Part B: no uv -> python3 -m venv + .venv/bin/python -m pip ---
    app_pip, bin_pip, log_pip, env_pip = _setup_run_sh_sandbox(tmp_path / "pip_case")
    _write_exec(bin_pip / "python3", """#!/usr/bin/env bash
echo "python3 $*" >> "$STUB_LOG"
if [[ "$1" == "-m" && "$2" == "venv" ]]; then
  mkdir -p "$3/bin"
  cat > "$3/bin/python" << 'EOF'
#!/usr/bin/env bash
echo "venv-python $*" >> "$STUB_LOG"
if [[ "$1" == "-m" && "$2" == "pip" && "$3" == "install" ]]; then
  printf '#!/usr/bin/env bash\\necho "gui-pip:$*" >> "$STUB_LOG"\\n' > .venv/bin/lokingual-gui
  chmod +x .venv/bin/lokingual-gui
  exit 0
fi
exit 0
EOF
  chmod +x "$3/bin/python"
  exit 0
fi
exit 1
""")
    r_pip = subprocess.run([str(app_pip / "run.sh")], env=env_pip, capture_output=True, text=True, check=False)
    assert r_pip.returncode == 0, r_pip.stderr
    pip_calls = log_pip.read_text(encoding="utf-8").splitlines()
    assert "python3 -m venv .venv" in pip_calls
    assert any(c.startswith("venv-python -m pip install") for c in pip_calls)
    assert "gui-pip:" in pip_calls
    assert (app_pip / ".venv" / ".lokingual-installed").is_file()

    # --- Part C: uv-made venv without pip when uv is missing prints a clear error message ---
    app_nopip, _bin_nopip, _log_nopip, env_nopip = _setup_run_sh_sandbox(tmp_path / "nopip_case")
    _write_exec(app_nopip / ".venv" / "bin" / "python", """#!/usr/bin/env bash
echo "No module named pip" >&2
exit 1
""")
    r_nopip = subprocess.run([str(app_nopip / "run.sh")], env=env_nopip, capture_output=True, text=True, check=False)
    assert r_nopip.returncode != 0
    assert "no pip" in r_nopip.stderr.lower() and "uv" in r_nopip.stderr.lower()
    assert not (app_nopip / ".venv" / ".lokingual-installed").exists()


# ------------------------------------------------------------------ 6. removed-game instance ID collisions
class _FakeMultiPlugin(GamePlugin):
    id = "fakemulti"
    name = "Fake Multi"
    multi_instance = True

    def detect(self, settings):
        p = settings.get("game_path") or ""
        return [self.probe(p)] if p and os.path.isdir(p) else []

    def probe(self, path):
        if not path or not os.path.isfile(os.path.join(path, "title.txt")):
            return None
        with open(os.path.join(path, "title.txt"), encoding="utf-8") as f:
            title = f.read().strip()
        return GameInstall(self.id, os.path.realpath(path), "1.0", {"title": title})

    def list_mods(self, install, settings):
        return [ModInfo("main", "Main", install.path)]

    def extract(self, install, mod):
        return [TextUnit("main", "line", "0", "Hello hero")]

    def build(self, install, units, mods, memory, lang, settings, backup_dir):
        return BuildResult(install.path, 0, [])


def test_removed_game_data_folder_not_reused_by_different_folder_with_same_title(tmp_path, monkeypatch):
    import lokingual.core.workspace as ws_mod

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    plugin = _FakeMultiPlugin()
    monkeypatch.setattr(ws_mod, "load_plugins", lambda: {"fakemulti": plugin})

    g1 = tmp_path / "one" / "Game"
    g2 = tmp_path / "two" / "Game"
    g1.mkdir(parents=True)
    g2.mkdir(parents=True)
    (g1 / "title.txt").write_text("Hero Quest", encoding="utf-8")
    (g2 / "title.txt").write_text("Hero Quest", encoding="utf-8")

    cfg = Config()
    gid1 = add_game_instance(cfg, plugin, plugin.probe(str(g1)))
    assert gid1 == "fakemulti:hero-quest"

    ws1 = Workspace(cfg, gid1)
    ws1.scan()
    ws1.memory.review("Hello hero", "Hallo Held")
    ws1.memory.save()
    ws1.close()

    # Remove game 1 (keeps its scan.json and memory on disk).
    cfg.remove_game(gid1)
    assert gid1 not in cfg["games"]

    # Adding another game folder with the same title gets "-2" instead of stealing g1's memory.
    gid2 = add_game_instance(cfg, plugin, plugin.probe(str(g2)))
    assert gid2 == "fakemulti:hero-quest-2"
    ws2 = Workspace(cfg, gid2)
    try:
        assert ws2.memory.translation("Hello hero") is None
    finally:
        ws2.close()

    # Adding the original game folder again reclaims its original ID and brings its memory back.
    gid1_again = add_game_instance(cfg, plugin, plugin.probe(str(g1)))
    assert gid1_again == "fakemulti:hero-quest"
    ws1_again = Workspace(cfg, gid1_again)
    try:
        assert ws1_again.memory.translation("Hello hero") == "Hallo Held"
    finally:
        ws1_again.close()

    # Unreadable/corrupt scan.json in an unused folder is treated as free.
    cfg.remove_game(gid2)
    bad_dir = Path(game_data_dir("fakemulti:hero-quest-2"))
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "scan.json").write_text("{corrupt json", encoding="utf-8")
    g3 = tmp_path / "three" / "Game"
    g3.mkdir(parents=True)
    (g3 / "title.txt").write_text("Hero Quest", encoding="utf-8")
    assert new_instance_id(cfg, "fakemulti", "Hero Quest", str(g3)) == "fakemulti:hero-quest-2"

    # games.migrate_single_instance_games also passes path so it avoids another game's data dir.
    cfg_mig = Config(str(tmp_path / "cfg_mig.json"))
    cfg_mig["games"]["fakemulti"] = {"game_path": str(g2)}
    notes = migrate_single_instance_games(cfg_mig, {"fakemulti": plugin})
    assert "fakemulti:hero-quest-2" in cfg_mig["games"]
    assert any("fakemulti:hero-quest-2" in n for n in notes)


# ------------------------------------------------------------------ 7. cli.py exit codes & error messages
class _CliFakePlugin(GamePlugin):
    id = "rimworld"
    name = "RimWorld"
    build_errors: list[str] = []
    build_calls: int = 0

    def detect(self, settings):
        return [GameInstall("rimworld", settings.get("game_path") or "/fake", "1.6")]

    def list_mods(self, install, settings):
        return [ModInfo("m1", "Alpha Mod", install.path)]

    def extract(self, install, mod):
        return [TextUnit("m1", "keyed", "K1", "Hello {0}")]

    def build(self, install, units, mods, memory, lang, settings, backup_dir):
        _CliFakePlugin.build_calls += 1
        return BuildResult(
            output_path="/fake/out",
            entries=1,
            mods=[("Alpha Mod", 1)],
            warnings=["minor warning"],
            errors=list(_CliFakePlugin.build_errors),
        )


def test_cli_build_errors_translate_all_failed_and_sqlite_os_errors(tmp_path, monkeypatch, capsys):
    import lokingual.core.workspace as ws_mod

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "sk")
    monkeypatch.setattr(secrets, "_keyring_key", lambda _p: "sk")

    plugin = _CliFakePlugin()
    _CliFakePlugin.build_errors = []
    _CliFakePlugin.build_calls = 0
    monkeypatch.setattr(cli, "load_plugins", lambda: {"rimworld": plugin})
    monkeypatch.setattr(ws_mod, "load_plugins", lambda: {"rimworld": plugin})

    cfg = Config()
    cfg.game("rimworld")["added"] = True
    cfg.game("rimworld")["game_path"] = str(tmp_path / "rw")
    cfg.set_provider("hub", "http://fake.invalid/v1", "fake-model")
    cfg.save()

    cli.main(["scan", "rimworld"])
    capsys.readouterr()

    # 1) build exits 1 when res.errors is non-empty, after printing everything.
    _CliFakePlugin.build_errors = ["broken tag in foo.xml"]
    with pytest.raises(SystemExit) as exc_build:
        cli.main(["build", "rimworld"])
    assert exc_build.value.code == 1
    build_out = capsys.readouterr().out
    assert "Wrote 1 entries" in build_out
    assert "Warning: minor warning" in build_out
    assert "XML error: broken tag in foo.xml" in build_out

    # 2) translate exits 1 when st.ok == 0 and st.failed > 0, and does NOT run --build.
    _CliFakePlugin.build_errors = []
    _CliFakePlugin.build_calls = 0
    monkeypatch.setattr(
        OpenAICompatible,
        "chat",
        lambda self, model, system, user: (f"{user.split(chr(9))[0]}\tDropped placeholder!", Usage(5, 5)),
    )
    with pytest.raises(SystemExit) as exc_tr:
        cli.main(["translate", "rimworld", "--provider", "hub", "--build"])
    assert exc_tr.value.code == 1
    tr_out = capsys.readouterr().out
    assert "Done: 0 translated, 0 refused, 1 failed" in tr_out
    assert _CliFakePlugin.build_calls == 0

    # When translation succeeds, translate --build exits 0 and runs build.
    monkeypatch.setattr(
        OpenAICompatible,
        "chat",
        lambda self, model, system, user: (f"{user.split(chr(9))[0]}\tHallo {{0}}", Usage(5, 5)),
    )
    cli.main(["translate", "rimworld", "--provider", "hub", "--build"])
    capsys.readouterr()
    assert _CliFakePlugin.build_calls == 1

    # 3) main turns sqlite3.Error and OSError into sys.exit("...") with a one-line message.
    monkeypatch.setattr(
        cli,
        "cmd_status",
        lambda *_a, **_k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked\ndetail line")),
    )
    with pytest.raises(SystemExit) as exc_sql:
        cli.main(["status", "rimworld"])
    assert isinstance(exc_sql.value.code, str) and exc_sql.value.code
    assert "\n" not in exc_sql.value.code
    assert "database is locked detail line" in exc_sql.value.code

    monkeypatch.setattr(
        cli,
        "cmd_status",
        lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("permission denied\non target")),
    )
    with pytest.raises(SystemExit) as exc_os:
        cli.main(["status", "rimworld"])
    assert isinstance(exc_os.value.code, str) and exc_os.value.code
    assert "\n" not in exc_os.value.code
    assert "permission denied on target" in exc_os.value.code


# ------------------------------------------------------------------ 8. config URL credentials -> LokingualError
def test_hand_edited_config_with_url_credentials_raises_lokingual_error_without_url(tmp_path, monkeypatch):
    secret_url = "https://alice:supersecret@priv.example.invalid/v1"

    # 1) Current-schema provider in config.json: Config.provider raises LokingualError naming provider, not URL.
    p_cur = tmp_path / "current.json"
    p_cur.write_text(json.dumps({
        "providers": {"hand_cur": {"url": secret_url, "model": "gpt-4o"}},
        "default_provider": "hand_cur",
    }), encoding="utf-8")
    cfg_cur = Config(str(p_cur))
    with pytest.raises(LokingualError) as exc_cur:
        cfg_cur.provider("hand_cur")
    msg_cur = str(exc_cur.value)
    assert "hand_cur" in msg_cur
    for forbidden in ("alice", "supersecret", "priv.example.invalid", secret_url):
        assert forbidden not in msg_cur

    # CLI commands exit cleanly without traceback or leaked URL.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    xdg_file = tmp_path / "xdg_cfg" / "lokingual" / "config.json"
    xdg_file.parent.mkdir(parents=True)
    shutil.copy2(p_cur, xdg_file)
    with pytest.raises(SystemExit) as exc_cli:
        cli.main(["provider", "list"])
    assert isinstance(exc_cli.value.code, str)
    assert "hand_cur" in exc_cli.value.code
    assert "supersecret" not in exc_cli.value.code and "priv.example.invalid" not in exc_cli.value.code

    # 2) Legacy-schema provider in config.json: migration raises LokingualError naming provider, not URL.
    p_leg = tmp_path / "legacy.json"
    p_leg.write_text(json.dumps({
        "providers": {"hand_legacy": {"url": secret_url, "models": ["m1", "m2"]}},
    }), encoding="utf-8")
    with pytest.raises(LokingualError) as exc_leg:
        Config(str(p_leg))
    msg_leg = str(exc_leg.value)
    assert "hand_legacy" in msg_leg
    for forbidden in ("alice", "supersecret", "priv.example.invalid", secret_url):
        assert forbidden not in msg_leg

    # 3) Direct callers catching ValueError on make_provider / set_provider keep working.
    with pytest.raises(ValueError):
        make_provider(secret_url, "m1")
    with pytest.raises(ValueError):
        Config(str(tmp_path / "fresh.json")).set_provider("p", secret_url, "m1")
