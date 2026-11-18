"""Exercise and assignment at expiry in the paper broker: shares bought or sold at the strike,
the journal's events, results, challenges, alerts and the web UI. Clocks are fixed."""

from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import (
    Approval,
    AssetClass,
    Bar,
    OptionLeg,
    OrderIntent,
    OrderStatus,
    OrderType,
    Quote,
    Side,
    Timeframe,
    resolve_instrument,
)
from opentrader.core.approval import issue
from opentrader.governance import OrderGate, RiskLimits, sync_note
from opentrader.governance.calendar import MARKET_TZ
from opentrader.governance.tools import trade_tools
from opentrader.journal import Journal, results_tools, trade_results
from opentrader.journal.challenges import score, start_challenge
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.triggers import Inbox, Notify, Outbox

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)  # Thursday noon in New York
EXPIRY = date(2026, 11, 20)  # a Friday
BEFORE_CLOSE = datetime(2026, 11, 20, 20, 30, tzinfo=UTC)  # 3:30 p.m. in New York
AFTER_CLOSE = datetime(2026, 11, 20, 21, 30, tzinfo=UTC)  # 4:30 p.m.
MONDAY = datetime(2026, 11, 23, 15, 0, tzinfo=UTC)
C190, C200 = "AAPL261120C00190000", "AAPL261120C00200000"
P170, P180, P185 = "AAPL261120P00170000", "AAPL261120P00180000", "AAPL261120P00185000"
PRICES = {
    "AAPL": "190",
    C190: "2.50",
    C200: "1.00",
    P170: "1.20",
    P180: "3.00",
    P185: "4.00",
}
LIMITS = RiskLimits(
    asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION}),
    max_order_notional=D(50000),
    max_risk_per_trade_pct=D(25),
    check_quote_age=False,  # the fake quotes keep one time while the clock moves
)
HOST = {"host": "127.0.0.1:8700"}


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class Data:
    """Contracts quoted 0.05 either side of their price; stocks at their price. `closes`:
    the stocks' daily closes, by day."""

    def __init__(self, **prices):
        self.prices = {k: D(str(v)) for k, v in (PRICES | prices).items()}
        self.closes: dict[tuple[str, date], Decimal] = {}

    def quote(self, instrument):
        p = self.prices[instrument.symbol]
        if instrument.option is not None:
            return Quote(instrument, p - D("0.05"), p + D("0.05"), p, NOW)
        return Quote(instrument, p, p, p, NOW)

    def bars(self, instrument, timeframe, start, end):
        out = []
        for (symbol, day), close in self.closes.items():
            ts = datetime.combine(day, time(0), MARKET_TZ)
            if symbol == instrument.symbol and start <= ts < end:
                assert timeframe is Timeframe.D1
                out.append(Bar(instrument, timeframe, ts, close, close, close, close, D(1000)))
        return out


def paper(cash="100000", path=None, **prices):
    clock = Clock()
    data = Data(**prices)
    broker = PaperBroker(data, starting_cash=D(cash), state_path=path, clock=clock)
    return broker, data, clock


def submit(broker, side, qty, symbol, limit=None):
    kind = OrderType.LIMIT if limit is not None else OrderType.MARKET
    intent = OrderIntent(
        "paper:main",
        resolve_instrument(symbol),
        side,
        D(qty),
        kind,
        limit_price=D(str(limit)) if limit is not None else None,
    )
    order = broker.submit(issue(intent, Approval("user:test", NOW, ())))
    assert order.status is OrderStatus.FILLED, order.broker_payload
    return order


def spread(broker, buy, sell, side, net):
    legs = (
        OptionLeg(resolve_instrument(buy), Side.BUY),
        OptionLeg(resolve_instrument(sell), Side.SELL),
    )
    intent = OrderIntent(
        "paper:main",
        legs[0].instrument,
        side,
        D(1),
        OrderType.LIMIT,
        limit_price=D(str(net)),
        legs=legs,
    )
    order = broker.submit(issue(intent, Approval("user:test", NOW, ())))
    assert order.status is OrderStatus.FILLED, order.broker_payload
    return order


def expire(broker, data, clock, close, at=AFTER_CLOSE):
    """Move past the close on expiry day with AAPL closing at `close`, and read the account."""
    data.closes[("AAPL", EXPIRY)] = D(str(close))
    data.prices["AAPL"] = D(str(close)) + 3  # the price now: the close is what counts
    clock.now = at
    return broker.account()


def held(broker):
    return {p.instrument.symbol: p.quantity for p in broker.positions()}


def events(broker):
    return [
        o.broker_payload["option_event"]
        for o in broker.orders()
        if "option_event" in o.broker_payload
    ]


