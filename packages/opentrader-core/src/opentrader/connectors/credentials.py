"""Where connector credentials come from. They go to the adapter, never to the model.

Each auth field is looked up in this order:

1. The environment: `OPENTRADER_<CONNECTOR>_<ACCOUNT>_<FIELD>`, then
   `OPENTRADER_<CONNECTOR>_<FIELD>`, then any vendor names the field lists in `env`
   (Alpaca's own `APCA_API_KEY_ID`, for example).
2. The OS keychain, through the `keyring` package, under the service `opentrader` and the
   user name `<connector>:<account>:<field>`. On a machine with no usable keychain (a server),
   or with `OPENTRADER_SECRETS=file`, the same entries live in an encrypted file instead (see
   `secretfile`): `_keyring()` is the one place either is picked, and every read and write
   goes through it.

Values passed explicitly (such as a CLI flag) win over both. A connector with
`descriptor.oauth` may instead have an OAuth access token saved as `<connector>:<account>:
oauth_token` (see `oauth`): an account with one uses it, and its required keys aren't
looked up at all. `opentrader connect` writes to the
keychain with `store_credentials`; `opentrader connectors --check` reports where each value was
found with `credential_sources`, never the value itself.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from typing import Any

from .descriptor import AuthField, ConnectorDescriptor

KEYRING_SERVICE = "opentrader"
TOKEN_FIELD = "oauth_token"  # an OAuth sign-in's access token, beside or instead of keys
TOKEN = AuthField(TOKEN_FIELD, "Sign-in (OAuth)", secret=True, required=False)


class MissingCredentialsError(LookupError):
    def __init__(self, connector: str, fields: list[AuthField]) -> None:
        self.connector = connector
        self.fields = fields
        hints = ", ".join(f"{f.label} ({env_names(connector, None, f)[-1]})" for f in fields)
        super().__init__(
            f"{connector} needs {hints}; set them in the environment or the OS keychain"
        )


class KeychainUnavailableError(RuntimeError):
    """No usable OS keychain: the `keyring` package is missing or has no backend."""


def _env_part(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", text.upper()).strip("_")


def env_names(connector: str, account: str | None, field: AuthField) -> list[str]:
    """Environment variables checked for one field, in order."""
    c, f = _env_part(connector), _env_part(field.key)
    names = []
    if account:
        names.append(f"OPENTRADER_{c}_{_env_part(account)}_{f}")
    names.append(f"OPENTRADER_{c}_{f}")
    names.extend(field.env)
    return names


def keyring_user(connector: str, account: str | None, field: AuthField) -> str:
    return f"{connector}:{account or 'default'}:{field.key}"


def token_user(connector: str, account: str | None) -> str:
    return keyring_user(connector, account, TOKEN)


def _keyring() -> Any | None:
    """Where saved keys live: the keyring module, the encrypted secrets file, or None (no
    keyring package, and `OPENTRADER_SECRETS=keyring`). Auto picks the file when keyring
    has no usable backend, as on a headless server."""
    from .secretfile import FileSecrets, choice

    picked = choice()
    if picked == "file":
        return FileSecrets.from_env()
    try:
        import keyring
    except ImportError:
        return None if picked == "keyring" else FileSecrets.from_env()
    if picked == "keyring":
        return keyring
    if _has_no_backend(keyring):
        return FileSecrets.from_env()
    return keyring


def store_name(backend: Any | None = None) -> str:
    """The store keys are saved to, in words: "the OS keychain" or the encrypted file."""
    from .secretfile import FileSecrets

    keychain = backend if backend is not None else _keyring()
    if isinstance(keychain, FileSecrets):
        return "the encrypted secrets file"
    return "the OS keychain"


def _keyring_get() -> Callable[[str, str], str | None] | None:
    backend = _keyring()
    return backend.get_password if backend is not None else None


Lookup = Callable[[str, str], str | None]


def _find(
    descriptor: ConnectorDescriptor,
    account: str | None,
    field: AuthField,
    env: Mapping[str, str],
    get: Lookup | None,
) -> tuple[str | None, str | None]:
    """The field's value and where it came from: an env var name or "keychain"."""
    for name in env_names(descriptor.id, account, field):
        if env.get(name):
            return env[name], name
    if get is not None:
        try:
            value = get(KEYRING_SERVICE, keyring_user(descriptor.id, account, field))
        except Exception:  # a locked or absent keychain is the same as no entry
            value = None
        if value:
            return value, "keychain"
    return None, None


