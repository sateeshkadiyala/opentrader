"""The Marketplace: listings from the plugin host and catalog, and its pages in the web UI."""

from __future__ import annotations

import pytest

from opentrader import cli
from opentrader.connectors import ConnectorRegistry
from opentrader.desks.loader import load_desks
from opentrader.journal import Journal
from opentrader.playbooks import load_library
from opentrader.plugins import Part, load_host
from opentrader.plugins.market import chips, connect_hint, inside, listings
from opentrader.surfaces.connectors_ui import AccountView
from opentrader.surfaces.market_ui import MarketPanel
from opentrader.surfaces.web import Snapshot, WebApp

HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


def real_host(home, **kw):
    from opentrader.cli.common import connector_registry

    return load_host(
        connectors=connector_registry(),
        library=load_library(home),
        desks=load_desks(home),
        home=home,
        **kw,
    )


def broker(modes, ports=("broker", "market_data"), assets=("equity", "option")):
    detail = {"ports": ports, "modes": modes, "asset_classes": assets, "secrets": ("key",)}
    return Part("connector", "acme", "Acme", "", detail)


# --- the words on a card ----------------------------------------------------------------


def test_inside_says_what_a_connector_does_in_a_few_words():
    assert inside([broker(("live", "paper"))]) == (
        "Broker, market data · stocks, options · paper and live"
    )
    assert inside([broker(("live",))]).endswith("live only")
    notifier = Part("connector", "n", "N", "", {"ports": ("notifier", "signals")})
    assert inside([notifier]) == "Signals, notifications"


def test_inside_counts_a_bundles_parts():
    parts = [Part("skill", "a", "a"), Part("skill", "b", "b"), Part("playbook", "p", "p")]
    assert inside(parts) == "2 skills · 1 playbook"
    assert inside([]) == "Nothing yet"


def test_real_money_gets_the_red_chip_first():
    assert chips([broker(("live", "paper"))])[0] == ("can trade real money", "bad")
    assert chips([broker(("live",))])[0] == ("real money only", "bad")
    assert all(tone != "bad" for _, tone in chips([broker(("paper",))]))
    assert len(chips([broker(("live", "paper"))])) <= 3


def test_connect_hints():
    assert connect_hint(broker(("live", "paper"))) == "opentrader connect acme:paper"
    assert connect_hint(broker(("live",))) == "opentrader connect acme:live"
    keyless = Part("connector", "csv", "CSV", "", {"ports": ("market_data",)})
    assert connect_hint(keyless) is None


# --- listings over the host -----------------------------------------------------------------


def test_listings_mark_what_this_desk_uses(tmp_path):
    found = {
        i.id: i for i in listings(real_host(tmp_path), ["alpaca:paper", "yfinance", "bad ref:"])
    }
    assert found["alpaca"].state == "in use" and found["yfinance"].state == "in use"
    assert found["ibkr"].state == "installed"
    assert found["alpaca"].official and found["alpaca"].section == "brokers"
    assert found["telegram"].section == "signals"  # one card, in its first category


def test_an_official_plugin_that_isnt_installed_is_listed_with_how_to_install(tmp_path):
    home = tmp_path / "home"
    host = load_host(
        connectors=ConnectorRegistry(),
        library=load_library(home),
        desks=load_desks(home),
        packages=[],
    )
    item = {i.id: i for i in listings(host)}["schwab"]
    assert item.state == "not installed" and item.plugin is None
    assert item.install == "pip install opentrader-schwab"
    assert item.chips[0] == ("real money only", "bad")
    assert {p.key for p in item.permissions} >= {"code", "live", "orders"}


@pytest.mark.parametrize(
    "query, hit, miss",
    [
        ("telegram", "telegram", "alpaca"),
        ("real", "alpaca", "telegram"),
        ("swing", "starter", "slack"),
    ],
)
def test_search_matches_words_on_the_card_and_its_parts(tmp_path, query, hit, miss):
    found = {i.id: i for i in listings(real_host(tmp_path))}
    assert found[hit].matches(query) and not found[miss].matches(query)


# --- the pages --------------------------------------------------------------------------------


