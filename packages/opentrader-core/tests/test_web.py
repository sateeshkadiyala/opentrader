import http.cookiejar
import urllib.request
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import Account, Instrument, OrderIntent, Position, Quote, Side
from opentrader.governance import OrderGate
from opentrader.journal import Journal
from opentrader.surfaces.web import Snapshot, WebApp, WebServer
from opentrader.triggers import Inbox, SignalQueue, manual_signal

D = Decimal
NOW = datetime.now(UTC)
HOST = {"host": "127.0.0.1:8700"}


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), datetime.now(UTC))

    def bars(self, instrument, timeframe, start, end):
        return []


def app(tmp_path, snapshot=None, place=None):
    journal = Journal(check_same_thread=False)
    placed = []

    def default_place(item, by):
        placed.append((item.ticket_id, by))
        Inbox(journal).claim(item.ticket_id, by)
        Inbox(journal).resolve(item.ticket_id, "approved", by, "placed as t-x")
        return "Placed: order paper-1 is filled."

    web = WebApp(
        journal,
        snapshot=snapshot or (lambda: Snapshot(error="no broker")),
        place=place or default_place,
        halt_path=tmp_path / "HALT",
        limits=lambda: {"max_order_notional": "10000"},
        describe=cli.summarize,
        key="k3y",
        port=8700,
    )
    return web, journal, placed


def get(web, path, cookie=True, **headers):
    h = {**HOST, **({"cookie": "opentrader_ui=k3y"} if cookie else {}), **headers}
    return web.handle("GET", path, h)


def post(web, path, body, **headers):
    h = {**HOST, "cookie": "opentrader_ui=k3y", **headers}
    return web.handle("POST", path, h, body.encode())


def queue_ticket(journal):
    data = Prices()
    inbox = Inbox(journal)
    gate = OrderGate(PaperBroker(data), data, journal, queue=inbox.add)
    intent = OrderIntent(
        "paper:main",
        Instrument("AAPL"),
        Side.BUY,
        D(10),
        stop_loss=D(95),
        rationale="<b>breakout</b>",
        source="signal:s1",
    )
    return gate.propose(intent).ticket_id


