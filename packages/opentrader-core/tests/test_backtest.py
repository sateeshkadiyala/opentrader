import math
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.backtest import (
    BacktestError,
    BacktestStore,
    Costs,
    journal_signals,
    load_signals_csv,
    parse_params,
    result_json,
    run_backtest,
)
from opentrader.backtest.engine import simulate
from opentrader.backtest.indicators import atr, ema, highest, rsi, sma
from opentrader.backtest.strategies import Plan, Setup, SignalReplay, StrategyError, make_strategy
from opentrader.backtest.tools import backtest_tools
from opentrader.core import Bar, Instrument, Side, Timeframe
from opentrader.governance import RiskLimits
from opentrader.journal import Journal
from opentrader.surfaces.web import BacktestRequest, WebApp
from opentrader.triggers import SignalQueue, manual_signal

D = Decimal
NO_COSTS = Costs(slippage_bps=D(0))
LOOSE = RiskLimits(max_order_notional=D(1000000), max_position_pct=D(100))
DAY0 = date(2024, 1, 1)


def day(n: int) -> datetime:
    return datetime.combine(DAY0 + timedelta(days=n), datetime.min.time(), UTC)


def make_bars(symbol, rows):
    """rows of (open, high, low, close), one per calendar day from DAY0."""
    inst = Instrument(symbol)
    return [
        Bar(inst, Timeframe.D1, day(i), D(str(o)), D(str(h)), D(str(lo)), D(str(c)), D(1000))
        for i, (o, h, lo, c) in enumerate(rows)
    ]


def run(rows, plan, limits=LOOSE, equity=D(10000), costs=NO_COSTS, symbol="XYZ"):  # noqa: B008
    bars = {symbol: make_bars(symbol, rows)}
    return simulate(
        bars,
        {symbol: plan},
        start=DAY0,
        end=DAY0 + timedelta(days=len(rows)),
        limits=limits,
        equity=equity,
        costs=costs,
    )


def flat(n, price=100):
    return [(price, price + 1, price - 1, price)] * n


# -- indicators ------------------------------------------------------------------------------


def test_indicators():
    assert sma([1, 2, 3, 4], 2) == [None, 1.5, 2.5, 3.5]
    assert ema([1, 1, 1, 1], 3)[2:] == [1.0, 1.0]
    assert rsi([float(i) for i in range(20)], 14)[-1] == 100.0
    assert rsi([float(-i) for i in range(20)], 14)[-1] == 0.0
    assert rsi([1.0] * 5, 14) == [None] * 5
    assert highest([1, 5, 3, 2], 2) == [None, None, 5, 5]
    assert atr([2, 2, 2], [1, 1, 1], [1.5, 1.5, 1.5], 1)[1:] == [1.0, 1.0]


# -- fills -----------------------------------------------------------------------------------


def test_buy_fills_at_the_next_open_and_sells_at_the_stop():
    rows = [(100, 101, 99, 100), (102, 103, 101, 102), (101, 101, 94, 95), (95, 96, 94, 95)]
    result = run(rows, Plan(entries={0: Setup(D(96), None, "test")}))
    (trade,) = result.trades
    assert (trade.entry_price, trade.exit_price, trade.exit) == (D(102), D(96), "stop")
    assert trade.opened_at == day(1) and trade.closed_at == day(2)
    # sized by the 2% risk limit: 200 / (102 - 96) = 33 shares
    assert trade.quantity == 33
    assert trade.r_multiple == -1


def test_gap_through_the_stop_fills_at_the_open():
    rows = [(100, 101, 99, 100), (100, 101, 99, 100), (90, 92, 89, 91)]
    (trade,) = run(rows, Plan(entries={0: Setup(D(95), None, "t")})).trades
    assert (trade.exit_price, trade.exit) == (D(90), "stop")


def test_target_and_the_cautious_reading_of_a_wide_day():
    rows = [(100, 101, 99, 100), (100, 101, 99, 100), (101, 112, 100, 111)]
    (trade,) = run(rows, Plan(entries={0: Setup(D(95), D(110), "t")})).trades
    assert (trade.exit_price, trade.exit) == (D(110), "target")
    # a day that reaches both the stop and the target counts as the stop
    rows[2] = (101, 112, 94, 100)
    (trade,) = run(rows, Plan(entries={0: Setup(D(95), D(110), "t")})).trades
    assert trade.exit == "stop"


