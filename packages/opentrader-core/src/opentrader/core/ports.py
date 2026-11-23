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
    NewsItem,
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
class FindsOrders(Protocol):
    """A broker that can look an order up by the client id it was sent with
    (`ApprovedOrder.client_id`): how the gate learns whether an order whose answer was lost
    (a dropped connection, a process that stopped mid-send) reached the broker."""

    def find(self, client_id: str) -> Order | None:
        """The order sent with `client_id`, or None when the broker has none. Raises when
        the broker can't be asked."""
        ...


@runtime_checkable
class LooksUpOrders(Protocol):
    """A broker whose `orders()` lists only recent orders (Alpaca: one page). Sync asks it
    for each order still open in the journal that the listing left out, so an order that
    filled or closed while nobody was syncing still reaches the journal."""

    def order(self, order_id: str) -> Order | None:
        """The order with the broker's own id `order_id`, or None when it has none."""
        ...


@runtime_checkable
class ReportsSettlements(Protocol):
    """A broker that settles option contracts itself and says so apart from its orders
    (Alpaca: account activities). The gate journals what it reports like a paper account's
    expiry orders, linked to the order that opened each contract."""

    def settlements(self) -> list[Order]:
        """Recent exercises, assignments and expiries as filled orders: the contract's
        closing order carries `broker_payload["option_event"]` (see `builtin.paper`), and
        it and any share order name the contract in `broker_payload["contract"]`."""
        ...


@runtime_checkable
class NewsPort(Protocol):
    """Headlines for symbols, as a broker's or data vendor's news API gives them."""

    def news(self, symbols: list[str], since: datetime) -> list[NewsItem]:
        """Items about any of `symbols` published at or after `since`, oldest first."""
        ...


@runtime_checkable
class SignalSource(Protocol):
    """A chat connector's feed. `opentrader run` polls it on every pass."""

    def poll(self) -> list[ChatMessage]:
        """Messages that arrived since the last poll, oldest first. Must not block for long."""
        ...


@dataclass(frozen=True)
class Action:
    """A button on a notification. Tapping it comes back as a `Reply` carrying `value`."""

    label: str
    value: str


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    level: Literal["info", "warning", "action"] = "info"
    actions: tuple[Action, ...] = ()
    # Our own link (the web UI's inbox, say), never one from a signal or a model. The title
    # and body may hold their text, so a notifier shows both as plain text, escaped for its
    # app, and only this as a link.
    link: str | None = None


@dataclass(frozen=True)
class SendResult:
    ok: bool
    message_id: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class Reply:
    """Someone tapped one of a notification's actions."""

    value: str  # the action's value
    sender_id: str  # who tapped, as the chat app identifies them
    chat_id: str
    message_id: str  # the notification it was on
    reply_id: str = ""  # the app's id for the tap, if answering it needs one


@runtime_checkable
class Notifier(Protocol):
    """Sends notifications to the one chat it was opened for."""

    def send(self, notification: Notification) -> SendResult: ...


@runtime_checkable
class ReplyChannel(Protocol):
    """A notifier whose actions can be tapped, such as Telegram's buttons."""

    def replies(self) -> list[Reply]:
        """Taps since the last call, oldest first. Must not block for long."""
        ...

    def answer(self, reply: Reply, text: str, keep_buttons: bool = False) -> None:
        """Tell the person who tapped what happened, and take the buttons off unless the
        notification is still waiting for an answer."""
        ...

    def close(self, message_id: str, text: str) -> None:
        """Take the buttons off a notification nobody answered, saying why."""
        ...


PORT_PROTOCOLS: dict[Port, type] = {
    Port.BROKER: BrokerPort,
    Port.MARKET_DATA: MarketDataPort,
    Port.SIGNALS: SignalSource,
    Port.NOTIFIER: Notifier,
}
"""Protocols the registry checks adapters against. Research and charting ports land later."""


PORT_VERSIONS: dict[Port, int] = {port: 1 for port in Port}
"""The contract version of each port. A plugin says which it was built against
(`implements = ["broker@1"]`); a port's version goes up only when its protocol changes in a
way an existing adapter would get wrong, so plugins keep working across opentrader releases."""


def port_contract(port: Port) -> str:
    """How a manifest names this port's current contract: `broker@1`."""
    return f"{port.value}@{PORT_VERSIONS[port]}"