# -- the paper broker ------------------------------------------------------------------------


def test_nothing_settles_until_the_close_on_expiry_day():
    broker, data, clock = paper()
    submit(broker, Side.BUY, 1, C190)
    expire(broker, data, clock, 195, at=BEFORE_CLOSE)
    assert held(broker) == {C190: 1}
    clock.now = AFTER_CLOSE
    assert held(broker) == {"AAPL": 100}


def test_a_long_call_in_the_money_buys_the_shares_at_the_strike():
    broker, data, clock = paper()
    submit(broker, Side.BUY, 2, C190)  # at the ask, 2.55
    cash = broker.cash
    expire(broker, data, clock, 195)
    (shares,) = broker.positions()
    assert (shares.instrument.symbol, shares.quantity, shares.avg_price) == ("AAPL", 200, 190)
    assert broker.cash == cash - 200 * 190
    (event,) = events(broker)
    assert event["kind"] == "option_exercise" and event["settled"] == "shares"
    assert event["message"] == "2 AAPL 190 calls exercised: bought 200 AAPL at 190"
    assert (event["quantity"], event["shares"], event["strike"]) == ("2", "200", "190")
    assert D(event["cash"]) == -38000 and event["settlement_price"] == "195"
    stock = broker.orders()[-1]  # the share order, at the strike, on the same ticket's order
    assert stock.intent.source == "exercise" and stock.avg_fill_price == 190
    assert stock.order_id == event["stock_order_id"] and stock.parent_id is not None


@pytest.mark.parametrize(
    ("close", "kind"),
    [
        ("190.01", "option_exercise"),
        ("190.004", "option_expired"),
        ("185", "option_expired"),
        ("190.009995", "option_exercise"),  # a feed's float noise for 190.01: to the cent
    ],
)
def test_a_cent_in_the_money_is_exercised_and_less_expires(close, kind):
    broker, data, clock = paper()
    submit(broker, Side.BUY, 1, C190)
    cash = broker.cash
    expire(broker, data, clock, close)
    (event,) = events(broker)
    assert event["kind"] == kind
    if kind == "option_expired":
        assert held(broker) == {} and broker.cash == cash
        assert event["message"].startswith("AAPL 190 call expired worthless (AAPL closed at")
    else:
        assert held(broker) == {"AAPL": 100}


def test_a_contract_past_its_expiry_close_takes_no_new_orders():
    broker, data, clock = paper()
    submit(broker, Side.BUY, 1, C190)
    data.closes[("AAPL", EXPIRY)] = D(195)
    clock.now = AFTER_CLOSE
    for side in (Side.SELL, Side.BUY):  # not closed or opened at the quote left at the close
        intent = OrderIntent("paper:main", resolve_instrument(C190), side, D(1))
        order = broker.submit(issue(intent, Approval("user:test", AFTER_CLOSE, ())))
        assert order.status is OrderStatus.REJECTED
        assert "stopped trading" in order.broker_payload["reason"]
    assert held(broker) == {"AAPL": 100}  # exercised, as it would have been


def test_without_a_close_the_last_price_settles_it():
    broker, data, clock = paper()
    submit(broker, Side.BUY, 1, C190)
    data.prices["AAPL"] = D(189)  # no daily bar: the last price, out of the money
    clock.now = MONDAY
    broker.account()
    (event,) = events(broker)
    assert event["kind"] == "option_expired" and event["settlement_price"] == "189"


def test_a_close_from_csv_files_is_the_expiry_days_not_the_next_days(tmp_path):
    from opentrader.builtin.csvdata import CsvMarketData

    # CSV bars are stamped at midnight UTC: the evening before in New York
    (tmp_path / "AAPL.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2026-11-17,190,190,190,190,1\n"
        "2026-11-18,195,195,195,195,1\n"
        "2026-11-19,185,185,185,185,1\n"
    )
    weekly = "AAPL261118C00190000"  # a Wednesday expiry
    broker, data, clock = paper(**{weekly: "2.50"})
    data.bars = CsvMarketData(tmp_path).bars
    submit(broker, Side.BUY, 1, weekly)
    data.prices["AAPL"] = D(185)
    clock.now = AFTER_CLOSE
    (event,) = events(broker)
    assert event["settlement_price"] == "195" and event["kind"] == "option_exercise"


