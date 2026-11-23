"""Scans: a backtest rule run on your symbols after the close, each hit an idea for the agent."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import unquote

import pytest

from opentrader import cli
from opentrader.cli.ui import strategy_panel
from opentrader.core import Bar, Instrument, Side, Timeframe
from opentrader.journal import Journal
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.surfaces.web.frame import Strategies
from opentrader.triggers import Automation, AutomationConfig
from opentrader.triggers.alerts import Outbox
from opentrader.triggers.fates import ideas
from opentrader.triggers.filters import parse_filter
from opentrader.triggers.jobsfile import add_scan, remove_scan
from opentrader.triggers.scans import parse_scan, run_scan, scan_from_form, with_watchlists

D = Decimal
NOW = datetime(2026, 11, 20, 21, 20, tzinfo=UTC)  # a Friday, 16:20 in New York
TODAY = NOW.date()


def days(n, last=TODAY):
    """`n` weekdays ending on `last`, oldest first."""
    out, day = [], last
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day -= timedelta(days=1)
    return out[::-1]


def series(symbol, last_close="100", n=30, last=TODAY):
    """Flat at 100 (high 101, low 99), then the last day closes at `last_close`."""
    out = []
    for i, day in enumerate(days(n, last)):
        close = D(last_close) if i == n - 1 else D(100)
        high = max(close, D(101)) + (1 if i == n - 1 and close > 101 else 0)
        out.append(
            Bar(
                Instrument(symbol),
                Timeframe.D1,
                datetime(day.year, day.month, day.day, tzinfo=UTC),
                D(100),
                high,
                min(close, D(99)),
                close,
                D(1000),
            )
        )
    return out


class Daily:
    def __init__(self, **bars):
        self.bars_by = bars
        self.asked = 0

    def quote(self, instrument):
        raise NotImplementedError

    def bars(self, instrument, timeframe, start, end):
        self.asked += 1
        assert timeframe is Timeframe.D1
        if instrument.symbol not in self.bars_by:
            raise LookupError("unknown symbol")
        return [b for b in self.bars_by[instrument.symbol] if start <= b.ts < end]


def breakouts(**more):
    return parse_scan({"name": "breakouts", "rule": "breakout", "symbols": ["NVDA", "amd"], **more})


def test_a_scan_is_read_and_checked():
    scan = breakouts(settings={"lookback": 20}, at="16:30")
    assert scan.symbols == ("NVDA", "AMD") and scan.source == "scan:breakouts"
    assert scan.describe() == "breakout (lookback=20) on NVDA, AMD, 16:30 New York, market days"
    assert parse_scan(scan.to_toml()) == scan
    for bad, why in (
        ({"rule": "magic"}, "rule must be one of sma-cross, breakout, rsi-dip"),
        ({"symbols": []}, "needs symbols or a watchlist"),
        ({"symbols": ["not a ticker"]}, "isn't a stock or ETF symbol"),
        ({"settings": {"colour": 1}}, "has no setting colour"),
        ({"settings": {"lookback": 0}}, "whole number"),
        ({"at": "late"}, "HH:MM"),
        ({"days": "sometimes"}, "days must be"),
        ({"name": "Big Scan"}, "lowercase"),
        ({"sector": "tech"}, "unknown scan settings"),
    ):
        with pytest.raises(ValueError, match=why):
            parse_scan({"name": "x", "rule": "breakout", "symbols": ["AAPL"], **bad})
    with pytest.raises(ValueError, match="scan names must be unique"):
        AutomationConfig.from_mapping({"scans": [scan.to_toml(), scan.to_toml()]})
    form = scan_from_form(
        {"name": "Dips", "rule": "rsi-dip", "symbols": "aapl, msft", "settings": "buy_below=25"}
    )
    assert form.name == "dips" and form.symbols == ("AAPL", "MSFT")
    assert dict(form.settings) == {"buy_below": 25.0}
    # a watchlist's symbols are added when it runs; a missing one skips the scan
    listed = parse_scan({"name": "techs", "rule": "breakout", "watchlist": "techs"})
    found, warnings = with_watchlists(
        (listed, breakouts()), lambda n: ("aapl", "NVDA") if n == "techs" else None
    )
    assert found[0].symbols == ("AAPL", "NVDA") and not warnings
    found, warnings = with_watchlists((listed,), lambda n: None)
    assert found == [] and "needs the techs watchlist" in warnings[0]


def test_a_rule_firing_on_the_last_close_is_a_buy_idea():
    data = Daily(NVDA=series("NVDA", "105"), AMD=series("AMD"))
    result = run_scan(breakouts(), data, NOW)
    assert result.looked == 2 and result.problems == ()
    [signal] = result.signals
    assert signal.instrument.symbol == "NVDA" and signal.side is Side.BUY
    assert signal.entry == D(105) and signal.stop is not None and signal.stop < D(105)
    assert signal.targets and signal.targets[0] > D(105)  # breakout's default target_r is 3
    assert signal.source == "scan:breakouts" and signal.signal_id.endswith("2026-11-20-buy")
    assert "closed above the 20-day high on Nov 20" in signal.raw_text
    # during market hours today's bar is still moving: the scan reads yesterday's close
    assert run_scan(breakouts(), data, NOW - timedelta(hours=6)).signals == ()
    # a symbol the feed can't read is a problem, not a stop
    data = Daily(NVDA=series("NVDA", "105"))
    result = run_scan(breakouts(), data, NOW)
    assert len(result.signals) == 1 and "AMD: no price history" in result.problems[0]
    # old bars, or too few, are said too
    stale = Daily(NVDA=series("NVDA", "105", last=NOW.date() - timedelta(days=10)))
    assert "no recent daily bars" in run_scan(breakouts(), stale, NOW).problems[0]
    short = Daily(NVDA=series("NVDA", "105", n=12), AMD=series("AMD", n=12))
    assert "the rule needs 20" in run_scan(breakouts(), short, NOW).problems[0]


def test_a_rule_saying_sell_is_an_idea_only_for_what_you_hold():
    data = Daily(NVDA=series("NVDA", "90"), AMD=series("AMD", "90"))  # under the 10-day low
    assert run_scan(breakouts(), data, NOW).signals == ()
    [sell] = run_scan(breakouts(), data, NOW, held={"AMD"}).signals
    assert sell.instrument.symbol == "AMD" and sell.side is Side.SELL and sell.entry is None
    assert "rule says sell" in sell.raw_text


def test_the_loop_runs_each_scan_once_at_its_time():
    journal = Journal(clock=lambda: NOW)
    now = [NOW - timedelta(minutes=10)]  # 16:10, before the scan's 16:15
    config = AutomationConfig(
        scans=(breakouts(),), filter=parse_filter({"skip_symbols": ["NVDA"]}, "[filter]")
    )
    ran = []

    def make_agent(*args):
        ran.append(args)
        raise RuntimeError("no model in this test")

    data = Daily(NVDA=series("NVDA", "105"), AMD=series("AMD"))
    auto = Automation(journal, config, make_agent, clock=lambda: now[0], data=lambda: data)
    assert auto.run_once() == [] and data.asked == 0  # not yet: and the feed isn't opened
    now[0] = NOW
    outcome, filtered = auto.run_once()
    assert outcome.origin == "scan:breakouts" and outcome.answer == "1 new idea: buy NVDA"
    assert "left out by your filter" in filtered.answer
    # the idea went where every idea goes: here, your filter left it out before the model
    assert ran == []
    [idea] = [i for i in ideas(journal, NOW) if i.instrument]
    assert idea.fate == "skipped" and "Left out by your filter" in idea.reason
    # once a day, however often the loop passes
    asked = data.asked
    assert auto.run_once() == [] and data.asked == asked
    [run] = journal.events(kind="scan_run")
    assert run.payload["looked"] == 2 and run.payload["error"] is None


def test_a_scan_that_reads_nothing_fails_loudly_and_tries_again():
    journal = Journal(clock=lambda: NOW)
    config = AutomationConfig(scans=(breakouts(),))
    auto = Automation(journal, config, lambda *a: None, clock=lambda: NOW, data=Daily())
    [outcome] = auto.run_once()
    assert outcome.error and "no symbol could be read" in outcome.error
    assert len(auto.run_once()) == 1 and len(auto.run_once()) == 1
    assert auto.run_once() == []  # three tries in its window, then it waits for tomorrow
    no_feed = Automation(Journal(clock=lambda: NOW), config, lambda *a: None, clock=lambda: NOW)
    assert "no market data" in (no_feed.run_once()[0].error or "")
    # a failure alerts once, like a failed job
    outbox = Outbox(journal, None, [], clock=lambda: NOW)  # type: ignore[arg-type]
    alerts = [a for e in journal.events(kind="scan_run") for a in outbox._from_event(e)]
    assert {a.key for a in alerts} == {"scan:breakouts:2026-11-20"}
    assert alerts[0].notification.title == "Scan breakouts failed"


def test_scans_are_added_and_taken_out_keeping_the_rest(tmp_path):
    path = tmp_path / "automation.toml"
    path.write_text('# mine\n[signals]\nplaybook = "swing"\n', encoding="utf-8")
    add_scan(path, breakouts(settings={"lookback": 30}))
    dips = parse_scan({"name": "dips", "rule": "rsi-dip", "watchlist": "techs"})
    add_scan(path, dips)
    config = AutomationConfig.load(path)
    assert [s.name for s in config.scans] == ["breakouts", "dips"]
    assert dict(config.scans[0].settings) == {"lookback": 30.0}
    with pytest.raises(ValueError, match="already there"):
        add_scan(path, dips)
    assert remove_scan(path, "breakouts") and not remove_scan(path, "breakouts")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# mine") and "breakouts" not in text
    assert AutomationConfig.load(path).signal_playbook == "swing"


def test_the_command_adds_lists_and_tries_a_scan(isolated_home, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "automation.toml")
    args = ["scans", "--config", path]
    assert cli.main([*args, "add", "breakouts", "--rule", "breakout", "--symbols", "nvda,amd"]) == 0
    assert "scan breakouts added" in capsys.readouterr().out
    assert cli.main([*args, "add", "bad", "--rule", "breakout"]) == 2
    assert "needs symbols or a watchlist" in capsys.readouterr().err
    assert cli.main(args) == 0
    assert "breakouts · breakout on NVDA, AMD" in capsys.readouterr().out
    data = Daily(NVDA=series("NVDA", "105"), AMD=series("AMD"))
    monkeypatch.setattr("opentrader.cli.results.open_data", lambda *a: data)
    monkeypatch.setattr("opentrader.cli.scans.datetime", _Frozen)
    assert cli.main([*args, "try", "breakouts"]) == 0
    out = capsys.readouterr().out
    assert "Scan breakouts: BUY NVDA, closed above the 20-day high" in out
    assert "nothing was queued" in out
    assert cli.main([*args, "remove", "breakouts"]) == 0
    assert cli.main([*args, "remove", "breakouts"]) == 2


def test_a_scans_test_link_fills_the_backtest_form(tmp_path):
    from opentrader.backtest import BacktestStore

    app = WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: None,
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        backtest=lambda req: "",
        backtests=BacktestStore(tmp_path / "bt"),
        key="k3y",
        port=8700,
    )
    host = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}
    page = app.handle("GET", "/backtest?rule=rsi-dip&symbols=NVDA+amd&settings=period%3D7", host)
    assert '<option value="rsi-dip" selected>' in page.body
    assert 'value="NVDA AMD"' in page.body and 'value="period=7"' in page.body


class _Frozen(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def test_the_strategy_page_adds_and_takes_out_scans(isolated_home, tmp_path):
    app = WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        strategies=Strategies(lambda: "main", lambda: []),
        strategy_pages=strategy_panel(None, False),
    )
    host = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}
    page = app.handle("GET", "/strategy", host).body
    assert "Scans: rules run on your symbols" in page and 'action="/strategy/scan"' in page
    assert '<option value="rsi-dip">' in page
    form = "name=breakouts&rule=breakout&symbols=nvda%2C+amd&at=16%3A15&settings=lookback%3D30"
    resp = app.handle("POST", "/strategy/scan", host, form.encode())
    assert "Added the breakouts scan" in unquote(dict(resp.headers)["Location"])
    page = app.handle("GET", "/strategy", host).body
    assert "breakout (lookback=30) on NVDA, AMD" in page
    assert "/backtest?rule=breakout&amp;symbols=NVDA+AMD&amp;settings=lookback%3D30" in page
    resp = app.handle("POST", "/strategy/scan", host, b"name=x&rule=breakout")
    assert "Not added" in unquote(dict(resp.headers)["Location"])
    resp = app.handle("POST", "/strategy/scan/remove", host, b"name=breakouts")
    assert "Took out the breakouts scan" in unquote(dict(resp.headers)["Location"])
    assert "None yet" in app.handle("GET", "/strategy", host).body
