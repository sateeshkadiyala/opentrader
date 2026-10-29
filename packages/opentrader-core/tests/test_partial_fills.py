"""Fills a broker reports a part at a time, and orders its listing leaves out."""

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal

from opentrader.core import Account, Instrument, OrderIntent, OrderStatus, OrderType, Quote, Side
from opentrader.core.models import Order
from opentrader.governance import OrderGate
from opentrader.journal import Journal
from opentrader.journal.results import trade_results

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


class Scripted:
    """A broker whose orders change only when the test says so. `listed`: which orders
    `orders()` shows (all of them by default); `order()` looks up any of them."""

    mode = "paper"

    def __init__(self):
        self.book: dict[str, Order] = {}
        self.listed: set[str] | None = None
        self.asked: list[str] = []

    def account(self):
        return Account("paper:main", "USD", D(100_000), D(100_000), D(100_000))

    def positions(self):
        return []

    def orders(self, status=None):
        shown = [o for o in self.book.values() if self.listed is None or o.order_id in self.listed]
        return [o for o in shown if status is None or o.status is status]

    def submit(self, order):
        placed = Order(f"o-{len(self.book) + 1}", order.intent, OrderStatus.OPEN)
        self.book[placed.order_id] = placed
        return placed

    def cancel(self, order_id):
        self.book[order_id] = dataclasses.replace(self.book[order_id], status=OrderStatus.CANCELED)
        return self.book[order_id]

    def order(self, order_id):
        self.asked.append(order_id)
        return self.book.get(order_id)

    def fill(self, order_id, quantity, avg, status=OrderStatus.PARTIALLY_FILLED):
        self.book[order_id] = dataclasses.replace(
            self.book[order_id], status=status, filled_quantity=D(quantity), avg_fill_price=D(avg)
        )


def setup():
    broker = Scripted()
    journal = Journal(clock=lambda: NOW)
    gate = OrderGate(broker, Prices(), journal, approver=lambda t: True, clock=lambda: NOW)
    return gate, broker, journal


def limit(side=Side.BUY, qty="10"):
    return OrderIntent(
        "paper:main",
        Instrument("AAPL"),
        side,
        D(qty),
        OrderType.LIMIT,
        limit_price=D(101),
        rationale="test",
    )


def fills(journal):
    return [(e.payload["quantity"], e.payload["price"]) for e in journal.events(kind="fill")]


def test_each_part_of_a_fill_is_journaled_at_its_own_price():
    gate, broker, journal = setup()
    order_id = gate.propose(limit()).order.order_id
    broker.fill(order_id, "4", "100")
    gate.sync()
    gate.sync()  # nothing new: nothing journaled again
    broker.fill(order_id, "10", "100.6", OrderStatus.FILLED)  # the other 6 at 101
    gate.sync()
    assert fills(journal) == [("4", "100"), ("6", "101")]
    first, rest = journal.events(kind="fill")
    assert first.payload["partial"] is True and "partial" not in rest.payload


def test_an_order_canceled_part_filled_books_what_filled():
    gate, broker, journal = setup()
    order_id = gate.propose(limit()).order.order_id
    broker.fill(order_id, "6", "100", OrderStatus.CANCELED)
    gate.sync()
    assert fills(journal) == [("6", "100")]
    held = trade_results(journal).open_lots
    assert [(lot.quantity, lot.price) for lot in held] == [(D(6), D(100))]


def test_an_order_that_fills_at_once_is_one_fill_as_before():
    gate, broker, journal = setup()
    order_id = gate.propose(limit()).order.order_id
    broker.fill(order_id, "10", "100.5", OrderStatus.FILLED)
    gate.sync()
    assert fills(journal) == [("10", "100.5")]


def test_an_open_order_the_listing_leaves_out_is_asked_for():
    gate, broker, journal = setup()
    order_id = gate.propose(limit()).order.order_id
    broker.fill(order_id, "10", "100", OrderStatus.FILLED)
    broker.listed = set()  # past the listing's one page now
    gate.sync()
    assert broker.asked == [order_id] and fills(journal) == [("10", "100")]
    gate.sync()  # filled now in the journal too: never asked again
    assert broker.asked == [order_id]


def test_listed_and_closed_orders_are_not_asked_for():
    gate, broker, journal = setup()
    order_id = gate.propose(limit()).order.order_id
    gate.sync()
    assert broker.asked == []
    broker.cancel(order_id)
    gate.sync()
    broker.listed = set()
    gate.sync()
    assert broker.asked == []
