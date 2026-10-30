"""Stops on shares an exercise or assignment moved, for a broker that settles contracts
itself (see `ReportsSettlements`)."""

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal

from opentrader.core import (
    Account,
    Instrument,
    OrderIntent,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    resolve_instrument,
)
from opentrader.core.models import Order
from opentrader.governance import OrderGate
from opentrader.journal import Journal

D = Decimal
NOW = datetime(2026, 11, 20, 22, 0, tzinfo=UTC)
CALL = "AAPL261120C00190000"
REF = "alpaca:paper"


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(200), D(200), D(200), NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


class Settling:
    """A broker that reports settlements apart from its orders, as Alpaca does."""

    mode = "paper"

    def __init__(self):
        self.held: dict[str, Decimal] = {}
        self.book: dict[str, Order] = {}
        self.reported: list[Order] = []
        self.canceled: list[str] = []

    def account(self):
        return Account(REF, "USD", D(100_000), D(100_000), D(100_000))

    def positions(self):
        return [
            Position(REF, Instrument(s), q, D(150), q * D(200)) for s, q in self.held.items() if q
        ]

    def orders(self, status=None):
        return list(self.book.values())

    def submit(self, order):
        raise AssertionError("nothing is sent here")

    def cancel(self, order_id):
        self.canceled.append(order_id)
        self.book[order_id] = dataclasses.replace(self.book[order_id], status=OrderStatus.CANCELED)
        return self.book[order_id]

    def settlements(self):
        return self.reported


def setup():
    broker = Settling()
    journal = Journal(clock=lambda: NOW)
    gate = OrderGate(broker, Prices(), journal, approver=lambda t: True, clock=lambda: NOW)
    # the call opentrader wrote, and a stop on the 100 shares under it
    sold = Order(
        "o-call",
        OrderIntent(REF, resolve_instrument(CALL), Side.SELL, D(1), rationale="covered call"),
        OrderStatus.FILLED,
        D(1),
        D("2.5"),
    )
    gate._record_order(sold, "t-call")
    return gate, broker, journal


def stop(qty):
    intent = OrderIntent(
        REF, Instrument("AAPL"), Side.SELL, D(qty), OrderType.STOP, stop_price=D(140)
    )
    return Order("o-stop", intent, OrderStatus.OPEN)


def assigned(kind="option_assignment", shares="-100"):
    event = {
        "kind": kind,
        "symbol": CALL,
        "underlying": "AAPL",
        "shares": shares,
        "settled": "shares",
        "message": "AAPL 190 call assigned: delivered 100 AAPL at 190",
    }
    close = Order(
        "act-1",
        OrderIntent(REF, resolve_instrument(CALL), Side.BUY, D(1), source="assignment"),
        OrderStatus.FILLED,
        D(1),
        D(0),
        broker_payload={"contract": CALL, "option_event": event},
    )
    moved = Order(
        "act-1-shares",
        OrderIntent(
            REF,
            Instrument("AAPL"),
            Side.SELL if shares.startswith("-") else Side.BUY,
            abs(D(shares)),
            source="assignment",
        ),
        OrderStatus.FILLED,
        abs(D(shares)),
        D(190),
        broker_payload={"contract": CALL},
    )
    return [close, moved]


def warnings(journal):
    return [e.payload for e in journal.events(kind="settlement_stops")]


def test_a_stop_on_shares_called_away_is_canceled():
    gate, broker, journal = setup()
    broker.book["o-stop"] = stop(100)
    broker.reported = assigned()  # and the 100 shares are gone
    gate.sync()
    assert broker.canceled == ["o-stop"]
    [warning] = warnings(journal)
    assert warning["canceled"] == ["o-stop"]
    assert "No AAPL is left, so its 1 stop was canceled" in warning["message"]
    assert journal.events(kind="option_assignment")
    gate.sync()  # reported again: nothing canceled or said twice
    assert broker.canceled == ["o-stop"] and len(warnings(journal)) == 1


def test_stops_that_would_sell_more_than_is_left_are_pointed_out():
    gate, broker, journal = setup()
    broker.held = {"AAPL": D(100)}  # 200 held before, 100 delivered
    broker.book["o-stop"] = stop(200)
    broker.reported = assigned()
    gate.sync()
    assert broker.canceled == []
    [warning] = warnings(journal)
    assert "100 AAPL are left, but stops would sell 200" in warning["message"]


def test_shares_that_arrive_with_no_stop_are_pointed_out():
    gate, broker, journal = setup()
    broker.held = {"AAPL": D(100)}
    broker.reported = assigned("option_exercise", "100")
    gate.sync()
    [warning] = warnings(journal)
    assert "The 100 AAPL held have no stop" in warning["message"]


def test_a_stop_that_still_fits_says_nothing():
    gate, broker, journal = setup()
    broker.held = {"AAPL": D(100)}
    broker.book["o-stop"] = stop(100)
    broker.reported = assigned("option_exercise", "100")
    gate.sync()
    assert warnings(journal) == [] and broker.canceled == []


def test_the_stop_of_a_bracket_buy_still_waiting_is_left_alone():
    gate, broker, journal = setup()
    buy = OrderIntent(
        REF,
        Instrument("AAPL"),
        Side.BUY,
        D(100),
        OrderType.LIMIT,
        limit_price=D(150),
        stop_loss=D(140),
        take_profit=D(170),
    )
    broker.book["o-buy"] = Order("o-buy", buy, OrderStatus.OPEN)  # a resting dip buy
    # Alpaca lists its stop leg as held (open) until the buy fills
    broker.book["o-stop"] = dataclasses.replace(stop(100), parent_id="o-buy")
    broker.reported = assigned()  # the covered shares are called away
    gate.sync()
    assert broker.canceled == []
    assert all("o-stop" not in w.get("canceled", []) for w in warnings(journal))
