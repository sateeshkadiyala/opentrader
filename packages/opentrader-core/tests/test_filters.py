"""Your criteria for which ideas a strategy looks at, and TradingView alerts per strategy."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import unquote

import pytest

from opentrader import cli
from opentrader.cli.strategies import make_strategy, strategy_info
from opentrader.cli.ui import strategy_panel
from opentrader.core import ChatMessage, Instrument, Side, Signal
from opentrader.journal import Journal
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.surfaces.web.frame import Strategies
from opentrader.triggers import Alerts, Automation, AutomationConfig, SignalQueue, WebhookServer
from opentrader.triggers.config import Source
from opentrader.triggers.fates import ideas
from opentrader.triggers.filters import SignalFilter, filter_from_form, parse_filter
from opentrader.triggers.jobsfile import set_filter

D = Decimal
NOW = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)


def idea(symbol="NVDA", side=Side.BUY, entry="215", text="", source="discord:main:Calls"):
    return Signal(
        f"s-{symbol}-{text}",
        source,
        Instrument(symbol),
        side,
        NOW,
        D(entry) if entry else None,
        raw_text=text,
    )


def test_a_filter_says_why_it_leaves_an_idea_out():
    f = parse_filter(
        {
            "symbols": ["nvda", "$AMD"],
            "skip_symbols": ["gme"],
            "sides": ["buy"],
            "keywords": ["breakout", "gap up"],
            "skip_keywords": ["lotto"],
            "min_price": 5,
            "max_price": "500",
        },
        "[filter]",
    )
    assert f.why_not(idea(text="NVDA breakout")) is None
    assert f.why_not(idea("TSLA", text="breakout")) == "TSLA isn't one of your symbols"
    assert "you take buys only" in f.why_not(idea(side=Side.SELL, text="breakout"))
    assert f.why_not(idea(text="nice gap up today")) is None  # a phrase
    assert "none of breakout, gap up" in f.why_not(idea(text="breakouts"))  # whole words
    assert f.why_not(idea(text="breakout lotto play")) == "it mentions lotto"
    assert "over $500" in f.why_not(idea(entry="600", text="breakout"))
    assert f.why_not(idea(entry="", text="breakout")) is None  # no price: the agent looks
    assert f.why_not(idea("GME", source="manual")) is None  # yours are never filtered
    assert f.describe()[0] == "only AMD, NVDA" and "price $5 to $500" in f.describe()
    assert parse_filter(f.to_toml(), "again") == f
    for bad, why in (
        ({"sides": ["hold"]}, "buy and sell"),
        ({"symbols": "NVDA"}, "list of words"),
        ({"min_price": "lots"}, "must be a number"),
        ({"min_price": 9, "max_price": 2}, "above max_price"),
        ({"symbols": ["not a ticker"]}, "isn't a symbol"),
    ):
        with pytest.raises(ValueError, match=why):
            parse_filter(bad, "[filter]")
    with pytest.raises(ValueError, match="unknown settings in \\[filter\\]"):
        AutomationConfig.from_mapping({"filter": {"sector": "tech"}})


def test_the_form_reads_commas_and_ticks():
    f = filter_from_form(
        {
            "symbols": "nvda, amd",
            "side_buy": "1",
            "skip_keywords": "lotto,yolo",
            "max_price": "$1,000",
        }
    )
    assert f.symbols == {"NVDA", "AMD"} and f.sides == {Side.BUY}
    assert f.skip_keywords == ("lotto", "yolo") and f.max_price == D(1000)
    both = filter_from_form({"side_buy": "1", "side_sell": "1"})
    assert both.empty
    with pytest.raises(ValueError, match="tick buys, sells or both"):
        filter_from_form({})


class Feed:
    def __init__(self, messages):
        self.messages = messages

    def poll(self):
        out, self.messages = self.messages, []
        return out


def msg(text, mid):
    return ChatMessage("discord:main", "1", mid, text, NOW, "@caller", "Calls", "caller")


def test_the_loop_skips_what_the_filters_leave_out_without_the_model():
    journal = Journal(clock=lambda: NOW)
    source = Source(
        "discord:main",
        frozenset({"1"}),
        filter=parse_filter({"skip_keywords": ["yolo"]}, "source"),
    )
    feed = Feed(
        [msg("BUY NVDA @ 215 yolo", "1"), msg("BUY AMD @ 150", "2"), msg("BUY TSLA @ 250", "3")]
    )
    config = AutomationConfig(filter=parse_filter({"skip_symbols": ["TSLA"]}, "[filter]"))
    ran = []

    def make_agent(*args):
        ran.append(args)
        raise RuntimeError("no model in this test")

    auto = Automation(journal, config, make_agent, feeds=[(source, feed)])
    outcomes = auto.run_once()
    # NVDA: the source's filter, at once; TSLA: the strategy's, before the model; AMD: the model
    assert len(ran) == 1
    tsla = next(o for o in outcomes if o.origin.endswith(":3"))
    assert "left out by your filter" in tsla.answer
    fates = {i.instrument.symbol: i for i in ideas(journal, NOW) if i.instrument}
    assert fates["NVDA"].fate == "skipped" and "mentions yolo" in fates["NVDA"].reason
    assert fates["TSLA"].fate == "skipped" and "Left out by your filter" in fates["TSLA"].reason
    # a filter saved while the loop runs applies to the next idea
    auto.criteria = lambda: SignalFilter()
    SignalQueue(journal).submit(idea("TSLA", text="again"))
    auto.run_once()
    assert any("s-TSLA-again" in args[2] for args in ran)


def test_the_filter_is_written_into_automation_toml_keeping_the_rest(tmp_path):
    path = tmp_path / "automation.toml"
    path.write_text(
        '# mine\n[signals]\nplaybook = "swing"\n\n[[jobs]]\nname = "a"\nat = "10:00"\n'
        'prompt = "look"\n',
        encoding="utf-8",
    )
    first = parse_filter({"symbols": ["NVDA"], "max_price": 7.5}, "f")
    set_filter(path, first)
    assert AutomationConfig.load(path).filter == first
    set_filter(path, parse_filter({"skip_keywords": ["lotto"]}, "f"))
    text = path.read_text(encoding="utf-8")
    assert text.count("[filter]") == 1 and text.count("its strategy page writes this") == 1
    assert text.startswith("# mine") and "NVDA" not in text
    config = AutomationConfig.load(path)
    assert config.signal_playbook == "swing" and [j.name for j in config.jobs] == ["a"]
    set_filter(path, SignalFilter())
    assert "[filter]" not in path.read_text(encoding="utf-8")


def test_an_alert_feeds_the_strategy_it_was_added_in(isolated_home, tmp_path):
    make_strategy("wheel")
    path = tmp_path / "journal.db"
    secret = Alerts(Journal(path, strategy="wheel")).add("puts")
    assert Alerts(Journal(path)).get("puts").strategy == "wheel"
    server = WebhookServer(path, port=0)
    body = {"alert": "puts", "secret": secret, "ticker": "AAPL", "action": "sell", "time": "1"}
    assert server.receive(json.dumps(body).encode()) == (200, "queued")
    journal = Journal(path)
    assert [s.source for s in SignalQueue(journal.view("wheel")).unhandled()] == [
        "tradingview:puts"
    ]
    assert SignalQueue(journal.view("main")).unhandled() == []
    # an archived strategy's alert is refused
    from opentrader.cli.strategies import archive_strategy

    archive_strategy("wheel", str(path))
    status, why = server.receive(json.dumps({**body, "time": "2"}).encode())
    assert status == 410 and "archived" in why
    server.httpd.server_close()


def test_the_strategy_page_saves_the_filter(isolated_home, tmp_path):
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
    assert "Ideas it looks at" in page and "Every idea your sources send" in page
    form = "symbols=nvda%2C+amd&side_buy=1&skip_keywords=lotto&max_price=500"
    resp = app.handle("POST", "/strategy/filter", host, form.encode())
    where = unquote(dict(resp.headers)["Location"])
    assert "Saved: only AMD, NVDA; buys only" in where
    assert strategy_info("main").criteria.max_price == D(500)
    page = app.handle("GET", "/strategy", host).body
    assert 'name="symbols" value="AMD, NVDA"' in page and "Only AMD, NVDA" in page
    resp = app.handle("POST", "/strategy/filter", host, b"min_price=lots&side_buy=1")
    assert "Not saved" in unquote(dict(resp.headers)["Location"])
