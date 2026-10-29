"""Fills dated by when the broker says they happened, not when a sync saw them."""

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from opentrader.core import Account, Instrument, OrderIntent, OrderStatus, OrderType, Quote, Side
from opentrader.core.models import Order
from opentrader.core.serialize import order_from_json
from opentrader.governance import OrderGate
from opentrader.journal import Journal
from opentrader.journal.results import fill_time, trade_results

D = Decimal
OPEN = datetime(2026, 10, 15, 13, 30, tzinfo=UTC)  # 9:30 in New York
SYNC = datetime(2026, 10, 16, 14, 0, tzinfo=UTC)  # the next day, when a sync first runs


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), OPEN)

    def bars(self, instrument, timeframe, start, end):
        return []


class Scripted:
    mode = "paper"

    def __init__(self):
        self.book: dict[str, Order] = {}

    def account(self):
        return Account("paper:main", "USD", D(100_000), D(100_000), D(100_000))

    def positions(self):
        return []

    def orders(self, status=None):
        return list(self.book.values())

    def submit(self, order):
        placed = Order(f"o-{len(self.book) + 1}", order.intent, OrderStatus.OPEN)
        self.book[placed.order_id] = placed
        return placed

    def cancel(self, order_id):
        return self.book[order_id]

    def fill(self, order_id, avg, at):
        o = self.book[order_id]
        self.book[order_id] = dataclasses.replace(
            o,
            status=OrderStatus.FILLED,
            filled_quantity=o.intent.quantity,
            avg_fill_price=D(avg),
            filled_at=at,
        )


def limit(side, price):
    return OrderIntent(
        "paper:main",
        Instrument("AAPL"),
        side,
        D(10),
        OrderType.LIMIT,
        limit_price=D(price),
        rationale="test",
    )


def setup():
    now = [OPEN]
    broker = Scripted()
    journal = Journal(clock=lambda: now[0])
    gate = OrderGate(broker, Prices(), journal, approver=lambda t: True, clock=lambda: now[0])
    return gate, broker, journal, now


def test_a_fill_seen_a_day_late_is_dated_when_it_happened():
    gate, broker, journal, now = setup()
    buy = gate.propose(limit(Side.BUY, 100)).order.order_id
    sell = gate.propose(limit(Side.SELL, 110)).order.order_id
    broker.fill(buy, "100", OPEN + timedelta(minutes=5))
    broker.fill(sell, "110", OPEN + timedelta(hours=2))
    now[0] = SYNC
    gate.sync()
    first = journal.events(kind="fill")[0]
    assert first.ts == SYNC and fill_time(first) == OPEN + timedelta(minutes=5)
    [trade] = trade_results(journal).trades
    assert trade.opened_at == OPEN + timedelta(minutes=5)
    assert trade.closed_at == OPEN + timedelta(hours=2)


def test_a_sell_journaled_before_its_buy_still_closes_it():
    gate, broker, journal, now = setup()
    buy = gate.propose(limit(Side.BUY, 100)).order.order_id
    sell = gate.propose(limit(Side.SELL, 110)).order.order_id
    broker.fill(buy, "100", OPEN + timedelta(minutes=5))
    broker.fill(sell, "110", OPEN + timedelta(hours=2))
    broker.book = {sell: broker.book[sell], buy: broker.book[buy]}  # listed newest first
    now[0] = SYNC
    gate.sync()
    assert [e.order_id for e in journal.events(kind="fill")] == [sell, buy]
    results = trade_results(journal)
    assert [t.exit_price - t.entry_price for t in results.trades] == [D(10)]
    assert results.unmatched_sells == 0 and results.open_lots == ()


def test_without_a_broker_time_the_journal_time_is_used():
    gate, broker, journal, now = setup()
    buy = gate.propose(limit(Side.BUY, 100)).order.order_id
    broker.fill(buy, "100", None)
    now[0] = SYNC
    gate.sync()
    [fill] = journal.events(kind="fill")
    assert "filled_at" not in fill.payload and fill_time(fill) == SYNC


def test_a_bare_broker_time_counts_as_utc():
    journal = Journal(clock=lambda: SYNC)
    journal.record("fill", {"quantity": "1", "price": "1", "filled_at": "2026-10-15T13:35:00"})
    assert fill_time(journal.events(kind="fill")[0]) == OPEN + timedelta(minutes=5)


def test_an_orders_fill_time_survives_the_journal():
    gate, broker, journal, _ = setup()
    buy = gate.propose(limit(Side.BUY, 100)).order.order_id
    broker.fill(buy, "100", OPEN)
    gate.sync()
    order = journal.events(kind="order", order_id=buy, newest_first=True, limit=1)[0]
    assert order_from_json(order.payload["order"]).filled_at == OPEN
