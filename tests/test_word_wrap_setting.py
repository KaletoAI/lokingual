"""Tests for the per-game word_wrap setting (core helpers, Settings -> Games combo, CLI set-option)."""
from __future__ import annotations

import os
import shutil

import pytest
from PySide6.QtWidgets import QFormLayout

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import lokingual.cli as cli_mod
import lokingual.core.secrets as secrets
import lokingual.core.workspace as ws_mod
import lokingual.gui.settings_dialog as sd
from lokingual.core.config import Config, game_display_name
from lokingual.core.units import ModInfo, TextUnit
from lokingual.core.workspace import Workspace
from lokingual.plugins.base import BuildResult, GameInstall, GamePlugin


class _BaseFakePlugin(GamePlugin):
    languages = {"de": "German"}

    def __init__(self):
        self.built_settings: list[dict] = []

    def probe(self, path):
        if not path or not os.path.isdir(path):
            return None
        rp = os.path.realpath(path)
        return GameInstall(self.id, rp, "1.0", {"title": os.path.basename(rp)})

    def detect(self, settings):
        inst = self.probe(settings.get("game_path") or "")
        return [inst] if inst else []

    def list_mods(self, install, settings):
        return [ModInfo("main", "Main", install.path)]

    def extract(self, install, mod):
        return [TextUnit("main", "dlg", "k0", "Hello there.")]

    def build(self, install, units, mods, memory, lang, settings, backup_dir):
        self.built_settings.append(dict(settings))
        return BuildResult(install.path, 0, ["main"])


class WrapMultiPlugin(_BaseFakePlugin):
    """Multi-instance plugin with a ``word_wrap_info`` hook."""
    id = "wrapmulti"
    name = "Wrap Multi"
    multi_instance = True

    def __init__(self, info_by_folder: dict[str, str | Exception]):
        super().__init__()
        self._info_by_folder = {os.path.realpath(k): v for k, v in info_by_folder.items()}

    def word_wrap_info(self, install):
        val = self._info_by_folder.get(os.path.realpath(install.path), "")
        if isinstance(val, Exception):
            raise val
        return val


class NoWrapMultiPlugin(_BaseFakePlugin):
    """Multi-instance plugin without a ``word_wrap_info`` hook."""
    id = "nowrapmulti"
    name = "No Wrap Multi"
    multi_instance = True


class NoWrapSinglePlugin(_BaseFakePlugin):
    """Single-instance plugin without a ``word_wrap_info`` hook."""
    id = "nowrapsingle"
    name = "No Wrap Single"


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(secrets, "get_key", lambda _p: "sk-test")
    monkeypatch.setattr(secrets, "_keyring_key", lambda _p: "sk-test")
    monkeypatch.setattr(secrets, "set_key", lambda _p, _k: None)
    monkeypatch.setattr(secrets, "delete_key", lambda _p: None)
    return tmp_path


def _combo_items(combo) -> list[tuple[object, str]]:
    return [(combo.itemData(i), combo.itemText(i)) for i in range(combo.count())]


