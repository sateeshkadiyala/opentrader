"""Where connector credentials come from. They go to the adapter, never to the model.

Each auth field is looked up in this order:

1. The environment: `OPENTRADER_<CONNECTOR>_<ACCOUNT>_<FIELD>`, then
   `OPENTRADER_<CONNECTOR>_<FIELD>`, then any vendor names the field lists in `env`
   (Alpaca's own `APCA_API_KEY_ID`, for example).
2. The OS keychain, through the optional `keyring` package, under the service `opentrader`
   and the user name `<connector>:<account>:<field>`.

Values passed explicitly (such as a CLI flag) win over both.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping

from .descriptor import AuthField, ConnectorDescriptor

KEYRING_SERVICE = "opentrader"


class MissingCredentialsError(LookupError):
    def __init__(self, connector: str, fields: list[AuthField]) -> None:
        self.connector = connector
        self.fields = fields
        hints = ", ".join(f"{f.label} ({env_names(connector, None, f)[-1]})" for f in fields)
        super().__init__(
            f"{connector} needs {hints}; set them in the environment or the OS keychain"
        )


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


def _keyring_get() -> Callable[[str, str], str | None] | None:
    try:
        import keyring
    except ImportError:
        return None
    return keyring.get_password


def resolve_credentials(
    descriptor: ConnectorDescriptor,
    account: str | None = None,
    explicit: Mapping[str, str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    keyring_get: Callable[[str, str], str | None] | None = None,
) -> dict[str, str]:
    """Collect every auth field the descriptor declares. Raises if a required one is missing."""
    env = os.environ if environ is None else environ
    get = keyring_get if keyring_get is not None else _keyring_get()
    values = {k: v for k, v in (explicit or {}).items() if v}
    missing = []
    for field in descriptor.auth_fields:
        if field.key in values:
            continue
        value = next((env[n] for n in env_names(descriptor.id, account, field) if env.get(n)), None)
        if value is None and get is not None:
            try:
                value = get(KEYRING_SERVICE, keyring_user(descriptor.id, account, field))
            except Exception:  # a locked or absent keychain is the same as no entry
                value = None
        if value:
            values[field.key] = value
        elif field.required:
            missing.append(field)
    if missing:
        raise MissingCredentialsError(descriptor.id, missing)
    return values
