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


# -- the chat pane ----------------------------------------------------------------------------

CSV = "date,open,high,low,close,volume\n2026-10-14,10,11,9,10.5,100\n"


def wait_for(predicate, timeout=5.0):
    import time

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def ui(monkeypatch, tmp_path, turns):
    """The real `opentrader ui` app on CSV data and the paper simulator, with a scripted model."""
    from opentrader.models import AssistantTurn  # noqa: F401 (turns are built by callers)

    class Gateway:
        def complete(self, **kwargs):
            return turns.pop(0)

    monkeypatch.setattr(cli, "AisuiteGateway", Gateway)
    captured = []
    monkeypatch.setattr(cli, "serve_ui", lambda args, path: captured.append(args) or 0)
    (tmp_path / "ABC.csv").write_text(CSV)
    journal = tmp_path / "journal.db"
    argv = ["ui", "--model", "fake:model", "--data", "csv", "--data-dir", str(tmp_path)]
    cli.main([*argv, "--paper-state", "", "--journal", str(journal)])
    web = cli.build_ui(captured[0], str(journal))
    web.key, web.port = "k3y", 8700
    return web, Journal(journal)


def order_turns(answer="Bought 4 ABC."):
    from opentrader.models import AssistantTurn, ToolCall

    args = {"symbol": "ABC", "side": "buy", "quantity": 4, "rationale": "test"}
    return [
        AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)),
        AssistantTurn(answer),
    ]


def asks(web):
    return [e for e in web.chat.state().entries if e.role == "ask"]


@pytest.mark.usefixtures("old_quotes_ok")
def test_chat_in_the_browser_places_an_approved_order(monkeypatch, tmp_path):
    web, journal = ui(monkeypatch, tmp_path, order_turns())
    page = get(web, "/").body
    assert 'id="compose"' in page and "connects on your first message" in page
    assert post(web, "/chat/send", "text=buy+4+abc&back=/inbox").status == 303
    assert wait_for(lambda: asks(web))
    [ask] = asks(web)
    assert "BUY 4 ABC market, about $42.00 at 10.5" in ask.text
    assert ask.text.startswith("Order ticket")  # no terminal indent
    assert "Approve" in get(web, "/").body
    resp = post(web, "/chat/answer", f"ask={ask.ask_id}&yes=1", **{"x-opentrader": "fetch"})
    assert resp.content_type == "application/json" and "Approved" in resp.body
    web.chat.join(5)
    state = web.chat.state()
    assert not state.busy and state.model == "fake:model"
    assert [e.role for e in state.entries][-1] == "agent"
    assert state.entries[-1].text == "Bought 4 ABC." and asks(web)[0].answer == "Approved"
    assert any(e.role == "tool" and "propose_order" in e.text for e in state.entries)
    kinds = [e.kind for e in journal.events()]
    assert "fill" in kinds and "model_turn" in kinds
    starts = [e.payload for e in journal.events(kind="session_start")]
    assert starts[-1]["source"] == "web"
    # a second click on the same ticket does nothing
    assert "already answered" in dict(post(web, "/chat/answer", f"ask={ask.ask_id}&yes=1").headers)[
        "Location"
    ].replace("%20", " ")


@pytest.mark.usefixtures("old_quotes_ok")
def test_chat_decline_and_no_answer_place_nothing(monkeypatch, tmp_path):
    web, journal = ui(monkeypatch, tmp_path, order_turns("Okay, not buying."))
    post(web, "/chat/send", "text=buy+4+abc")
    assert wait_for(lambda: asks(web))
    post(web, "/chat/answer", f"ask={asks(web)[0].ask_id}&yes=0")
    web.chat.join(5)
    assert asks(web)[0].answer == "Declined"
    assert "fill" not in [e.kind for e in journal.events()]

    web, journal = ui(monkeypatch, tmp_path, order_turns("Okay."))
    web.chat._wait = 0.05
    post(web, "/chat/send", "text=buy+4+abc")
    web.chat.join(5)
    assert asks(web)[0].answer == "No answer; declined"
    assert "fill" not in [e.kind for e in journal.events()]


@pytest.mark.usefixtures("old_quotes_ok")
def test_chat_log_polls_and_escapes(monkeypatch, tmp_path):
    from opentrader.models import AssistantTurn

    web, _ = ui(monkeypatch, tmp_path, [AssistantTurn("<script>alert(1)</script> fine")])
    post(web, "/chat/send", "text=%3Cimg+src%3Dx%3E")
    web.chat.join(5)
    resp = get(web, "/chat/log")
    data = __import__("json").loads(resp.body)
    assert not data["busy"] and data["v"] > 0 and data["model"] == "fake:model"
    assert "<script>" not in data["html"] and "&lt;script&gt;" in data["html"]
    assert "<img" not in data["html"] and "&lt;img src=x&gt;" in data["html"]
    assert "<script>alert" not in get(web, "/").body


def test_chat_one_message_at_a_time_and_new_chat():
    from opentrader.surfaces.chat import WebChat

    release = __import__("threading").Event()

    class Desk:
        model = "m"
        gate = None
        session = None

        class engine:  # noqa: N801
            @staticmethod
            def run(session, text):
                release.wait(5)
                from opentrader.runtime.engine import TurnResult

                return TurnResult("done", (), 1, "answered")

    chat = WebChat(lambda c: Desk, str)
    assert chat.send("   ") == "Type a message first."
    assert chat.send("hi") is None
    assert "still working" in chat.send("again")
    assert "Wait for the agent" in chat.reset()
    release.set()
    chat.join(5)
    assert [e.text for e in chat.state().entries] == ["hi", "done"]
    assert chat.reset() == "New chat started." and chat.state().entries == ()


def test_chat_shows_setup_errors_and_tries_again():
    from opentrader.surfaces.chat import WebChat

    calls = []

    def start(chat):
        calls.append(1)
        raise RuntimeError("risk settings in risk.toml: bad")

    chat = WebChat(start, str)
    chat.send("hi")
    chat.join(5)
    assert (
        chat.state().entries[-1].role == "error"
        and "risk settings" in chat.state().entries[-1].text
    )
    chat.send("hi again")
    chat.join(5)
    assert len(calls) == 2


def test_the_script_is_served_and_allowed(tmp_path):
    web, _, _ = app(tmp_path)
    resp = get(web, "/app.js")
    assert resp.status == 200 and resp.content_type.startswith("text/javascript")
    assert get(web, "/app.js", cookie=False).status == 401
    server = WebServer(web, port=0)
    server.start()
    try:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with opener.open(server.login_url, timeout=5) as r:
            csp = r.headers["Content-Security-Policy"]
        assert "script-src 'self'" in csp and "'unsafe-inline'" not in csp.split("script-src")[1]
    finally:
        server.stop()


def test_chat_back_link_stays_on_this_site(tmp_path):
    from opentrader.surfaces.chat import WebChat

    web, _, _ = app(tmp_path)
    web.chat = WebChat(lambda c: None, str)
    for back in ("https://evil.example/", "//evil.example", "/nope"):
        resp = post(web, "/chat/new", f"back={back}")
        assert dict(resp.headers)["Location"].startswith("/?msg=")
    assert dict(post(web, "/chat/new", "back=/inbox").headers)["Location"].startswith("/inbox?")