def test_a_long_put_sells_the_shares_held_and_settles_in_cash_without_them():
    broker, data, clock = paper()
    submit(broker, Side.BUY, 150, "AAPL")
    submit(broker, Side.BUY, 2, P185)
    cash = broker.cash
    expire(broker, data, clock, 180)
    # one contract sells 100 shares at 185; the other has no shares behind it: 5 x 100 in cash
    assert held(broker) == {"AAPL": 50}
    assert broker.cash == cash + 100 * 185 + 500
    shares, settled = events(broker)
    assert shares["message"] == "AAPL 185 put exercised: sold 100 AAPL at 185"
    assert settled["settled"] == "cash" and D(settled["cash"]) == 500
    assert "doesn't sell short" in settled["message"]


def test_a_covered_call_assigned_delivers_the_shares():
    broker, data, clock = paper()
    submit(broker, Side.BUY, 100, "AAPL")
    submit(broker, Side.SELL, 1, C200)  # at the bid, 0.95
    cash = broker.cash
    expire(broker, data, clock, 205)
    assert held(broker) == {} and broker.cash == cash + 100 * 200
    (event,) = events(broker)
    assert event["kind"] == "option_assignment" and event["position"] == "short"
    assert event["message"] == "AAPL 200 call assigned: delivered 100 AAPL at 200"
    assert event["shares"] == "-100"


def test_a_covered_call_out_of_the_money_keeps_the_shares():
    broker, data, clock = paper()
    submit(broker, Side.BUY, 100, "AAPL")
    submit(broker, Side.SELL, 1, C200)
    cash = broker.cash
    expire(broker, data, clock, 199)
    assert held(broker) == {"AAPL": 100} and broker.cash == cash
    assert broker.account().buying_power == broker.cash  # nothing set aside any more


def test_a_call_assigned_without_shares_settles_in_cash():
    # a bear call spread ending between its strikes: the short 190 has no shares behind it,
    # and the long 200 that covered it expires worthless, so it can't deliver
    broker, data, clock = paper()
    spread(broker, C200, C190, Side.SELL, "1.40")
    cash = broker.cash
    expire(broker, data, clock, 195)
    assert held(broker) == {} and broker.cash == cash - 500
    assigned, expired = events(broker)
    assert assigned["kind"] == "option_assignment" and assigned["settled"] == "cash"
    assert "no AAPL shares to deliver" in assigned["message"]
    assert expired["kind"] == "option_expired"


def test_a_cash_secured_put_assigned_buys_the_shares():
    broker, data, clock = paper()
    submit(broker, Side.SELL, 1, P180)
    cash = broker.cash
    expire(broker, data, clock, 175)
    assert held(broker) == {"AAPL": 100} and broker.cash == cash - 100 * 180
    (event,) = events(broker)
    assert event["message"] == "AAPL 180 put assigned: bought 100 AAPL at 180"


def test_shares_that_cant_be_paid_for_settle_in_cash():
    broker, data, clock = paper(cash="2000")
    submit(broker, Side.BUY, 2, C190)
    cash = broker.cash
    expire(broker, data, clock, 195)
    assert held(broker) == {} and broker.cash == cash + 2 * 500
    (event,) = events(broker)
    assert event["settled"] == "cash" and "not enough cash" in event["message"]


def test_cash_set_aside_for_a_later_put_cant_pay_for_the_shares():
    later = "AAPL261218P00180000"  # written, so 18000 stays set aside after this expiry
    broker, data, clock = paper(cash="30000", **{later: "5"})
    submit(broker, Side.SELL, 1, later)
    submit(broker, Side.BUY, 1, C190)
    cash = broker.cash
    expire(broker, data, clock, 195)  # 19000 for the shares: only 12000 or so is free
    assert held(broker) == {later: -1} and broker.cash == cash + 500
    (event,) = events(broker)
    assert event["settled"] == "cash" and "not enough cash" in event["message"]
    assert broker.account().buying_power >= 0


@pytest.mark.parametrize(
    ("buy", "sell", "side", "net", "close", "shares", "cash"),
    [
        (C190, C200, Side.BUY, "1.60", 205, {}, 1000),  # both in: 100 at 190, out at 200
        (C190, C200, Side.BUY, "1.60", 195, {"AAPL": 100}, -19000),  # the long one only
        (C190, C200, Side.BUY, "1.60", 185, {}, 0),  # neither
        (P170, P180, Side.SELL, "1.70", 165, {}, -1000),  # in at 180, out at 170
        (C200, C190, Side.SELL, "1.40", 205, {}, -1000),  # in at 200, delivered at 190
    ],
)
def test_a_vertical_spread_settles_leg_by_leg(buy, sell, side, net, close, shares, cash):
    broker, data, clock = paper()
    spread(broker, buy, sell, side, net)
    before = broker.cash
    expire(broker, data, clock, close)
    assert held(broker) == shares and broker.cash - before == cash
    assert len(events(broker)) == 2


