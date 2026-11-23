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
    account_number: str | None = None  # the broker's own number, where it gives one
    last_close_equity: Decimal | None = None  # equity at the last close, where it gives one


@dataclass(frozen=True)
class Position:
    account_ref: str
    instrument: Instrument
    quantity: Decimal  # negative for short
    avg_price: Decimal
    market_value: Decimal | None = None


@dataclass(frozen=True)
class OptionLeg:
    """One contract of a multi-leg option order (a spread): bought or sold, `ratio` contracts
    for each spread the order trades."""

    instrument: Instrument
    side: Side
    ratio: int = 1


@dataclass(frozen=True)
class OrderIntent:
    """What the agent proposes. It is not an order until governance approves it.

    A spread is one intent with `legs`: `quantity` counts spreads, `limit_price` is the net
    price per share, `side` is buy for a net debit and sell for a net credit, and
    `instrument` is the first leg's contract (see `core.spreads`)."""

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
    # A bracket: once the buy fills, the broker places a sell stop at `stop_loss` and a sell
    # limit at `take_profit`, and when one of them fills it cancels the other.
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    legs: tuple[OptionLeg, ...] = ()

    def __post_init__(self) -> None:
        if self.quantity <= 0:
            raise ValueError("quantity must be positive; use side for direction")
        if self.legs:
            if len(self.legs) < 2:
                raise ValueError("a multi-leg order needs two legs or more")
            if any(leg.instrument.option is None for leg in self.legs):
                raise ValueError("every leg of a spread is an option contract")
            if any(leg.ratio < 1 for leg in self.legs):
                raise ValueError("leg ratios are whole numbers, 1 or more")
            if self.instrument != self.legs[0].instrument:
                raise ValueError("a spread's instrument is its first leg's contract")
            if self.order_type is not OrderType.LIMIT or self.limit_price is None:
                raise ValueError("a spread needs a net limit price")
            if self.limit_price <= 0:
                raise ValueError("a spread's net limit is positive; its side says debit or credit")
            if self.stop_loss is not None or self.take_profit is not None:
                raise ValueError("a spread takes no stop-loss or take-profit")
        needs_limit = self.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
        needs_stop = self.order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
        if needs_limit != (self.limit_price is not None):
            raise ValueError(f"{self.order_type.value} orders need a limit price, others must not")
        if needs_stop != (self.stop_price is not None):
            raise ValueError(f"{self.order_type.value} orders need a stop price, others must not")
        if self.instrument.asset_class is AssetClass.OPTION:
            if self.quantity != self.quantity.to_integral_value():
                raise ValueError("options trade in whole contracts")
            if self.bracketed:
                raise ValueError("a stop-loss or take-profit can't be attached to an option")
        if self.bracketed:
            if self.side is not Side.BUY:
                raise ValueError("a stop-loss or take-profit can only be attached to a buy")
            if self.order_type not in (OrderType.MARKET, OrderType.LIMIT):
                raise ValueError("a stop-loss or take-profit needs a market or limit entry")
            if any(p is not None and p <= 0 for p in (self.stop_loss, self.take_profit)):
                raise ValueError("stop-loss and take-profit prices must be positive")
            if self.stop_loss is not None and self.take_profit is not None:
                if self.stop_loss >= self.take_profit:
                    raise ValueError("the stop-loss must be below the take-profit")

    @property
    def bracketed(self) -> bool:
        return self.stop_loss is not None or self.take_profit is not None

    @property
    def is_spread(self) -> bool:
        return bool(self.legs)

    def leg_orders(self) -> tuple[tuple[Instrument, Side, Decimal], ...]:
        """Each contract this order buys or sells, with how many: its legs for a spread,
        else just its own instrument."""
        if not self.legs:
            return ((self.instrument, self.side, self.quantity),)
        return tuple((leg.instrument, leg.side, self.quantity * leg.ratio) for leg in self.legs)


@dataclass(frozen=True)
class Order:
    order_id: str
    intent: OrderIntent
    status: OrderStatus
    filled_quantity: Decimal = Decimal(0)
    avg_fill_price: Decimal | None = None
    submitted_at: datetime | None = None
    broker_payload: dict[str, Any] = field(default_factory=dict, compare=False)
    parent_id: str | None = None  # set on the stop-loss and take-profit legs of a bracket
    leg_prices: tuple[Decimal, ...] = ()  # a filled spread: each leg's price, as its legs
    # When the broker says it last filled (None when it doesn't say): fills are journaled
    # when a sync sees them, which can be hours later, so results date them by this.
    filled_at: datetime | None = None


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
class ChatMessage:
    """A message from a chat group a signal connector reads (a Discord channel, a Telegram
    group). Untrusted text: it becomes a signal only if a clear trade call is found in it."""

    source: str  # the connector ref, such as telegram:main
    chat_id: str
    message_id: str
    text: str
    ts: datetime
    author: str | None = None  # a username or display name, as the app gives it
    chat_title: str | None = None
    # Who posted it, as the app vouches for it: their username, lower case and without @, or
    # their numeric id when they have none. Never a display name, which anyone can copy.
    author_handle: str | None = None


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


@dataclass(frozen=True)
class NewsItem:
    """One headline from a news feed: an article, a press release or a filing. Untrusted text,
    like a signal's: it can start the agent looking, never approve anything."""

    item_id: str  # the feed's own id for it, so the same story is read once
    headline: str
    published: datetime
    symbols: tuple[str, ...] = ()  # the tickers the feed tags it with (empty: none given)
    summary: str = ""
    url: str = ""
    publisher: str = ""  # "Benzinga", "SEC EDGAR", a site's name
