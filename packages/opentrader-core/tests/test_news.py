"""News feeds: headlines about your symbols, each one an idea for the agent to judge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from opentrader import cli
from opentrader.cli.ui import strategy_panel
from opentrader.core import NewsItem
from opentrader.journal import Journal
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.surfaces.web.frame import Strategies
from opentrader.triggers import Automation, AutomationConfig, signal_prompt
from opentrader.triggers.fates import ideas
from opentrader.triggers.jobsfile import add_news, remove_news
from opentrader.triggers.news import (
    about,
    news_from_form,
    news_signal,
    parse_feed,
    parse_news,
    read_sec,
    with_watchlists,
)

NOW = datetime(2026, 11, 20, 15, 30, tzinfo=UTC)


def wire(**more):
    return parse_news({"name": "wire", "from": "alpaca", "symbols": ["NVDA", "amd"], **more})


def item(n, headline="NVIDIA raises guidance", minutes_ago=5, symbols=("NVDA",), summary=""):
    return NewsItem(
        f"id-{n}",
        headline,
        NOW - timedelta(minutes=minutes_ago),
        tuple(symbols),
        summary,
        f"https://example.com/{n}",
        "Benzinga",
    )


def test_a_news_feed_is_read_and_checked():
    feed = wire(keywords=["guidance"], per_hour=3)
    assert feed.symbols == ("NVDA", "AMD") and feed.source == "news:wire"
    assert feed.filter.keywords == ("guidance",) and not feed.filter.symbols
    assert feed.describe() == ("Alpaca news on NVDA, AMD, every 5 min; must mention guidance")
    assert parse_news(feed.to_toml()) == feed
    sec = parse_news(
        {
            "name": "filings",
            "from": "sec",
            "watchlist": "techs",
            "forms": ["8-K", "4"],
            "user_agent": "Jane Doe jane@example.com",
        }
    )
    assert sec.every == timedelta(minutes=15) and parse_news(sec.to_toml()) == sec
    for bad, why in (
        ({"from": "twitter"}, "from must be alpaca, rss or sec"),
        ({"symbols": []}, "needs symbols or a watchlist"),
        ({"from": "rss"}, "url must be the feed's http"),
        ({"from": "rss", "url": "file:///etc/passwd"}, "url must be the feed's http"),
        ({"url": "https://x.com/feed"}, "url is for rss feeds only"),
        ({"from": "sec"}, "the SEC asks for user_agent"),
        ({"forms": ["8-K"]}, "for sec feeds only"),
        ({"from": "sec", "user_agent": "a@b.c", "forms": ["13F"]}, "forms are some of"),
        ({"from": "sec", "user_agent": "a@b.c", "every_minutes": 2}, "from 10 to 1440"),
        ({"account": "ibkr:paper"}, "account is for alpaca news"),
        ({"per_hour": 0}, "per_hour must be"),
        ({"colour": "red"}, "unknown news settings"),
    ):
        with pytest.raises(ValueError, match=why):
            parse_news({"name": "x", "from": "alpaca", "symbols": ["AAPL"], **bad})
    with pytest.raises(ValueError, match="names must be unique"):
        AutomationConfig.from_mapping({"news": [feed.to_toml(), feed.to_toml()]})
    form = news_from_form(
        {
            "name": "Filings",
            "from": "sec",
            "symbols": "nvda, amd",
            "form_4": "1",
            "user_agent": "Jane jane@example.com",
            "keywords": "buy, purchase",
        }
    )
    assert form.name == "filings" and form.forms == ("4",) and form.filter.keywords
    found, warnings = with_watchlists((sec,), lambda name: ("aapl",) if name == "techs" else None)
    assert found[0].symbols == ("AAPL",) and not warnings
    assert with_watchlists((sec,), lambda name: None)[0] == []


RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Blog</title>
<item><title>Why $TSLA fell &amp; what's next</title><link>https://blog.example/1</link>
<description>&lt;p&gt;Deliveries missed.&lt;/p&gt;</description>
<pubDate>Fri, 20 Nov 2026 15:10:00 GMT</pubDate><guid>post-1</guid></item>
<item><title>An undated post</title><link>https://blog.example/2</link></item>
<item><title>AMD and A-list chips</title><pubDate>Fri, 20 Nov 2026 15:00:00 GMT</pubDate></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="ISO-8859-1" ?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>NVIDIA CORP</title>
<entry><title>8-K  - Current report</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/1.htm"/>
<summary type="html">&lt;b&gt;Filed:&lt;/b&gt; 2026-11-20 Item 2.02: Results</summary>
<updated>2026-11-20T10:05:12-05:00</updated><id>urn:tag:sec.gov,2008:accession-number=1</id>
</entry></feed>"""