def test_settling_survives_a_restart_and_happens_once(tmp_path):
    path = tmp_path / "paper.json"
    broker, data, clock = paper(path=path)
    submit(broker, Side.BUY, 1, C190)
    submit(broker, Side.SELL, 1, P180)
    data.closes[("AAPL", EXPIRY)] = D(175)
    clock.now = AFTER_CLOSE
    other = PaperBroker(data, state_path=path, clock=clock)  # another process on the file
    assert held(other) == {"AAPL": 100}  # the put assigned; the call expired
    cash, orders = other.cash, len(other.orders())
    for b in (broker, other, PaperBroker(data, state_path=path, clock=clock)):
        assert held(b) == {"AAPL": 100} and b.account().cash == cash
        assert len(b.orders()) == orders and len(events(b)) == 2


# -- the journal, results and challenges -----------------------------------------------------


def desk(cash="100000", path=None):
    broker, data, clock = paper(cash, path)
    journal = Journal(clock=clock)
    gate = OrderGate(broker, data, journal, LIMITS, lambda t: True, clock=clock)
    tools = {t.__name__: t for t in trade_tools(gate, "paper:main")}
    return broker, data, clock, journal, gate, tools


def test_the_gate_journals_each_event_once_with_its_fills():
    broker, data, clock, journal, gate, tools = desk()
    tools["propose_option_order"](C190, "buy", 1, 2.55, "into earnings")
    expire(broker, data, clock, 195)
    notes = [sync_note(o) for o in gate.sync()]
    assert "AAPL 190 call exercised: bought 100 AAPL at 190" in notes and None in notes
    gate.sync()
    (event,) = journal.events(kind="option_exercise")
    proposal = journal.events(kind="proposal")[0]
    assert event.ticket_id == proposal.ticket_id and event.payload["symbol"] == C190
    assert cli.summarize(event) == "AAPL 190 call exercised: bought 100 AAPL at 190"
    assert len(journal.events(kind="fill")) == 3  # the buy, the contract closed, the shares
    assert journal.events(kind="option_exercise", symbol="AAPL")  # found by the stock too


def test_results_add_up_with_the_premium():
    broker, data, clock, journal, gate, tools = desk()
    start = broker.cash
    tools["propose_option_order"](C190, "buy", 2, 2.55)
    expire(broker, data, clock, 195)
    gate.sync()
    results = trade_results(journal)
    (option,) = results.trades
    # scored at its value at expiry: 5 a share against 2.55 paid
    assert option.exit == "exercise" and option.exit_price == 5
    assert option.pnl == 2 * 100 * (D(5) - D("2.55")) and option.r_multiple == D(490) / D(510)
    (lot,) = results.open_lots
    assert (lot.symbol, lot.quantity, lot.price) == ("AAPL", 200, 195)
    # sell the shares: the two trades come to the cash the account made
    data.prices["AAPL"] = D(198)
    clock.now = MONDAY
    tools["propose_order"]("AAPL", "sell", 200)
    trades = trade_results(journal).trades
    assert sum(t.pnl for t in trades) == broker.cash - start == D(1090)
    out = results_tools(journal, clock)[0]()
    assert [t["exit_by"] for t in out["recent_trades"]] == ["exercise", "sell"]


def test_results_of_a_covered_call_assigned_and_a_spread():
    broker, data, clock, journal, gate, tools = desk()
    start = broker.cash
    tools["propose_order"]("AAPL", "buy", 100)  # no stop: its leg would hold the shares
    tools["propose_option_order"](C200, "sell", 1, 0.95)
    tools["propose_option_spread"]([P180], [P170], 1, 1.9)
    expire(broker, data, clock, 205)
    gate.sync()
    results = trade_results(journal)
    assert results.open_lots == () and held(broker) == {}
    by = {t.symbol: t for t in results.trades}
    assert by["AAPL"].exit == "assignment" and by[C200].exit == "assignment"
    assert by[P180].exit == by[P170].exit == "expiry"
    assert sum(t.pnl for t in results.trades) == broker.cash - start


def test_a_challenge_scores_an_exercise_without_a_false_loss_or_rule_break():
    broker, data, clock, journal, gate, tools = desk(cash="10000")
    c = start_challenge(
        journal,
        name="calls",
        account_ref="paper:main",
        starting_equity=D(10000),
        days=60,
        goal_pct=D(5),
        max_drawdown_pct=D(5),
        max_risk_pct=D(10),
        now=NOW,
    )
    tools["propose_option_order"](C190, "buy", 2, 2.55)  # 510, under 10% of the account
    expire(broker, data, clock, 205)  # deep in the money: 200 shares at 190 cost 38000
    gate.sync()
    s = score(journal, c, clock.now, broker.account().equity)
    # the cash couldn't pay for the shares, so the calls settled in cash at 15
    assert s.state == "running" and s.breaks == () and s.max_drawdown_pct == 0
    assert s.trades.pnl == 2 * 100 * (D(15) - D("2.55"))


