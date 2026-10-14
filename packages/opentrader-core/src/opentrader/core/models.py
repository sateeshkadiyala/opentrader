"""Canonical trading types.

Every adapter translates vendor payloads into these types, so nothing vendor-shaped crosses a
port. Prices and quantities are `Decimal` to avoid float rounding in money math.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any


class AssetClass(StrEnum):
    EQUITY = "equity"
    OPTION = "option"
    CRYPTO = "crypto"
    FUTURE = "future"
    FOREX = "forex"


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"


class TimeInForce(StrEnum):
    DAY = "day"
    GTC = "gtc"
    IOC = "ioc"
    FOK = "fok"


class OrderStatus(StrEnum):
    PENDING = "pending"
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"


class Timeframe(StrEnum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    D1 = "1d"
    W1 = "1w"


class OptionRight(StrEnum):
    CALL = "call"
    PUT = "put"


@dataclass(frozen=True)
class OptionDetails:
    underlying: str
    expiry: datetime
    strike: Decimal
    right: OptionRight
    multiplier: int = 100


@dataclass(frozen=True)
class Instrument:
    symbol: str
    asset_class: AssetClass = AssetClass.EQUITY
    exchange: str | None = None
    currency: str = "USD"
    option: OptionDetails | None = None

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValueError("Instrument.symbol is required")
        if (self.asset_class is AssetClass.OPTION) != (self.option is not None):
            raise ValueError("option details are required for options, and only for options")


@dataclass(frozen=True)
class Quote:
    instrument: Instrument
    bid: Decimal | None
    ask: Decimal | None
    last: Decimal | None
    ts: datetime


@dataclass(frozen=True)
class Bar:
    instrument: Instrument
    timeframe: Timeframe
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class Account:
    account_ref: str  # e.g. "alpaca:paper"
    currency: str
    cash: Decimal
    equity: Decimal
    buying_power: Decimal


@dataclass(frozen=True)
class Position:
    account_ref: str
    instrument: Instrument
    quantity: Decimal  # negative for short
    avg_price: Decimal
    market_value: Decimal | None = None


@dataclass(frozen=True)
class OrderIntent:
    """What the agent proposes. It is not an order until governance approves it."""

    account_ref: str
    instrument: Instrument
    side: Side
    quantity: Decimal
    order_type: OrderType = OrderType.MARKET
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    time_in_force: TimeInForce = TimeInForce.DAY
    rationale: str = ""
    source: str = "agent"  # agent | user | playbook:<name> | signal:<id>

    def __post_init__(self) -> None:
        if self.quantity <= 0:
            raise ValueError("quantity must be positive; use side for direction")
        needs_limit = self.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
        needs_stop = self.order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
        if needs_limit != (self.limit_price is not None):
            raise ValueError(f"{self.order_type.value} orders need a limit price, others must not")
        if needs_stop != (self.stop_price is not None):
            raise ValueError(f"{self.order_type.value} orders need a stop price, others must not")


@dataclass(frozen=True)
class Order:
    order_id: str
    intent: OrderIntent
    status: OrderStatus
    filled_quantity: Decimal = Decimal(0)
    avg_fill_price: Decimal | None = None
    submitted_at: datetime | None = None
    broker_payload: dict[str, Any] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class Fill:
    order_id: str
    instrument: Instrument
    side: Side
    quantity: Decimal
    price: Decimal
    ts: datetime
    fee: Decimal = Decimal(0)


@dataclass(frozen=True)
class Signal:
    """A trade idea from outside the agent: a TradingView alert, a chat group call, a screener.

    Signals are untrusted input. They can start a playbook or open a ticket, never approve one.
    """

    signal_id: str
    source: str  # e.g. "tradingview", "telegram:<group>", "discord:<channel>"
    instrument: Instrument
    side: Side | None
    ts: datetime
    entry: Decimal | None = None
    stop: Decimal | None = None
    targets: tuple[Decimal, ...] = ()
    author: str | None = None
    raw_text: str = ""
