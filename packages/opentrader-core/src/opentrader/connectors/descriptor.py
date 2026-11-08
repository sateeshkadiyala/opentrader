"""Connector descriptors and the connector contract.

A descriptor is data: what the connector is, which ports it implements, what credentials it
needs and how to explain them. Setup screens and the CLI wizard are generated from it, so
adding a connector is mostly a descriptor plus the port methods.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from ..core.models import AssetClass
from ..core.ports import Port

Mode = Literal["paper", "live"]


FieldKind = Literal["text", "secret", "number", "path", "choice"]
FIELD_KINDS: tuple[FieldKind, ...] = ("text", "secret", "number", "path", "choice")


@dataclass(frozen=True)
class AuthField:
    """One setting a connector account needs: the schema `opentrader connect`, the web
    form on Settings › Connectors and a sign-in again all render from, so a connector never
    writes its own setup screen.

    `kind` says how it is asked for and checked: text, secret (hidden as it's typed, never
    shown again), a whole number, a path on this computer, or one of `choices`. `default` is
    what an empty answer means; it is shown, and saved only for a required field."""

    key: str
    label: str
    secret: bool = False
    required: bool = True
    help: str = ""
    env: tuple[str, ...] = ()  # vendor environment variables also read, such as APCA_API_KEY_ID
    kind: FieldKind = "text"
    default: str = ""
    choices: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in FIELD_KINDS:
            raise ValueError(f"field {self.key!r}: kind must be one of {', '.join(FIELD_KINDS)}")
        if self.secret and self.kind == "text":
            object.__setattr__(self, "kind", "secret")
        elif self.kind == "secret":
            object.__setattr__(self, "secret", True)
        elif self.secret:
            raise ValueError(f"field {self.key!r}: a secret is asked for as kind secret")
        if (self.kind == "choice") != bool(self.choices):
            raise ValueError(f"field {self.key!r}: choices go with kind choice, and only it")
        if self.secret and self.default:
            raise ValueError(f"field {self.key!r}: a secret has no default")
        if self.default:
            self.parse(self.default)

    def parse(self, value: str) -> str:
        """The answer as it is saved: trimmed, the default for an empty answer to a required
        field, and checked against the kind. Raises ValueError saying what's wrong (never
        quoting a secret)."""
        value = value.strip()
        if not value:
            return self.default if self.required else ""
        if "\n" in value or "\r" in value or "\x00" in value:
            raise ValueError(f"{self.label} must be one line")
        if len(value) > 4096:
            raise ValueError(f"{self.label} is too long")
        if self.kind == "number" and not (value.isascii() and value.isdigit()):
            raise ValueError(f"{self.label} must be a whole number, such as {self.default or 1}")
        if self.kind == "choice" and value.lower() not in self.choices:
            raise ValueError(f"{self.label} must be one of {', '.join(self.choices)}")
        return value.lower() if self.kind == "choice" else value


@dataclass(frozen=True)
class ConnectorDescriptor:
    id: str  # short, lowercase, used in refs like "alpaca:paper"
    title: str
    ports: frozenset[Port]
    asset_classes: frozenset[AssetClass] = frozenset()
    modes: frozenset[Mode] = frozenset({"paper"})
    auth_fields: tuple[AuthField, ...] = ()
    description: str = ""
    docs_url: str | None = None
    oauth: bool = False  # can also sign in with OAuth instead of keys (see `oauth.py`)

    def __post_init__(self) -> None:
        if not self.id or not self.id.replace("_", "").replace("-", "").isalnum():
            raise ValueError(f"invalid connector id {self.id!r}")
        if self.id != self.id.lower():
            raise ValueError(f"connector id must be lowercase: {self.id!r}")
        if not self.ports:
            raise ValueError(f"connector {self.id!r} declares no ports")
        if Port.BROKER in self.ports and not self.modes:
            raise ValueError(f"broker connector {self.id!r} declares no modes")


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    identity: str | None = None  # shown back to the user, never a secret
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Connector(Protocol):
    """What a plugin registers under the `opentrader.connectors` entry-point group."""

    descriptor: ConnectorDescriptor

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        """Make one real read call to confirm the credentials work. `context` carries the
        account label (`account`) for connectors that keep state per account."""
        ...

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> Any:
        """Return an adapter implementing every port in `descriptor.ports`.

        `context` carries harness services, for example `market_data` for a simulated broker.
        """
        ...