def test_limit_entries_wait_and_expire():
    rows = [(100, 101, 99, 100), (100, 101, 99, 100), (99, 99, 96, 97), (97, 98, 96, 97)]
    plan = Plan(entries={0: Setup(D(90), None, "t", limit=D(97), valid=3)})
    (trade,) = run(rows, plan).trades
    assert trade.entry_price == D(97) and trade.opened_at == day(2)
    plan = Plan(entries={0: Setup(D(90), None, "t", limit=D(50), valid=2)})
    result = run(rows, plan)
    assert not result.trades
    assert [s.reason for s in result.skipped] == ["entry price never reached"]


def test_strategy_exit_time_exit_and_end():
    rows = flat(6)
    plan = Plan(entries={0: Setup(None, None, "t")}, exits={2})
    (trade,) = run(rows, plan).trades
    assert trade.exit == "sell" and trade.closed_at == day(3)
    (trade,) = run(rows, Plan(entries={0: Setup(None, None, "t", max_hold=2)})).trades
    assert trade.exit == "time" and trade.closed_at == day(3)
    result = run(rows, Plan(entries={0: Setup(None, None, "t")}))
    assert result.trades[0].exit == "end"
    assert result.final_equity == D(10000)


def test_sizing_follows_the_risk_limits():
    rows = flat(4)
    limits = RiskLimits(max_order_notional=D(1500))
    result = run(rows, Plan(entries={0: Setup(D(90), None, "t")}), limits=limits)
    assert result.trades[0].quantity == 15
    assert result.sized_by == {"max_order_notional": 1}
    limits = RiskLimits(max_order_notional=D(1000000), max_position_pct=D(10))
    result = run(rows, Plan(entries={0: Setup(None, None, "t")}), limits=limits)
    assert result.trades[0].quantity == 10  # 10% of $10,000 at $100


def test_limits_that_skip_entries():
    rows = flat(4)
    plan = Plan(entries={0: Setup(None, None, "t")})
    result = run(rows, plan, limits=RiskLimits(require_stop_loss=True))
    assert not result.trades and "no stop-loss" in result.skipped[0].reason
    result = run(rows, plan, limits=RiskLimits(blocked_symbols=frozenset({"XYZ"})))
    assert not result.trades and result.skipped[0].reason == "a blocked symbol"
    bars = {s: make_bars(s, rows) for s in ("AAA", "BBB")}
    result = simulate(
        bars,
        {s: plan for s in bars},
        start=DAY0,
        end=day(4).date(),
        limits=RiskLimits(max_open_positions=1),
        equity=D(10000),
    )
    assert [t.symbol for t in result.trades] == ["AAA"]
    assert result.skipped[0].reason == "max_open_positions reached"


def test_costs_and_metrics():
    rows = [(100, 101, 99, 100), (100, 101, 99, 100), (110, 111, 109, 110), (120, 121, 119, 120)]
    costs = Costs(slippage_bps=D(10), fee=D(1))
    result = run(rows, Plan(entries={0: Setup(None, None, "t")}, exits={2}), costs=costs)
    (trade,) = result.trades
    assert trade.entry_price == D("100.10") and trade.exit_price == D("119.88")
    assert result.fees == 2
    assert result.return_pct > 0 and result.max_drawdown_pct <= 0
    assert result.benchmark_pct == 20


# -- strategies ------------------------------------------------------------------------------


def walk(symbol, days=900, seed=None):
    rnd = random.Random(seed or symbol)
    rows, p = [], 100.0
    for _ in range(days):
        o = p
        p = p * math.exp(rnd.gauss(0.0004, 0.02))
        rows.append(
            (round(o, 2), round(max(o, p) * 1.005, 2), round(min(o, p) * 0.995, 2), round(p, 2))
        )
    return make_bars(symbol, rows)