def resolve_credentials(
    descriptor: ConnectorDescriptor,
    account: str | None = None,
    explicit: Mapping[str, str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    keyring_get: Lookup | None = None,
) -> dict[str, str]:
    """Collect every auth field the descriptor declares. Raises if a required one is missing."""
    env = os.environ if environ is None else environ
    get = keyring_get if keyring_get is not None else _keyring_get()
    values = {k: v for k, v in (explicit or {}).items() if v}
    token = _saved_token(descriptor, account, get)
    if token:
        values[TOKEN_FIELD] = token
    missing = []
    for field in descriptor.auth_fields:
        if field.key in values or (token and field.required):
            continue  # signed in with OAuth: no keys
        value, _ = _find(descriptor, account, field, env, get)
        if value:
            values[field.key] = value
        elif field.required:
            missing.append(field)
    if missing:
        raise MissingCredentialsError(descriptor.id, missing)
    return values


def _saved_token(
    descriptor: ConnectorDescriptor, account: str | None, get: Lookup | None
) -> str | None:
    if not descriptor.oauth or get is None:
        return None
    try:
        return get(KEYRING_SERVICE, token_user(descriptor.id, account)) or None
    except Exception:  # a locked or absent keychain is the same as no entry
        return None


def credential_sources(
    descriptor: ConnectorDescriptor,
    account: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    keyring_get: Lookup | None = None,
) -> list[tuple[AuthField, str | None]]:
    """Where each auth field would be read from (None when it is not set). No values."""
    env = os.environ if environ is None else environ
    get = keyring_get if keyring_get is not None else _keyring_get()
    rows = [(f, _find(descriptor, account, f, env, get)[1]) for f in descriptor.auth_fields]
    if not _saved_token(descriptor, account, get):
        return rows
    # signed in with OAuth: the keys aren't used, so they aren't listed
    return [(TOKEN, "keychain")] + [(f, s) for f, s in rows if not f.required]


def require_keychain(backend: Any | None = None) -> Any:
    """The keyring module (or the given backend), or an error saying why there is none."""
    from .secretfile import FileSecrets

    keychain = backend if backend is not None else _keyring()
    if keychain is None:
        raise KeychainUnavailableError("the OS keychain needs the keyring package")
    if isinstance(keychain, FileSecrets):
        keychain.ready()  # a key, and a file that opens with it
        return keychain
    if backend is None and _has_no_backend(keychain):
        raise KeychainUnavailableError("no OS keychain was found on this machine")
    return keychain


def _has_no_backend(keyring: Any) -> bool:
    """True when keyring fell back to its fail backend, as on a headless Linux box."""
    try:
        from keyring.backends.fail import Keyring as Fail

        return isinstance(keyring.get_keyring(), Fail)
    except Exception:
        return False


def store_credentials(
    descriptor: ConnectorDescriptor,
    account: str | None,
    values: Mapping[str, str],
    *,
    backend: Any | None = None,
) -> list[str]:
    """Save values to the OS keychain (or the secrets file). Returns the user names written."""
    keychain = require_keychain(backend)
    known = {f.key: f for f in descriptor.auth_fields}
    written = []
    for key, value in values.items():
        if key not in known:
            raise KeyError(f"{descriptor.id} has no credential field {key!r}")
        if not value:
            continue
        user = keyring_user(descriptor.id, account, known[key])
        try:
            keychain.set_password(KEYRING_SERVICE, user, value)
        except KeychainUnavailableError:
            raise
        except Exception as exc:
            raise KeychainUnavailableError(f"could not write to the OS keychain: {exc}") from exc
        written.append(user)
    return written


def forget_credentials(
    descriptor: ConnectorDescriptor, account: str | None, *, backend: Any | None = None
) -> list[str]:
    """Remove every saved field of one connector account from the keychain, and its OAuth
    sign-in."""
    keychain = require_keychain(backend)
    removed = []
    for field in descriptor.auth_fields + ((TOKEN,) if descriptor.oauth else ()):
        user = keyring_user(descriptor.id, account, field)
        try:
            keychain.delete_password(KEYRING_SERVICE, user)
        except Exception:  # nothing saved under this name
            continue
        removed.append(user)
    return removed
