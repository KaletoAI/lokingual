"""Safety net for the whole suite: the real system keyring is never read or written in tests."""
import pytest


@pytest.fixture(autouse=True)
def _block_real_keyring(monkeypatch):
    try:
        import keyring
    except ImportError:
        return

    def blocked(*_a, **_k):
        raise RuntimeError("the real keyring is blocked in tests")
    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, blocked)