def test_only_the_login_link_opens_it(tmp_path):
    web, _, _ = app(tmp_path)
    assert get(web, "/", cookie=False).status == 401
    assert get(web, "/login?key=wrong", cookie=False).status == 401
    resp = get(web, "/login?key=k3y", cookie=False)
    assert resp.status == 303 and ("Location", "/") in resp.headers
    cookie = dict(resp.headers)["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert get(web, "/").status == 200
    assert web.handle("GET", "/", {**HOST, "cookie": "opentrader_ui=nope"}).status == 401


def test_other_hosts_are_refused(tmp_path):
    web, _, _ = app(tmp_path)
    for host in ("evil.example:8700", "127.0.0.1:9999", "192.168.1.5:8700", ""):
        assert web.handle("GET", "/", {"host": host, "cookie": "opentrader_ui=k3y"}).status == 403
    assert (
        web.handle("GET", "/", {"host": "localhost:8700", "cookie": "opentrader_ui=k3y"}).status
        == 200
    )
    resp = post(web, "/halt", "", origin="https://evil.example")
    assert resp.status == 403 and not (tmp_path / "HALT").exists()


def test_the_desk_shows_the_account(tmp_path):
    snap = Snapshot(
        Account("paper:main", "USD", D(50_000), D(58_400), D(50_000)),
        [Position("paper:main", Instrument("NVDA"), D(40), D(200))],
        {"NVDA": Quote(Instrument("NVDA"), D(209), D(211), D(210), NOW)},
    )
    web, _, _ = app(tmp_path, snapshot=lambda: snap)
    body = get(web, "/").body
    assert "$58,400.00" in body and "NVDA" in body and "+$400.00" in body
    assert "Halt all trading" in body and "0 tickets waiting" in body
    web, _, _ = app(tmp_path)
    assert "No account: no broker" in get(web, "/").body


def test_approve_and_decline_from_the_inbox(tmp_path):
    web, journal, placed = app(tmp_path)
    first = queue_ticket(journal)
    second = queue_ticket(journal)
    page = get(web, "/inbox").body
    assert first in page and "BUY 10 AAPL market" in page
    assert "&lt;b&gt;breakout&lt;/b&gt;" in page and "<b>breakout" not in page
    resp = post(web, "/inbox/approve", f"ticket={first}")
    assert resp.status == 303 and placed == [(first, "web:local")]
    assert "Placed" in dict(resp.headers)["Location"]
    resp = post(web, "/inbox/approve", f"ticket={first}")  # a second click does nothing
    assert len(placed) == 1 and "is%20approved" in dict(resp.headers)["Location"]
    post(web, "/inbox/decline", f"ticket={second}")
    assert Inbox(journal).get(second, datetime.now(UTC)).status == "declined"
    assert "Nothing waiting" in get(web, "/inbox").body
    assert (
        "That%20ticket%20isn"
        in dict(post(web, "/inbox/approve", "ticket=t-nope").headers)["Location"]
    )


def test_halt_and_resume(tmp_path):
    web, journal, _ = app(tmp_path)
    post(web, "/halt", "", origin="http://127.0.0.1:8700")
    assert (tmp_path / "HALT").exists() and "Kill switch on" in get(web, "/").body
    post(web, "/resume", "")
    assert not (tmp_path / "HALT").exists()
    assert [e.kind for e in journal.events() if e.kind in ("halted", "resumed")] == [
        "halted",
        "resumed",
    ]


def test_queue_a_signal_from_the_browser(tmp_path):
    web, journal, _ = app(tmp_path)
    resp = post(web, "/signals/new", "symbol=nvda&side=buy&entry=215&stop=208&targets=230+240")
    assert "Queued%20buy%20NVDA" in dict(resp.headers)["Location"]
    [signal] = SignalQueue(journal).unhandled()
    assert signal.source == "web" and signal.stop == D(208) and signal.targets == (D(230), D(240))
    for bad in ("symbol=<x>", "symbol=NVDA&stop=1e9", "symbol=NVDA&side=hold"):
        assert post(web, "/signals/new", bad).status == 303
    assert len(SignalQueue(journal).unhandled()) == 1
    assert "NVDA" in get(web, "/signals").body


def test_outside_text_is_escaped(tmp_path):
    web, journal, _ = app(tmp_path)
    evil = manual_signal("x", "AAPL", Side.BUY, NOW, source="<script>alert(1)</script>")
    SignalQueue(journal).submit(evil)
    for page in ("/signals", "/journal"):
        body = get(web, page).body
        assert "<script>" not in body and "&lt;script&gt;" in body
    assert "<script>" not in get(web, "/?msg=<script>").body


def test_every_page_renders(tmp_path):
    web, journal, _ = app(tmp_path)
    ticket = queue_ticket(journal)
    for path in (
        "/",
        "/inbox",
        "/signals",
        "/journal",
        "/journal?all=1",
        "/report?days=7",
        "/risk",
    ):
        assert get(web, path).status == 200, path
    assert "waiting in the inbox" in get(web, f"/journal?ticket={ticket}").body
    assert "max order notional" in get(web, "/risk").body
    assert get(web, "/nope").status == 404


def test_the_server_over_a_socket(tmp_path):
    web, _, _ = app(tmp_path)
    server = WebServer(web, port=0)
    server.start()
    try:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with opener.open(server.login_url, timeout=5) as resp:
            assert resp.status == 200 and "Desk" in resp.read().decode()
            assert "default-src 'none'" in resp.headers["Content-Security-Policy"]
        assert server.httpd.server_address[0] == "127.0.0.1"
    finally:
        server.stop()


def test_ui_needs_a_journal_file(capsys):
    assert cli.main(["ui", "--journal", "", "--no-browser"]) == 2
    assert "reads the journal" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "abc", "0", "-5", "1e3", "2000000"])
def test_prices_from_the_form_are_checked(value, tmp_path):
    web, journal, _ = app(tmp_path)
    post(web, "/signals/new", f"symbol=NVDA&stop={value}")
    queued = SignalQueue(journal).unhandled()
    assert queued == [] or queued[0].stop is None
