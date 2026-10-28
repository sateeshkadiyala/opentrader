"""Crypto stop-losses: stop-limit sells, and the stop the gate places once a crypto buy fills."""

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from opentrader.builtin import PaperBroker
from opentrader.core import (
    Account,
    Approval,
    AssetClass,
    OrderIntent,
    OrderStatus,
    OrderType,
    Quote,
    Side,
    TimeInForce,
    resolve_instrument,
)
from opentrader.core.approval import issue
from opentrader.core.crypto import stop_limit_price
from opentrader.governance import OrderGate, RiskContext, RiskEngine, RiskLimits
from opentrader.governance.gate import FREE_WAIT, PLACING_TIMEOUT
from opentrader.governance.risk import max_buy_shares
from opentrader.governance.tools import stock_intent, trade_tools
from opentrader.journal import Journal
from opentrader.journal.challenges import score, start_challenge
from opentrader.triggers import Inbox, Notify, Outbox

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)
CRYPTO = RiskLimits(asset_classes=frozenset({AssetClass.EQUITY, AssetClass.CRYPTO}))
BTC = resolve_instrument("BTC/USD")


class Prices:
    """BTC/USD with a $10 spread around `price`."""

    def __init__(self, price=60000):
        self.price = D(price)

    def quote(self, instrument):
        return Quote(instrument, self.price - 5, self.price + 5, self.price, NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


def setup(limits=CRYPTO, broker_cls=PaperBroker):
    data = Prices()
    broker = broker_cls(data, starting_cash=D(100000), clock=lambda: NOW)
    journal = Journal(clock=lambda: NOW)
    gate = OrderGate(broker, data, journal, limits, lambda t: True, clock=lambda: NOW)
    return gate, broker, data, journal


def intent(side="buy", qty="0.1", kind="market", **kw):
    return stock_intent("paper:main", "BTC/USD", side, D(qty), kind, **kw)


def submit(broker, i):
    return broker.submit(issue(i, Approval("user:test", NOW, ())))


def stops(broker):
    return [
        o
        for o in broker.orders()
        if o.intent.order_type is OrderType.STOP_LIMIT and o.status is OrderStatus.OPEN
    ]


def protective(journal):
    return [e.payload["state"] for e in journal.events(kind="protective_stop")]


# -- building the order -----------------------------------------------------------------------


def test_a_crypto_stop_becomes_a_gtc_stop_limit_sell():
    i = intent("sell", kind="stop", stop_price=D(55000))
    assert i.order_type is OrderType.STOP and i.time_in_force is TimeInForce.GTC
    gate, broker, _, _ = setup()
    gate.propose(intent())
    ticket = gate.check(i)
    shaped = ticket.intent
    assert shaped.order_type is OrderType.STOP_LIMIT and shaped.time_in_force is TimeInForce.GTC
    assert (shaped.stop_price, shaped.limit_price) == (D(55000), D("53900.00"))
    assert ticket.report.passed
    price = next(c for c in ticket.report.checks if c.name == "price")
    assert "may not fill" in price.detail
    wider = dataclasses.replace(CRYPTO, crypto_stop_limit_pct=D(5))
    gate.set_limits(wider)
    assert gate.check(i).intent.limit_price == D("52250.00")


def test_crypto_takes_no_take_profit_and_buy_stops_are_refused():
    with pytest.raises(ValueError, match="no take-profit"):
        intent(stop_loss=D(55000), take_profit=D(70000))
    with pytest.raises(ValueError, match="for selling"):
        intent("buy", kind="stop", stop_price=D(65000))
    # an intent built elsewhere is still blocked by the checks
    i = OrderIntent("paper:main", BTC, Side.BUY, D("0.1"), take_profit=D(70000))
    gate, *_ = setup()
    failed = {c.name: c.detail for c in gate.check(i).report.failures}
    assert "no take-profit" in failed["crypto"]


def test_stop_limit_prices_round_down():
    assert stop_limit_price(D(60000), D(2)) == D("58800.00")
    assert stop_limit_price(D("0.123456"), D(2)) == D("0.1209")
    with pytest.raises(ValueError):
        RiskLimits(crypto_stop_limit_pct=D(0))
    with pytest.raises(ValueError):
        RiskLimits.from_mapping({"crypto_stop_limit_pct": 30})


def test_playbooks_can_only_widen_the_stop_limit_gap():
    assert CRYPTO.tightened({"crypto_stop_limit_pct": 1}).crypto_stop_limit_pct == D(2)
    assert CRYPTO.tightened({"crypto_stop_limit_pct": 4}).crypto_stop_limit_pct == D(4)


# -- risk checks -----------------------------------------------------------------------------


def context(i, equity="100000"):
    return RiskContext(
        intent=i,
        mode="paper",
        account=Account("paper:main", "USD", D(equity), D(equity), D(equity)),
        positions=[],
        open_orders=[],
        quote=Quote(i.instrument, D(59995), D(60005), D(60000), NOW),
        orders_today=0,
        start_of_day_equity=D(equity),
        now=NOW,
    )


def test_risk_at_stop_measures_a_crypto_buy_to_its_stop_limits_limit():
    i = intent(stop_loss=D(57000))  # limit 55860; from the 60005 ask, $414.50 on 0.1
    report = RiskEngine(CRYPTO).check(context(i))
    risk = next(c for c in report.checks if c.name == "risk_at_stop")
    assert risk.passed and "$414.50" in risk.detail and "55860.00" in risk.detail
    tight = dataclasses.replace(CRYPTO, max_risk_per_trade_pct=D("0.4"))
    failed = {c.name: c.detail for c in RiskEngine(tight).check(context(i)).failures}
    assert "$414.50" in failed["risk_at_stop"]
    # sizing prices the stop the same way
    sized = max_buy_shares(context(i), tight)
    assert sized["limited_by"] == "max_loss_at_stop"
    assert sized["max_quantity"] == D("0.096501")  # $400 / $4,145 a coin, cut to 6 places


def test_require_stop_loss_is_met_by_a_crypto_stop():
    required = dataclasses.replace(CRYPTO, require_stop_loss=True)
    assert not RiskEngine(required).check(context(intent())).passed
    assert RiskEngine(required).check(context(intent(stop_loss=D(57000)))).passed


# -- the paper broker ------------------------------------------------------------------------


def test_paper_stop_limit_sell_fills_at_the_bid_once_triggered():
    gate, broker, data, _ = setup()
    submit(broker, intent())
    stop = OrderIntent(
        "paper:main",
        BTC,
        Side.SELL,
        D("0.1"),
        OrderType.STOP_LIMIT,
        limit_price=D(54000),
        stop_price=D(55000),
        time_in_force=TimeInForce.GTC,
    )
    order = submit(broker, stop)
    assert order.status is OrderStatus.OPEN
    data.price = D(56000)  # above the stop: nothing
    assert stops(broker)
    data.price = D(54800)  # bid 54795: triggered, and at or above the limit
    (filled,) = [o for o in broker.orders() if o.order_id == order.order_id]
    assert filled.status is OrderStatus.FILLED and filled.avg_fill_price == D(54795)
    assert broker.positions() == []


def test_paper_stop_limit_rests_as_a_limit_after_a_drop_past_it():
    gate, broker, data, _ = setup()
    submit(broker, intent())
    stop = OrderIntent(
        "paper:main",
        BTC,
        Side.SELL,
        D("0.1"),
        OrderType.STOP_LIMIT,
        limit_price=D(54000),
        stop_price=D(55000),
    )
    order = submit(broker, stop)
    data.price = D(50000)  # gapped through the stop and the limit
    (resting,) = stops(broker)
    assert resting.broker_payload.get("triggered") is True
    data.price = D(54500)  # back above the limit, though under the stop: it is a limit now
    (filled,) = [o for o in broker.orders() if o.order_id == order.order_id]
    assert filled.status is OrderStatus.FILLED and filled.avg_fill_price == D(54495)


def test_paper_refuses_plain_crypto_stops_and_buy_stop_limits():
    _, broker, _, _ = setup()
    submit(broker, intent())
    plain = OrderIntent("paper:main", BTC, Side.SELL, D("0.1"), OrderType.STOP, stop_price=D(55000))
    assert submit(broker, plain).status is OrderStatus.REJECTED
    buy = OrderIntent(
        "paper:main",
        BTC,
        Side.BUY,
        D("0.1"),
        OrderType.STOP_LIMIT,
        limit_price=D(66000),
        stop_price=D(65000),
    )
    assert submit(broker, buy).status is OrderStatus.REJECTED


def test_the_agent_protects_coins_it_holds_with_a_stop():
    gate, broker, data, _ = setup()
    tools = {t.__name__: t for t in trade_tools(gate, "paper:main")}
    tools["propose_order"]("BTC/USD", "buy", 0.1)
    out = tools["propose_order"]("BTC/USD", "sell", 0.1, order_type="stop", stop_price=55000)
    assert out["outcome"] == "submitted"
    assert out["order"]["intent"]["order_type"] == "stop_limit"
    assert out["order"]["intent"]["limit_price"] == "53900.00"
    assert "may not fill" in tools["propose_order"].__doc__
    shown = tools["get_risk_limits"]("BTC/USD", stop_loss=55000)
    assert shown["crypto"]["crypto_stop_limit_pct"] == D(2)


# -- the gate places a crypto buy's stop once it fills --------------------------------------


def test_a_filled_crypto_buy_gets_its_stop_once():
    gate, broker, _, journal = setup()
    res = gate.propose(intent(stop_loss=D(57000)))
    assert res.outcome == "submitted" and res.order.status is OrderStatus.FILLED
    assert res.order.intent.stop_loss is None  # sent without it: no crypto brackets
    assert "stop-loss is placed" in res.message and "may not fill" in res.message
    (stop,) = stops(broker)
    assert stop.intent.side is Side.SELL and stop.intent.quantity == D("0.1")
    assert (stop.intent.stop_price, stop.intent.limit_price) == (D(57000), D("55860.00"))
    assert stop.intent.time_in_force is TimeInForce.GTC
    gate.sync()
    gate.sync()
    # a restart: a new gate on the same journal and account
    OrderGate(broker, Prices(), journal, CRYPTO, None, clock=lambda: NOW).sync()
    assert len(stops(broker)) == 1
    assert protective(journal) == ["waiting", "placing", "placed"]
    [row] = journal.events(kind="order", order_id=stop.order_id)
    assert row.ticket_id == res.ticket_id
    assert row.payload["order"]["parent_id"] == res.order.order_id


def test_a_resting_crypto_buy_gets_its_stop_when_it_fills():
    gate, broker, data, journal = setup()
    res = gate.propose(intent(kind="limit", limit_price=D(59000), stop_loss=D(57000)))
    assert res.order.status is OrderStatus.OPEN
    assert "once the buy fills" in res.message
    gate.sync()
    assert stops(broker) == [] and protective(journal) == ["waiting"]
    data.price = D(58900)  # the ask 58905 is under the limit: it fills
    placed = [o for o in gate.sync() if o.intent.order_type is OrderType.STOP_LIMIT]
    assert len(placed) == 1 and placed[0].parent_id == res.order.order_id
    gate.sync()
    assert len(stops(broker)) == 1


def test_a_buy_cancelled_unfilled_needs_no_stop():
    gate, broker, _, journal = setup()
    res = gate.propose(intent(kind="limit", limit_price=D(59000), stop_loss=D(57000)))
    gate.cancel(res.order.order_id)
    gate.sync()
    assert stops(broker) == [] and protective(journal)[-1] == "dropped"


class NoStops(PaperBroker):
    """A broker that is down for the stop: every stop-limit submit raises."""

    def submit(self, order):
        if order.intent.order_type is OrderType.STOP_LIMIT:
            raise ConnectionError("broker unreachable")
        return super().submit(order)


def test_a_stop_that_cant_be_placed_is_journaled_and_alerted():
    gate, broker, _, journal = setup(broker_cls=NoStops)
    outbox = Outbox(journal, Inbox(journal), [(Notify("slack:a"), None)], clock=lambda: NOW)
    res = gate.propose(intent(stop_loss=D(57000)))
    assert res.outcome == "submitted" and "WARNING" in res.message
    assert protective(journal) == ["waiting", "placing", "failed"]
    gate.sync()  # never tried again: it could be placed twice
    assert protective(journal)[-1] == "failed" and stops(broker) == []
    [alert] = [a for a in outbox.collect() if a.kind == "failures"]
    assert "Stop-loss not placed: BTC/USD" in alert.notification.title
    assert "broker unreachable" in alert.notification.body


class Late(PaperBroker):
    """A broker that lists a position a while after its fill."""

    late = True

    def positions(self):
        return [] if self.late else super().positions()


def test_a_stop_waits_for_the_coins_to_be_listed_then_says_so():
    gate, broker, _, journal = setup(broker_cls=Late)
    res = gate.propose(intent(stop_loss=D(57000)))
    assert protective(journal) == ["waiting"] and "once the buy fills" in res.message
    broker.late = False
    gate.sync()
    assert protective(journal)[-1] == "placed" and len(stops(broker)) == 1
    # never listed: after FREE_WAIT the user hears of it
    gate, broker, _, journal = setup(broker_cls=Late)
    gate.propose(intent(stop_loss=D(57000)))
    later = NOW + FREE_WAIT + timedelta(seconds=1)
    journal._clock = journal.clock = lambda: later
    gate.sync()
    assert protective(journal)[-1] == "failed" and stops(broker) == []
    assert (
        "no BTC/USD is free to sell" in journal.events(kind="protective_stop")[-1].payload["error"]
    )


def test_a_stop_cut_short_while_placing_is_never_sent_again():
    gate, broker, _, journal = setup()
    res = gate.propose(intent(kind="limit", limit_price=D(59000), stop_loss=D(57000)))
    (waiting,) = journal.events(kind="protective_stop")
    # another process claimed it, then stopped before it sent the stop
    journal.record(
        "protective_stop",
        {**waiting.payload, "state": "placing"},
        account_ref="paper:main",
        ticket_id=res.ticket_id,
        order_id=res.order.order_id,
    )
    later = NOW + PLACING_TIMEOUT + timedelta(seconds=1)
    journal._clock = journal.clock = lambda: later
    gate.sync()
    assert protective(journal)[-1] == "failed" and stops(broker) == []


class Trimmed(PaperBroker):
    """A broker that lists prices without their trailing zeros: 55860.00 as 55860."""

    def orders(self, status=None):
        out = []
        for o in super().orders(status):
            i = o.intent
            limit = i.limit_price.normalize() if i.limit_price is not None else None
            out.append(dataclasses.replace(o, intent=dataclasses.replace(i, limit_price=limit)))
        return out


def test_a_stop_cut_short_is_found_at_the_broker_whatever_its_price_spelling():
    gate, broker, _, journal = setup(broker_cls=Trimmed)
    res = gate.propose(intent(kind="limit", limit_price=D(59000), stop_loss=D(57000)))
    (waiting,) = journal.events(kind="protective_stop")
    assert waiting.payload["limit_price"] == "55860.00"
    journal.record(
        "protective_stop",
        {**waiting.payload, "state": "placing"},
        account_ref="paper:main",
        ticket_id=res.ticket_id,
        order_id=res.order.order_id,
    )
    gate.data.price = D(58900)  # the buy fills
    gate.sync()
    # the other process sent the stop, then stopped before journaling it
    sent = OrderIntent(
        "paper:main",
        BTC,
        Side.SELL,
        D("0.1"),
        OrderType.STOP_LIMIT,
        limit_price=D("55860.00"),
        stop_price=D(57000),
        time_in_force=TimeInForce.GTC,
    )
    resting = submit(broker, sent)
    later = NOW + PLACING_TIMEOUT + timedelta(seconds=1)
    journal._clock = journal.clock = lambda: later
    gate.sync()
    last = journal.events(kind="protective_stop", newest_first=True, limit=1)[0]
    assert last.payload["state"] == "placed"  # not failed: the Desk would say "has no stop"
    assert last.payload["stop_order_id"] == resting.order_id


def test_a_new_buy_doesnt_mark_another_buys_stop_failed():
    """A stop another process was placing is looked for in the broker's whole listing, never
    in just the order a proposal sent: there it is missing, and was marked failed while it
    rested at the broker (the Desk said "has no stop", and a second one could be added)."""
    gate, broker, data, journal = setup(broker_cls=Late)
    first = gate.propose(intent(stop_loss=D(57000)))
    (waiting,) = journal.events(kind="protective_stop")
    journal.record(
        "protective_stop",
        {**waiting.payload, "state": "placing"},
        account_ref="paper:main",
        ticket_id=first.ticket_id,
        order_id=first.order.order_id,
    )
    broker.late = False
    # the other process sent the stop, then stopped before journaling it
    sent = OrderIntent(
        "paper:main",
        BTC,
        Side.SELL,
        D("0.1"),
        OrderType.STOP_LIMIT,
        limit_price=D("55860.00"),
        stop_price=D(57000),
        time_in_force=TimeInForce.GTC,
    )
    resting = submit(broker, sent)
    later = NOW + PLACING_TIMEOUT + timedelta(seconds=1)

    def approve(ticket):  # the user takes a while to answer
        journal._clock = journal.clock = lambda: later
        return True

    gate = OrderGate(broker, data, journal, CRYPTO, approve, clock=lambda: NOW)
    second = gate.propose(intent("buy", "0.01", stop_loss=D(57000)))
    assert second.outcome == "submitted"
    plans = {e.order_id: e.payload for e in journal.events(kind="protective_stop")}
    assert plans[first.order.order_id]["state"] == "placing"
    assert plans[second.order.order_id]["state"] == "placed"
    gate.sync()  # the whole listing: the stop is found
    last = journal.events(
        kind="protective_stop", order_id=first.order.order_id, newest_first=True, limit=1
    )[0]
    assert last.payload["state"] == "placed"
    assert last.payload["stop_order_id"] == resting.order_id


# -- challenges ------------------------------------------------------------------------------


def test_challenges_measure_a_crypto_stop_to_its_limit():
    gate, broker, _, journal = setup(dataclasses.replace(CRYPTO, max_crypto_pct=D(50)))
    c = start_challenge(
        journal,
        name="crypto",
        account_ref="paper:main",
        starting_equity=D(100000),
        days=30,
        goal_pct=D(5),
        max_risk_pct=D("0.5"),
        now=NOW - timedelta(days=1),
    )
    gate.propose(intent(stop_loss=D(57000)))  # $414.50 to the limit: 0.41%
    assert score(journal, c, NOW).breaks == ()
    gate.propose(intent(stop_loss=D(50000)))  # limit 49000: $1,100.50, 1.1%
    (broke,) = score(journal, c, NOW).breaks
    assert "risked 1.1%" in broke
    gate.propose(intent("buy", "0.01"))  # no stop: the whole $600.05 counts
    assert any("risked 0.6%" in b for b in score(journal, c, NOW).breaks)


# -- the run loop -----------------------------------------------------------------------------


def test_the_run_loop_syncs_while_a_crypto_stop_waits_for_its_fill(monkeypatch, tmp_path):
    """The gate places a crypto buy's stop only once a sync sees the buy filled, so the run
    loop syncs while one waits, even with no destination that wants fill alerts."""
    import argparse

    from opentrader import cli
    from opentrader.triggers import AutomationConfig, runner

    opened, synced = [], []

    class Gate:
        def __init__(self, *args):
            pass

        def sync(self):
            synced.append(1)

    def open_connectors(*args, **kw):
        opened.append(1)
        return "data", "broker"

    now = [1000.0]
    monkeypatch.setattr(cli.automation, "open_connectors", open_connectors)
    monkeypatch.setattr(cli.automation, "OrderGate", Gate)
    monkeypatch.setattr(cli.clock, "monotonic", lambda: now[0])
    args = argparse.Namespace(data=None, data_dir=None, paper_state=None, broker="alpaca:paper")
    journal = Journal(clock=lambda: NOW)
    sync = cli.order_sync(args, journal, AutomationConfig.from_mapping({}))
    sync()
    assert opened == [] and synced == []  # nothing waits: the broker isn't even opened
    plan = {"state": "waiting", "symbol": "BTC/USD", "stop_price": "57000"}
    journal.record("protective_stop", plan, account_ref="alpaca:paper", order_id="buy-1")
    now[0] += cli.SYNC_EVERY + 1
    sync()
    assert synced == [1]
    placed = {**plan, "state": "placed"}
    journal.record("protective_stop", placed, account_ref="alpaca:paper", order_id="buy-1")
    now[0] += cli.SYNC_EVERY + 1
    sync()
    assert synced == [1]

    # and `opentrader run` calls it with no [[notify]] at all
    calls = []
    monkeypatch.setattr(cli.automation, "order_sync", lambda *a: lambda: calls.append(1))
    monkeypatch.setattr(runner.Automation, "run_once", lambda self: [])
    config = str(tmp_path / "none.toml")
    path = str(tmp_path / "journal.db")
    argv = ["run", "--once", "--config", config, "--journal", path, "--paper-state", ""]
    assert cli.main(argv) == 0
    assert calls == [1]
