"""Orders whose answer from the broker was lost: a dropped connection, or a process that
stopped between sending an order and journaling it. None may be lost or sent twice."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import AssetClass, Instrument, OrderIntent, OrderStatus, OrderType, Quote, Side
from opentrader.governance import OrderGate, RiskLimits, SubmitUnknown
from opentrader.journal import Journal
from opentrader.triggers.inbox import CLAIM_TTL, Inbox

D = Decimal
START = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def wait(self, **kw):
        self.now += timedelta(**kw)


class Prices:
    def quote(self, instrument):
        p = D(100)
        return Quote(instrument, p, p, p, START)

    def bars(self, instrument, timeframe, start, end):
        return []


class Killed(BaseException):
    """Stands in for the process being killed: nothing in opentrader catches it."""


class Flaky:
    """A paper broker whose answers can go missing. `send`: "ok"; "lost" (the order is
    placed, then the connection drops); "died" (placed, then the process stops); "down"
    (nothing placed). `find`: "ok" or "down"."""

    def __init__(self, clock):
        self.paper = PaperBroker(Prices(), clock=clock)
        self.mode = self.paper.mode
        self.send, self.lookup = "ok", "ok"
        self.finds = 0

    def account(self):
        return self.paper.account()

    def positions(self):
        return self.paper.positions()

    def orders(self, status=None):
        return self.paper.orders(status)

    def cancel(self, order_id):
        return self.paper.cancel(order_id)

    def submit(self, order):
        if self.send == "down":
            raise ConnectionError("no route to the broker")
        placed = self.paper.submit(order)
        if self.send == "lost":
            raise TimeoutError("read timed out")
        if self.send == "died":
            raise Killed
        return placed

    def find(self, client_id):
        self.finds += 1
        if self.lookup == "down":
            raise ConnectionError("no route to the broker")
        return self.paper.find(client_id)


def setup(**kw):
    clock = Clock()
    broker = Flaky(clock)
    journal = Journal(clock=clock)
    gate = OrderGate(broker, Prices(), journal, approver=lambda t: True, clock=clock, **kw)
    return gate, broker, journal, clock


def buy(qty="10"):
    return OrderIntent(
        "paper:main", Instrument("AAPL"), Side.BUY, D(qty), OrderType.MARKET, rationale="test"
    )


def kinds(journal, ticket_id):
    return [e.kind for e in journal.events(ticket_id=ticket_id)]


def test_the_client_id_is_journaled_before_the_order_goes_out_and_is_sent():
    gate, broker, journal, _ = setup()
    res = gate.propose(buy())
    [approval] = journal.events(kind="approval")
    client_id = approval.payload["client_id"]
    assert client_id.startswith("ot-") and len(client_id) <= 48  # Alpaca takes up to 48
    assert broker.paper.find(client_id).order_id == res.order.order_id


def test_a_lost_answer_finds_the_order_the_broker_took():
    gate, broker, journal, _ = setup()
    broker.send = "lost"
    res = gate.propose(buy())
    assert res.outcome == "submitted" and res.order.status is OrderStatus.FILLED
    assert kinds(journal, res.ticket_id) == ["proposal", "risk_check", "approval", "order", "fill"]
    assert len(broker.paper.orders()) == 1


def test_a_failure_the_broker_confirms_raises_as_before():
    gate, broker, journal, clock = setup()
    broker.send = "down"
    with pytest.raises(ConnectionError):
        gate.propose(buy())
    [error] = journal.events(kind="order_error")
    assert "no route" in error.payload["error"] and not error.payload.get("unknown")
    clock.wait(minutes=5)
    finds = broker.finds
    gate.sync()
    assert broker.finds == finds  # already known not to be there: never asked again


def test_when_the_broker_cant_be_asked_the_next_sync_finds_it():
    gate, broker, journal, clock = setup()
    broker.send, broker.lookup = "lost", "down"
    with pytest.raises(SubmitUnknown, match="may be live"):
        gate.propose(buy())
    assert journal.events(kind="order") == []
    assert journal.events(kind="order_error")[0].payload["unknown"] is True
    broker.lookup = "ok"
    gate.sync()  # too soon: it may still be on its way
    assert journal.events(kind="order") == []
    clock.wait(minutes=3)
    gate.sync()
    [order] = journal.events(kind="order")
    assert order.payload["order"]["status"] == "filled" and journal.events(kind="fill")
    gate.sync()
    assert len(journal.events(kind="order")) == 1


def test_an_order_sent_by_a_process_that_died_is_journaled_by_the_next_one():
    gate, broker, journal, clock = setup()
    broker.send = "died"
    with pytest.raises(Killed):
        gate.propose(buy())
    assert journal.events(kind="order") == [] and len(broker.paper.orders()) == 1
    clock.wait(minutes=3)
    broker.send = "ok"
    again = OrderGate(broker, Prices(), journal, approver=lambda t: True, clock=clock)
    again.sync()
    [order] = journal.events(kind="order")
    assert order.ticket_id == journal.events(kind="approval")[0].ticket_id


def test_an_order_that_never_arrived_is_checked_once():
    gate, broker, journal, clock = setup()
    broker.send = "died"
    broker.paper.submit = lambda order: (_ for _ in ()).throw(Killed())
    with pytest.raises(Killed):
        gate.propose(buy())
    clock.wait(minutes=3)
    gate.sync()
    [checked] = journal.events(kind="order_checked")
    assert checked.payload["found"] is False and journal.events(kind="order") == []
    finds = broker.finds
    gate.sync()
    assert broker.finds == finds


def test_another_accounts_broker_is_never_asked():
    gate, broker, journal, clock = setup()
    broker.send = "died"
    with pytest.raises(Killed):
        gate.propose(buy())
    clock.wait(minutes=3)
    other = Flaky(clock)
    other.paper = PaperBroker(Prices(), account_ref="paper:other", clock=clock)
    OrderGate(other, Prices(), journal, approver=lambda t: True, clock=clock).sync()
    assert other.finds == 0 and journal.events(kind="order_checked") == []
    broker.send = "ok"
    gate.sync()  # and the account's own broker still finds it
    assert len(journal.events(kind="order")) == 1


def test_old_approvals_are_not_looked_up():
    gate, broker, journal, clock = setup()
    broker.send = "died"
    with pytest.raises(Killed):
        gate.propose(buy())
    clock.wait(days=4)
    gate.sync()
    assert broker.finds == 0 and journal.events(kind="order") == []


def test_a_crypto_buys_stop_plan_survives_a_lost_answer():
    clock = Clock()
    broker = Flaky(clock)
    journal = Journal(clock=clock)
    limits = RiskLimits(asset_classes=frozenset({AssetClass.EQUITY, AssetClass.CRYPTO}))
    gate = OrderGate(broker, Prices(), journal, limits, lambda t: True, clock=clock)
    coin = OrderIntent(
        "paper:main",
        Instrument("BTC/USD", asset_class=AssetClass.CRYPTO),
        Side.BUY,
        D("0.01"),
        OrderType.LIMIT,
        limit_price=D(100),
        stop_loss=D(90),
        rationale="test",
    )
    broker.send, broker.lookup = "died", "ok"
    with pytest.raises(Killed):
        gate.propose(coin)
    assert journal.events(kind="protective_stop") == []
    clock.wait(minutes=3)
    broker.send = "ok"
    gate.sync()
    plans = journal.events(kind="protective_stop")
    buy_id = journal.events(kind="order")[0].order_id
    assert {p.order_id for p in plans} == {buy_id} and plans[0].payload["stop_price"] == "90"
    assert plans[-1].payload["state"] == "placed"  # and the stop went out once the buy filled
    [stop] = [o for o in broker.orders() if o.intent.side is Side.SELL]
    assert stop.intent.stop_price == D(90)


# --- the inbox ----------------------------------------------------------------------------


def queued(journal, clock):
    inbox = Inbox(journal, clock=clock)
    queue = OrderGate(PaperBroker(Prices(), clock=clock), Prices(), journal, queue=inbox.add)
    ticket_id = queue.propose(buy()).ticket_id
    return inbox, inbox.get(ticket_id, clock())


def test_a_ticket_sent_by_a_process_that_died_is_never_placed_again():
    gate, broker, journal, clock = setup()
    inbox, item = queued(journal, clock)
    broker.send = "died"
    with pytest.raises(Killed):
        cli.place_ticket(inbox, gate, item, "user:local", lambda t: True, [])
    clock.wait(minutes=1)
    assert inbox.claim(item.ticket_id, "user:local") is None
    clock.wait(seconds=(CLAIM_TTL * 2).total_seconds())  # a plain claim would have lapsed
    assert inbox.claim(item.ticket_id, "user:local") is None
    assert len(broker.paper.orders()) == 1


def test_a_ticket_whose_order_may_be_live_stays_held():
    gate, broker, journal, clock = setup()
    inbox, item = queued(journal, clock)
    broker.send, broker.lookup = "lost", "down"
    with pytest.raises(SubmitUnknown):
        cli.place_ticket(inbox, gate, item, "user:local", lambda t: True, [])
    clock.wait(seconds=(CLAIM_TTL * 2).total_seconds())
    assert inbox.claim(item.ticket_id, "user:local") is None


def test_a_ticket_the_broker_never_got_is_free_again():
    gate, broker, journal, clock = setup()
    inbox, item = queued(journal, clock)
    broker.send = "down"
    with pytest.raises(ConnectionError):
        cli.place_ticket(inbox, gate, item, "user:local", lambda t: True, [])
    assert inbox.claim(item.ticket_id, "user:local") is not None


def test_a_ticket_declined_at_the_prompt_is_free_again():
    gate, broker, journal, clock = setup()
    inbox, item = queued(journal, clock)
    result = cli.place_ticket(inbox, gate, item, "user:local", lambda t: False, [])
    assert result.outcome == "declined"
    assert inbox.claim(item.ticket_id, "user:local") is not None


def test_a_journal_error_after_the_order_went_out_keeps_the_ticket_held():
    import sqlite3

    gate, broker, journal, clock = setup()
    inbox, item = queued(journal, clock)
    real, calls = journal.record_order_if, []

    def locked_once(*args, **kw):  # another process holds the journal's write lock
        if not calls:
            calls.append(1)
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kw)

    journal.record_order_if = locked_once
    with pytest.raises(sqlite3.OperationalError):
        cli.place_ticket(inbox, gate, item, "user:local", lambda t: True, [])
    assert len(broker.paper.orders()) == 1
    assert inbox.claim(item.ticket_id, "user:local") is None


class NoFind:
    """A Flaky broker that can't look an order up by its client id (Schwab)."""

    def __init__(self, clock):
        self.flaky = Flaky(clock)
        self.paper, self.mode = self.flaky.paper, self.flaky.mode
        self.account, self.positions = self.flaky.account, self.flaky.positions
        self.orders, self.cancel, self.submit = (
            self.flaky.orders,
            self.flaky.cancel,
            self.flaky.submit,
        )


