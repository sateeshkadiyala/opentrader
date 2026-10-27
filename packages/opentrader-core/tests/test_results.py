from datetime import UTC, datetime, timedelta
from decimal import Decimal

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import Approval, Instrument, OrderIntent, Quote, Side
from opentrader.core.approval import issue
from opentrader.governance import OrderGate, RiskLimits
from opentrader.journal import Journal, results_tools, trade_results

D = Decimal
START = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        self.now += timedelta(minutes=1)
        return self.now


class Prices:
    def __init__(self, **prices):
        self.prices = {k: D(str(v)) for k, v in prices.items()}

    def quote(self, instrument):
        p = self.prices[instrument.symbol]
        return Quote(instrument, p, p, p, START)

    def bars(self, instrument, timeframe, start, end):
        return []


def desk(path=":memory:"):
    clock = Clock()
    data = Prices(AAPL=100, MSFT=200)
    broker = PaperBroker(data, clock=clock)
    journal = Journal(path, clock=clock)
    limits = RiskLimits(max_position_pct=D(100), check_quote_age=False)
    gate = OrderGate(broker, data, journal, limits, lambda t: True, clock=clock)
    return gate, data, broker, journal


def order(side, qty, symbol="AAPL", **kw):
    return OrderIntent("paper:main", Instrument(symbol), side, D(qty), **kw)


def play_a_week(gate, data):
    gate.playbook = "swing"
    gate.propose(order(Side.BUY, 10, stop_loss=D(95), take_profit=D(110)))
    gate.sync()  # picks up the bracket legs
    data.prices["AAPL"] = D(111)
    gate.sync()  # the target fills at 110
    gate.playbook = None
    data.prices["AAPL"] = D(100)
    gate.propose(order(Side.BUY, 10))
    data.prices["AAPL"] = D(90)
    gate.propose(order(Side.SELL, 10))
    gate.propose(order(Side.BUY, 5, "MSFT"))


def test_closed_trades_win_rate_and_r():
    gate, data, _, journal = desk()
    play_a_week(gate, data)
    results = trade_results(journal)
    target, loser = results.trades
    assert (target.pnl, target.exit, target.playbook, target.r_multiple) == (
        D(100),
        "target",
        "swing",
        D(2),
    )
    assert (loser.pnl, loser.exit, loser.playbook, loser.r_multiple) == (
        D(-100),
        "sell",
        None,
        None,
    )
    s = results.summary
    assert (s.trades, s.wins, s.losses, s.pnl, s.profit_factor) == (2, 1, 1, D(0), D(1))
    assert s.win_rate == D(50) and s.average_r == D(2) and s.with_stop == 1
    assert set(results.by_playbook()) == {"swing", None}
    (lot,) = results.open_lots
    assert (lot.symbol, lot.quantity, lot.price) == ("MSFT", D(5), D(200))
    assert trade_results(journal, playbook="swing").summary.trades == 1
    assert trade_results(journal, since=gate._clock() + timedelta(days=1)).trades == ()


def test_a_stop_out_is_minus_one_r():
    gate, data, _, journal = desk()
    gate.propose(order(Side.BUY, 10, stop_loss=D(95)))
    gate.sync()
    data.prices["AAPL"] = D(95)
    gate.sync()
    (trade,) = trade_results(journal).trades
    assert trade.exit == "stop" and trade.r_multiple == D(-1)


def test_sells_close_the_oldest_lots_first_and_unmatched_sells_are_counted():
    gate, data, broker, journal = desk()
    gate.propose(order(Side.BUY, 10))
    data.prices["AAPL"] = D(110)
    gate.propose(order(Side.BUY, 10))
    data.prices["AAPL"] = D(120)
    gate.propose(order(Side.SELL, 15))
    first, second = trade_results(journal).trades
    assert (first.quantity, first.pnl) == (D(10), D(200))
    assert (second.quantity, second.pnl) == (D(5), D(50))
    # shares bought outside the gate, then sold through it, have nothing to match
    broker.submit(issue(order(Side.BUY, 5, "MSFT"), Approval("user:elsewhere", START, ())))
    gate.propose(order(Side.SELL, 5, "MSFT"))
    assert trade_results(journal).unmatched_sells == 1


def test_results_tool_for_the_agent():
    gate, data, _, journal = desk()
    play_a_week(gate, data)
    tool, _ = results_tools(journal, clock=lambda: gate._clock())
    out = tool(days=30)
    assert out["summary"]["trades"] == 2 and out["summary"]["win_rate_pct"] == 50.0
    assert out["by_playbook"]["swing"]["pnl"] == "100.00"
    assert out["recent_trades"][0]["exit_by"] == "target" and out["recent_trades"][0]["r"] == 2.0
    assert out["open_lots"][0]["symbol"] == "MSFT"
    assert tool(days=30, playbook="swing")["summary"]["trades"] == 1


def test_report_command(capsys, tmp_path):
    path = tmp_path / "journal.db"
    gate, data, _, _ = desk(path)
    play_a_week(gate, data)
    assert cli.main(["report", "--journal", str(path), "--days", "0"]) == 0
    out = capsys.readouterr().out
    assert "results for all time" in out
    assert "2 closed trades, 1 won, 1 lost (50% won)" in out
    assert "P&L +$0.00 · average win +$100.00 · average loss -$100.00 · profit factor 1.00" in out
    assert "average +2.00R over 1 trade with a stop-loss" in out
    assert "swing" in out and "(none)" in out
    assert "AAPL   10 @ 100 -> 110  +$100.00  +2.00R  target  swing" in out
    assert "MSFT   5 @ 200 since" in out
    assert cli.main(["report", "--journal", str(tmp_path / "none.db")]) == 0
    assert "no journal yet" in capsys.readouterr().out
    assert cli.main(["report", "--journal", str(path), "--days", "-1"]) == 2


def test_report_dates_are_new_york_days_wherever_the_machine_is(capsys, tmp_path, monkeypatch):
    import time

    from opentrader.governance.calendar import MARKET_TZ

    path = tmp_path / "journal.db"
    gate, data, _, journal = desk(path)
    play_a_week(gate, data)
    tzset = getattr(time, "tzset", lambda: None)  # Windows can't move the machine's zone
    monkeypatch.setenv("TZ", "Asia/Tokyo")  # noon in New York is the next day here
    tzset()
    try:
        assert cli.main(["report", "--journal", str(path), "--days", "0"]) == 0
    finally:
        monkeypatch.undo()
        tzset()
    out = capsys.readouterr().out
    results = trade_results(journal)
    for t in results.trades:
        assert f"  {t.closed_at.astimezone(MARKET_TZ).date()}  {t.symbol}" in out
    for lot in results.open_lots:
        assert f"since {lot.opened_at.astimezone(MARKET_TZ).date()}" in out
