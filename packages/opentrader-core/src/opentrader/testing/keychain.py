"""An in-memory stand-in for the OS keychain, with the three `keyring` calls opentrader uses."""

from __future__ import annotations

import pytest


class MemoryKeychain:
    def __init__(self) -> None:
        self.saved: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, user: str) -> str | None:
        return self.saved.get((service, user))

    def set_password(self, service: str, user: str, value: str) -> None:
        self.saved[(service, user)] = value

    def delete_password(self, service: str, user: str) -> None:
        if (service, user) not in self.saved:
            raise LookupError(f"nothing saved for {user}")
        del self.saved[(service, user)]


@pytest.fixture
def memory_keychain(monkeypatch: pytest.MonkeyPatch) -> MemoryKeychain:
    """Point every credential lookup and write at a fresh MemoryKeychain."""
    keychain = MemoryKeychain()
    monkeypatch.setattr("opentrader.connectors.credentials._keyring", lambda: keychain)
    return keychain
