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


@dataclass(frozen=True)
class AuthField:
    key: str
    label: str
    secret: bool = False
    required: bool = True
    help: str = ""
    env: tuple[str, ...] = ()  # vendor environment variables also read, such as APCA_API_KEY_ID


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
