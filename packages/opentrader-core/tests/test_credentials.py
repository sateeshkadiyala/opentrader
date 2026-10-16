import pytest

from opentrader.connectors import (
    AuthField,
    ConnectorDescriptor,
    MissingCredentialsError,
    resolve_credentials,
)
from opentrader.connectors.credentials import KEYRING_SERVICE, env_names
from opentrader.core import Port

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