def test_settings_dialog_word_wrap_visibility_texts_preselection_and_round_trip(qtbot, isolated_env, monkeypatch):
    g_yep = isolated_env / "YepGame"
    g_none = isolated_env / "NoPluginGame"
    g_err = isolated_env / "BrokenWrapGame"
    g_missing = isolated_env / "MissingGame"
    g_nowrap_multi = isolated_env / "PlainMultiGame"
    g_nowrap_single = isolated_env / "PlainSingleGame"
    for d in (g_yep, g_none, g_err, g_missing, g_nowrap_multi, g_nowrap_single):
        d.mkdir()

    wrap_plugin = WrapMultiPlugin({
        str(g_yep): "YEP_MessageCore",
        str(g_none): "",
        str(g_err): RuntimeError("bad Plugins.js"),
        str(g_missing): "YEP_MessageCore",
    })
    plugins = {
        "wrapmulti": wrap_plugin,
        "nowrapmulti": NoWrapMultiPlugin(),
        "nowrapsingle": NoWrapSinglePlugin(),
    }
    monkeypatch.setattr(sd, "load_plugins", lambda: plugins)
    monkeypatch.setattr(ws_mod, "load_plugins", lambda: plugins)

    cfg = Config()
    cfg.game("nowrapsingle")["added"] = True
    cfg.game("nowrapsingle")["game_path"] = str(g_nowrap_single)
    gid_yep = cfg.add_game_instance(wrap_plugin, wrap_plugin.probe(str(g_yep)))
    gid_none = cfg.add_game_instance(wrap_plugin, wrap_plugin.probe(str(g_none)))
    gid_err = cfg.add_game_instance(wrap_plugin, wrap_plugin.probe(str(g_err)))
    gid_missing = cfg.add_game_instance(wrap_plugin, wrap_plugin.probe(str(g_missing)))
    gid_nowrap = cfg.add_game_instance(plugins["nowrapmulti"], plugins["nowrapmulti"].probe(str(g_nowrap_multi)))
    # Unknown stored value falls back to "auto" in the combo
    cfg.game(gid_err)["word_wrap"] = "bogus_mode"
    cfg.save()

    # Remove g_missing so install is None when the dialog opens
    shutil.rmtree(g_missing)

    dlg = sd.SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    combos = dlg.games_tab.wrap_combos

    # Shown only for games whose plugin has a callable word_wrap_info
    assert set(combos) == {gid_yep, gid_none, gid_err, gid_missing}
    assert gid_nowrap not in combos
    assert "nowrapsingle" not in combos

    expected_tooltip = (
        "Lets the game wrap translated messages to the window width (needs a word-wrap "
        "plugin in the game, e.g. YEP_MessageCore). Applied when you deploy."
    )
    yep_combo = combos[gid_yep]
    form = dlg.games_tab.boxes[gid_yep].layout()
    assert isinstance(form, QFormLayout)
    assert form.labelForField(yep_combo).text() == "Word wrap:"
    assert yep_combo.toolTip() == expected_tooltip

    # Texts and item data for detected plugin, no plugin found, hook raising, and missing install
    assert _combo_items(yep_combo) == [
        ("auto", "Auto – YEP_MessageCore"),
        ("wordwrap", "Word wrap (game plugin)"),
        ("off", "Off – keep the original line breaks"),
    ]
    assert _combo_items(combos[gid_none])[0] == ("auto", "Auto – no wrap plugin found (off)")
    assert _combo_items(combos[gid_err])[0] == ("auto", "Auto")
    assert _combo_items(combos[gid_missing])[0] == ("auto", "Auto")

    # Preselection: missing -> auto, unknown -> auto
    assert yep_combo.currentData() == "auto"
    assert combos[gid_none].currentData() == "auto"
    assert combos[gid_err].currentData() == "auto"
    assert combos[gid_missing].currentData() == "auto"

    # Round trip 1: accepting with untouched "auto" does NOT add word_wrap="auto" to every game,
    # while a game that already had word_wrap stored keeps/normalises its stored key.
    assert dlg.accept()
    saved_1 = Config()
    assert "word_wrap" not in saved_1.game(gid_yep)
    assert "word_wrap" not in saved_1.game(gid_none)
    assert "word_wrap" not in saved_1.game(gid_missing)
    assert saved_1.game(gid_err)["word_wrap"] == "auto"
    assert "word_wrap" not in saved_1.game(gid_nowrap)
    assert "word_wrap" not in saved_1.game("nowrapsingle")

    # Round trip 2: select "wordwrap" on gid_yep and "off" on gid_none -> stored on accept
    dlg_2 = sd.SettingsDialog(saved_1)
    qtbot.addWidget(dlg_2)
    dlg_2.games_tab.wrap_combos[gid_yep].setCurrentIndex(
        dlg_2.games_tab.wrap_combos[gid_yep].findData("wordwrap")
    )
    dlg_2.games_tab.wrap_combos[gid_none].setCurrentIndex(
        dlg_2.games_tab.wrap_combos[gid_none].findData("off")
    )
    assert dlg_2.accept()
    saved_2 = Config()
    assert saved_2.game(gid_yep)["word_wrap"] == "wordwrap"
    assert saved_2.game(gid_none)["word_wrap"] == "off"
    assert "word_wrap" not in saved_2.game(gid_missing)

    # Reopen: preselects stored "wordwrap" and "off"; Cancel discards edits
    dlg_cancel = sd.SettingsDialog(saved_2)
    qtbot.addWidget(dlg_cancel)
    assert dlg_cancel.games_tab.wrap_combos[gid_yep].currentData() == "wordwrap"
    assert dlg_cancel.games_tab.wrap_combos[gid_none].currentData() == "off"
    dlg_cancel.games_tab.wrap_combos[gid_yep].setCurrentIndex(
        dlg_cancel.games_tab.wrap_combos[gid_yep].findData("off")
    )
    dlg_cancel.reject()
    assert Config().game(gid_yep)["word_wrap"] == "wordwrap"

    # Round trip 3: switching back to "auto" when a value was stored before stores "auto"
    dlg_back = sd.SettingsDialog(Config())
    qtbot.addWidget(dlg_back)
    dlg_back.games_tab.wrap_combos[gid_yep].setCurrentIndex(
        dlg_back.games_tab.wrap_combos[gid_yep].findData("auto")
    )
    assert dlg_back.accept()
    assert Config().game(gid_yep)["word_wrap"] == "auto"


