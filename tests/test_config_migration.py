"""Provider schema (one provider = one model) and migration of old configs."""
import json

import pytest

from lokingual.core import secrets
from lokingual.core.config import Config, duplicate_name, short_model, split_legacy_provider


@pytest.fixture
def keyring(monkeypatch):
    """In-memory keyring; nothing touches the real one."""
    store = {}
    monkeypatch.setattr(secrets, "set_key", lambda p, k: store.__setitem__(p, k))
    monkeypatch.setattr(secrets, "get_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "_keyring_key", lambda p: store.get(p, ""))
    monkeypatch.setattr(secrets, "delete_key", lambda p: store.pop(p, None))
    return store


def _write(path, data):
    path.write_text(json.dumps(data))
    return str(path)


OLD = {
    "target_language": "de",
    "default_provider": "hub",
    "providers": {
        "hub": {"url": "https://hub.invalid/v1", "models": ["openai/gpt-4o-mini", "anthropic/claude-x", "aion"],
                "prices": {"openai/gpt-4o-mini": {"in": 0.15, "out": 0.6}, "aion": {"in": "1", "out": 2}},
                "context": {"anthropic/claude-x": 200000, "aion": "junk"}},
        "local": {"url": "http://localhost:11434/v1"},
        "flat": {"url": "https://flat.invalid/v1", "models": ["m"], "price_per_1k": 0.002},
    },
}


def test_short_model_and_duplicate_name():
    assert short_model("anthropic/claude-x:free") == "claude-x:free"
    assert short_model("plain") == "plain" and short_model("") == ""
    assert duplicate_name("hub", "openai/gpt-4o") == "hub · gpt-4o"
    assert duplicate_name("hub", "openai/gpt-4o", {"hub · gpt-4o"}) == "hub · gpt-4o (2)"
    assert duplicate_name("hub", "") == "hub (copy)"


def test_migration_splits_models_and_copies_keys(tmp_path, keyring):
    keyring["hub"] = "sk-hub"
    path = _write(tmp_path / "config.json", OLD)
    cfg = Config(path)
    p = cfg["providers"]
    assert p["hub"] == {"url": "https://hub.invalid/v1", "model": "openai/gpt-4o-mini",
                        "price": {"in": 0.15, "out": 0.6}}
    assert p["hub · claude-x"] == {"url": "https://hub.invalid/v1", "model": "anthropic/claude-x",
                                   "context": 200000}
    assert p["hub · aion"] == {"url": "https://hub.invalid/v1", "model": "aion", "price": {"in": 1.0, "out": 2.0}}
    assert p["local"] == {"url": "http://localhost:11434/v1", "model": ""}
    assert p["flat"]["price"] == {"in": 2.0, "out": 2.0}            # old USD per 1k -> per 1M
    assert cfg["default_provider"] == "hub"
    assert keyring["hub · claude-x"] == keyring["hub · aion"] == "sk-hub"
    assert "keys_to_reenter" not in cfg
    assert sorted(cfg.migrated) == ["hub · aion", "hub · claude-x"]
    # written back, with a backup of the old file
    assert json.loads(open(path).read())["providers"] == p
    assert json.loads(open(path + ".before-migration").read()) == OLD


def test_migration_is_idempotent(tmp_path, keyring):
    path = _write(tmp_path / "config.json", OLD)
    first = Config(path)
    second = Config(path)
    assert second["providers"] == first["providers"] and not second.migrated
    assert not second.migrate()
    assert list(second["providers"]) == list(first["providers"])


def test_migration_keeps_unrelated_keys_and_avoids_name_clash(tmp_path, keyring):
    data = {"providers": {"hub": {"url": "u", "models": ["a", "x/b"], "note": "mine"},
                          "hub · b": {"url": "other", "model": "zzz"}}}
    cfg = Config(_write(tmp_path / "config.json", data))
    assert cfg["providers"]["hub · b"] == {"url": "other", "model": "zzz"}      # untouched
    assert cfg["providers"]["hub · b (2)"]["model"] == "x/b"
    assert cfg["providers"]["hub"] == {"url": "u", "model": "a", "note": "mine"}


def test_migration_keyring_failure_is_flagged(tmp_path, keyring, monkeypatch):
    keyring["hub"] = "sk-hub"

    def refuse(p, k):
        raise secrets.SecretsError("locked")
    monkeypatch.setattr(secrets, "set_key", refuse)
    cfg = Config(_write(tmp_path / "config.json", OLD))
    assert sorted(cfg["keys_to_reenter"]) == ["hub · aion", "hub · claude-x"]
    cfg.key_entered("hub · aion")
    cfg.key_entered("hub · claude-x")
    assert "keys_to_reenter" not in cfg


def test_migration_without_key_needs_no_flag(tmp_path, keyring):
    cfg = Config(_write(tmp_path / "config.json", OLD))
    assert "keys_to_reenter" not in cfg and "hub · aion" not in keyring


def test_migration_survives_junk(tmp_path, keyring):
    data = {"providers": {"a": "not a dict", "b": {"models": "nope", "url": 5}, "c": {"url": "u", "models": []}}}
    cfg = Config(_write(tmp_path / "config.json", data))
    assert cfg.provider("a") == {"url": "", "model": ""}
    assert cfg.provider("b") == {"url": "", "model": ""}
    assert cfg.provider("c") == {"url": "u", "model": ""}


def test_provider_helpers(tmp_path, keyring):
    cfg = Config(str(tmp_path / "config.json"))
    assert cfg.provider_names() == []
    cfg.set_provider("hub", "https://hub.invalid/v1 ", "openai/gpt-4o", {"in": 1, "out": 2}, 128000)
    assert cfg["default_provider"] == "hub"
    assert cfg.provider("hub") == {"url": "https://hub.invalid/v1", "model": "openai/gpt-4o",
                                   "price": {"in": 1.0, "out": 2.0}, "context": 128000}
    cfg.set_provider("other", "u", "m", {"in": -1, "out": 2}, 0)                 # invalid -> dropped
    assert cfg.provider("other") == {"url": "u", "model": "m"} and cfg["default_provider"] == "hub"
    with pytest.raises(KeyError):
        cfg.provider("missing")
    # a legacy entry put into memory without migration resolves to its first model
    cfg["providers"]["old"] = {"url": "u", "models": ["m1", "m2"], "prices": {"m1": {"in": 1, "out": 1}}}
    assert cfg.provider("old") == {"url": "u", "model": "m1", "price": {"in": 1.0, "out": 1.0}}


def test_duplicate_provider_copies_url_and_key(tmp_path, keyring):
    cfg = Config(str(tmp_path / "config.json"))
    cfg.set_provider("hub", "https://hub.invalid/v1", "openai/gpt-4o", {"in": 1, "out": 2}, 1000)
    keyring["hub"] = "sk"
    name, copied = cfg.duplicate_provider("hub", model="anthropic/claude-x")
    assert (name, copied) == ("hub · claude-x", True) and keyring[name] == "sk"
    assert cfg.provider(name) == {"url": "https://hub.invalid/v1", "model": "anthropic/claude-x"}  # no stale price
    name2, _ = cfg.duplicate_provider("hub", "my copy")                          # same model keeps price
    assert cfg.provider(name2)["price"] == {"in": 1.0, "out": 2.0} and cfg.provider(name2)["context"] == 1000
    with pytest.raises(ValueError):
        cfg.duplicate_provider("hub", "my copy", "x")
    assert cfg.provider_names() == ["hub", "hub · claude-x", "my copy"]


def test_duplicate_provider_keyring_refuses(tmp_path, keyring, monkeypatch):
    cfg = Config(str(tmp_path / "config.json"))
    cfg.set_provider("hub", "u", "a")
    keyring["hub"] = "sk"

    def refuse(p, k):
        raise secrets.SecretsError("locked")
    monkeypatch.setattr(secrets, "set_key", refuse)
    name, copied = cfg.duplicate_provider("hub", model="b")
    assert not copied and cfg["keys_to_reenter"] == [name]


def test_split_legacy_single_model_field():
    assert split_legacy_provider("x", {"url": "u", "model": "m", "models": ["n"]}, ()) == [
        ("x", {"url": "u", "model": "m"}), ("x · n", {"url": "u", "model": "n"})]


def test_real_hub_model_names(tmp_path, keyring):
    """Model ids of a real hub (slashes, colons, dots) give readable unique names."""
    models = ["openai/gpt-4o-mini", "openai/gpt-4o-mini:free", "meta-llama/llama-3.1-8b-instruct",
              "x-ai/grok-4.1", "other/grok-4.1"]
    cfg = Config(_write(tmp_path / "config.json", {"providers": {"hub": {"url": "u", "models": models}}}))
    assert cfg.provider_names() == ["hub", "hub · gpt-4o-mini:free", "hub · llama-3.1-8b-instruct",
                                    "hub · grok-4.1", "hub · grok-4.1 (2)"]
    assert [cfg.provider(n)["model"] for n in cfg.provider_names()] == models


def test_migration_backup_never_overwritten(tmp_path, keyring):
    path = _write(tmp_path / "config.json", OLD)
    Config(path)
    second = dict(OLD, target_language="fr")
    _write(tmp_path / "config.json", second)
    Config(path)
    assert json.loads(open(path + ".before-migration").read()) == OLD
    assert json.loads(open(path + ".before-migration.2").read()) == second


def test_copy_key_never_persists_environment_key(monkeypatch):
    from lokingual.core import secrets as real
    stored = {}
    monkeypatch.setattr(real, "_keyring_key", lambda p: stored.get(p, ""))
    monkeypatch.setattr(real, "set_key", lambda p, k: stored.__setitem__(p, k))
    monkeypatch.setenv("LOKINGUAL_KEY_ENVONLY", "sk-env")
    assert real.get_key("envonly") == "sk-env"
    assert real.copy_key("envonly", "copy") is False and stored == {}
    stored["inring"] = "sk-ring"
    assert real.copy_key("inring", "copy") is True and stored["copy"] == "sk-ring"