def test_a_challenge_doesnt_count_shares_from_an_exercise_as_a_buy_without_a_stop():
    broker, data, clock, journal, gate, tools = desk()
    c = start_challenge(
        journal,
        name="wheel",
        account_ref="paper:main",
        starting_equity=D(100000),
        days=60,
        goal_pct=D(5),
        max_drawdown_pct=D(5),
        now=NOW,
    )
    tools["propose_option_order"](C190, "buy", 2, 2.55)
    expire(broker, data, clock, 195)
    gate.sync()
    s = score(journal, c, clock.now, broker.account().equity)
    assert s.state == "running" and s.breaks == () and s.max_drawdown_pct == 0


# -- alerts and the web UI -------------------------------------------------------------------


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, notification):
        from opentrader.core import SendResult

        self.sent.append(notification)
        return SendResult(True, str(len(self.sent)))


def test_expiries_alert_once_and_their_fills_dont():
    broker, data, clock, journal, gate, tools = desk()
    expiries = Notify("slack:a", alerts=frozenset({"expiries"}))
    fills = Notify("slack:b", alerts=frozenset({"fills", "exits"}))
    a, b = FakeNotifier(), FakeNotifier()
    box = Outbox(journal, Inbox(journal), [(expiries, a), (fills, b)], clock=clock)
    tools["propose_option_order"](C190, "buy", 1, 2.55)
    tools["propose_option_order"](P180, "sell", 1, 2.95)
    box.run_once()
    paper = "Main · PAPER · Filled"
    assert [n.title for n in b.sent] == [f"{paper}: {C190}", f"{paper}: {P180}"]
    expire(broker, data, clock, 195)
    gate.sync()
    box.run_once()
    box.run_once()
    assert [n.title.removeprefix("Main · PAPER · ") for n in a.sent] == [
        "AAPL 190 call exercised",
        "AAPL 180 put expired worthless",
        "Check the stops on AAPL",  # the 100 shares the exercise bought have none
    ]
    assert "The 100 AAPL held have no stop" in a.sent[2].body
    body = "AAPL 190 call exercised: bought 100 AAPL at 190. Cash -$19,000.00."
    assert a.sent[0].body == body
    assert a.sent[0].level == "warning" and a.sent[1].level == "info"
    assert len(b.sent) == 2  # the expiry's own fills aren't sent as fills or take-profits


def test_the_desk_and_journal_show_what_happened_at_expiry(tmp_path):
    broker, data, clock, journal, gate, tools = desk()
    tools["propose_order"]("AAPL", "buy", 100)  # no stop: its leg would hold the shares
    tools["propose_option_order"](C200, "sell", 1, 0.95)
    expire(broker, data, clock, 205)
    gate.sync()
    web = WebApp(
        journal,
        snapshot=lambda: Snapshot(broker.account(), broker.positions(), {}, []),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
    )
    cookie = {**HOST, "cookie": "opentrader_ui_8700=k3y"}
    page = web.handle("GET", "/", cookie).body
    assert "At expiry" in page and "AAPL 200 call assigned: delivered 100 AAPL at 200" in page
    assert "+$20,000.00" in page
    journal_page = web.handle("GET", "/results/log", cookie).body
    assert "option_assignment" in journal_page
    assert "delivered 100 AAPL at 200" in journal_page
    clock.now = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)  # weeks later: off the desk
    later = web.handle("GET", "/", cookie).body
    assert "At expiry" not in later


def test_ui_snapshot_journals_the_paper_brokers_expiries(tmp_path):
    path = tmp_path / "paper.json"
    broker, data, clock, journal, gate, tools = desk(path=path)
    tools["propose_option_order"](C190, "buy", 1, 2.55)
    data.closes[("AAPL", EXPIRY)] = D(195)
    clock.now = AFTER_CLOSE

    class Connectors:
        use = __import__("threading").Lock()
        problem = None

        def get(self):
            return data, PaperBroker(data, state_path=path, clock=clock)

    snap = cli.ui_snapshot(None, Connectors(), journal)
    assert [p.instrument.symbol for p in snap.positions] == ["AAPL"]
    assert len(journal.events(kind="option_exercise")) == 1