def test_cli_set_option_word_wrap_and_workspace_passthrough(isolated_env, monkeypatch, capsys):
    g_wrap = isolated_env / "WrapGame"
    g_nowrap_multi = isolated_env / "NoWrapMultiGame"
    g_nowrap_single = isolated_env / "NoWrapSingleGame"
    for d in (g_wrap, g_nowrap_multi, g_nowrap_single):
        d.mkdir()

    wrap_plugin = WrapMultiPlugin({str(g_wrap): "YEP_MessageCore"})
    plugins = {
        "wrapmulti": wrap_plugin,
        "nowrapmulti": NoWrapMultiPlugin(),
        "nowrapsingle": NoWrapSinglePlugin(),
    }
    monkeypatch.setattr(cli_mod, "load_plugins", lambda: plugins)
    monkeypatch.setattr(ws_mod, "load_plugins", lambda: plugins)

    cfg = Config()
    cfg.game("nowrapsingle")["added"] = True
    cfg.game("nowrapsingle")["game_path"] = str(g_nowrap_single)
    gid_wrap = cfg.add_game_instance(wrap_plugin, wrap_plugin.probe(str(g_wrap)))
    gid_nowrap = cfg.add_game_instance(plugins["nowrapmulti"], plugins["nowrapmulti"].probe(str(g_nowrap_multi)))
    cfg.save()

    # Valid values: wordwrap, off, auto (case-insensitive)
    for raw_val, expected in (("wordwrap", "wordwrap"), ("off", "off"), ("AUTO", "auto")):
        cli_mod.main(["set-option", gid_wrap, "word_wrap", raw_val])
        out = capsys.readouterr().out
        assert f"{gid_wrap}: word_wrap = {expected}" in out
        reloaded = Config()
        assert reloaded.game(gid_wrap)["word_wrap"] == expected

    # Workspace passes game settings (including word_wrap) to plugin.build(...)
    cli_mod.main(["set-option", gid_wrap, "word_wrap", "wordwrap"])
    capsys.readouterr()
    ws = Workspace(Config(), gid_wrap)
    ws.scan()
    ws.build()
    ws.close()
    assert wrap_plugin.built_settings[-1]["word_wrap"] == "wordwrap"

    # Invalid value for word_wrap lists the allowed values and leaves config untouched
    for bad_val in ("on", "maybe"):
        with pytest.raises(SystemExit) as exc:
            cli_mod.main(["set-option", gid_wrap, "word_wrap", bad_val])
        msg = str(exc.value)
        for allowed in ("auto", "wordwrap", "off"):
            assert allowed in msg
    assert Config().game(gid_wrap)["word_wrap"] == "wordwrap"

    # Invalid value for use_reference lists its allowed values; valid on/off still works
    with pytest.raises(SystemExit) as exc_ref:
        cli_mod.main(["set-option", gid_wrap, "use_reference", "auto"])
    assert "on" in str(exc_ref.value) and "off" in str(exc_ref.value)
    cli_mod.main(["set-option", gid_wrap, "use_reference", "on"])
    capsys.readouterr()
    assert Config().game(gid_wrap)["use_reference"] is True

    # Unsupported plugins (multi-instance and single-instance without word_wrap_info)
    nowrap_multi_name = game_display_name(Config(), plugins, gid_nowrap)
    with pytest.raises(SystemExit) as exc_multi:
        cli_mod.main(["set-option", gid_nowrap, "word_wrap", "off"])
    assert f"{nowrap_multi_name} does not support word_wrap" in str(exc_multi.value)
    assert "word_wrap" not in Config().game(gid_nowrap)

    with pytest.raises(SystemExit) as exc_single:
        cli_mod.main(["set-option", "nowrapsingle", "word_wrap", "auto"])
    assert "No Wrap Single does not support word_wrap" in str(exc_single.value)
    assert "word_wrap" not in Config().game("nowrapsingle")
