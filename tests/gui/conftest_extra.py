"""Extra GUI test helpers for the one-provider-one-model schema (import explicitly in test modules)."""
import pytest

URL = "http://fake.invalid/v1"


def set_providers(cfg, providers: dict, default: str | None = None, keys: dict | None = None) -> None:
    """Replace the providers of `cfg` (new schema) and store test keys in the (patched) keyring."""
    from lokingual.core import secrets
    cfg["providers"] = {name: dict(p) for name, p in providers.items()}
    cfg["default_provider"] = default if default is not None else next(iter(providers), "")
    for name, key in (keys or {}).items():
        secrets.set_key(name, key)


@pytest.fixture
def providers(workspace):
    """fake (fake-model, priced), strict (model "refuser" refuses everything), other (other-model)."""
    set_providers(workspace.cfg, {
        "fake": {"url": URL, "model": "fake-model", "price": {"in": 0.5, "out": 1.5}},
        "strict": {"url": URL, "model": "refuser", "price": {"in": 1.0, "out": 2.0}},
        "other": {"url": URL, "model": "other-model"},
    }, default="fake", keys={"strict": "k-strict", "other": "k-other"})
    return workspace
