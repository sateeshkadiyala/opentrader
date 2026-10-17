import pytest

from opentrader.connectors import (
    AuthField,
    ConnectorDescriptor,
    KeychainUnavailableError,
    MissingCredentialsError,
    credential_sources,
    forget_credentials,
    require_keychain,
    resolve_credentials,
    store_credentials,
)
from opentrader.connectors.credentials import KEYRING_SERVICE, env_names
from opentrader.core import Port
from opentrader.testing import MemoryKeychain

DESC = ConnectorDescriptor(
    id="acme-broker",
    title="Acme",
    ports=frozenset({Port.BROKER}),
    auth_fields=(
        AuthField("api_key", "API key", env=("ACME_KEY",)),
        AuthField("secret", "Secret", secret=True),
        AuthField("region", "Region", required=False),
    ),
)


def test_env_names_in_lookup_order():
    field = DESC.auth_fields[0]
    assert env_names("acme-broker", "main", field) == [
        "OPENTRADER_ACME_BROKER_MAIN_API_KEY",
        "OPENTRADER_ACME_BROKER_API_KEY",
        "ACME_KEY",
    ]


def test_account_specific_env_wins_then_generic_then_vendor():
    env = {
        "ACME_KEY": "vendor",
        "OPENTRADER_ACME_BROKER_API_KEY": "generic",
        "OPENTRADER_ACME_BROKER_MAIN_API_KEY": "main",
        "OPENTRADER_ACME_BROKER_SECRET": "s",
    }
    got = resolve_credentials(DESC, "main", environ=env, keyring_get=lambda *a: None)
    assert got == {"api_key": "main", "secret": "s"}
    got = resolve_credentials(DESC, "other", environ=env, keyring_get=lambda *a: None)
    assert got["api_key"] == "generic"
    del env["OPENTRADER_ACME_BROKER_API_KEY"]
    assert resolve_credentials(DESC, None, environ=env, keyring_get=None)["api_key"] == "vendor"


def test_explicit_values_win_and_keychain_fills_the_rest():
    asked = []

    def keychain(service, user):
        asked.append((service, user))
        return {"acme-broker:main:secret": "from-keychain"}.get(user)

    got = resolve_credentials(DESC, "main", {"api_key": "flag"}, environ={}, keyring_get=keychain)
    assert got == {"api_key": "flag", "secret": "from-keychain"}
    assert (KEYRING_SERVICE, "acme-broker:main:secret") in asked


def test_missing_required_fields_are_named():
    with pytest.raises(MissingCredentialsError) as err:
        resolve_credentials(DESC, None, environ={}, keyring_get=None)
    assert [f.key for f in err.value.fields] == ["api_key", "secret"]
    assert "ACME_KEY" in str(err.value) and "OPENTRADER_ACME_BROKER_SECRET" in str(err.value)


def test_a_broken_keychain_counts_as_empty():
    def broken(service, user):
        raise RuntimeError("locked")

    env = {"ACME_KEY": "k"}
    with pytest.raises(MissingCredentialsError):
        resolve_credentials(DESC, None, environ=env, keyring_get=broken)


def test_stored_values_are_found_and_sources_name_no_values():
    keychain = MemoryKeychain()
    written = store_credentials(
        DESC, "main", {"api_key": "k", "secret": "s", "region": ""}, backend=keychain
    )
    assert written == ["acme-broker:main:api_key", "acme-broker:main:secret"]
    got = resolve_credentials(DESC, "main", environ={}, keyring_get=keychain.get_password)
    assert got == {"api_key": "k", "secret": "s"}
    env = {"ACME_KEY": "from-env"}
    sources = credential_sources(DESC, "main", environ=env, keyring_get=keychain.get_password)
    assert [(f.key, src) for f, src in sources] == [
        ("api_key", "ACME_KEY"),
        ("secret", "keychain"),
        ("region", None),
    ]


def test_forget_removes_only_what_was_saved():
    keychain = MemoryKeychain()
    store_credentials(DESC, "main", {"secret": "s"}, backend=keychain)
    assert forget_credentials(DESC, "main", backend=keychain) == ["acme-broker:main:secret"]
    assert keychain.saved == {}
    assert forget_credentials(DESC, "main", backend=keychain) == []


def test_storing_needs_a_keychain_and_known_fields(monkeypatch):
    monkeypatch.setattr("opentrader.connectors.credentials._keyring", lambda: None)
    with pytest.raises(KeychainUnavailableError, match="keyring package"):
        store_credentials(DESC, "main", {"secret": "s"})
    with pytest.raises(KeyError):
        store_credentials(DESC, "main", {"nope": "x"}, backend=MemoryKeychain())

    class Locked(MemoryKeychain):
        def set_password(self, service, user, value):
            raise RuntimeError("no backend")

    with pytest.raises(KeychainUnavailableError, match="no backend"):
        store_credentials(DESC, "main", {"secret": "s"}, backend=Locked())


def test_a_machine_without_a_keychain_is_reported_up_front(monkeypatch):
    import keyring
    from keyring.backends.fail import Keyring as Fail

    monkeypatch.setattr(keyring, "get_keyring", lambda: Fail())
    monkeypatch.setattr("opentrader.connectors.credentials._keyring", lambda: keyring)
    with pytest.raises(KeychainUnavailableError, match="no OS keychain"):
        require_keychain()