@pytest.mark.parametrize("name", ["sma-cross", "breakout", "rsi-dip"])
def test_strategies_only_buy_with_a_stop_under_the_price(name):
    bars = walk("AAA")
    plan = make_strategy(name).plan(bars)
    assert plan.entries or name == "rsi-dip"
    for i, setup in plan.entries.items():
        assert setup.stop is not None and setup.stop < bars[i].close
        assert setup.target is None or setup.target > bars[i].close


def test_strategy_settings_are_checked():
    assert make_strategy("sma-cross", {"fast": "10", "slow": 30}).values["fast"] == 10
    with pytest.raises(StrategyError, match="shorter"):
        make_strategy("sma-cross", {"fast": 50, "slow": 20})
    with pytest.raises(StrategyError, match="no setting"):
        make_strategy("breakout", {"speed": 1})
    with pytest.raises(StrategyError, match="whole number"):
        make_strategy("breakout", {"lookback": 2.5})
    with pytest.raises(StrategyError, match="no strategy"):
        make_strategy("moon")
    assert parse_params(["fast=10, slow=30", "stop-atr=1"]) == {
        "fast": "10",
        "slow": "30",
        "stop_atr": "1",
    }
    with pytest.raises(StrategyError):
        parse_params(["fast"])


def test_signal_replay_acts_from_the_next_session():
    bars = make_bars("AAA", flat(10))
    after_open = datetime(2024, 1, 3, 15, 0, tzinfo=UTC)  # 10:00 in New York
    before_open = datetime(2024, 1, 5, 12, 0, tzinfo=UTC)  # 07:00 in New York
    signals = [
        manual_signal("a", "AAA", Side.BUY, after_open, stop=D(95)),
        manual_signal("b", "AAA", Side.SELL, before_open),
    ]
    replay = SignalReplay(signals)
    plan = replay.plan_for("AAA", bars)
    # the engine acts on a plan's entry the bar after its key
    assert list(plan.entries) == [2] and bars[3].ts.date() == date(2024, 1, 4)
    assert plan.exits == {3} and bars[4].ts.date() == date(2024, 1, 5)


def test_signal_replay_reports_unusable_calls():
    bars = make_bars("AAA", flat(5))
    when = day(1)
    replay = SignalReplay(
        [
            manual_signal("x", "AAA", Side.BUY, when, entry=D(100), stop=D(101)),
            manual_signal("y", "AAA", Side.BUY, day(30)),
        ]
    )
    replay.plan_for("AAA", bars)
    assert [why for _, why in replay.unusable] == [
        "stop is not under the entry",
        "no price data after it arrived",
    ]


class Data:
    def __init__(self, series):
        self.series = series

    def quote(self, instrument):
        raise NotImplementedError

    def bars(self, instrument, timeframe, start, end):
        if instrument.symbol not in self.series:
            raise KeyError(instrument.symbol)
        return [b for b in self.series[instrument.symbol] if start <= b.ts <= end]


def test_run_backtest_end_to_end():
    data = Data({"AAA": walk("AAA"), "BBB": walk("BBB")})
    result = run_backtest(
        data,
        "breakout",
        ["aaa", "BBB", "ZZZ"],
        start=day(200).date(),
        end=day(899).date(),
        limits=RiskLimits(),
    )
    assert result.symbols == ("AAA", "BBB")
    assert any("ZZZ" in n for n in result.notes)
    assert result.trades and all(t.account_ref == "backtest" for t in result.trades)
    out = result_json(result)
    assert out["summary"]["trades"] == len(result.trades)
    assert out["equity_curve"][0][0] == result.start.isoformat()
    assert "max_order_notional" in out["sized_by"]
    with pytest.raises(BacktestError, match="end date"):
        run_backtest(data, "breakout", ["AAA"], start=DAY0, end=DAY0, limits=RiskLimits())
    with pytest.raises(BacktestError, match="no price history"):
        run_backtest(data, "breakout", ["ZZZ"], start=DAY0, end=day(9).date(), limits=LOOSE)
    with pytest.raises(BacktestError, match="ticker"):
        run_backtest(data, "breakout", ["A B;"], start=DAY0, end=day(9).date(), limits=LOOSE)