def test_a_lost_answer_on_a_broker_that_cant_look_orders_up_keeps_the_ticket_held():
    clock = Clock()
    broker = NoFind(clock)
    journal = Journal(clock=clock)
    gate = OrderGate(broker, Prices(), journal, approver=lambda t: True, clock=clock)
    inbox, item = queued(journal, clock)
    broker.flaky.send = "lost"  # placed, then the answer timed out
    with pytest.raises(SubmitUnknown, match="check the broker"):
        cli.place_ticket(inbox, gate, item, "user:local", lambda t: True, [])
    assert inbox.claim(item.ticket_id, "user:local") is None
    assert len(broker.paper.orders()) == 1
    [error] = journal.events(kind="order_error")
    assert error.payload["unknown"] is True


def test_a_ticket_found_on_the_broker_later_shows_as_placed():
    gate, broker, journal, clock = setup()
    inbox, item = queued(journal, clock)
    broker.send = "died"
    with pytest.raises(Killed):
        cli.place_ticket(inbox, gate, item, "user:local", lambda t: True, [])
    clock.wait(minutes=3)
    broker.send = "ok"
    gate.sync()  # the next process finds the order
    clock.wait(days=1)
    placed = inbox.get(item.ticket_id, clock())
    assert placed.status == "approved" and "found on the broker later" in placed.note


def test_a_ticket_the_broker_never_got_after_a_crash_is_free_again():
    gate, broker, journal, clock = setup()
    inbox, item = queued(journal, clock)

    def killed_before_sending(order):
        raise Killed

    broker.submit = killed_before_sending  # the process stopped before the order went out
    with pytest.raises(Killed):
        cli.place_ticket(inbox, gate, item, "user:local", lambda t: True, [])
    clock.wait(minutes=3)
    gate.sync()  # the broker has no such order
    assert inbox.claim(item.ticket_id, "user:local") is not None


# --- the paper broker ----------------------------------------------------------------------


def test_paper_finds_an_order_by_client_id_and_takes_each_once():
    from opentrader.core.approval import Approval, issue

    paper = PaperBroker(Prices(), clock=lambda: START)
    order = issue(buy(), Approval("user:local", START, ()), "ot-abc")
    placed = paper.submit(order)
    assert paper.find("ot-abc") == placed and paper.find("ot-other") is None
    with pytest.raises(ValueError, match="already sent"):
        paper.submit(order)
