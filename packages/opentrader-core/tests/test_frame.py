"""The frame around every page: the strategy switcher, four tabs, the status line, the old
addresses, and switching `opentrader ui` to another strategy."""

from __future__ import annotations

from types import SimpleNamespace

from opentrader import cli
from opentrader.cli.ui import strategy_switcher
from opentrader.core.paths import strategy
from opentrader.journal import Journal
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.surfaces.web.frame import Strategies, StrategyCard

HOST = {"host": "127.0.0.1:8700"}
COOKIE = {"cookie": "opentrader_ui_8700=k3y"}


def app(tmp_path, strategies=None):
    return WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        broker_mode=lambda: "paper",
        strategies=strategies,
        key="k3y",
        port=8700,
    )


def get(web, path):
    return web.handle("GET", path, {**HOST, **COOKIE})


def post(web, path, body):
    return web.handle("POST", path, {**HOST, **COOKIE, "origin": "http://127.0.0.1:8700"}, body)


def test_four_tabs_then_marketplace_and_settings(tmp_path):
    body = get(app(tmp_path), "/activity").body
    nav = body.split("<nav>", 1)[1].split("</nav>", 1)[0]
    names = [n.split("</span>")[0] for n in nav.split("<span>")[1:]]
    assert names == ["Home", "Signals", "Trades", "Results", "Marketplace", "Settings"]
    assert '<a href="/signals" class="here" aria-current="page">' in nav  # the loop is Signals'
    assert '<nav class="subtabs" aria-label="Signals">' in body
    assert '<a href="/activity" class=here aria-current=page>Sources and loop</a>' in body
    assert 'class="subtabs"' not in get(app(tmp_path), "/").body  # Home has one page
    results = get(app(tmp_path), "/backtest").body
    assert '<a href="/results" class="here"' in results and "Test on the past" in results


def test_old_addresses_go_to_the_new_ones(tmp_path):
    web = app(tmp_path)
    for old, new in (
        ("/inbox", "/signals"),  # the inbox is the top of Signals
        ("/journal?ticket=t-1", "/results/log?ticket=t-1"),
        ("/report?days=7", "/results?days=7"),
        ("/report/challenges", "/results/challenges"),
        ("/journal", "/results/log"),
    ):
        resp = get(web, old)
        assert resp.status == 301 and dict(resp.headers)["Location"] == new, old
    assert get(web, "/trades").status == 200 and get(web, "/results").status == 200


def test_the_status_line_is_on_every_page_and_stops_everything(tmp_path):
    web = app(tmp_path)
    for path in ("/", "/signals", "/trades", "/results", "/settings", "/marketplace"):
        body = get(web, path).body
        assert 'class="statusline"' in body and "Stop all trading" in body, path
        assert "Find a symbol" in body and "Market " in body, path
    resp = post(web, "/halt", b"back=/trades")
    assert resp.status == 303 and dict(resp.headers)["Location"].startswith("/trades?msg=")
    body = get(web, "/results").body
    assert 'class="statusline stopped"' in body and "Trading stopped" in body
    assert "Resume trading" in body and "Stop all trading" not in body
    resp = post(web, "/resume", b"back=/results&resume=1")
    assert dict(resp.headers)["Location"].startswith("/results?msg=Trading%20resumed")
    assert not (tmp_path / "HALT").exists()


def cards():
    return [
        StrategyCard("main", "alpaca:paper", waiting=1),
        StrategyCard("swing", "alpaca:paper", waiting=2),
        StrategyCard("long-term", "schwab:live", live=True),
    ]


def test_the_switcher_names_the_strategy_and_lists_the_others(tmp_path):
    picked = []

    def switch(name):
        picked.append(name)
        return None

    web = app(tmp_path, Strategies(lambda: "main", cards, switch))
    body = get(web, "/trades").body
    side = body.split('<aside class="side">', 1)[1].split("<nav>", 1)[0]
    assert "<strong>Main</strong>" in side and "alpaca:paper" in side
    assert '<span class="pill">PAPER</span>' in side
    assert 'value="swing" aria-label="Switch to Swing"' in side
    assert 'aria-label="2 signals waiting"' in side
    assert "Long term" in side and '<span class="pill live">LIVE</span>' in side
    assert f"background:{StrategyCard('x', '', live=True).colour}" in side  # live is red
    assert 'name="back" value="/trades"' in side  # switching keeps the tab
    assert "<strong>Ask</strong>" not in body  # no chat in this app
    resp = post(web, "/strategy/use", b"name=swing&back=/trades")
    assert picked == ["swing"]
    assert dict(resp.headers)["Location"].startswith("/trades?msg=Now%20on%20Swing")


def test_a_switch_that_fails_says_why_and_a_ui_without_one_says_so(tmp_path):
    web = app(tmp_path, Strategies(lambda: "main", cards, lambda name: "it broke"))
    resp = post(web, "/strategy/use", b"name=swing&back=/")
    assert "Still%20on%20Main" in dict(resp.headers)["Location"]
    web = app(tmp_path, Strategies(lambda: "main", cards))
    assert 'value="swing"' not in get(web, "/").body  # nothing to press
    resp = post(web, "/strategy/use", b"name=swing&back=/")
    assert "can%27t%20switch" in dict(resp.headers)["Location"]


def test_the_ui_switches_to_another_strategy_and_keeps_the_tab(
    isolated_home, tmp_path, monkeypatch
):
    assert cli.main(["strategy", "new", "swing"]) == 0
    captured = []
    monkeypatch.setattr(cli, "serve_ui", lambda args, path: captured.append(args) or 0)
    journal = str(tmp_path / "j.db")
    assert cli.main(["ui", "--journal", journal, "--no-signals"]) == 0
    args = captured[-1]
    first = cli.build_ui(args, journal)
    first.key, first.port = "k3y", 8700
    server = SimpleNamespace(app=first)
    switch = strategy_switcher(server, args.raw_argv, journal, None, {})
    first.strategies.switch = switch
    assert 'value="swing"' in get(first, "/signals").body
    resp = post(first, "/strategy/use", b"name=swing&back=/signals")
    assert dict(resp.headers)["Location"].startswith("/signals?msg=Now%20on%20Swing")
    now = server.app
    assert now is not first and strategy() == "swing"
    assert now.automation_path == str(isolated_home / "strategies" / "swing" / "automation.toml")
    assert now.journal.strategy == "swing" and now.key == "k3y"
    assert "<strong>Swing</strong>" in get(now, "/signals").body
    assert (isolated_home / "strategies" / "current").read_text().strip() == "swing"
    assert switch("nope") == "there is no strategy 'nope'" and server.app is now
    (isolated_home / "desk.toml").write_text("not toml [")
    assert "desk.toml is not valid TOML" in switch("main") and server.app is now  # stayed
    assert strategy() == "swing"


def test_the_switcher_mark_does_not_restyle_the_home_tiles():
    import re

    from opentrader.surfaces.web.assets import _CSS

    # The Home money tiles own `.tile`; only one bare `.tile {` rule may exist,
    # or another widget's square leaks into them (dark Home looked broken).
    assert len(re.findall(r"(?m)^\.tile \{", _CSS)) == 1
    assert ".switcher .mark {" in _CSS
