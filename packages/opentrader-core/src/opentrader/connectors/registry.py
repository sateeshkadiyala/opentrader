"""Connector registry: discovers plugins by entry point and opens adapters behind their ports.

Connectors are addressed like aisuite addresses models: `"<connector>:<account>"`, for
example `"alpaca:paper"` or `"ibkr:main"`. The account part is a user-chosen label.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from importlib.metadata import EntryPoint, entry_points
from typing import Any

from ..core.ports import PORT_PROTOCOLS, Port
from .descriptor import Connector, ConnectorDescriptor, Mode

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "opentrader.connectors"


class ConnectorError(Exception):
    pass


class UnknownConnectorError(ConnectorError, KeyError):
    pass


class PortMismatchError(ConnectorError, TypeError):
    pass


class ConnectorOffError(ConnectorError, KeyError):
    """The connector's plugin is installed but not on this desk, so it wasn't loaded."""

    def __init__(self, connector_id: str, plugin_id: str) -> None:
        super().__init__(
            f"{connector_id} comes with the {plugin_id} plugin, which is off on this desk; "
            f"add it with `opentrader plugins enable {plugin_id}`"
        )
        self.connector_id = connector_id
        self.plugin_id = plugin_id

    def __str__(self) -> str:
        return str(self.args[0])


@dataclass(frozen=True)
class ConnectorRef:
    connector: str
    account: str | None = None

    @classmethod
    def parse(cls, ref: str) -> ConnectorRef:
        connector, sep, account = (ref or "").strip().partition(":")
        if not connector or (sep and not account):
            raise ValueError(f"invalid connector ref {ref!r} (expected 'connector[:account]')")
        return cls(connector.lower(), account or None)

    def __str__(self) -> str:
        return f"{self.connector}:{self.account}" if self.account else self.connector


@dataclass(frozen=True)
class DiscoveryError:
    entry_point: str
    error: str


class ConnectorRegistry:
    def __init__(self) -> None:
        self._connectors: dict[str, Connector] = {}
        self.discovery_errors: list[DiscoveryError] = []
        # connector id -> the Python distribution its entry point came from; connectors
        # registered directly (the ones that ship with opentrader) have none
        self.sources: dict[str, str] = {}
        # connector id -> the plugin it comes with, for connectors whose plugin is off this
        # desk: they were never loaded, and opening one says which plugin to turn on
        self.off: dict[str, str] = {}

    def register(self, connector: Connector, *, replace: bool = False) -> None:
        if not isinstance(connector, Connector):
            raise TypeError(f"{connector!r} does not implement the Connector contract")
        cid = connector.descriptor.id
        if cid in self._connectors and not replace:
            raise ConnectorError(f"connector {cid!r} is already registered")
        self._connectors[cid] = connector

    def discover(
        self,
        eps: Iterable[EntryPoint] | None = None,
        *,
        skip: Callable[[EntryPoint], bool] | None = None,
    ) -> list[str]:
        """Load connectors from installed plugins. A broken plugin is recorded, not fatal.
        An entry point `skip` says yes to (its plugin is off this desk) is never imported."""
        found: list[str] = []
        for ep in entry_points(group=ENTRY_POINT_GROUP) if eps is None else eps:
            if skip is not None and skip(ep):
                continue
            try:
                obj = ep.load()
                connector = obj() if isinstance(obj, type) else obj
                self.register(connector)
                found.append(connector.descriptor.id)
                dist = getattr(ep, "dist", None)
                if dist is not None:
                    self.sources[connector.descriptor.id] = dist.name
            except Exception as exc:  # one broken plugin must not break the rest
                log.warning("failed to load connector %s: %s", ep.name, exc)
                self.discovery_errors.append(
                    DiscoveryError(ep.name, f"{type(exc).__name__}: {exc}")
                )
        return found

    def get(self, connector_id: str) -> Connector:
        try:
            return self._connectors[connector_id.lower()]
        except KeyError:
            if connector_id.lower() in self.off:
                raise ConnectorOffError(
                    connector_id.lower(), self.off[connector_id.lower()]
                ) from None
            known = ", ".join(sorted(self._connectors)) or "none"
            raise UnknownConnectorError(
                f"unknown connector {connector_id!r} (installed: {known})"
            ) from None

    def descriptors(self) -> list[ConnectorDescriptor]:
        return [c.descriptor for c in self._connectors.values()]

    def open(
        self,
        ref: str | ConnectorRef,
        credentials: Mapping[str, str],
        mode: Mode,
        **context: Any,
    ) -> Any:
        """Open an adapter and verify it implements every port its descriptor declares.

        `context` passes services an adapter may need from the harness, such as the
        `market_data` adapter the paper broker fills against.
        """
        parsed = ConnectorRef.parse(ref) if isinstance(ref, str) else ref
        connector = self.get(parsed.connector)
        desc = connector.descriptor
        if mode not in desc.modes:
            raise ConnectorError(f"connector {desc.id!r} does not support {mode} mode")
        adapter = connector.open(credentials, mode, **context)
        check_ports(adapter, desc)
        check_mode(adapter, desc, mode)
        return adapter


def check_mode(adapter: Any, descriptor: ConnectorDescriptor, mode: Mode) -> None:
    """A broker must report the mode it was opened in. The risk gate keys live trading off
    `broker.mode`, so an adapter opened for paper that says otherwise (or one opened for live
    that says paper) is refused here, before anything can trade through it."""
    if Port.BROKER not in descriptor.ports:
        return
    reported = getattr(adapter, "mode", None)
    if reported != mode:
        close = getattr(adapter, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # refusing matters more than a clean close
                log.debug("closing a refused %s adapter failed", descriptor.id, exc_info=True)
        raise ConnectorError(
            f"connector {descriptor.id!r} was opened for {mode} but its broker reports "
            f"{reported!r}; refusing to trade through it"
        )


def check_ports(adapter: Any, descriptor: ConnectorDescriptor) -> None:
    missing = [
        port.value
        for port in descriptor.ports
        if port in PORT_PROTOCOLS and not isinstance(adapter, PORT_PROTOCOLS[port])
    ]
    if missing:
        raise PortMismatchError(
            f"connector {descriptor.id!r} declares {', '.join(sorted(missing))} "
            "but its adapter does not implement them"
        )
