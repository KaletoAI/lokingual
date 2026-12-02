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
    assert json.loads(open(path, encoding="utf-8").read())["providers"] == p
    assert json.loads(open(path + ".before-migration", encoding="utf-8").read()) == OLD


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


def test_secrets_keyring_error_propagates_and_get_key_records_last_error(tmp_path, monkeypatch):
    from lokingual.core.errors import LokingualError
    assert issubclass(secrets.SecretsError, LokingualError)

    # conftest blocks real keyring with RuntimeError -> _keyring_key raises SecretsError
    with pytest.raises(secrets.SecretsError, match="blocked in tests"):
        secrets._keyring_key("hub")
    with pytest.raises(secrets.SecretsError):
        secrets.copy_key("hub", "copy")

    # get_key stays tolerant and records last_error; env key clears last_error
    assert secrets.get_key("hub") == ""
    assert secrets.last_error and "blocked in tests" in secrets.last_error
    assert not secrets.has_env_key("hub")
    monkeypatch.setenv("LOKINGUAL_KEY_HUB", "sk-from-env")
    assert secrets.has_env_key("hub")
    assert secrets.get_key("hub") == "sk-from-env"
    assert secrets.last_error is None

    # Config.migrate and duplicate_provider catch SecretsError from copy_key read failure
    cfg = Config(_write(tmp_path / "config.json", OLD))
    assert sorted(cfg["keys_to_reenter"]) == ["hub · aion", "hub · claude-x"]
    name, copied = cfg.duplicate_provider("hub", model="other-m")
    assert not copied and name in cfg["keys_to_reenter"]


def test_corrupt_or_non_dict_config_raises_lokingual_error_and_games_null_ok(tmp_path):
    from lokingual.core.errors import LokingualError

    bad = tmp_path / "corrupt.json"
    bad.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(LokingualError, match="not valid JSON – fix or delete it") as exc:
        Config(str(bad))
    assert str(bad) in str(exc.value)

    arr = tmp_path / "list.json"
    arr.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(LokingualError, match="not valid JSON – fix or delete it") as exc2:
        Config(str(arr))
    assert str(arr) in str(exc2.value)

    null_games = tmp_path / "null_games.json"
    null_games.write_text('{"games": null}', encoding="utf-8")
    cfg = Config(str(null_games))
    cfg.game("rimworld")["game_path"] = "/tmp/rw"
    assert cfg["games"]["rimworld"]["game_path"] == "/tmp/rw"


def test_config_rejects_url_credentials_and_validates_target_language(tmp_path, capsys):
    from lokingual.core.config import DEFAULTS, make_provider

    for bad_url in ("https://user:pass@api.example.com/v1", "http://token@localhost:8000/v1"):
        with pytest.raises(ValueError, match="Do not put credentials in the URL"):
            make_provider(bad_url, "m")
        cfg = Config(str(tmp_path / "c.json"))
        with pytest.raises(ValueError, match="Do not put credentials in the URL"):
            cfg.set_provider("p", bad_url, "m")

    # deepcopy of DEFAULTS keeps module defaults untouched
    cfg = Config(str(tmp_path / "fresh.json"))
    cfg["providers"]["x"] = {"url": "http://localhost/v1", "model": "m"}
    assert DEFAULTS["providers"] == {}

    # valid target_language tags kept
    valid_path = tmp_path / "valid_lang.json"
    valid_path.write_text('{"target_language": "pt-BR"}', encoding="utf-8")
    assert Config(str(valid_path))["target_language"] == "pt-BR"
    assert capsys.readouterr().err == ""

    # invalid target_language falls back to default and warns on stderr
    for bad_lang in ("../evil", "de/fr", "de\n", "", 42):
        p = tmp_path / "bad_lang.json"
        p.write_text(json.dumps({"target_language": bad_lang}), encoding="utf-8")
        loaded = Config(str(p))
        assert loaded["target_language"] == DEFAULTS["target_language"]
        assert "target_language" in capsys.readouterr().err