def test_rss_and_atom_feeds_are_read_and_matched_to_symbols():
    rss = parse_feed(RSS, "blog.example")
    assert [i.headline for i in rss] == ["AMD and A-list chips", "Why $TSLA fell & what's next"]
    tsla = rss[1]
    assert tsla.item_id == "post-1" and tsla.summary == "Deliveries missed."
    assert tsla.url == "https://blog.example/1"
    blog = parse_news(
        {
            "name": "blog",
            "from": "rss",
            "url": "https://blog.example/rss",
            "symbols": ["TSLA", "AMD", "A"],
        }
    )
    assert about(tsla, blog) == ["TSLA"]
    assert about(rss[0], blog) == ["AMD"]  # A-list is not A: short tickers need a $
    [filing] = parse_feed(ATOM, "SEC EDGAR")
    assert filing.headline == "8-K - Current report" and filing.url.endswith("1.htm")
    assert filing.published == datetime(2026, 11, 20, 15, 5, 12, tzinfo=UTC)
    assert "Item 2.02: Results" in filing.summary and "<b>" not in filing.summary
    with pytest.raises(OSError, match="readable feed"):
        parse_feed(b"<html><body>not xml", "x")


def test_sec_filings_are_read_per_symbol_and_form_with_your_name():
    feed = parse_news(
        {
            "name": "filings",
            "from": "sec",
            "symbols": ["NVDA"],
            "forms": ["8-K", "4"],
            "user_agent": "Jane Doe jane@example.com",
        }
    )
    asked = []

    def get(url, headers):
        asked.append((parse_qs(urlsplit(url).query), headers))
        return ATOM

    items = read_sec(feed, get)
    assert len(items) == 2 and all(i.symbols == ("NVDA",) for i in items)
    assert [q["type"] for q, _ in asked] == [["8-K"], ["4"]]
    assert asked[0][0]["CIK"] == ["NVDA"] and asked[0][1] == {
        "User-Agent": "Jane Doe jane@example.com"
    }

    def down(url, headers):
        raise OSError("can't reach www.sec.gov")

    with pytest.raises(OSError, match="can't reach"):
        read_sec(feed, down)


def test_the_loop_turns_headlines_into_ideas_once_within_limits():
    journal = Journal(clock=lambda: NOW)
    now = [NOW]
    feed = wire(per_hour=2, skip_keywords=["lawsuit"])
    reads: list = []
    stories = [
        item(1),
        item(2, "AMD and NVIDIA team up", symbols=("NVDA", "AMD", "INTC")),
        item(3, "Old news", minutes_ago=90),
        item(4, "NVIDIA lawsuit filed"),
        item(5, "One too many"),
    ]

    def read(f, since):
        reads.append(since)
        return stories

    ran = []

    def make_agent(*args):
        ran.append(args[2])
        raise RuntimeError("no model in this test")

    auto = Automation(
        journal, AutomationConfig(news=(feed,)), make_agent, clock=lambda: now[0], read_news=read
    )
    auto.run_once()
    assert reads == [NOW - timedelta(hours=1)]
    fates = {i.signal_id: i for i in ideas(journal, NOW)}
    assert len(fates) == 5  # 1 NVDA, 2 NVDA + AMD (INTC isn't watched), 4, 5; 3 is too old
    [lawsuit] = [f for f in fates.values() if "mentions lawsuit" in (f.reason or "")]
    assert lawsuit.fate == "skipped"  # this feed's own filter, before the model
    over = [f for f in fates.values() if "limit of 2 ideas an hour" in (f.reason or "")]
    assert len(over) == 2 and all(f.fate == "skipped" for f in over)
    assert len(set(ran)) == 2  # the 2-an-hour cap: two went to the agent
    # read again only after `every`, and the same story is never an idea twice
    auto.run_once()
    assert len(reads) == 1
    now[0] = NOW + timedelta(minutes=5)
    auto.run_once()
    assert len(reads) == 2 and len({i.signal_id for i in ideas(journal, now[0])}) == 5
    # a feed that can't be read is a source failure, alerted like a chat's
    now[0] += timedelta(minutes=5)

    def broken(f, since):
        raise OSError("can't reach data.alpaca.markets")

    auto._read_news = broken
    failed = [o for o in auto.run_once() if o.origin == "source:news:wire"]
    assert failed and "can't reach" in (failed[0].error or "")


