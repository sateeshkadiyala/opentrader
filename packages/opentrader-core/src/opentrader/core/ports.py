"""Ports: the typed contracts every adapter implements.

The core depends only on these protocols. An adapter declares which ports it implements in
its `ConnectorDescriptor`, and the connector registry turns port methods into agent tools.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable

from .approval import ApprovedOrder
from .models import (
    Account,
    Bar,
    ChatMessage,
    Instrument,
    Order,
    OrderStatus,
    Position,
    Quote,
    Timeframe,
)


class Port(StrEnum):
    BROKER = "broker"
    MARKET_DATA = "market_data"
    SIGNALS = "signals"
    RESEARCH = "research"
    CHARTING = "charting"
    NOTIFIER = "notifier"


@runtime_checkable
class MarketDataPort(Protocol):
    def quote(self, instrument: Instrument) -> Quote: ...

    def bars(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]: ...


@runtime_checkable
class StreamingMarketDataPort(MarketDataPort, Protocol):
    def stream(self, instruments: list[Instrument]) -> AsyncIterator[Quote]: ...


@runtime_checkable
class BrokerPort(Protocol):
    mode: Literal["paper", "live"]

    def account(self) -> Account: ...

    def positions(self) -> list[Position]: ...

    def orders(self, status: OrderStatus | None = None) -> list[Order]: ...

    def submit(self, order: ApprovedOrder) -> Order: ...

    def cancel(self, order_id: str) -> Order: ...


@runtime_checkable
class SignalSource(Protocol):
    """A chat connector's feed. `opentrader run` polls it on every pass."""

    def poll(self) -> list[ChatMessage]:
        """Messages that arrived since the last poll, oldest first. Must not block for long."""
        ...


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    level: Literal["info", "warning", "action"] = "info"


@dataclass(frozen=True)
class SendResult:
    ok: bool
    message_id: str | None = None
    error: str | None = None


@runtime_checkable
class Notifier(Protocol):
    def send(self, notification: Notification) -> SendResult: ...


PORT_PROTOCOLS: dict[Port, type] = {
    Port.BROKER: BrokerPort,
    Port.MARKET_DATA: MarketDataPort,
    Port.SIGNALS: SignalSource,
    Port.NOTIFIER: Notifier,
}
"""Protocols the registry checks adapters against. Research and charting ports land later."""