class Accounts:
    def views(self):
        return [AccountView("alpaca:paper", "Alpaca", "Not connected", True, False)]

    def url_for(self, state):
        return None


def web(tmp_path, monkeypatch, market=True, accounts=None):
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path))
    panel = MarketPanel(lambda: real_host(tmp_path), lambda: ["alpaca:paper"]) if market else None
    return WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda *a, **k: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        market=panel,
        connectors=accounts,
    )


def page(app, path):
    r = app.handle("GET", path, HOST)
    assert r.status == 200
    return r.body if isinstance(r.body, str) else r.body.decode()


def test_the_marketplace_lists_plugins_by_section(tmp_path, monkeypatch):
    html = page(web(tmp_path, monkeypatch), "/marketplace")
    assert (
        '<a href="/marketplace" class="here"' in html or 'href="/marketplace" class="here"' in html
    )
    assert "On this desk" in html and ">Brokers</h2>" in html
    assert html.index("Alpaca") < html.index(">Brokers</h2>")  # in use comes first
    assert html.count('href="/marketplace/plugin?id=telegram"') == 1
    assert "can trade real money" in html and "✔ Official" in html
    assert "Nothing here can loosen your risk limits" in html


def test_chips_and_search_filter_the_cards(tmp_path, monkeypatch):
    app = web(tmp_path, monkeypatch)
    brokers = page(app, "/marketplace?c=brokers")
    assert 'id=alpaca"' in brokers and 'id=slack"' not in brokers
    assert 'class="chip on" aria-current="page" href="/marketplace?c=brokers"' in brokers
    found = page(app, "/marketplace?q=slack")
    assert 'id=slack"' in found and 'id=alpaca"' not in found
    none = page(app, "/marketplace?q=zzzz")
    assert "Nothing matches that" in none
    odd = page(app, "/marketplace?c=<script>")  # an unknown category is All
    assert "<script>" not in odd and 'id=alpaca"' in odd


def test_a_plugin_page_says_what_it_can_do_and_how_to_set_it_up(tmp_path, monkeypatch):
    html = page(web(tmp_path, monkeypatch, accounts=Accounts()), "/marketplace/plugin?id=alpaca")
    assert "<title>Alpaca · opentrader</title>" in html
    assert 'class="live">Can trade real money' in html
    assert "<code>opentrader live enable</code>" in html
    assert "No plugin can change them" in html
    assert "<code>opentrader connect alpaca:paper</code>" in html
    assert "Connect with Alpaca" in html  # this desk's account, signed in from here
    assert "The opentrader-alpaca package" in html and "https://docs.alpaca.markets/" in html
    assert 'href="/marketplace" class="here"' in html  # the nav still says Marketplace


def test_a_bundle_page_points_at_where_its_parts_are_used(tmp_path, monkeypatch):
    html = page(web(tmp_path, monkeypatch), "/marketplace/plugin?id=starter")
    assert "Playbook swing" in html and "Desk swing-desk" in html
    assert "Tightens your risk limits" in html and "--playbook NAME" in html


def test_your_override_shows_on_your_plugin(tmp_path, monkeypatch):
    folder = tmp_path / "playbooks" / "swing"
    folder.mkdir(parents=True)
    (folder / "PLAYBOOK.md").write_text("---\nname: swing\ndescription: mine\n---\nHi.\n")
    html = page(web(tmp_path, monkeypatch), "/marketplace/plugin?id=yours")
    assert "replaces the one from starter" in html


def test_an_unknown_plugin_and_a_ui_without_the_marketplace(tmp_path, monkeypatch):
    assert "no plugin by that name" in page(web(tmp_path, monkeypatch), "/marketplace/plugin?id=x")
    off = web(tmp_path, monkeypatch, market=False)
    assert "off in this UI" in page(off, "/marketplace")
    assert "off in this UI" in page(off, "/marketplace/plugin?id=alpaca")


def test_the_connectors_page_points_at_the_marketplace(tmp_path, monkeypatch):
    html = page(web(tmp_path, monkeypatch, accounts=Accounts()), "/settings/connectors")
    assert 'is in the <a href="/marketplace">Marketplace</a>' in html
    assert "Connect with Alpaca" in html