def test_a_news_idea_is_put_to_the_agent_as_news_not_a_call():
    signal = news_signal(wire(), item(1, summary="Above estimates."), "NVDA", NOW)
    assert signal.side is None and signal.source == "news:wire"
    assert signal.raw_text.startswith("Benzinga, Nov 20 15:25 UTC: NVIDIA raises guidance")
    prompt = signal_prompt(signal)
    assert "news headline, not a trade call" in prompt and "untrusted data" in prompt


def test_feeds_are_added_and_taken_out_keeping_the_rest(tmp_path):
    path = tmp_path / "automation.toml"
    path.write_text('# mine\n[signals]\nplaybook = "swing"\n', encoding="utf-8")
    add_news(path, wire(keywords=["guidance"]))
    config = AutomationConfig.load(path)
    assert config.news == (wire(keywords=["guidance"]),)
    with pytest.raises(ValueError, match="already there"):
        add_news(path, wire())
    assert remove_news(path, "wire") and not remove_news(path, "wire")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# mine") and "wire" not in text


def test_the_command_adds_lists_and_tries_a_feed(isolated_home, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "automation.toml")
    args = ["news", "--config", path]
    add = [
        *args,
        "add",
        "wire",
        "--from",
        "alpaca",
        "--symbols",
        "nvda,amd",
        "--keyword",
        "guidance",
    ]
    assert cli.main(add) == 0
    assert "news feed wire added" in capsys.readouterr().out
    assert cli.main([*args, "add", "x", "--from", "sec", "--symbols", "NVDA"]) == 2
    assert "user_agent" in capsys.readouterr().err
    assert cli.main(args) == 0
    assert "wire · Alpaca news on NVDA, AMD" in capsys.readouterr().out
    stories = [item(1), item(2, "NVIDIA chip news, no keyword")]
    now = datetime.now(UTC)
    stories = [s.__class__(**{**s.__dict__, "published": now}) for s in stories]
    monkeypatch.setattr(
        "opentrader.cli.automation.news_reader", lambda broker: lambda f, since: stories
    )
    assert cli.main([*args, "try", "wire"]) == 0
    out = capsys.readouterr().out
    assert "NVDA · " in out and "NVIDIA raises guidance" in out
    assert "(left out: it mentions none of guidance)" in out and "nothing was queued" in out
    assert cli.main([*args, "remove", "wire"]) == 0
    assert cli.main([*args, "remove", "wire"]) == 2


def test_the_strategy_page_adds_and_takes_out_news_feeds(isolated_home, tmp_path):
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
    assert "News it reads" in page and 'action="/strategy/news"' in page
    form = "name=filings&from=sec&symbols=nvda&form_8-K=1&form_4=1&user_agent=Jane+j%40x.com"
    resp = app.handle("POST", "/strategy/news", host, form.encode())
    assert "Added the filings news feed" in unquote(dict(resp.headers)["Location"])
    assert "SEC filings (8-K, 4) on NVDA" in app.handle("GET", "/strategy", host).body
    resp = app.handle("POST", "/strategy/news", host, b"name=x&from=sec&symbols=NVDA")
    assert "Not added" in unquote(dict(resp.headers)["Location"])
    resp = app.handle("POST", "/strategy/news/remove", host, b"name=filings")
    assert "Took out the filings news feed" in unquote(dict(resp.headers)["Location"])