def test_signals_from_the_journal_and_a_csv(tmp_path):
    journal = Journal()
    queue = SignalQueue(journal)
    sig = manual_signal("1", "AAA", Side.BUY, day(3), stop=D(90), source="telegram-user:me:Club")
    queue.submit(sig)
    queue.submit(manual_signal("2", "BBB", Side.BUY, day(3), source="tradingview:x"))
    assert [s.signal_id for s in journal_signals(journal, "TELEGRAM")] == ["1"]
    assert len(journal_signals(journal)) == 2
    path = tmp_path / "calls.csv"
    path.write_text(
        "date,symbol,side,entry,stop,target\n"
        "2024-01-03,aaa,buy,,95,120\n"
        "2024-01-04T10:30,AAA,sell,,,\n"
    )
    calls = load_signals_csv(path)
    assert calls[0].instrument.symbol == "AAA" and calls[0].targets == (D(120),)
    assert calls[1].side is Side.SELL
    path.write_text("date,symbol,side\nyesterday,AAA,buy\n")
    with pytest.raises(BacktestError, match="line 2"):
        load_signals_csv(path)
    data = Data({"AAA": make_bars("AAA", flat(20))})
    result = run_backtest(
        data,
        "signals",
        [],
        start=DAY0,
        end=day(19).date(),
        limits=LOOSE,
        signals=[sig],
        equity=D(10000),
    )
    assert [t.symbol for t in result.trades] == ["AAA"]


def test_store_keeps_runs(tmp_path):
    store = BacktestStore(tmp_path / "bt", keep=2)
    result = run(flat(5), Plan(entries={0: Setup(None, None, "t")}))
    ids = [store.save(result) for _ in range(3)]
    assert len(store.list()) == 2
    assert store.load(ids[-1]).data["trade_count"] == 1
    assert store.load("../etc") is None


def test_the_agent_tool():
    data = Data({"AAA": walk("AAA")})
    journal = Journal()
    (tool,) = backtest_tools(data, RiskLimits(), journal, clock=lambda: day(899))
    out = tool("sma-cross", "AAA", start="2024-06-01", settings="fast=10,slow=30")
    assert out["settings"].startswith("fast=10, slow=30")
    assert "equity_curve" not in out
    with pytest.raises(ValueError, match="strategies"):
        tool("moon", "AAA")
    with pytest.raises(ValueError, match="no buy or sell calls"):
        tool("signals")


def test_the_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path))
    folder = tmp_path / "csv"
    folder.mkdir()
    lines = ["date,open,high,low,close,volume"]
    for b in walk("AAA", days=700):
        lines.append(f"{b.ts.date()},{b.open},{b.high},{b.low},{b.close},1000")
    (folder / "AAA.csv").write_text("\n".join(lines))
    args = ["backtest", "breakout", "AAA", "--data", "csv", "--data-dir", str(folder)]
    args += ["--start", "2024-06-01", "--end", "2025-11-30", "--risk", "", "--save"]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "breakout on AAA, 2024-06-01 to 2025-11-30" in out and "saved as" in out
    assert len(BacktestStore(tmp_path / "backtests").list()) == 1
    assert cli.main(["backtest", "list"]) == 0
    assert "rsi-dip" in capsys.readouterr().out
    assert cli.main([*args[:7], "--set", "lookback=0", "--risk", ""]) == 1
    assert "lookback" in capsys.readouterr().err


# -- the web page ----------------------------------------------------------------------------

HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


def web_app(tmp_path, backtest):
    return WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: None,
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        backtest=backtest,
        backtests=BacktestStore(tmp_path / "bt"),
        playbooks=["swing"],
        key="k3y",
        port=8700,
    )


