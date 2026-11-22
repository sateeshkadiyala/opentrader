"""The Trades tab, a trade's story, and Results by strategy, source and month."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import Instrument, OrderIntent, OrderStatus, Quote, Side
from opentrader.governance import OrderGate, RiskLimits
from opentrader.governance.calendar import MARKET_TZ
from opentrader.journal import Journal, trade_results
from opentrader.journal.results import source_words
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.triggers import SignalQueue, manual_signal

D = Decimal
START = datetime.now(UTC) - timedelta(days=3)
HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        self.now += timedelta(minutes=1)
        return self.now


class Prices:
    def __init__(self):
        self.prices = {"AAPL": D(100), "MSFT": D(200), "NVDA": D(50)}

    def quote(self, instrument):
        p = self.prices[instrument.symbol]
        return Quote(instrument, p, p, p, START)

    def bars(self, instrument, timeframe, start, end):
        return []


def order(side, qty, symbol="AAPL", **kw):
    return OrderIntent("paper:main", Instrument(symbol), side, D(qty), **kw)


def week():
    """main: a telegram signal's AAPL trade won 2R; a chat MSFT trade is open with a stop.
    swing: an NVDA trade from a job lost; an NVDA position bought by you has no stop."""
    clock = Clock()
    data = Prices()
    broker = PaperBroker(data, clock=clock)
    journal = Journal(clock=clock, strategy="main", check_same_thread=False)
    limits = RiskLimits(max_position_pct=D(100), check_quote_age=False)
    gate = OrderGate(broker, data, journal, limits, lambda t: True, clock=clock)
    SignalQueue(journal).submit(
        manual_signal("s1", "AAPL", Side.BUY, START, source="telegram:main")
    )
    gate.propose(order(Side.BUY, 10, stop_loss=D(95), take_profit=D(110), source="signal:s1"))
    gate.sync()
    data.prices["AAPL"] = D(111)
    gate.sync()  # the target fills at 110: +100, 2R
    gate.propose(order(Side.BUY, 5, "MSFT", stop_loss=D(190)))
    gate.sync()
    swing = OrderGate(broker, data, journal.view("swing"), limits, lambda t: True, clock=clock)
    swing.propose(order(Side.BUY, 4, "NVDA", source="job:dip"))
    data.prices["NVDA"] = D(45)
    swing.propose(order(Side.SELL, 4, "NVDA", source="job:dip"))  # -20
    swing.propose(order(Side.BUY, 2, "NVDA", source="user"))
    data.prices["MSFT"] = D(210)
    return journal, broker, data


def web_for(journal, broker, data, tmp_path):
    def snapshot():
        held = broker.positions()
        quotes = {p.instrument.symbol: data.quote(p.instrument) for p in held}
        return Snapshot(broker.account(), held, quotes, broker.orders(OrderStatus.OPEN))

    return WebApp(
        journal,
        snapshot=snapshot,
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
    )


def get(web, path):
    return web.handle("GET", path, HOST).body


def test_each_trade_knows_its_strategy_and_source():
    journal, _, _ = week()
    results = trade_results(journal)
    by = {t.symbol: t for t in results.trades}
    assert (by["AAPL"].strategy, by["AAPL"].source, by["AAPL"].r_multiple) == (
        "main",
        "telegram:main",
        D(2),
    )
    assert by["AAPL"].stop == D(95) and by["AAPL"].close_ticket_id
    assert (by["NVDA"].strategy, by["NVDA"].source, by["NVDA"].pnl) == ("swing", "job dip", D(-20))
    assert {k: s.pnl for k, s in results.by_strategy().items()} == {"main": D(100), "swing": D(-20)}
    assert set(results.by_source()) == {"telegram:main", "job dip"}
    month = START.astimezone(MARKET_TZ).strftime("%Y-%m")
    assert results.by_month(MARKET_TZ)[month].trades in (1, 2)  # both, unless a month turned
    lots = {lot.symbol: lot for lot in results.open_lots}
    assert (lots["MSFT"].stop, lots["MSFT"].source, lots["MSFT"].risk) == (D(190), "chat", D(50))
    assert (lots["NVDA"].stop, lots["NVDA"].source, lots["NVDA"].strategy) == (None, "you", "swing")
    # one strategy's journal sees only its own trades
    assert [t.symbol for t in trade_results(journal.view("swing")).trades] == ["NVDA"]


def test_source_words():
    signals = {"s1": "discord:alerts"}
    assert source_words("signal:s1", signals) == "discord:alerts"
    assert source_words("signal:gone", signals) == "a signal"
    assert source_words("job:friday") == "job friday"
    assert source_words("playbook:swing") == "playbook swing"
    assert (source_words("agent"), source_words("user"), source_words(None)) == (
        "chat",
        "you",
        "unknown",
    )


def test_trades_shows_open_trades_protected_or_not_and_closed_ones(tmp_path):
    journal, broker, data = week()
    web = web_for(journal, broker, data, tmp_path)
    page = get(web, "/trades")
    opened, closed = page.split("<h2>Open</h2>")[1].split("<h2>Closed</h2>")
    msft = opened.split('href="/symbol?s=MSFT"')[1].split("</tr>")[0]
    # entry 200, stop 190 (risk $50), now 210: +$50, +1R, with its story
    assert 'data-label="Stop">190<' in msft
    assert 'data-label="Held"><span class="nowrap">2 days<' in msft
    assert "+$50.00" in msft and "+1.00R" in msft and "Story" in msft
    # main's journal doesn't know swing's NVDA, and it has no stop: flagged
    nvda = opened.split('href="/symbol?s=NVDA"')[1].split("</tr>")[0]
    assert '<span class="bad">none</span>' in nvda and "Story" not in nvda
    assert "Working orders" in opened
    # closed: main's AAPL with its source and story; swing's NVDA is another strategy's
    assert "telegram:main" in closed and "+2.00R" in closed and "/trades/story?ticket=" in closed
    assert "job dip" not in closed


def test_a_trade_tells_its_story_from_signal_to_exit(tmp_path):
    journal, broker, data = week()
    web = web_for(journal, broker, data, tmp_path)
    [aapl] = [t for t in trade_results(journal).trades if t.symbol == "AAPL"]
    page = get(web, f"/trades/story?ticket={aapl.ticket_id}")
    assert "<title>AAPL trade" in page
    assert (
        "Bought 10 AAPL at 100, closed at 110 by target: +$100.00 (+2.00R)" in page
        and "From telegram:main, strategy main." in page
    )
    story = page.split('<ol class="story">')[1].split("</ol>")[0]
    steps = [s.split("</strong>")[0] for s in story.split("<strong>")[1:]]
    assert steps[:3] == ["Signal", "Plan", "Checks"]
    assert "Approved" in steps and "Fill" in steps
    assert story.index("buy AAPL from telegram:main") < story.index("Plan")
    # the old journal link to a ticket opens its story; an unknown one says so
    assert "Bought 10 AAPL" in get(web, f"/trades?ticket={aapl.ticket_id}")
    assert "Nothing recorded for ticket t-nope" in get(web, "/trades/story?ticket=t-nope")
    # a trade still open says what it holds
    [msft] = [lot for lot in trade_results(journal).open_lots if lot.symbol == "MSFT"]
    held = get(web, f"/trades/story?ticket={msft.ticket_id}")
    assert "Holding 5 MSFT bought at 200, stop 190" in held and "From chat" in held


def test_results_by_source_and_strategy_and_narrowed_to_one(tmp_path):
    journal, broker, data = week()
    web = web_for(journal, broker, data, tmp_path)
    page = get(web, "/results")
    assert '<div class="tiles">' in page and "+$100.00" in page and "+2.00R" in page
    assert "<h2>By source</h2>" in page and "telegram:main" in page
    assert "<h2>By strategy</h2>" not in page and "job dip" not in page  # this strategy only
    every = get(web, "/results?all=1")
    assert "<h2>By strategy</h2>" in every and "job dip" in every and "-$20.00" in every
    assert 'href="/results?days=30&amp;all=1&amp;source=job%20dip"' in every
    one = get(web, "/results?days=30&all=1&source=job%20dip")
    assert (
        "Only trades from source job dip." in one
        and "telegram:main" not in one.split("Show every trade")[1]
    )
    swing = get(web, "/results?strategy=swing")
    assert "strategy swing" in swing and "-$20.00" in swing and "+$100.00" not in swing
    # the log is under Results, and still finds one ticket
    [aapl] = [t for t in trade_results(journal).trades if t.symbol == "AAPL"]
    log = get(web, f"/results/log?ticket={aapl.ticket_id}")
    assert f"Everything for ticket {aapl.ticket_id}" in log and "Its story" in log
    assert 'href="/results/log"' in get(web, "/results")  # Results › Log
