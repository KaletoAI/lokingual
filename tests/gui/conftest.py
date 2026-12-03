"""Shared GUI fixtures: an isolated fake RimWorld install, config and LLM.

Nothing here touches the user's real game, config, data or keyring.
"""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ABOUT = '<ModMetaData><name>{name}</name><packageId>test.{pid}</packageId></ModMetaData>'
DEFS = '''<Defs>
  <ThoughtDef><defName>T_{pid}</defName><stages><li><label>happy {pid}</label>
    <description>I feel good about {pid}.</description></li></stages></ThoughtDef>
  <RulePackDef><defName>R_{pid}</defName><rulePack><rulesStrings>
    <li>r_logentry->[INITIATOR_nameDef] waved at {pid}.</li></rulesStrings></rulePack></RulePackDef>
</Defs>'''
KEYED = '<LanguageData><K_{pid}_Hello>Hello {{0}} from {pid}</K_{pid}_Hello></LanguageData>'


def _make_game(root):
    game = root / "RimWorld"
    (game / "Mods").mkdir(parents=True)
    (game / "Version.txt").write_text("1.6.4871 rev600")
    for pid, name in (("alpha", "Alpha Mod"), ("beta", "Beta Mod")):
        m = game / "Mods" / pid
        (m / "About").mkdir(parents=True)
        (m / "About" / "About.xml").write_text(ABOUT.format(name=name, pid=pid))
        (m / "Defs").mkdir()
        (m / "Defs" / "d.xml").write_text(DEFS.format(pid=pid))
        (m / "Languages" / "English" / "Keyed").mkdir(parents=True)
        (m / "Languages" / "English" / "Keyed" / "k.xml").write_text(KEYED.format(pid=pid))
    return game


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Redirect config/data dirs and keyring to tmp."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("LOKINGUAL_KEY_FAKE", "test-key")
    store = {}
    import lokingual.core.secrets as sec
    monkeypatch.setattr(sec, "set_key", lambda p, k: store.__setitem__(p, k))
    monkeypatch.setattr(sec, "delete_key", lambda p: store.pop(p, None))
    monkeypatch.setattr(sec, "get_key", lambda p: store.get(p) or os.environ.get(sec._env_name(p), ""))
    monkeypatch.setattr(sec, "_keyring_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(sec, "backend_name", lambda: "test")
    return tmp_path


@pytest.fixture
def cfg(isolated):
    from lokingual.core.config import Config
    c = Config(str(isolated / "config" / "lokingual" / "config.json"))
    c.game("rimworld")["added"] = True
    c.game("rimworld")["game_path"] = str(_make_game(isolated))
    c.game("rimworld")["config_path"] = str(isolated / "rwconfig")
    c["providers"]["fake"] = {"url": "http://fake.invalid/v1", "models": ["fake-model", "fake-fallback"]}
    c["default_provider"] = "fake"
    c.save()
    return c


@pytest.fixture
def fake_llm(monkeypatch):
    """Every request is answered with 'DE <text>'; model 'refuser' refuses everything."""
    from lokingual.core.llm import OpenAICompatible, Usage
    calls = []

    def chat(self, model, system, user):
        calls.append(model)
        if model == "refuser":
            return "I'm sorry, I can't help with that.", Usage(5, 5)
        lines = [l.split("\t") for l in user.splitlines() if not l.startswith("#")]
        return "\n".join(f"{i}\tDE {t}" for i, *_, t in lines), Usage(10, 12)

    monkeypatch.setattr(OpenAICompatible, "chat", chat)
    return calls


@pytest.fixture
def workspace(cfg):
    from lokingual.core.workspace import Workspace
    ws = Workspace(cfg, "rimworld")
    ws.scan()
    return ws