def test_backtest_page(tmp_path):
    asked = []
    store = BacktestStore(tmp_path / "bt")

    def backtest(req: BacktestRequest) -> str:
        asked.append(req)
        if req.symbols == ["FAIL"]:
            raise BacktestError("fast must be shorter than slow")
        return store.save(run(flat(5), Plan(entries={0: Setup(D(90), None, "t")})))

    web = web_app(tmp_path, backtest)
    page = web.handle("GET", "/backtest?s=NVDA", HOST)
    assert page.status == 200 and 'value="NVDA"' in page.body and "rsi-dip" in page.body
    body = "strategy=breakout&symbols=aapl+msft&start=2023-01-01&settings=lookback%3D30"
    body += "&playbook=swing&equity=50000"
    resp = web.handle("POST", "/backtest/run", HOST, body.encode())
    assert resp.status == 303
    location = dict(resp.headers)["Location"]
    assert location.startswith("/backtest?run=")
    (req,) = asked
    assert req.symbols == ["AAPL", "MSFT"] and req.start == date(2023, 1, 1)
    assert req.equity == 50000 and req.playbook == "swing" and req.settings == "lookback=30"
    page = web.handle("GET", location, HOST)
    assert "Max drawdown" in page.body and "<svg" in page.body and "Latest trades" in page.body
    assert "Saved runs" in page.body
    resp = web.handle("POST", "/backtest/run", HOST, b"strategy=breakout&symbols=FAIL")
    assert "shorter" in dict(resp.headers)["Location"].replace("%20", " ")
    for bad in (
        b"strategy=moon&symbols=AAA",
        b"strategy=breakout&symbols=",
        b"strategy=breakout&symbols=AAA&start=soon",
        b"strategy=breakout&symbols=AAA&playbook=evil",
    ):
        resp = web.handle("POST", "/backtest/run", HOST, bad)
        assert resp.status == 303 and "run=" not in dict(resp.headers)["Location"]
    assert len(asked) == 2
    resp = web.handle("POST", "/backtest/run", {**HOST, "origin": "http://evil.example"}, b"")
    assert resp.status == 403


def test_signals_backtest_from_the_page_reads_the_journal(tmp_path):
    asked = []
    web = web_app(tmp_path, lambda req: asked.append(req) or "0" * 12)
    SignalQueue(web.journal).submit(manual_signal("1", "AAA", Side.BUY, day(1), source="discord:x"))
    web.handle("POST", "/backtest/run", HOST, b"strategy=signals&source=discord")
    assert [s.signal_id for s in asked[0].signals] == ["1"]


def test_signal_replay_skips_crypto_and_option_calls_and_reads_lowercase_symbols():
    data = Data({"AAA": make_bars("AAA", flat(20))})
    signals = [
        manual_signal("1", "AAA", Side.BUY, day(3), stop=D(90)),
        manual_signal("2", "BTC/USD", Side.BUY, day(3)),
        manual_signal("3", "AAPL261120C00190000", Side.BUY, day(3)),
    ]
    kw = dict(start=DAY0, end=day(19).date(), limits=LOOSE, signals=signals, equity=D(10000))
    result = run_backtest(data, "signals", [], **kw)
    assert [t.symbol for t in result.trades] == ["AAA"]
    assert any("BTC/USD" in n and "AAPL261120C00190000" in n for n in result.notes)
    result = run_backtest(data, "signals", ["aaa"], **kw)
    assert [t.symbol for t in result.trades] == ["AAA"]


def test_a_limit_filled_below_the_open_takes_the_target_only_if_the_close_reaches_it():
    # the high came before the price fell to the limit, so the target wasn't reached after it
    rows = [(100, 101, 99, 100), (100, 106, 96, 98), (98, 99, 97, 98)]
    plan = Plan(entries={0: Setup(D(90), D(105), "t", limit=D(97), valid=2)})
    (trade,) = run(rows, plan).trades
    assert trade.entry_price == D(97) and trade.exit == "end"
    rows[1] = (100, 106, 96, 105.5)  # closing above the target, it was reached after the fill
    (trade,) = run(rows, plan).trades
    assert (trade.exit_price, trade.exit) == (D(105), "target")


def test_trade_pnl_counts_the_fees():
    rows = [(100, 101, 99, 100), (100, 101, 99, 100), (110, 111, 109, 110)]
    costs = Costs(slippage_bps=D(0), fee=D(5))
    result = run(rows, Plan(entries={0: Setup(None, None, "t")}, exits={1}), costs=costs)
    (trade,) = result.trades
    assert trade.pnl == (D(110) - D(100)) * trade.quantity - D(10)
    assert result.summary.pnl == result.final_equity - result.starting_equity
