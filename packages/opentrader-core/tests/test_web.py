import http.cookiejar
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import Account, Instrument, OrderIntent, Position, Quote, Side
from opentrader.core.paths import MODES_APPLY
from opentrader.governance import OrderGate, RiskLimits
from opentrader.governance.calendar import MARKET_TZ
from opentrader.journal import Journal
from opentrader.surfaces.web import Snapshot, WebApp, WebServer
from opentrader.testing import owner_only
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
    h = {**HOST, **({"cookie": "opentrader_ui_8700=k3y"} if cookie else {}), **headers}
    return web.handle("GET", path, h)


def post(web, path, body, **headers):
    h = {**HOST, "cookie": "opentrader_ui_8700=k3y", **headers}
    return web.handle("POST", path, h, body.encode())


INBOX_ORDER = '<span class="side-buy">BUY</span> 10 <a class="sym" href="/symbol?s=AAPL">AAPL</a>'


def queue_ticket(journal):
    data = Prices()
    inbox = Inbox(journal)
    # no closed-market cushion: the ticket's cost is the same at any hour
    limits = RiskLimits(market_gap_pct=D(0))
    gate = OrderGate(PaperBroker(data), data, journal, limits, queue=inbox.add)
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
    assert web.handle("GET", "/", {**HOST, "cookie": "opentrader_ui_8700=nope"}).status == 401


def test_the_login_cookie_is_for_this_port_and_any_key_text_is_a_401(tmp_path):
    web, _, _ = app(tmp_path)
    cookie = dict(get(web, "/login?key=k3y", cookie=False).headers)["Set-Cookie"]
    assert cookie.startswith("opentrader_ui_8700=k3y;")
    # another UI's cookie (another port) is not this one's
    assert web.handle("GET", "/", {**HOST, "cookie": "opentrader_ui_8701=k3y"}).status == 401
    assert get(web, "/login?key=%C3%A9", cookie=False).status == 401
    assert web.handle("GET", "/", {**HOST, "cookie": "opentrader_ui_8700=\u00e9"}).status == 401


def test_other_hosts_are_refused(tmp_path):
    web, _, _ = app(tmp_path)
    for host in ("evil.example:8700", "127.0.0.1:9999", "192.168.1.5:8700", ""):
        assert (
            web.handle("GET", "/", {"host": host, "cookie": "opentrader_ui_8700=k3y"}).status == 403
        )
    assert (
        web.handle(
            "GET", "/", {"host": "localhost:8700", "cookie": "opentrader_ui_8700=k3y"}
        ).status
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
    assert "Stop all trading" in body and "tickets waiting" not in body
    # P&L and its percent share a column, so the table fits beside the chat
    assert '+$400.00</span><br><small class="good">+5.00%</small>' in body
    assert "P&amp;L %" not in body
    web, _, _ = app(tmp_path)
    assert "No account: no broker" in get(web, "/").body


def test_approve_and_decline_from_the_inbox(tmp_path):
    web, journal, placed = app(tmp_path)
    first = queue_ticket(journal)
    second = queue_ticket(journal)
    page = get(web, "/signals").body
    assert first in page and INBOX_ORDER in page
    # the chat's ticket card: price, cost, what it risks, and the checks it passed
    assert "<dt>Cost</dt><dd>$1,000.00</dd>" in page and "<dt>At risk</dt><dd>$50.00</dd>" in page
    assert "risk checks passed" in page and "signal:s1 · expires in" in page
    assert "&lt;b&gt;breakout&lt;/b&gt;" in page and "<b>breakout" not in page
    resp = post(web, "/inbox/approve", f"ticket={first}")
    assert resp.status == 303 and placed == [(first, "web:local")]
    assert "Placed" in dict(resp.headers)["Location"]
    resp = post(web, "/inbox/approve", f"ticket={first}")  # a second click does nothing
    assert len(placed) == 1 and "is%20approved" in dict(resp.headers)["Location"]
    post(web, "/inbox/decline", f"ticket={second}")
    assert Inbox(journal).get(second, datetime.now(UTC)).status == "declined"
    assert "Nothing waits for you" in get(web, "/signals").body
    assert (
        "That%20ticket%20isn"
        in dict(post(web, "/inbox/approve", "ticket=t-nope").headers)["Location"]
    )


def test_halt_and_resume(tmp_path):
    web, journal, _ = app(tmp_path)
    post(web, "/halt", "", origin="http://127.0.0.1:8700")
    page = get(web, "/trades").body  # on every page: stopped, with Resume beside it
    assert (tmp_path / "HALT").exists() and "Trading stopped" in page
    assert 'action="/resume"' in page and "Stop all trading" not in page
    post(web, "/resume", "")
    assert "Stop all trading" in get(web, "/trades").body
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
    for page in ("/signals", "/results/log"):
        body = get(web, page).body
        assert "<script>" not in body and "&lt;script&gt;" in body
    assert "<script>" not in get(web, "/?msg=<script>").body


def test_every_page_renders(tmp_path):
    web, journal, _ = app(tmp_path)
    ticket = queue_ticket(journal)
    for path in (
        "/",
        "/signals",
        "/signals?show=all",
        "/signals?show=skipped",
        "/trades",
        "/trades?all=1",
        "/results?days=7",
        "/risk",
    ):
        assert get(web, path).status == 200, path
    assert "waiting in the inbox" in get(web, f"/trades?ticket={ticket}").body
    assert "Max order size ($)" in get(web, "/risk").body
    missing = get(web, "/nope")
    assert missing.status == 404 and '<a href="/">Back to the Desk</a>' in missing.body


def test_the_server_over_a_socket(tmp_path):
    web, _, _ = app(tmp_path)
    server = WebServer(web, port=0)
    server.start()
    try:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with opener.open(server.login_url, timeout=5) as resp:
            assert resp.status == 200 and "<h1>Home</h1>" in resp.read().decode()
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


def ui(monkeypatch, tmp_path, turns, paper=""):
    """The real `opentrader ui` app on CSV data and the paper simulator, with a scripted model."""
    from opentrader.models import AssistantTurn  # noqa: F401 (turns are built by callers)

    class Gateway:
        def complete(self, **kwargs):
            return turns.pop(0)

    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    captured = []
    monkeypatch.setattr(cli, "serve_ui", lambda args, path: captured.append(args) or 0)
    (tmp_path / "ABC.csv").write_text(CSV)
    journal = tmp_path / "journal.db"
    argv = ["ui", "--model", "fake:model", "--data", "csv", "--data-dir", str(tmp_path)]
    cli.main([*argv, "--paper-state", paper, "--journal", str(journal)])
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
    assert 'id="compose"' in page and "fake:model" in page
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
        broker = None

        class session:  # noqa: N801
            messages = [{"role": "system", "content": "s"}]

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
    assert "Wait for the agent" in chat.configure("ollama:x", None)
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
    # an old address goes where it moved
    assert dict(post(web, "/chat/new", "back=/inbox").headers)["Location"].startswith("/signals?")


# -- markdown, cards and saved chats ----------------------------------------------------------


def test_agent_markdown_is_formatted_and_safe():
    from opentrader.surfaces.markdown import render

    html = render(
        "## Plan\n**NVDA** near `212`, *watch* volume.\n\n- entry 210\n- stop <205>\n\n"
        "| Level | Price |\n|---|---:|\n| stop | 205 |\n\n1. one\n2. two\n\n"
        "```\n<b>raw</b>\n```\n[ok](https://example.com/a?b=1) [no](javascript:alert(1))"
    )
    assert "<h4>Plan</h4>" in html and "<strong>NVDA</strong>" in html
    assert "<code>212</code>" in html and "<em>watch</em>" in html
    assert "<ul><li>entry 210</li><li>stop &lt;205&gt;</li></ul>" in html
    assert "<th>Level</th>" in html and "<td>205</td>" in html and "<ol><li>one" in html
    assert "<pre><code>&lt;b&gt;raw&lt;/b&gt;</code></pre>" in html
    assert 'href="https://example.com/a?b=1"' in html and 'rel="noopener noreferrer"' in html
    assert "javascript:" not in html.split("[no]")[0] and "<a" not in html.split("[no]")[1]
    assert render("snake_case and 2*3*4") == "<p>snake_case and 2*3*4</p>"


def test_a_code_span_in_a_link_cannot_add_attributes():
    from opentrader.surfaces.markdown import inline

    html = inline('[x](https://a/`" style="position:fixed;inset:0" x=`)')
    # not a link: the address is shown as text, its code span as code
    assert html == '[x](https://a/<code>" style="position:fixed;inset:0" x=</code>)'
    link = inline("[**b** `c`](https://a/_x_y)")
    assert (
        link.startswith('<a href="https://a/_x_y" ') and "<strong>b</strong> <code>c</code>" in link
    )
    assert inline("a \x005\x00 b") == "a 5 b"  # a stray placeholder is dropped, not an error


def test_ticket_card_parts():
    from opentrader.core import Instrument, OrderIntent, OrderType, Side
    from opentrader.governance import RiskReport, Ticket
    from opentrader.governance.risk import CheckResult
    from opentrader.surfaces.chat import ticket_card

    intent = OrderIntent(
        "paper:main",
        Instrument("MSFT"),
        Side.BUY,
        D(5),
        OrderType.LIMIT,
        limit_price=D(410),
        stop_loss=D(398),
        take_profit=D(434),
        rationale="pullback",
    )
    report = RiskReport((CheckResult("a", True),))
    ticket = Ticket("t-1", intent, "paper", D(410), D(2050), report, NOW, playbook="swing")
    card = ticket_card(ticket, D(100_000))
    assert card["side"] == "BUY" and card["how"] == "limit 410" and card["est"] == "$2,050.00"
    assert card["risk"] == "$60.00" and card["risk_pct"] == "0.06% of equity"
    assert card["reward"] == "2.0R" and card["playbook"] == "swing" and card["why"] == "pullback"


def test_chat_shows_cards_and_folds_tools(tmp_path):
    from opentrader.surfaces.chat import ChatState, Entry
    from opentrader.surfaces.web.html import _chat_log

    card = {
        "ticket": "t-1",
        "side": "BUY",
        "qty": "5",
        "symbol": "MSFT",
        "how": "market",
        "account": "paper account paper:main",
        "checks": "All 3 risk checks passed",
        "why": "<i>x</i>",
    }
    state = ChatState(
        3,
        (
            Entry("you", "buy msft"),
            Entry("tool", "get_quote({})"),
            Entry("tool", "get_bars({})"),
            Entry("ask", "plain", "a1", None, card),
            Entry("agent", "**Done**"),
        ),
        True,
        "m",
        False,
    )
    html = _chat_log(state)
    assert "Used 2 tools" in html and html.count("<details") == 1
    assert 'class="side-buy"' in html and 'href="/symbol?s=MSFT"' in html
    assert "&lt;i&gt;x&lt;/i&gt;" in html and 'name="ask" value="a1"' in html
    assert "<strong>Done</strong>" in html and 'class="typing"' in html


def test_chats_are_saved_and_picked_up_again(tmp_path):

    from opentrader.runtime.engine import TurnResult
    from opentrader.surfaces.chat import ChatStore, WebChat

    seen = []

    class Desk:
        model = "m:1"
        gate = None
        broker = None

        def __init__(self):
            self.session = type("S", (), {"messages": [{"role": "system", "content": "new"}]})()
            desk = self

            class engine:  # noqa: N801
                @staticmethod
                def run(session, text):
                    seen.append(list(session.messages))
                    session.messages += [
                        {"role": "user", "content": text},
                        {"role": "assistant", "content": f"re: {text}"},
                    ]
                    return TurnResult(f"re: {text}", (), 1, "answered")

            desk.engine = engine

    store = ChatStore(tmp_path / "chats")
    chat = WebChat(lambda c: Desk(), str, store=store)
    chat.send("first question about NVDA")
    chat.join(5)
    [saved] = store.list()
    assert saved.title == "first question about NVDA"
    path = tmp_path / "chats" / f"{saved.chat_id}.json"
    assert owner_only(path)

    chat.reset()
    assert chat.state().entries == ()
    assert chat.open(saved.chat_id).startswith("Opened")
    assert [e.text for e in chat.state().entries] == [
        "first question about NVDA",
        "re: first question about NVDA",
    ]
    chat.send("second")
    chat.join(5)
    # the model sees the old conversation under today's system prompt
    assert [m["content"] for m in seen[-1]] == [
        "new",
        "first question about NVDA",
        "re: first question about NVDA",
    ]
    assert len(store.list()) == 1
    assert chat.open("../etc") == "That chat isn't saved here."
    assert "open chat" in chat.delete(saved.chat_id)
    chat.reset()
    assert chat.delete(saved.chat_id) == "Deleted." and store.list() == []


def test_stop_ends_the_turn_and_declines_what_waits():
    from opentrader.surfaces.chat import WebChat

    class Desk:
        model = "m:1"
        gate = None
        broker = None
        session = type("S", (), {"messages": [{"role": "system", "content": "s"}]})()

    chat = WebChat(lambda c: Desk, str)

    class engine:  # noqa: N801
        @staticmethod
        def run(session, text):
            session.messages.append({"role": "user", "content": text})
            answer = chat._ask("place it?")
            chat.on_event("tool_end", None)  # the next step notices the stop
            return answer

    Desk.engine = engine
    chat.send("buy")
    assert wait_for(lambda: any(e.role == "ask" for e in chat.state().entries))
    assert chat.stop() == "Stopping after the current step."
    chat.join(5)
    entries = chat.state().entries
    assert entries[1].answer == "Declined" and entries[-1].text == "Stopped."
    assert not chat.state().busy and chat.stop() == "Nothing to stop."
    assert [m["content"] for m in Desk.session.messages] == ["s", "buy", "(stopped by the user)"]


def test_model_and_playbook_choice(tmp_path):
    from opentrader.surfaces.chat import WebChat

    web, _, _ = app(tmp_path)
    web.chat = WebChat(lambda c: None, str)
    web.playbooks = ["swing"]
    resp = post(web, "/chat/settings", "model=ollama%3Aqwen3.5&playbook=swing&back=/risk")
    assert "/risk?msg=Next%20replies%20use%20ollama%3Aqwen3.5" in dict(resp.headers)["Location"]
    assert web.chat.model == "ollama:qwen3.5" and web.chat.playbook == "swing"
    bad = post(web, "/chat/settings", "model=rm+-rf&playbook=")
    assert "provider%3Aname" in dict(bad.headers)["Location"]
    nope = post(web, "/chat/settings", "model=&playbook=yolo")
    assert "isn%27t%20installed" in dict(nope.headers)["Location"]
    page = get(web, "/").body
    assert "ollama:qwen3.5" in page and "<option selected>swing</option>" in page


# -- the desk, symbols, cancel and close ------------------------------------------------------


def desk_snapshot():
    from opentrader.core import Order, OrderIntent, OrderStatus, OrderType

    stop = Order(
        "o-stop",
        OrderIntent(
            "paper:main", Instrument("NVDA"), Side.SELL, D(40), OrderType.STOP, stop_price=D(190)
        ),
        OrderStatus.OPEN,
    )
    return Snapshot(
        Account("paper:main", "USD", D(50_000), D(58_400), D(50_000)),
        [
            Position("paper:main", Instrument("NVDA"), D(40), D(200)),
            Position("paper:main", Instrument("AAPL"), D(10), D(100)),
        ],
        {"NVDA": Quote(Instrument("NVDA"), D(209), D(211), D(210), NOW)},
        [stop],
    )


def test_desk_tiles_risk_and_actions(tmp_path):
    web, journal, _ = app(tmp_path, snapshot=desk_snapshot)
    journal.record("equity_snapshot", {"equity": "58000"}, account_ref="paper:main")
    body = get(web, "/").body
    assert "Equity · paper:main" in body and "$58,400.00" in body
    stamp = journal.events(kind="equity_snapshot")[0].ts.astimezone(MARKET_TZ)
    assert "+$400.00" in body and f"+0.69% since {stamp:%H:%M} New York time" in body
    # NVDA: (210 - 190) * 40 at risk; AAPL has no stop
    assert "$800.00" in body and "1 without a stop" in body
    assert 'href="/symbol?s=NVDA"' in body and "confirm=close" in body
    assert 'action="/orders/cancel"' in body and 'value="o-stop"' in body
    assert '<td class="num">+5.00%</td>' not in body and "+5.00%" in body


def test_cancel_and_close_go_through_the_hooks(tmp_path):
    web, _, _ = app(tmp_path, snapshot=desk_snapshot)
    calls = []
    web.cancel = lambda order_id: calls.append(("cancel", order_id)) or "Order o-stop is canceled."
    web.close = lambda symbol: calls.append(("close", symbol)) or "Closing NVDA."
    resp = post(web, "/orders/cancel", "order=o-stop&back=/symbol?s=NVDA")
    assert dict(resp.headers)["Location"].startswith("/symbol?s=NVDA&msg=Order")
    resp = post(web, "/positions/close", "symbol=nvda")
    assert dict(resp.headers)["Location"].startswith("/symbol?s=NVDA&msg=Closing")
    assert post(web, "/positions/close", "symbol=<x>").status == 303
    assert calls == [("cancel", "o-stop"), ("close", "NVDA")]


def test_symbol_page(tmp_path):
    from datetime import timedelta

    from opentrader.core import Bar, Timeframe
    from opentrader.surfaces.chat import WebChat
    from opentrader.surfaces.web import SymbolData

    bars = [
        Bar(
            Instrument("NVDA"), Timeframe.D1, NOW - timedelta(days=30 - i), *(D(190 + i),) * 4, D(1)
        )
        for i in range(30)
    ]
    web, journal, _ = app(tmp_path, snapshot=desk_snapshot)
    web.chat = WebChat(lambda c: None, str)
    web.symbol_data = lambda s, span: SymbolData(
        Quote(Instrument(s), None, None, D(220), NOW), bars
    )
    SignalQueue(journal).submit(manual_signal("s1", "NVDA", Side.BUY, NOW))
    body = get(web, "/symbol?s=nvda").body
    assert "<h1>NVDA</h1>" in body and "220.00" in body and "<svg" in body
    assert "avg cost 200.00" in body and "stop 190.00" in body
    assert "Ask the agent about NVDA" in body and 'value="/symbol?s=NVDA"' in body
    assert "signal" in body and "Yes, close NVDA" not in body
    web.close = lambda symbol: "closed"
    confirm = get(web, "/symbol?s=NVDA&confirm=close").body
    assert "Sell all 40 NVDA at market?" in confirm and "cancels its 1 exit order" in confirm
    assert "You don&#x27;t hold MSFT" in get(web, "/symbol?s=MSFT").body
    assert 'name="s"' in get(web, "/symbol?s=<x>").body


def test_sidebar_lists_saved_chats(tmp_path):
    from opentrader.surfaces.chat import ChatStore, WebChat

    store = ChatStore(tmp_path / "chats")
    store.save(
        {"id": "a" * 12, "title": "<b>NVDA plan</b>", "updated": NOW.isoformat(), "entries": []}
    )
    web, _, _ = app(tmp_path)
    web.chat = WebChat(lambda c: None, str, store=store)
    body = get(web, "/trades").body
    assert "&lt;b&gt;NVDA plan&lt;/b&gt;" in body and 'value="aaaaaaaaaaaa"' in body
    resp = post(web, "/chat/open", f"id={'a' * 12}&back=/journal")
    assert dict(resp.headers)["Location"].startswith("/results/log?msg=Opened")


@pytest.mark.usefixtures("old_quotes_ok")
def test_close_and_cancel_on_the_paper_broker(monkeypatch, tmp_path):
    from opentrader.models import AssistantTurn, ToolCall

    args = {"symbol": "ABC", "side": "buy", "quantity": 4, "rationale": "t", "stop_loss": 9}
    turns = [
        AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)),
        AssistantTurn("Bought."),
    ]
    web, journal = ui(monkeypatch, tmp_path, turns, str(tmp_path / "paper.json"))
    web.chat.send("buy 4 abc with a stop at 9")
    assert wait_for(lambda: asks(web))
    web.chat.answer(asks(web)[0].ask_id, True)
    web.chat.join(5)
    message = web.close("ABC")
    assert (
        message.startswith("Closing ABC: order") and "Cancelled its 1 exit order first" in message
    )
    approvals = [e.payload["approval"] for e in journal.events(kind="approval")]
    assert approvals[-1]["approved_by"] == "web:local"
    assert web.close("ABC") == "You don't hold ABC."
    assert web.cancel("nope").startswith("Not cancelled")


@pytest.mark.usefixtures("old_quotes_ok")
def test_a_blocked_close_keeps_the_positions_stop(monkeypatch, tmp_path):
    from opentrader.models import AssistantTurn, ToolCall

    args = {"symbol": "ABC", "side": "buy", "quantity": 4, "rationale": "t", "stop_loss": 9}
    turns = [AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)), AssistantTurn("")]
    web, journal = ui(monkeypatch, tmp_path, turns, str(tmp_path / "paper.json"))
    web.chat.send("buy 4 abc with a stop at 9")
    assert wait_for(lambda: asks(web))
    web.chat.answer(asks(web)[0].ask_id, True)
    web.chat.join(5)
    cli.halt_path().parent.mkdir(parents=True, exist_ok=True)
    cli.halt_path().touch()
    message = web.close("ABC")
    assert "kill_switch" in message and "no stop" not in message
    latest = {e.order_id: e.payload["order"] for e in journal.events(kind="order")}
    [stop] = [o for o in latest.values() if o["intent"]["order_type"] == "stop"]
    assert stop["status"] == "open"


# -- the signal loop ----------------------------------------------------------------------


def test_signal_runner_keeps_output_and_stops():
    import sys

    from opentrader.surfaces.runner import SignalRunner

    script = (
        "import time\nprint('reading 1 chat(s)')\nprint('<b>hi</b>', flush=True)\ntime.sleep(30)"
    )
    runner = SignalRunner([sys.executable, "-c", script])
    assert runner.state().summary == "off"
    assert runner.start() == "Signal loop started."
    assert runner.start() == "The signal loop is already running."
    assert wait_for(lambda: "<b>hi</b>" in runner.state().lines)
    assert runner.state().running and runner.state().summary == "running"
    assert runner.stop() == "Signal loop stopped."
    assert not runner.state().running and runner.stop() == "The signal loop isn't running."

    failing = SignalRunner([sys.executable, "-c", "import sys; print('error: busy'); sys.exit(2)"])
    failing.start()
    assert wait_for(lambda: failing.state().exit_code == 2)
    assert wait_for(lambda: failing.state().summary == "stopped: error: busy")


def test_activity_page_and_sidebar(tmp_path):
    import sys

    from opentrader.surfaces.runner import SignalRunner

    web, _, _ = app(tmp_path)
    assert "signal loop is off in this UI" in get(web, "/activity").body
    web.runner = SignalRunner([sys.executable, "-c", "print('<script>x</script>')"])
    page = get(web, "/activity").body
    assert "Start the loop" in page and "Signal loop off" in page
    resp = post(web, "/signals/start", "")
    assert dict(resp.headers)["Location"].startswith("/activity?msg=Signal%20loop%20started")
    assert wait_for(lambda: web.runner.state().exit_code == 0)
    page = get(web, "/activity").body
    assert "&lt;script&gt;x&lt;/script&gt;" in page and "<script>x" not in page
    assert "Signal loop stopped" in page


def test_ui_starts_run_with_its_own_settings(monkeypatch, tmp_path):
    captured = []
    monkeypatch.setattr(cli, "serve_ui", lambda args, path: captured.append(args) or 0)
    journal = str(tmp_path / "j.db")
    cli.main(["ui", "--journal", journal, "--model", "ollama:qwen3.5", "--every", "60"])
    web = cli.build_ui(captured[0], journal)
    command = web.runner.command
    assert command[1:4] == ["-m", "opentrader", "run"]
    assert command[command.index("--journal") + 1] == journal
    assert command[command.index("--model") + 1] == "ollama:qwen3.5"
    assert command[-2:] == ["--every", "60"]
    cli.main(["ui", "--journal", journal, "--no-signals"])
    assert cli.build_ui(captured[-1], journal).runner is None


def test_one_signal_loop_per_journal(tmp_path, capsys):
    journal = str(tmp_path / "j.db")
    first = cli.run_lock(journal)
    assert first not in (None, True)
    assert cli.run_lock(journal) is None
    assert cli.main(["run", "--journal", journal, "--once"]) == 2
    assert "already handling signals" in capsys.readouterr().err
    first.close()
    second = cli.run_lock(journal)
    assert second is not None
    second.close()
    assert cli.run_lock(":memory:") is True


# -- fixes from the phase 3 UI review -----------------------------------------------------


def test_a_refused_chat_message_says_why(tmp_path):
    from opentrader.surfaces.chat import WebChat

    web, _, _ = app(tmp_path)
    web.chat = WebChat(lambda c: None, str)
    web.chat._ended = True  # the chat used its token budget
    resp = post(web, "/chat/send", "text=hello", **{"x-opentrader": "fetch"})
    assert resp.content_type == "application/json"
    assert "token budget" in __import__("json").loads(resp.body)["msg"]
    page = get(web, "/").body
    assert 'id="said"' in page  # where the script puts the reason
    script = get(web, "/app.js").body
    # the script reads the reply, and puts the text back when the UI refused it
    assert "(await r.json()).msg" in script and "box.value = text" in script


def test_a_slow_broker_holds_up_only_its_own_page(tmp_path):
    import threading
    import time

    from opentrader.surfaces.chat import WebChat

    release, inside = threading.Event(), threading.Event()

    def slow_snapshot():
        inside.set()
        release.wait(5)
        return Snapshot(error="slow")

    web, journal, _ = app(tmp_path, snapshot=slow_snapshot)
    web.chat = WebChat(lambda c: None, str)
    queue_ticket(journal)
    desk = threading.Thread(target=lambda: get(web, "/"))
    desk.start()
    try:
        assert inside.wait(5)
        started = time.monotonic()
        assert get(web, "/chat/log").status == 200
        assert INBOX_ORDER in get(web, "/signals").body
        assert post(web, "/halt", "").status == 303
        assert time.monotonic() - started < 1
    finally:
        release.set()
        desk.join(5)


def test_the_inbox_reads_only_what_is_new(tmp_path):
    web, journal, _ = app(tmp_path)
    first = queue_ticket(journal)
    assert [i.ticket_id for i in web.inbox.pending(datetime.now(UTC))] == [first]
    for _ in range(50):
        journal.record("model_turn", {})
    read = []
    seen = web.inbox.journal  # the inbox reads its strategy's view of the journal
    events = seen.events

    def counting(**kw):
        found = events(**kw)
        read.extend(found)
        return found

    seen.events = counting
    get(web, "/risk")  # its sidebar badge asks the inbox
    assert read == []
    second = queue_ticket(journal)
    Inbox(journal).decline(first, "test")
    read.clear()
    pending = web.inbox.pending(datetime.now(UTC))
    assert [i.ticket_id for i in pending] == [second]
    assert {e.kind for e in read} <= {"inbox_added", "inbox_resolved"} and len(read) == 2
    assert web.inbox.get(first, datetime.now(UTC)).status == "declined"


def test_the_ui_opens_its_broker_once(monkeypatch, tmp_path):
    from opentrader.models import AssistantTurn

    web, _ = ui(monkeypatch, tmp_path, [AssistantTurn("hi")], str(tmp_path / "paper.json"))
    opened = []
    real = cli.open_connectors
    monkeypatch.setattr(
        cli.ui, "open_connectors", lambda *a, **kw: opened.append(a) or real(*a, **kw)
    )
    for _ in range(3):
        assert "Equity · paper:main" in get(web, "/").body
    assert len(opened) == 1


def test_the_pill_names_the_broker_mode(monkeypatch, tmp_path):
    web, _, _ = app(tmp_path)
    assert '<span class="pill none"' in get(web, "/").body and "no broker" in get(web, "/").body
    web.broker_mode = lambda: "paper"
    assert '<span class="pill">PAPER</span>' in get(web, "/signals").body
    web.broker_mode = lambda: "live"
    assert '<span class="pill live">LIVE</span>' in get(web, "/signals").body
    # the real UI: from the opened broker, and "no broker" when it can't be opened
    captured = []
    monkeypatch.setattr(cli, "serve_ui", lambda args, path: captured.append(args) or 0)
    journal = str(tmp_path / "j.db")
    (tmp_path / "ABC.csv").write_text(CSV)
    data = ["--data", "csv", "--data-dir", str(tmp_path), "--no-signals"]
    cli.main(["ui", "--journal", journal, *data])
    real = cli.build_ui(captured[-1], journal)
    real.key, real.port = "k3y", 8700
    assert '<span class="pill">PAPER</span>' in get(real, "/signals").body
    cli.main(["ui", "--journal", journal, *data, "--broker", "nope"])
    broken = cli.build_ui(captured[-1], journal)
    broken.key, broken.port = "k3y", 8700
    assert ">no broker</span>" in get(broken, "/signals").body


def test_tables_stack_on_a_phone(tmp_path):
    web, _, _ = app(tmp_path, snapshot=desk_snapshot)
    body = get(web, "/").body
    assert '<div class="table stack">' in body
    assert '<td class="num" data-label="P&amp;L">' in body and 'data-label="Stop"' in body
    # the Close link and the Cancel button stay in their own labelled-off cells
    assert '<td class="act" data-label=""><a href="/symbol?s=NVDA&amp;confirm=close">' in body
    assert '<td data-label=""><form method="post" action="/orders/cancel"' in body
    assert "@media (max-width: 640px)" in body and "content: attr(data-label)" in body


def test_a_halt_shows_on_every_page(tmp_path):
    from opentrader.surfaces.chat import WebChat

    web, _, _ = app(tmp_path)
    web.chat = WebChat(lambda c: None, str)
    for path in ("/", "/trades", "/risk", "/signals"):
        assert "Trading is halted" not in get(web, path).body
    (tmp_path / "HALT").touch()  # set from the CLI or Telegram, not this page
    for path in ("/", "/trades", "/risk", "/signals"):
        assert '<div class="halted" role="alert">' in get(web, path).body, path
    assert __import__("json").loads(get(web, "/chat/log").body)["halted"] is True
    script = get(web, "/app.js").body
    assert "halted(!!s.halted)" in script and '".side .status"' in script


def test_chat_errors_are_red():
    from opentrader.surfaces.web.assets import _CSS

    assert ".note.bad { color: var(--bad); }" in _CSS
    assert _CSS.index(".note.bad") > _CSS.index(".note {")


@pytest.mark.parametrize("days", ["1e400", "1e9", "nan", "-5", "inf", "abc", "99999999999"])
def test_report_days_never_fail(tmp_path, days):
    web, _, _ = app(tmp_path)
    resp = get(web, f"/results?days={days}")
    assert resp.status == 200 and "Results for the last 30 days" in resp.body


def test_report_days_choices(tmp_path):
    web, _, _ = app(tmp_path)
    assert "the last 7 days" in get(web, "/results?days=7").body
    assert "all time" in get(web, "/results?days=0").body
    assert "all time" in get(web, "/results?days=all").body


@pytest.mark.parametrize(
    "form, why",
    [
        ("side=buy&entry=400&stop=500&targets=420", "stop goes below the entry"),
        ("side=buy&entry=400&stop=380&targets=380", "targets go above the entry"),
        ("side=buy&entry=400&stop=400", "stop goes below the entry"),
        ("side=sell&entry=400&stop=380&targets=350", "stop goes above the entry"),
        ("side=sell&entry=400&stop=420&targets=410+450", "targets go below the entry"),
        ("side=buy&stop=400&targets=390", "targets go above the stop"),
    ],
)
def test_a_signal_plan_must_make_sense(tmp_path, form, why):
    web, journal, _ = app(tmp_path)
    resp = post(web, "/signals/new", f"symbol=NVDA&{form}")
    assert why in dict(resp.headers)["Location"].replace("%20", " ")
    assert SignalQueue(journal).unhandled() == []


def test_a_sensible_sell_plan_is_queued(tmp_path):
    web, journal, _ = app(tmp_path)
    post(web, "/signals/new", "symbol=NVDA&side=sell&entry=400&stop=420&targets=380+360")
    [signal] = SignalQueue(journal).unhandled()
    assert signal.stop == D(420) and signal.targets == (D(380), D(360))


def test_class_shares_and_crypto_pairs_are_symbols(tmp_path):
    web, journal, _ = app(tmp_path)
    for symbol in ("BRK-B", "BRK.B", "BTC/USD"):
        assert f"<h1>{symbol}</h1>" in get(web, f"/symbol?s={symbol.lower()}").body
    resp = post(web, "/signals/new", "symbol=brk-b&side=buy")
    assert "Queued%20buy%20BRK-B" in dict(resp.headers)["Location"]
    for bad in ("-B", "BRK B", "BTC/EUR", "A" * 11):
        assert 'name="s"' in get(web, f"/symbol?s={bad}").body  # back to the search box


def test_activity_times_are_new_york_time(tmp_path):
    import sys

    from opentrader.surfaces.runner import SignalRunner

    web, _, _ = app(tmp_path)
    script = (
        "from datetime import datetime; from opentrader.cli import loop_zone; "
        "print(datetime.now(loop_zone()).strftime('%Z'))"
    )
    web.runner = SignalRunner([sys.executable, "-c", script])
    before = datetime.now(UTC).astimezone(MARKET_TZ)
    web.runner.start()
    assert wait_for(lambda: web.runner.state().exit_code == 0)
    lines = web.runner.state().lines
    after = datetime.now(UTC).astimezone(MARKET_TZ)  # either side of an hour turning over
    assert lines[0].startswith(
        (f"--- started {before:%b %d %H:}", f"--- started {after:%b %d %H:}")
    )
    assert lines[0].endswith("New York time ---")
    assert lines[1] in ("EST", "EDT")  # the loop's own stamps: New York too
    assert "Times below are New York time" in get(web, "/activity").body


def test_today_is_measured_from_the_last_close_when_the_broker_knows_it(tmp_path):
    import dataclasses

    snap = desk_snapshot()
    account = dataclasses.replace(snap.account, last_close_equity=D(58_000))
    web, journal, _ = app(tmp_path, snapshot=lambda: dataclasses.replace(snap, account=account))
    journal.record("equity_snapshot", {"equity": "58300"}, account_ref="paper:main")
    body = get(web, "/").body
    assert "+$400.00" in body and "+0.69% since the last close" in body
    web, _, _ = app(tmp_path, snapshot=desk_snapshot)  # nothing recorded today
    assert "no equity recorded yet today" in get(web, "/").body


def test_new_chat_goes_back_to_the_default_model():
    from opentrader.surfaces.chat import WebChat

    chat = WebChat(lambda c: None, str, model="ollama:default", playbook="swing")
    chat.configure("anthropic:claude-x", None)
    assert chat.state().model == "anthropic:claude-x" and chat.playbook is None
    chat.reset()
    assert chat.state().model == "ollama:default" and chat.playbook == "swing"


def raw_request(server, data):
    import socket

    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as sock:
        sock.sendall(data)
        reply = b""
        while chunk := sock.recv(4096):
            reply += chunk
    return reply


@pytest.mark.parametrize("length", ["abc", "-1", "1.5", "²"])
def test_a_bad_content_length_gets_a_400(tmp_path, length):
    web, _, _ = app(tmp_path)
    server = WebServer(web, port=0)
    server.start()
    try:
        head = (
            f"POST /halt HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
            f"Cookie: opentrader_ui_8700=k3y\r\nContent-Length: {length}\r\n\r\n"
        )
        reply = raw_request(server, head.encode())
        assert reply.startswith(b"HTTP/1.0 400") or reply.startswith(b"HTTP/1.1 400")
        assert not (tmp_path / "HALT").exists()
    finally:
        server.stop()


def test_a_chat_save_uses_its_own_temporary_file(tmp_path):
    from opentrader.surfaces.chat import ChatStore

    store = ChatStore(tmp_path / "chats")
    (tmp_path / "chats").mkdir()
    (tmp_path / "chats" / "abcdef012345.tmp").mkdir()  # another save's fixed name, say
    store.save({"id": "abcdef012345", "title": "t"})
    assert store.load("abcdef012345")["title"] == "t"
    assert sorted(p.name for p in (tmp_path / "chats").iterdir()) == [
        "abcdef012345.json",
        "abcdef012345.tmp",
    ]


def test_a_stop_just_before_an_ask_declines_it_at_once(tmp_path):
    import threading
    import time

    from opentrader.surfaces.chat import ChatStore, WebChat

    chat = WebChat(lambda c: None, str, store=ChatStore(tmp_path / "chats"), wait=5)
    real = chat._lock

    class StopLands:
        """Stop takes the lock right before the ask does."""

        def __enter__(self):
            real.acquire()
            chat._stop = True
            return self

        def __exit__(self, *exc):
            real.release()

    chat._lock = StopLands()
    start = time.monotonic()
    assert (
        chat.ask_tool(type("S", (), {"name": "x"})(), type("C", (), {"arguments": {}})()) is False
    )
    assert time.monotonic() - start < 1 and isinstance(real, type(threading.Lock()))


def test_the_page_refresh_keeps_a_form_being_filled_in():
    from opentrader.surfaces.web.assets import _SCRIPT

    check = _SCRIPT.split("async function refreshCenter()")[1].split("\n")[2]
    assert "edited(center)" in check and "return" in check
    assert "el.checked !== el.defaultChecked" in _SCRIPT  # the Real money box
    assert "el.value !== el.defaultValue" in _SCRIPT


@pytest.mark.usefixtures("old_quotes_ok")
def test_the_price_poll_reads_the_previous_close_again_on_a_new_day(monkeypatch, tmp_path):
    from datetime import timedelta, timezone

    from opentrader.core import Bar

    def ny(day, hour, minute=0):
        return datetime(2026, 10, day, hour, minute, tzinfo=timezone(timedelta(hours=-4)))

    class Feed:
        now = ny(20, 9)  # Tuesday before the open: the last trade was Monday's close

        def quote(self, inst):
            ts = ny(19, 16) if self.now < ny(20, 9, 30) else self.now
            return Quote(inst, D(105), D(105), D(105), ts)

        def bars(self, inst, tf, start, end):
            closes = [(15, 95), (16, 100), (19, 105)] + (
                [(20, 110)] if self.now >= ny(20, 9, 30) else []
            )
            return [Bar(inst, tf, ny(d, 0), D(c), D(c), D(c), D(c), D(1)) for d, c in closes]

    web, _ = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    feed = Feed()
    monkeypatch.setattr(cli.UiConnectors, "get", lambda self: (feed, None))
    assert web.live_quote("ABC").prev_close == D(100)
    feed.now = ny(20, 9, 45)  # the open: Monday's 105 is the previous close now
    assert web.live_quote("ABC").prev_close == D(105)


def test_the_empty_chat_list_lines_up(tmp_path):
    from opentrader.surfaces.chat import ChatStore, WebChat

    web, _, _ = app(tmp_path)
    web.chat = WebChat(lambda c: None, str, store=ChatStore(tmp_path / "none"))
    body = get(web, "/").body
    assert '<li class="muted none">None yet</li>' in body and "0_10px" not in body
    assert ".chats .none { padding: 0 10px; }" in body


# -- the signal loop dies with the UI ---------------------------------------------------------


def test_the_loop_has_its_own_process_group_and_outlives_the_page_thread():
    import os
    import sys
    import threading
    import time

    from opentrader.surfaces.runner import SignalRunner

    script = (
        "from opentrader.surfaces.runner import watch_parent\n"
        "import time\nprint(watch_parent(), flush=True)\ntime.sleep(30)"
    )
    runner = SignalRunner([sys.executable, "-c", script])
    # a page's thread starts it and ends: on Linux the parent-death signal follows the
    # thread that started the child, so the loop mustn't die with that thread
    page = threading.Thread(target=runner.start)
    page.start()
    page.join()
    try:
        assert wait_for(lambda: "True" in runner.state().lines)
        time.sleep(1.5)
        assert runner.state().running
        if os.name == "posix":
            assert os.getpgid(runner._proc.pid) != os.getpgid(0)
    finally:
        runner.stop()


@pytest.mark.skipif(__import__("os").name != "posix", reason="kills a process with SIGKILL")
def test_the_loop_ends_when_the_ui_is_killed(tmp_path):
    import os
    import signal
    import subprocess
    import sys
    import time

    pidfile = tmp_path / "loop.pid"
    loop = (
        "import os, time\nfrom opentrader.surfaces.runner import watch_parent\nwatch_parent()\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)"
    )
    ui = (
        "import sys, time\nfrom opentrader.surfaces.runner import SignalRunner\n"
        f"SignalRunner([sys.executable, '-c', {loop!r}]).start()\ntime.sleep(60)"
    )
    parent = subprocess.Popen([sys.executable, "-c", ui])
    try:
        assert wait_for(lambda: pidfile.exists() and pidfile.read_text(), timeout=10)
        child = int(pidfile.read_text())
        parent.send_signal(signal.SIGKILL)  # no chance to stop the loop itself
        parent.wait(5)

        def gone():
            try:
                state = Path(f"/proc/{child}/status").read_text(encoding="utf-8")
                return "\nState:\tZ" in state  # dead, not yet reaped by init
            except FileNotFoundError:
                return True
            except OSError:
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    return True
                return False

        started = time.monotonic()
        assert wait_for(gone, timeout=5)
        assert time.monotonic() - started < 3
    finally:
        parent.kill()


# -- polish -----------------------------------------------------------------------------------


def test_chat_errors_say_what_to_do(monkeypatch):
    from opentrader.surfaces.chat import WebChat, explain_error

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    no_key = TypeError("Could not resolve authentication method. Expected either api_key ...")
    text = explain_error(no_key, "anthropic:claude-sonnet-5-5")
    assert "No Anthropic key" in text and "ANTHROPIC_API_KEY" in text and "another model" in text
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-SECRETSECRETSECRET")
    refused = RuntimeError("Error code: 401 - invalid x-api-key sk-ant-api03-SECRETSECRETSECRET")
    text = explain_error(refused, "anthropic:claude-sonnet-5-5")
    assert "refused the key in ANTHROPIC_API_KEY" in text and "SECRET" not in text
    down = RuntimeError("LLMError: Connection error")
    assert "Can't reach Ollama at localhost:11434. Is it running?" in explain_error(
        down, "ollama:qwen3.5"
    )
    assert "ollama pull qwen3.5" in explain_error(
        RuntimeError("model 'qwen3.5' not found"), "ollama:qwen3.5"
    )
    other = ValueError("bad thing api_key=abcdef123456 and a token: zz-very-secret-value\nmore")
    text = explain_error(other, "anthropic:x")
    assert text.startswith("The reply failed (ValueError): bad thing")
    assert "abcdef123456" not in text and "very-secret" not in text and "more" not in text

    class SetupError(Exception):
        pass

    def start(chat):
        raise SetupError("risk settings in risk.toml: bad")

    chat = WebChat(start, str, resolve_model=lambda m, p: "anthropic:claude-sonnet-5-5")
    chat.send("hi")
    chat.join(5)
    assert chat.state().entries[-1].text == "risk settings in risk.toml: bad"


def test_the_sidebar_says_when_the_loops_last_pass_failed(tmp_path):
    from opentrader.surfaces.runner import RunnerState

    web, _, _ = app(tmp_path)
    lines = [
        "--- started Oct 21 09:30:00 New York time ---",
        "opentrader run · signals and jobs (none) · tickets go to the inbox · Ctrl-C stops",
        "09:31:00  signal:s1: t-1 waiting in `opentrader inbox`",
        "09:32:00  signal:s2: failed, LLMError: Connection error to the model provider, after a "
        "long wait and three tries",
    ]

    class Runner:
        def __init__(self, lines):
            self.lines = lines

        def state(self):
            return RunnerState(True, NOW, None, tuple(self.lines))

    web.runner = Runner(lines)
    side = get(web, "/trades").body
    assert '<span class="dot warn"></span>Last signal failed:' in side
    assert "LLMError: Connection error to the model provider, after a…" in side
    page = get(web, "/activity").body
    assert 'class="dot warn"' in page and "The last pass failed: LLMError" in page
    # no sources and no jobs: how to add one
    assert "No signal sources or jobs yet" in page and "[[sources]]" in page
    web.runner = Runner([*lines, "09:33:00  signal:s3: no order. Not a setup."])
    side = get(web, "/trades").body
    assert "Last signal failed" not in side and '<span class="dot good"></span>Agent ready' in side
    web.runner = Runner([*lines[:1], "reading 1 chat(s) from telegram:main", *lines[1:]])
    assert "No signal sources" not in get(web, "/activity").body


def test_the_chat_names_its_model_and_flags_a_missing_key(monkeypatch, tmp_path):
    from opentrader.surfaces.chat import WebChat

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    web, _, _ = app(tmp_path)
    web.chat = WebChat(
        lambda c: None, str, resolve_model=lambda m, p: m or "anthropic:claude-sonnet-5-5"
    )
    web.models = ["anthropic:claude-sonnet-5-5", "ollama:qwen3.5"]
    page = get(web, "/").body
    assert '<span class="model">anthropic:claude-sonnet-5-5</span>' in page
    assert "Default model" not in page and 'ANTHROPIC_API_KEY is not set">· no key' in page
    assert 'label="anthropic:claude-sonnet-5-5 (no ANTHROPIC_API_KEY set)"' in page
    assert '<option value="ollama:qwen3.5">' in page  # needs no key
    data = __import__("json").loads(get(web, "/chat/log").body)
    assert data["model"] == "anthropic:claude-sonnet-5-5" and data["nokey"] == "ANTHROPIC_API_KEY"
    web.chat.configure("ollama:qwen3.5", None)
    page = get(web, "/").body
    assert '<span class="model">ollama:qwen3.5</span>' in page and 'class="nokey"' not in page


def test_a_broker_that_wont_open_says_why_once(monkeypatch, tmp_path, capsys):
    captured = []
    monkeypatch.setattr(cli, "serve_ui", lambda args, path: captured.append(args) or 0)
    journal = str(tmp_path / "j.db")
    (tmp_path / "ABC.csv").write_text(CSV)
    data = ["--data", "csv", "--data-dir", str(tmp_path), "--no-signals"]
    cli.main(["ui", "--journal", journal, *data, "--broker", "nope"])
    monkeypatch.setattr(cli.UiConnectors, "RETRY", 0.0)  # tried again on every page
    web = cli.build_ui(captured[-1], journal)
    web.key, web.port = "k3y", 8700
    capsys.readouterr()
    for _ in range(3):
        body = get(web, "/").body
    assert "unknown connector &#x27;nope&#x27; (installed:" in body and "paper:main" in body
    assert "see the terminal" not in body
    err = capsys.readouterr().err
    assert err.count("warning: no broker") == 1


def test_an_unknown_symbol_says_so(monkeypatch, tmp_path):
    from opentrader.models import AssistantTurn

    web, _ = ui(monkeypatch, tmp_path, [AssistantTurn("hi")])
    body = get(web, "/symbol?s=ZZZZ").body
    assert "No data for ZZZZ. Check the symbol." in body and "KeyError" not in body
    known = get(web, "/symbol?s=ABC").body
    assert "No data for" not in known and "10.50" in known


def test_a_long_outcome_is_cut_at_a_word_with_the_rest_in_a_tooltip(tmp_path):
    web, journal, _ = app(tmp_path)
    signal = manual_signal("s1", "AAPL", Side.BUY, NOW, source="web")
    queue = SignalQueue(journal)
    queue.submit(signal)
    why = "The model said: " + "nothing to do here today because " * 6 + "Or finally"
    queue.mark_handled(signal, why, [])
    body = get(web, "/signals").body
    from html import escape

    assert f'<span title="{escape(why)}.">' in body  # its fate, said as a sentence
    cut = body.split(f'<span title="{escape(why)}.">')[1].split("</span>")[0]
    assert cut.endswith("…") and len(cut) <= 120 and cut[:-1].split()[-1] in why.split()


def test_the_journal_puts_more_events_in_words(tmp_path):
    from opentrader.journal import JournalEvent

    def say(kind, payload):
        return cli.summarize(JournalEvent(1, NOW, "s", kind, None, None, None, payload))

    assert say("signal_failed", {"signal_id": "s1", "error": "LLMError: down"}) == (
        "s1 failed: LLMError: down"
    )
    assert "refused it" in say("order_error", {"error": "insufficient buying power"})
    assert say("job_run", {"job": "review", "tickets": [], "error": None}) == "review ran, no order"
    assert "morning brief" in say("brief_sent", {"ref": "telegram:main"})
    assert say("live_disabled", {"by": "cli"}) == "live trading off by cli"
    for kind in ("session_start", "inbox_released", "notice_sent", "tv_alert_revoked"):
        assert not say(kind, {"name": "x", "ref": "r", "model": "m"}).startswith("{"), kind


def test_empty_pages_say_so(tmp_path):
    web, _, _ = app(tmp_path)
    assert "Nothing logged yet" in get(web, "/results/log").body
    assert "<th>When</th>" not in get(web, "/results/log").body
    report = get(web, "/results").body
    assert "No closed trades yet in the last 30 days" in report and "<th>Trades</th>" not in report
    assert "Nothing waits for you" in get(web, "/signals").body


def test_results_mark_the_window_and_counts_read_right(tmp_path):
    web, _, _ = app(tmp_path)
    body = get(web, "/results?days=7").body
    assert '<strong class="chosen" aria-current="page">7 days</strong>' in body
    assert '<a href="/results?days=30">30 days</a>' in body
    body = get(web, "/results?days=all").body
    assert '<strong class="chosen" aria-current="page">all time</strong>' in body
    from opentrader.surfaces.web.common import _count

    assert _count(1, "closed trade") == "1 closed trade" and _count(0, "ticket") == "0 tickets"
    web, _, _ = app(tmp_path, snapshot=desk_snapshot)
    assert "Last 30 days: 0 closed trades" in get(web, "/").body


@pytest.mark.usefixtures("old_quotes_ok")
def test_results_of_clicks_are_in_words(monkeypatch, tmp_path):
    from opentrader.models import AssistantTurn, ToolCall

    args = {"symbol": "ABC", "side": "buy", "quantity": 4, "rationale": "t", "stop_loss": 9}
    turns = [
        AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)),
        AssistantTurn("Bought."),
    ]
    web, _ = ui(monkeypatch, tmp_path, turns, str(tmp_path / "paper.json"))
    web.chat.send("buy 4 abc with a stop at 9")
    assert wait_for(lambda: asks(web))
    web.chat.answer(asks(web)[0].ask_id, True)
    web.chat.join(5)
    resp = post(web, "/positions/close", "symbol=ABC")
    location = urllib.parse.unquote(dict(resp.headers)["Location"])
    assert "Sold 4 ABC at 10.50. Cancelled its 1 exit order first." in location, location
    msg = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["msg"][0]
    assert "paper-" not in msg
    # and where it shows now: sold, so only the journal
    page = get(web, dict(resp.headers)["Location"]).body
    assert "Sold 4 ABC at 10.50. Cancelled its 1 exit order first. See its" in page
    script = get(web, "/app.js").body
    assert 'searchParams.delete("msg")' in script and "history.replaceState" in script


def test_an_order_in_a_sentence():
    from opentrader.core import Order, OrderStatus, OrderType
    from opentrader.surfaces.web.common import _order_sentence

    intent = OrderIntent("paper:main", Instrument("MSFT"), Side.BUY, D(5))
    assert _order_sentence(Order("o1", intent, OrderStatus.FILLED, D(5), D("462.54"))) == (
        "Bought 5 MSFT at 462.54."
    )
    stop = OrderIntent(
        "paper:main", Instrument("MSFT"), Side.SELL, D(5), OrderType.STOP, stop_price=D(450)
    )
    assert _order_sentence(Order("o2", stop, OrderStatus.OPEN)) == (
        "Order to sell 5 MSFT (stop 450) is open."
    )
    assert _order_sentence(Order("o2", stop, OrderStatus.CANCELED)) == (
        "Cancelled the order to sell 5 MSFT (stop 450)."
    )


def test_charts_are_drawn_for_a_phone_too(tmp_path):
    from opentrader.surfaces.charts import responsive_chart
    from opentrader.surfaces.web.assets import _CSS

    days = [datetime(2026, 1, d + 1, tzinfo=UTC) for d in range(10)]
    svg = responsive_chart(days, [D(100 + d) for d in range(10)], [("stop", D(98))])
    assert svg.count("<svg") == 2 and 'class="chart good wide"' in svg
    assert 'class="chart good narrow" viewBox="0 0 380 230"' in svg
    assert ".chart.wide { display: none; } .chart.narrow { display: block; }" in _CSS


def test_the_chat_is_a_sheet_on_a_phone(tmp_path):
    from opentrader.surfaces.chat import WebChat
    from opentrader.surfaces.web.assets import _CSS

    web, _, _ = app(tmp_path)
    web.chat = WebChat(lambda c: None, str)
    body = get(web, "/signals").body
    assert '<a href="#chat" class="chat-tab">' in body and 'id="chat"' in body
    assert 'class="chats sheet-chats"' in body and 'action="/chat/send#chat"' in body
    assert 'placeholder="Ask about a stock or a trade"' in body
    assert ".chat:target { display: flex; }" in _CSS


def _contrast(a, b):
    def lum(h):
        c = [int(h[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_faint_text_meets_wcag_aa_in_both_themes():
    import re

    from opentrader.surfaces.web.assets import _CSS

    light, dark = re.findall(r':root(?:\[data-theme="dark"\])? \{([^}]*)\}', _CSS)[:2]
    for theme in (light, dark):
        colors = dict(re.findall(r"--([a-z-]+): (#[0-9a-f]{6})", theme))
        for background in ("card", "side", "bg"):
            assert _contrast(colors["faint"], colors[background]) >= 4.5, background
        assert colors["focus"] != colors["accent-soft"]
    assert "outline: 2px solid var(--focus)" in _CSS


def test_screen_readers_hear_the_chat_and_the_inbox(tmp_path):
    from opentrader.surfaces.chat import ChatState, Entry, WebChat
    from opentrader.surfaces.web.html import _chat_log

    web, journal, _ = app(tmp_path)
    queue_ticket(journal)
    body = get(web, "/trades").body
    assert 'aria-label="1 signal waiting for you"' in body
    assert '<button class="small" aria-label="Open symbol">Go</button>' in body
    web.chat = WebChat(lambda c: None, str)
    assert 'id="log" aria-live="polite"' in get(web, "/").body
    busy = ChatState(1, (Entry("you", "hi"),), True, None, False)
    assert '<div class="typing" role="status"' in _chat_log(busy)


def test_the_script_rests_while_the_tab_is_hidden_and_takes_one_click(tmp_path):
    web, _, _ = app(tmp_path)
    script = get(web, "/app.js").body
    assert "if (document.hidden) return;" in script and '"visibilitychange"' in script
    assert "f.dataset.sent" in script and "b.disabled = true" in script
    # pages without the chat still get it, for the notes and the buttons
    assert '<script src="/app.js"></script>' in get(web, "/signals").body


def test_the_chat_list_reads_a_file_again_only_when_it_changed(tmp_path, monkeypatch):
    import os

    from opentrader.surfaces.chat import ChatStore

    store = ChatStore(tmp_path)
    for n in range(3):
        store.save(
            {"id": f"{n:012x}", "title": f"chat {n}", "updated": NOW.isoformat(), "model": "m:x"}
        )
    reads = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: reads.append(self) or real(self))
    assert [s.title for s in store.list()] != [] and len(reads) == 3
    assert store.list()[0].model == "m:x"
    assert len(reads) == 3  # nothing changed: nothing read
    path = tmp_path / f"{1:012x}.json"
    store.save({"id": f"{1:012x}", "title": "renamed", "updated": NOW.isoformat()})
    os.utime(path, ns=(1, 1))
    assert "renamed" in [s.title for s in store.list()] and len(reads) == 4
    store.delete(f"{2:012x}")
    assert len(store.list()) == 2


# -- settings ------------------------------------------------------------------------------


def location(resp):
    return urllib.parse.unquote(dict(resp.headers)["Location"])


def test_settings_pages_render_under_one_nav_entry(tmp_path):
    web, _, _ = app(tmp_path)
    web.risk_path = tmp_path / "risk.toml"
    body = get(web, "/settings").body
    assert '<a href="/settings" class="foot here" aria-current="page"><span>Settings</span>' in body
    assert '<a href="/risk"' not in body  # the old Risk entry is under Settings now
    for path in (
        "/settings/doctor",
        "/settings/rules",
        "/settings/automation",
        "/settings/risk",
        "/risk",
    ):
        page = get(web, path)
        assert page.status == 200, path
        assert 'class="foot here" aria-current="page"><span>Settings</span>' in page.body, path
        assert '<p class="windows tabs">' in page.body, path


def test_the_doctor_runs_on_demand_and_the_model_check_only_when_asked(tmp_path):
    web, _, _ = app(tmp_path)
    calls = []

    def doctor(skip_model, model):
        calls.append((skip_model, model))
        return [
            ("note", "broker paper:main"),
            ("ok", "account paper:main: equity $100,000.00"),
            ("fail", "quote for ZZZZ: <b>no data</b>"),
        ]

    web.doctor = doctor
    web.keys = lambda: [
        ("alpaca:paper", "API key", "from ALPACA_PAPER_API_KEY"),
        ("alpaca:paper", "Secret", "not set"),
        ("anthropic models", "ANTHROPIC_API_KEY", "set"),
    ]
    page = get(web, "/settings/doctor").body
    assert calls == []  # nothing runs on a page load: it makes real calls
    assert "from ALPACA_PAPER_API_KEY" in page and '<span class="bad">not set</span>' in page
    assert 'name="model" value="1"' in page and "Last run" not in page
    resp = post(web, "/settings/doctor/run", "")
    assert calls == [(True, None)] and "1 problem found" in location(resp)
    page = get(web, "/settings/doctor").body
    assert '<span class="tag good">ok</span> account paper:main' in page
    assert '<span class="tag bad">FAIL</span> quote for ZZZZ: &lt;b&gt;no data' in page
    assert "The model wasn't checked." in page
    post(web, "/settings/doctor/run", "model=1")
    assert calls[-1] == (False, None)
    assert "The model wasn" not in get(web, "/settings/doctor").body


def test_the_doctor_checkup_collects_lines_without_printing(capsys, tmp_path):
    (tmp_path / "AAPL.csv").write_text(CSV)
    check = cli.Checkup(echo=None)
    code = cli.doctor(
        None, "csv", str(tmp_path), "paper:main", None, None, "AAPL", True, "", check=check
    )
    assert code == 0 and capsys.readouterr().out == ""
    assert ("ok", "account paper:main: equity $100,000.00, buying power $100,000.00") in (
        check.lines
    )
    assert check.lines[-1] == ("note", "all good")
    assert any(level == "note" and "skipped" in text for level, text in check.lines)


def test_key_status_says_where_keys_come_from_never_their_values(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-very-secret")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    rows = cli.key_status(["paper:main", "nope:x"])
    flat = repr(rows)
    assert "sk-ant-very-secret" not in flat
    assert ("anthropic models", "ANTHROPIC_API_KEY", "set") in rows
    assert ("openai models", "OPENAI_API_KEY", "not set") in rows
    assert ("paper:main", "", "needs no keys") in rows or any(r[0] == "paper:main" for r in rows)
    assert any(r[0] == "nope:x" and r[2].startswith("not installed") for r in rows)


def test_standing_rules_from_the_web_keep_the_cli_checks(tmp_path):
    from opentrader.governance import StandingRules

    web, journal, _ = app(tmp_path)
    web.playbooks = ["swing"]
    resp = post(web, "/settings/rules/add", "max_notional=500&symbols=aapl%2C+msft&side=buy")
    assert "Added r-" in location(resp)
    [rule] = StandingRules(journal).active()
    assert rule.max_notional == 500 and rule.symbols == {"AAPL", "MSFT"}
    assert rule.created_by == "web:local"
    page = get(web, "/settings/rules").body
    assert "paper orders up to $500.00, in AAPL, MSFT, buys only" in page
    assert "never approve a live order" in page
    # the hard cap and the CLI's own checks
    for body, why in (
        ("max_notional=30000", "at most $25,000 per order (a hard limit)"),
        ("max_notional=lots", "is not a number"),
        ("max_notional=5&days=0", "positive number of days"),
        ("max_notional=5&per_day=0", "max_per_day must be at least 1"),
        ("max_notional=5&playbook=nope", "That playbook isn't installed."),
    ):
        assert why in location(post(web, "/settings/rules/add", body)), body
    assert len(StandingRules(journal).active()) == 1
    resp = post(web, "/settings/rules/revoke", f"rule={rule.rule_id}")
    assert f"Revoked {rule.rule_id}" in location(resp)
    assert StandingRules(journal).active() == []
    assert "already revoked" in location(
        post(web, "/settings/rules/revoke", f"rule={rule.rule_id}")
    )
    assert "revoked by web:local" in get(web, "/settings/rules?all=1").body


def test_the_automation_page_shows_the_file_and_masks_secrets(tmp_path):
    web, _, _ = app(tmp_path)
    path = tmp_path / "automation.toml"
    web.automation_path = str(path)
    assert "no automation file yet" in get(web, "/settings/automation").body.lower()
    path.write_text(
        '[signals]\nplaybook = "swing"\n\n'
        '[[sources]]\nref = "telegram:main"\nchats = ["-1001234567890"]\nauthors = ["@caller"]\n\n'
        '[[jobs]]\nname = "morning-review"\nat = "09:45"\n'
        'prompt = "Review my positions. token=hunter2hunter2 and '
        '123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"\n\n'
        '[notify]\nref = "telegram:main"\nchat = "123456789"\nbrief = "09:00"\n'
    )
    page = get(web, "/settings/automation").body
    assert str(path) in page and "telegram:main" in page and "-1001234567890" in page
    assert "caller" in page and "morning-review" in page and "09:45" in page
    assert "09:00 New York time, market days" in page and "swing" in page
    assert "hunter2" not in page and "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw" not in page
    assert "••••••" in page and "stop and start the signal loop" in page
    path.write_text("[[sources]]\nref = 'telegram:main'\n")
    assert "can't read this file" in get(web, "/settings/automation").body


RISK = """# my limits
max_order_notional = 5000   # dollars per order
check_quote_age = true
"""


def risk_app(tmp_path):
    web, journal, _ = app(tmp_path)
    web.risk_path = tmp_path / "risk.toml"
    web.risk_path.write_text(RISK)
    saved = []
    web.on_risk_saved = saved.append
    return web, journal, saved


def test_tightening_a_risk_limit_applies_at_once_and_keeps_the_file(tmp_path):
    from opentrader.governance import RiskLimits

    web, journal, saved = risk_app(tmp_path)
    page = get(web, "/settings/risk").body
    assert 'name="max_order_notional" value="5000"' in page and "at most 1,000,000" in page
    resp = post(web, "/settings/risk/save", "max_order_notional=2500&max_position_pct=25")
    assert "max order notional 5000 to 2500" in location(resp)
    assert "review=" not in location(resp)
    text = web.risk_path.read_text()
    assert text == RISK.replace("5000", "2500")  # comments and layout kept
    assert RiskLimits.load(web.risk_path).max_order_notional == 2500
    assert [s.max_order_notional for s in saved] == [2500]
    [event] = journal.events(kind="risk_changed")
    assert event.payload["changes"][0]["looser"] is False
    assert "risk limits changed by web:local" in cli.summarize(event)
    assert "Nothing changed." in location(
        post(web, "/settings/risk/save", "max_order_notional=2500")
    )


def test_loosening_a_risk_limit_shows_the_change_and_wants_the_box(tmp_path):
    from opentrader.governance import RiskLimits

    web, _, saved = risk_app(tmp_path)
    resp = post(web, "/settings/risk/save", "max_order_notional=4000&max_position_pct=40")
    where = location(resp)
    assert where.startswith("/settings/risk?review=") and web.risk_path.read_text() == RISK
    token = where.split("review=")[1]
    page = get(web, where).body
    assert "This loosens 1 limit." in page and 'name="confirm" value="1" required' in page
    assert '<td data-label="Limit">Max position (%)</td>' in page and "looser" in page
    assert "tighter" in page  # the other change in the same save
    resp = post(web, "/settings/risk/confirm", f"review={token}")
    assert "tick the box" in location(resp) and web.risk_path.read_text() == RISK and not saved
    resp = post(web, "/settings/risk/confirm", f"review={token}&confirm=1")
    assert "Saved to" in location(resp)
    limits = RiskLimits.load(web.risk_path)
    assert (limits.max_order_notional, limits.max_position_pct) == (4000, 40)
    assert "# dollars per order" in web.risk_path.read_text()
    assert "is gone" in location(post(web, "/settings/risk/confirm", f"review={token}&confirm=1"))


def test_two_confirms_of_one_risk_review_save_once(tmp_path):
    web, journal, _ = risk_app(tmp_path)
    token = location(post(web, "/settings/risk/save", "max_position_pct=40")).split("review=")[1]
    replies = []

    class Racing(dict):
        """The second click arrives while the first has just read the review."""

        def _race(self):
            if not replies:
                replies.append("racing")
                replies[0] = location(post(web, "/settings/risk/confirm", body))

        def get(self, *args):
            value = super().get(*args)
            self._race()
            return value

        def pop(self, *args):
            value = super().pop(*args)
            self._race()
            return value

    body = f"review={token}&confirm=1"
    web._risk_reviews = Racing(web._risk_reviews)
    first = location(post(web, "/settings/risk/confirm", body))
    assert sorted("Saved to" in r for r in (first, *replies)) == [False, True]
    assert len(journal.events(kind="risk_changed")) == 1


def test_risk_edits_keep_the_hard_caps_and_live_stays_cli_only(tmp_path):
    from opentrader.governance import RiskLimits

    web, _, saved = risk_app(tmp_path)
    resp = post(web, "/settings/risk/save", "max_order_notional=2000000")
    where = location(resp)
    assert "max_order_notional can be at most 1000000 (a hard limit)" in where
    assert 'value="2000000"' in get(web, where.split("&msg=")[0]).body  # what you typed stays
    for bad, why in (("max_open_positions=2.5", "whole number"), ("price_band_pct=-1", "")):
        assert "Not saved" in location(post(web, "/settings/risk/save", bad)), why
    assert web.risk_path.read_text() == RISK and not saved
    # turning live off is a tightening; turning it back on is for the terminal
    post(web, "/settings/risk/save", "allow_live=false")
    assert RiskLimits.load(web.risk_path).allow_live is False
    page = get(web, "/settings/risk").body
    assert 'name="allow_live"' not in page and "turned back on only in risk.toml" in page
    resp = post(web, "/settings/risk/save", "allow_live=true")
    assert "can't be turned back on from the browser" in location(resp)
    assert RiskLimits.load(web.risk_path).allow_live is False
    assert "opentrader live enable" in page and "Live trading is off for every account" in page


def test_a_risk_review_is_refused_when_the_file_changed_meanwhile(tmp_path):
    web, _, _ = app(tmp_path)
    web.risk_path = tmp_path / "risk.toml"  # no file yet: the defaults
    where = location(post(web, "/settings/risk/save", "max_order_notional=20000"))
    web.risk_path.write_text("max_order_notional = 100\n")
    resp = post(web, "/settings/risk/confirm", f"review={where.split('review=')[1]}&confirm=1")
    assert "changed since" in location(resp)
    assert web.risk_path.read_text() == "max_order_notional = 100\n"


@pytest.mark.usefixtures("old_quotes_ok")
def test_a_saved_risk_limit_reaches_the_open_chat(monkeypatch, tmp_path, old_quotes_ok):
    web, _ = ui(monkeypatch, tmp_path, order_turns())
    assert web.risk_path == old_quotes_ok
    web.chat.send("buy 4 abc")
    assert wait_for(lambda: asks(web))
    web.chat.answer(asks(web)[0].ask_id, False)
    web.chat.join(5)
    assert web.chat.desk.gate.risk.limits.max_order_notional == 10000
    post(web, "/settings/risk/save", "max_order_notional=5")
    assert web.chat.desk.gate.risk.limits.max_order_notional == 5
    assert "check_quote_age = false" in old_quotes_ok.read_text()


# -- the inbox in the title, and notifications ------------------------------------------------


def test_waiting_tickets_show_in_the_title_and_the_poll(tmp_path):
    import json

    web, journal, _ = app(tmp_path)
    assert "<title>Home · opentrader</title>" in get(web, "/").body
    ticket = queue_ticket(journal)
    for path in ("/", "/trades", "/settings"):
        assert "<title>(1) " in get(web, path).body, path
    data = json.loads(get(web, "/inbox/poll").body)
    assert data["n"] == 1 and data["tickets"][0]["id"] == ticket
    assert "BUY 10 AAPL" in data["tickets"][0]["what"]
    assert get(web, "/inbox/poll", cookie=False).status == 401
    inbox = get(web, "/signals").body
    assert '<button type="button" class="small" data-notify hidden>' in inbox
    assert "<script>" not in inbox.split("</style>")[1]  # still one script, our own file


def test_the_script_notifies_once_per_ticket_and_guards_storage(tmp_path):
    web, _, _ = app(tmp_path)
    script = get(web, "/app.js").body
    assert 'fetch("/inbox/poll"' in script and "Notification.requestPermission()" in script
    assert "try { return localStorage.getItem(k); } catch (e) { return null; }" in script
    assert "try { localStorage.setItem(k, v); } catch (e) {}" in script
    assert "!before.has(t.id)" in script and "tag: t.id" in script
    assert 'document.title = (n ? `(${n}) ` : "") + title;' in script


# -- chats: rename, delete, older --------------------------------------------------------------


def saved_chats(tmp_path, n):
    from datetime import timedelta

    from opentrader.surfaces.chat import ChatStore

    store = ChatStore(tmp_path / "chats")
    for i in range(n):
        when = (NOW - timedelta(hours=i)).isoformat()
        store.save({"id": f"{i:012x}", "title": f"chat {i}", "updated": when, "entries": []})
    return store


def test_the_sidebar_lists_30_chats_and_links_the_older_ones(tmp_path):
    from opentrader.surfaces.chat import WebChat

    store = saved_chats(tmp_path, 34)
    web, _, _ = app(tmp_path)
    web.chat = WebChat(lambda c: None, str, store=store)
    side = get(web, "/trades").body.split('<main class="center"')[0]
    assert "chat 29" in side and "chat 30" not in side
    assert '<a href="/chats#older">Older chats (4)</a>' in side
    page = get(web, "/chats").body
    assert '<h2 id="older">Older chats (4)</h2>' in page and "chat 33" in page
    assert page.count('action="/chat/rename"') == 34


def test_rename_and_delete_a_chat(tmp_path):
    from opentrader.surfaces.chat import WebChat

    store = saved_chats(tmp_path, 3)
    web, _, _ = app(tmp_path)
    web.chat = WebChat(lambda c: None, str, store=store)
    first = f"{0:012x}"
    resp = post(web, "/chat/rename", f"id={first}&title=++NVDA+%3Cplan%3E++&back=/chats")
    assert location(resp) == "/chats?msg=Renamed it NVDA <plan>."
    assert [s.title for s in store.list()] == ["NVDA <plan>", "chat 1", "chat 2"]  # same order
    assert "Type a name" in location(post(web, "/chat/rename", f"id={first}&title=+"))
    assert "isn't saved" in location(post(web, "/chat/rename", "id=../x&title=x"))
    # delete asks first, then posts
    page = get(web, f"/chats?delete={0:012x}").body
    assert 'Delete "NVDA &lt;plan&gt;"?' in page and 'action="/chat/delete"' in page
    resp = post(web, "/chat/delete", f"id={first}&back=/chats")
    assert location(resp) == "/chats?msg=Deleted."
    assert [s.title for s in store.list()] == ["chat 1", "chat 2"]


def test_renaming_the_open_chat_lasts(tmp_path):
    from opentrader.runtime.engine import TurnResult
    from opentrader.surfaces.chat import ChatStore, WebChat

    class Desk:
        model = "m:1"
        gate = None
        broker = None
        playbook = None
        session = type("S", (), {"messages": [{"role": "system", "content": "s"}]})()

        class engine:  # noqa: N801
            @staticmethod
            def run(session, text):
                return TurnResult("ok", (), 1, "answered")

    store = ChatStore(tmp_path / "chats")
    chat = WebChat(lambda c: Desk, str, store=store)
    chat.send("first question")
    chat.join(5)
    cid = chat.state().chat_id
    assert chat.rename(cid, "My plan") == "Renamed it My plan."
    assert chat.state().title == "My plan"
    chat.send("second")
    chat.join(5)
    assert [s.title for s in store.list()] == ["My plan"]
    chat.reset()
    assert chat.state().title == ""
    chat.open(cid)
    assert chat.state().title == "My plan"
    web, _, _ = app(tmp_path)
    web.chat = chat
    body = get(web, "/").body
    assert 'action="/chat/rename#chat"' in body and 'value="My plan"' in body
    assert '<span class="muted">open now</span>' in get(web, "/chats").body
    assert 'Delete "My plan' not in get(web, f"/chats?delete={cid}").body


# -- retrying a failed signal --------------------------------------------------------------------


def failing_loop(journal, fail=True):
    from opentrader.triggers.config import AutomationConfig
    from opentrader.triggers.runner import Agent, Automation

    runs = []

    def make_agent(playbook, model, origin, budget):
        runs.append(origin)
        if fail:
            raise ConnectionError("ollama is not running")

        class engine:  # noqa: N801
            @staticmethod
            def run(session, prompt):
                from opentrader.runtime.engine import TurnResult

                return TurnResult("No trade: too extended.", (), 1, "answered")

        return Agent(engine, None)

    return Automation(journal, AutomationConfig(), make_agent), runs


def test_a_failed_signal_can_be_retried_through_the_loop(tmp_path):
    web, journal, _ = app(tmp_path)
    SignalQueue(journal).submit(manual_signal("s1", "AAPL", Side.BUY, NOW))
    loop, runs = failing_loop(journal)
    for _ in range(4):
        loop.run_once()
    assert len(runs) == 3 and loop.signals.unhandled() == []
    page = get(web, "/signals").body
    assert "The agent couldn&#x27;t finish it: ConnectionError: ollama is not running." in page
    assert 'action="/signals/retry"' in page and 'name="signal" value="s1"' in page
    resp = post(web, "/signals/retry", "signal=s1")
    assert "Queued buy AAPL again" in location(resp)
    [event] = journal.events(kind="signal_retry")
    assert event.payload["by"] == "web:local" and "retried by web:local" in cli.summarize(event)
    assert [s.signal_id for s in SignalQueue(journal).unhandled()] == ["s1"]
    assert "The signal loop hands it to the agent next." in get(web, "/signals").body
    assert "already waiting" in location(post(web, "/signals/retry", "signal=s1"))
    # the loop takes it again, with three fresh tries
    loop.run_once()
    loop.run_once()
    assert len(runs) == 5 and [s.signal_id for s in loop.signals.unhandled()] == ["s1"]
    ok_loop, ok_runs = failing_loop(journal, fail=False)
    ok_loop.run_once()
    assert ok_runs == ["signal:s1"] and ok_loop.signals.unhandled() == []
    assert "didn't fail" in location(post(web, "/signals/retry", "signal=s1"))
    assert 'action="/signals/retry"' not in get(web, "/signals").body
    assert "isn't in the journal" in location(post(web, "/signals/retry", "signal=nope"))


def test_a_signal_that_queued_a_ticket_is_never_retried(tmp_path):
    web, journal, _ = app(tmp_path)
    queue = SignalQueue(journal)
    signal = manual_signal("s2", "AAPL", Side.BUY, NOW)
    queue.submit(signal)
    journal.record("queued", {"origin": "signal:s2"}, ticket_id="t-1")
    queue.failed(signal, "boom")
    queue.mark_handled(signal, "boom (after queuing a ticket)", [], failed=True)
    assert queue.retryable() == set()
    resp = post(web, "/signals/retry", "signal=s2")
    assert "put a ticket in the inbox" in location(resp)
    assert journal.events(kind="signal_retry") == []
    assert queue.unhandled() == []


# -- the user's own orders: the order ticket, stops and targets, options ----------------------


def review_token(resp):
    location = dict(resp.headers)["Location"]
    assert "review=" in location, location
    return urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["review"][0]


def flash(resp):
    return urllib.parse.unquote(dict(resp.headers)["Location"])


def ticket(web, **fields):
    form = {"kind": "order", "page": "ABC", "side": "buy", "order_type": "market", **fields}
    return post(web, "/trade/preview", urllib.parse.urlencode(form))


def paper_orders(tmp_path):
    from opentrader.builtin.csvdata import CsvMarketData

    broker = PaperBroker(CsvMarketData(tmp_path), state_path=tmp_path / "paper.json")
    return broker, broker.orders()


@pytest.mark.usefixtures("old_quotes_ok")
def test_the_order_ticket_reviews_then_places_through_the_gate(monkeypatch, tmp_path):
    from opentrader.governance import StandingRules

    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    # a standing rule that covers this order: a click on the ticket is the approval, as a
    # `y` at the terminal is, and no rule approves it instead
    StandingRules(journal).add(D(5000))
    page = get(web, "/symbol?s=ABC").body
    assert 'action="/trade/preview"' in page and "Trade ABC" in page
    resp = ticket(web, quantity="4", stop_loss="9", take_profit="12", note="breakout")
    token = review_token(resp)
    # a review sends nothing and journals nothing
    assert not [e for e in journal.events() if e.kind in ("proposal", "approval", "order")]
    page = get(web, f"/symbol?s=ABC&review={token}").body
    assert "Order ticket · ABC." in page and "Nothing is sent until you approve" in page
    assert "<dt>Price</dt><dd>10.50</dd>" in page and "<dt>Cost</dt><dd>$42.00</dd>" in page
    assert "<dt>At risk</dt><dd>$6.00</dd>" in page and "0.01% of equity" in page
    assert "<dt>Reward</dt><dd>1.0R</dd>" in page and "Risk checks (17)" in page
    assert 'action="/trade/confirm"' in page and 'name="real_money"' not in page
    resp = post(web, "/trade/confirm", f"review={token}")
    assert "Bought 4 ABC at 10.50." in flash(resp), flash(resp)
    [proposal] = journal.events(kind="proposal")
    assert proposal.payload["intent"]["source"] == "user"
    assert proposal.payload["intent"]["time_in_force"] == "gtc"  # protective: outlives the day
    [approval] = journal.events(kind="approval")
    assert approval.payload["approval"]["approved_by"] == "web:local"
    assert {e.kind for e in journal.events(ticket_id=proposal.ticket_id)} >= {
        "proposal",
        "risk_check",
        "approval",
        "order",
        "fill",
    }
    # one Approve per review
    resp = post(web, "/trade/confirm", f"review={token}")
    assert "that review is gone" in flash(resp) and len(journal.events(kind="approval")) == 1
    _, orders = paper_orders(tmp_path)
    legs = sorted((o.intent.order_type.value, o.status.value) for o in orders if o.parent_id)
    assert legs == [("limit", "open"), ("stop", "open")]


@pytest.mark.usefixtures("old_quotes_ok")
def test_the_inbox_lists_the_order_tickets_open_reviews(monkeypatch, tmp_path):
    import json
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    assert "Nothing waits for you" in get(web, "/signals").body
    token = review_token(ticket(web, quantity="4", stop_loss="9", take_profit="12"))
    blocked = review_token(ticket(web, quantity="2000"))
    review_token(ticket(web, quantity="1.5"))  # makes no sense: nothing to approve
    page = get(web, "/signals").body
    assert "<h2>From the order ticket</h2>" in page and "Nothing waiting" not in page
    assert page.count("Order ticket · ABC.") == 2 and "expires in 15 min" in page
    assert f'href="/symbol?s=ABC&amp;review={token}#review">Open it on the ABC page' in page
    assert page.count('action="/trade/confirm"') == 1 and 'name="real_money"' not in page
    assert f'name="review" value="{blocked}"' in page and "Change it on its page." in page
    keep = f'name="review" value="{token}"><input type="hidden" name="back" value="/signals">'
    assert page.count(keep) == 2 and 'id="review"' not in page  # Approve and Discard
    # counted in the sidebar, the title and the poll, but never notified: they're the user's
    assert "<title>(2) Signals" in page and '<span class="badge" aria-label="2 signals' in page
    assert "<title>(2) Signals" in get(web, "/signals").body
    poll = json.loads(get(web, "/inbox/poll").body)
    assert poll == {"n": 2, "tickets": []}
    # approved from the inbox: placed once, back on the inbox, saying where it is now
    resp = post(web, "/trade/confirm", f"review={token}&back=%2Fsignals")
    location = dict(resp.headers)["Location"]
    assert location.startswith("/signals?placed=paper-") and "Bought 4 ABC at 10.50." in flash(resp)
    page = get(web, location).body
    [order] = journal.events(kind="order", limit=1)
    assert (
        "Bought 4 ABC at 10.50. It&#x27;s in" not in page
        and 'Bought 4 ABC at 10.50. It\'s in <a href="/trades">Trades</a> under open trades (its '
        "exits under working orders), with its "
        f'<a href="/trades/story?ticket={order.ticket_id}">story</a>.'
        in page
    ), page
    assert page.count("Order ticket · ABC.") == 1 and "<title>(1) Signals" in page
    # the same review from its symbol page: gone
    resp = post(web, "/trade/confirm", f"review={token}&back=%2Fsymbol%3Fs%3DABC")
    assert flash(resp).startswith("/symbol?s=ABC&msg=Nothing placed: that review is gone")
    assert len(journal.events(kind="approval")) == 1
    # discarded from the inbox, back on the inbox
    resp = post(web, "/trade/discard", f"review={blocked}&back=%2Fsignals")
    assert flash(resp) == "/signals?msg=Discarded. Nothing was sent or recorded."
    assert "Nothing waits for you" in get(web, "/signals").body
    # a stop's review counts too; an old one doesn't
    form = "kind=exit&page=ABC&what=stop&order=&price=8"
    stop = review_token(post(web, "/trade/preview", form))
    assert "Add a stop · ABC." in get(web, "/signals").body
    old = datetime.now(UTC) - timedelta(minutes=16)
    web._drafts[stop] = replace(web._drafts[stop], created=old)
    assert json.loads(get(web, "/inbox/poll").body)["n"] == 0
    assert "Nothing waits for you" in get(web, "/signals").body


@pytest.mark.usefixtures("old_quotes_ok")
def test_approve_and_discard_say_where_the_order_is(monkeypatch, tmp_path):
    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    # from the symbol page, back to it
    resp = post(
        web,
        "/trade/confirm",
        f"review={review_token(ticket(web, quantity='4'))}&back=/symbol?s=ABC",
    )
    location = dict(resp.headers)["Location"]
    assert location.startswith("/symbol?s=ABC&placed=paper-"), location
    [order] = journal.events(kind="order", limit=1)
    assert (
        'Bought 4 ABC at 10.50. It\'s in <a href="/trades">Trades</a> under open trades, with '
        f'its <a href="/trades/story?ticket={order.ticket_id}">story</a>.'
    ) in get(web, location).body
    # a resting order: under Open orders
    token = review_token(ticket(web, quantity="2", order_type="limit", limit_price="9"))
    location = dict(post(web, "/trade/confirm", f"review={token}").headers)["Location"]
    page = get(web, location).body
    assert 'is open. It\'s in <a href="/trades">Trades</a> under working orders, with its' in page
    # nothing known, nothing added; a back to another site goes home
    assert "It's in" not in get(web, "/signals?msg=hi&placed=nope").body
    token = review_token(ticket(web, quantity="1"))
    resp = post(web, "/trade/discard", f"review={token}&back=https://evil.example/")
    assert flash(resp) == "/?msg=Discarded. Nothing was sent or recorded."
    assert flash(post(web, "/trade/discard", f"review={token}")).endswith(
        "Nothing discarded: that review was already gone."
    )


def test_signals_and_activity_say_what_goes_there(tmp_path):
    import sys

    from opentrader.surfaces.runner import SignalRunner

    web, _, _ = app(tmp_path)
    page = get(web, "/signals").body
    assert "Signals are trade calls from your sources" in page
    assert "Each one shows here with what became of it." in page
    elsewhere = "Orders from a symbol's order ticket don't go through the loop"
    assert elsewhere in get(web, "/activity").body  # the loop is off here
    web.runner = SignalRunner([sys.executable, "-c", "pass"])
    page = get(web, "/activity").body
    assert "This is the signal loop's log" in page and elsewhere in page
    assert 'class="console"' not in page


def test_the_journal_names_the_order_ticket():
    from opentrader.journal import JournalEvent

    def say(kind, payload):
        return cli.summarize(JournalEvent(1, NOW, "s", kind, None, None, None, payload))

    intent = {
        "side": "buy",
        "quantity": "4",
        "instrument": {"symbol": "ABC"},
        "order_type": "market",
        "rationale": "Entered on the order ticket.",
        "source": "user",
    }
    assert say("proposal", {"intent": intent}) == (
        "buy 4 ABC market from the order ticket (Entered on the order ticket.)"
    )
    closed = {**intent, "side": "sell", "rationale": "closed from the web UI"}
    assert "sell 4 ABC market from Close in the web UI" in say("proposal", {"intent": closed})
    agent = {**intent, "source": "agent", "rationale": "t"}
    assert say("proposal", {"intent": agent}) == "buy 4 ABC market (t)"
    assert say("approval", {"approval": {"approved_by": "web:local"}}) == (
        "approved by web:local (your click in the web UI)"
    )
    assert say("approval", {"approval": {"approved_by": "cli:me"}}) == "approved by cli:me"


@pytest.mark.usefixtures("old_quotes_ok")
def test_dollar_risk_sizes_the_buy_from_the_stop(monkeypatch, tmp_path):
    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    token = review_token(ticket(web, risk="30", stop_loss="9"))
    page = get(web, f"/symbol?s=ABC&review={token}").body
    assert "Sized to risk $30.00: $1.50 a share from 10.5 to the stop, so 20 shares." in page
    assert '<span class="side-buy">BUY</span> 20' in page
    # never past the risk limits: max_order_notional is $10,000, so 952 shares at 10.5
    token = review_token(ticket(web, risk="5000", stop_loss="9"))
    page = get(web, f"/symbol?s=ABC&review={token}").body
    assert "so 3333 shares, cut to 952, the most max order value allows." in page
    assert "Bought 952 ABC" in flash(post(web, "/trade/confirm", f"review={token}"))


@pytest.mark.usefixtures("old_quotes_ok")
def test_a_ticket_the_checks_block_has_no_approve(monkeypatch, tmp_path):
    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    token = review_token(ticket(web, quantity="2000"))
    page = get(web, f"/symbol?s=ABC&review={token}").body
    assert "Blocked: 1 of 17 risk checks failed" in page and "per-order limit" in page
    assert 'action="/trade/confirm"' not in page and "Discard" in page
    assert "Nothing placed: the risk checks blocked" in flash(
        post(web, "/trade/confirm", f"review={token}")
    )
    # a form that makes no sense is shown again with what was typed
    token = review_token(ticket(web, quantity="5", risk="40", stop_loss="9"))
    page = get(web, f"/symbol?s=ABC&review={token}").body
    assert "not ready.</strong> Give the number of shares or the $" in page
    assert 'name="quantity" inputmode="numeric" placeholder="10" value="5"' in page
    for fields, why in [
        ({"side": "sell", "quantity": "1", "stop_loss": "9"}, "To protect shares you hold"),
        ({"quantity": "1", "order_type": "limit"}, "needs its limit price"),
        ({"quantity": "1", "stop_loss": "9", "take_profit": "8"}, "targets go above"),
        ({"quantity": "1.5"}, "whole number"),
    ]:
        token = review_token(ticket(web, **fields))
        assert why in get(web, f"/symbol?s=ABC&review={token}").body, why
    assert not journal.events(kind="proposal")
    assert "Discarded." in flash(post(web, "/trade/discard", f"review={token}"))


@pytest.mark.usefixtures("old_quotes_ok")
def test_add_and_change_a_stop_on_the_paper_broker(monkeypatch, tmp_path):
    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    post(web, "/trade/confirm", f"review={review_token(ticket(web, quantity='4'))}")
    desk = get(web, "/").body
    assert "1 without a stop" in desk and 'href="/symbol?s=ABC&amp;exit=stop#exit">Add stop' in desk
    # the symbol's page offers it once, under the position, not in its table too
    assert get(web, "/symbol?s=ABC").body.count(">Add stop</a>") == 1
    page = get(web, "/symbol?s=ABC&exit=stop").body
    assert "Add a stop</strong>. A sell stop for 4 shares" in page
    form = "kind=exit&page=ABC&what=stop&order=&price=9"
    token = review_token(post(web, "/trade/preview", form))
    page = get(web, f"/symbol?s=ABC&review={token}").body
    assert "SELL</span> 4" in page and "stop 9" in page and "<dt>At risk</dt><dd>$6.00</dd>" in page
    text = flash(post(web, "/trade/confirm", f"review={token}"))
    assert "Order to sell 4 ABC (stop 9) is open." in text, text
    _, orders = paper_orders(tmp_path)
    [old] = [o for o in orders if o.status.value == "open"]
    # change it: the old stop is cancelled, the new one rests
    assert f'order={old.order_id}#exit">Change stop' in get(web, "/").body
    page = get(web, f"/symbol?s=ABC&exit=stop&order={old.order_id}").body
    assert f"It replaces the stop at 9 ({old.order_id})" in page
    form = f"kind=exit&page=ABC&what=stop&order={old.order_id}&price=9.75"
    token = review_token(post(web, "/trade/preview", form))
    page = get(web, f"/symbol?s=ABC&review={token}").body
    assert "Approving cancels first:" in page and f"sell 4 ABC stop 9 ({old.order_id})" in page
    text = flash(post(web, "/trade/confirm", f"review={token}"))
    assert "Order to sell 4 ABC (stop 9.75) is open. It replaces sell 4 ABC stop 9" in text, text
    _, orders = paper_orders(tmp_path)
    status = {o.order_id: (o.status.value, o.intent.stop_price) for o in orders}
    assert status[old.order_id] == ("canceled", D(9))
    assert sorted(v for v in status.values() if v[0] == "open") == [("open", D("9.75"))]
    approvals = [e.payload["approval"]["approved_by"] for e in journal.events(kind="approval")]
    assert approvals == ["web:local"] * 3


@pytest.mark.usefixtures("old_quotes_ok")
def test_stops_and_closes_of_a_position_over_the_per_order_cap(monkeypatch, tmp_path):
    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    for _ in range(2):  # 1,904 shares at 10.50, about $20,000, over the $10,000 an order
        post(web, "/trade/confirm", f"review={review_token(ticket(web, quantity='952'))}")
    form = "kind=exit&page=ABC&what=stop&order=&price=9"
    text = flash(
        post(web, "/trade/confirm", f"review={review_token(post(web, '/trade/preview', form))}")
    )
    assert "Order to sell 1904 ABC (stop 9) is open." in text, text
    _, orders = paper_orders(tmp_path)
    [old] = [o for o in orders if o.status.value == "open"]
    form = f"kind=exit&page=ABC&what=stop&order={old.order_id}&price=9.75"
    text = flash(
        post(web, "/trade/confirm", f"review={review_token(post(web, '/trade/preview', form))}")
    )
    assert "(stop 9.75) is open. It replaces" in text, text
    message = web.close("ABC")
    assert message.startswith("Closing ABC: order") and "Cancelled its 1 exit order" in message


@pytest.mark.usefixtures("old_quotes_ok")
def test_a_new_stop_for_a_bracket_cancels_both_legs_and_says_so(monkeypatch, tmp_path):
    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    fields = {"quantity": "4", "stop_loss": "9", "take_profit": "12"}
    post(web, "/trade/confirm", f"review={review_token(ticket(web, **fields))}")
    _, orders = paper_orders(tmp_path)
    stop = next(o for o in orders if o.intent.order_type.value == "stop")
    form = f"kind=exit&page=ABC&what=stop&order={stop.order_id}&price=9.5"
    token = review_token(post(web, "/trade/preview", form))
    page = get(web, f"/symbol?s=ABC&review={token}").body
    assert "sell 4 ABC limit 12" in page and "other exit orders go too" in page
    post(web, "/trade/confirm", f"review={token}")
    _, orders = paper_orders(tmp_path)
    open_now = [
        (o.intent.order_type.value, o.intent.stop_price) for o in orders if o.status.value == "open"
    ]
    assert open_now == [("stop", D("9.5"))]


def test_a_failed_replacement_says_the_position_is_unprotected(tmp_path):
    from opentrader.core import OrderType, TimeInForce
    from opentrader.governance import RiskLimits
    from opentrader.surfaces.trading import UiTrader

    class Flaky(PaperBroker):
        fail = False

        def submit(self, order):
            if self.fail:
                raise ConnectionError("broker down")
            return super().submit(order)

    journal = Journal()
    broker = Flaky(Prices())
    limits = RiskLimits(check_quote_age=False)
    gate = OrderGate(broker, Prices(), journal, limits, approver=lambda t: True)
    gate.propose(OrderIntent("paper:main", Instrument("AAPL"), Side.BUY, D(5)))

    def stop(price):
        return OrderIntent(
            "paper:main",
            Instrument("AAPL"),
            Side.SELL,
            D(5),
            OrderType.STOP,
            stop_price=D(price),
            time_in_force=TimeInForce.GTC,
        )

    old = gate.propose(stop(90)).order
    trader = UiTrader(lambda: gate)
    # the checks block the new one (trading halted): the old stop is never touched
    halt = tmp_path / "HALT"
    gate.halt_path = halt
    halt.touch()
    text = trader.place(stop(95), seen=D(100), cancel_first=[old.order_id])
    assert text.startswith("Not placed, blocked by risk checks: kill_switch")
    assert "unprotected" not in text and broker.orders()[-1].status.value == "open"
    halt.unlink()
    # the price moved more than 2% since the review: nothing is cancelled either
    text = trader.place(stop(95), seen=D(90), cancel_first=[old.order_id])
    assert "the price moved 11.1% since you reviewed it" in text
    assert {o.order_id: o.status.value for o in broker.orders()}[old.order_id] == "open"
    # the broker fails on the new one after the old one was cancelled: the page says so
    broker.fail = True
    text = trader.place(stop(95), seen=D(100), cancel_first=[old.order_id])
    assert "broker down" in text and "WARNING: AAPL is unprotected now" in text
    assert "(sell 5 AAPL stop 90) was cancelled" in text


# -- options on the symbol page ---------------------------------------------------------------


def option_desk(tmp_path, options=True):
    from datetime import date, timedelta

    from opentrader.core import AssetClass, OptionQuote, OptionRight, OrderType
    from opentrader.core.options import occ_symbol, resolve_instrument
    from opentrader.governance import RiskLimits
    from opentrader.surfaces.trading import UiTrader

    soon = date.today() + timedelta(days=30)
    later = soon + timedelta(days=28)

    class Chains(Prices):
        def quote(self, instrument):
            if instrument.option is not None:
                return Quote(instrument, D(2), D("2.2"), D("2.1"), datetime.now(UTC))
            return super().quote(instrument)

        def option_expirations(self, underlying):
            return [date.today() - timedelta(days=1), soon, later, later + timedelta(days=7)]

        def option_chain(self, underlying, expiry):
            out = []
            for strike in range(80, 125, 5):
                for right in (OptionRight.CALL, OptionRight.PUT):
                    inst = resolve_instrument(occ_symbol(underlying, expiry, right, D(strike)))
                    out.append(OptionQuote(inst, D(2), D("2.2"), D("2.1")))
            return out

    data = Chains()
    journal = Journal(check_same_thread=False)
    broker = PaperBroker(data)
    classes = {AssetClass.EQUITY, AssetClass.OPTION} if options else {AssetClass.EQUITY}
    limits = RiskLimits(asset_classes=frozenset(classes), check_quote_age=False)
    contract = occ_symbol("AAPL", soon, OptionRight.CALL, D(100))
    OrderGate(
        broker,
        data,
        journal,
        RiskLimits(
            asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION}), check_quote_age=False
        ),
        approver=lambda t: True,
    ).propose(
        OrderIntent(
            "paper:main",
            resolve_instrument(contract),
            Side.BUY,
            D(1),
            OrderType.LIMIT,
            limit_price=D("2.2"),
        )
    )

    def gate():
        return OrderGate(broker, data, journal, limits, approver=lambda t: True)

    web = WebApp(
        journal,
        snapshot=lambda: cli._read_snapshot(data, broker),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        trading=UiTrader(gate, data=lambda: data, limits=lambda: limits),
        key="k3y",
        port=8700,
    )
    return web, journal, broker, contract


def test_options_show_on_the_stocks_page_and_close_at_the_mid(tmp_path):
    web, journal, broker, contract = option_desk(tmp_path)
    desk = get(web, "/").body
    close = f"/symbol?s=AAPL&amp;opt={contract}&amp;act=close#optticket"
    assert f'href="{close}">Close' in desk
    page = get(web, f"/symbol?s=AAPL&opt={contract}&act=close").body
    assert '<h2 id="options">Options</h2>' in page and "AAPL" in page
    assert page.count("<h3>Expires") == 2  # the nearest two that haven't expired
    assert page.count("<strong>100</strong>") == 2 and "<strong>80</strong>" not in page
    assert "<strong>90</strong>" in page and "<strong>110</strong>" in page  # 5 around 100
    assert (
        'name="side" value="sell"' in page
        and 'name="contracts" inputmode="numeric" required\n    value="1"' in page
    )
    assert 'value="2.10"' in page and "A roll is two tickets" not in page
    form = f"kind=option&page=AAPL&contract={contract}&side=sell&contracts=1&limit_price=2.10"
    token = review_token(post(web, "/trade/preview", form))
    page = get(web, f"/symbol?s=AAPL&review={token}").body
    assert (
        "Option ticket." in page
        and "limit 2.10" in page
        and "<dt>Cost</dt><dd>$210.00</dd>" in page
    )
    text = flash(post(web, "/trade/confirm", f"review={token}"))
    # a limit at the mid rests until a buyer meets it
    assert "Order to sell 1 AAPL" in text and "call (limit 2.10) is open." in text, text
    [resting] = [o for o in broker.orders() if o.status.value == "open"]
    assert resting.intent.limit_price == D("2.10") and resting.intent.time_in_force.value == "day"
    page = get(web, "/symbol?s=AAPL").body
    assert resting.order_id in page  # the stock's page lists its contracts' orders
    approval = journal.events(kind="approval")[-1].payload["approval"]
    assert approval["approved_by"] == "web:local"
    # the chain's Buy opens a ticket for a new contract
    buy = get(web, f"/symbol?s=AAPL&opt={contract}&act=buy").body
    assert 'name="side" value="buy"' in buy and 'value="2.10"' in buy


def test_roll_says_it_is_two_tickets_and_options_off_shows_no_chain(tmp_path):
    web, _, _, contract = option_desk(tmp_path)
    page = get(web, f"/symbol?s=AAPL&opt={contract}&act=roll").body
    assert "A roll is two tickets here." in page and 'name="roll" value="1"' in page
    web, _, _, contract = option_desk(tmp_path, options=False)
    page = get(web, "/symbol?s=AAPL").body
    assert "<h3>Expires" not in page and "add &quot;option&quot; to asset_classes" in page
    # a close is still reviewed, and the gate blocks it
    form = f"kind=option&page=AAPL&contract={contract}&side=sell&contracts=1&limit_price=2.10"
    token = review_token(post(web, "/trade/preview", form))
    assert "option is not allowed" in get(web, f"/symbol?s=AAPL&review={token}").body
    # a contract on another stock is refused
    form = form.replace("page=AAPL", "page=MSFT")
    token = review_token(post(web, "/trade/preview", form))
    assert "That contract isn&#x27;t on MSFT." in get(web, f"/symbol?s=MSFT&review={token}").body


def test_trade_posts_keep_the_site_checks(tmp_path):
    web, journal, _, _ = option_desk(tmp_path)
    body = b"kind=order&page=AAPL&side=buy&quantity=1"
    assert web.handle("POST", "/trade/preview", {**HOST}, body).status == 401
    headers = {**HOST, "cookie": "opentrader_ui_8700=k3y", "origin": "https://evil.example"}
    assert web.handle("POST", "/trade/preview", headers, body).status == 403
    assert web.handle("POST", "/trade/confirm", {**headers, "host": "evil:8700"}, b"").status == 403
    assert not web._drafts


@pytest.mark.usefixtures("old_quotes_ok")
def test_a_new_target_never_cancels_a_stop(monkeypatch, tmp_path):
    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    fields = {"quantity": "4", "stop_loss": "9", "take_profit": "12"}
    post(web, "/trade/confirm", f"review={review_token(ticket(web, **fields))}")
    _, orders = paper_orders(tmp_path)
    target = next(o for o in orders if o.intent.order_type.value == "limit")
    assert "exit=target#exit" not in get(web, "/symbol?s=ABC").body  # no Add target
    form = f"kind=exit&page=ABC&what=target&order={target.order_id}&price=13"
    token = review_token(post(web, "/trade/preview", form))
    page = get(web, f"/symbol?s=ABC&review={token}").body
    assert "a new target would cancel the stop. The stop stays" in page
    assert 'action="/trade/confirm"' not in page
    _, after = paper_orders(tmp_path)
    assert [o.status for o in after] == [o.status for o in orders]


# -- the journal: filters and pages -----------------------------------------------------------


def _links(body):
    import re
    from html import unescape

    return {
        m.group(2): unescape(m.group(1))
        for m in re.finditer(r'<a href="(/results/log\?[^"]*)" rel="(prev|next)"', body)
    }


def test_journal_pages_older_and_newer(tmp_path):
    web, journal, _ = app(tmp_path)
    for i in range(250):
        journal.record("note", {"symbol": "AAPL" if i % 2 else "MSFT", "i": i})
        journal.record("model_turn", {"tool_calls": [], "text": "hm"})  # hidden unless asked
    first = get(web, "/results/log").body
    assert first.count("<tr>") == 101 and "Older" in first  # a header row and 100 events
    assert set(_links(first)) == {"next"}
    second = get(web, _links(first)["next"]).body
    assert set(_links(second)) == {"prev", "next"} and "Newest" in second
    third = get(web, _links(second)["next"]).body
    assert third.count("<tr>") == 51 and set(_links(third)) == {"prev"}
    back = get(web, _links(third)["prev"]).body
    assert back.count("<tr>") == 101
    assert _links(back)["next"] == _links(second)["next"]  # the same page as before
    shown = get(web, "/results/log?all=1").body
    assert "model_turn" in shown and "model_turn" not in first.split("<table")[1]


def test_journal_filters_by_kind_symbol_and_day(tmp_path):
    from datetime import timedelta

    web, journal, _ = app(tmp_path)
    clock = {"now": datetime(2026, 10, 1, 16, tzinfo=UTC)}
    journal._clock = lambda: clock["now"]
    for day in range(10):
        clock["now"] = datetime(2026, 10, 1, 16, tzinfo=UTC) + timedelta(days=day)
        journal.record("signal", {"signal": manual_signal(f"s{day}", "NVDA", Side.BUY, NOW)})
        journal.record("halted", {"by": "me"})
    body = get(web, "/results/log?kind=signal&symbol=nvda&from=2026-10-03&to=2026-10-05").body
    rows = body.split("<table")[1]
    assert rows.count("<tr>") == 4 and "halted" not in rows
    assert "Oct 05" in rows and "Oct 06" not in rows and "Oct 02" not in rows
    assert (
        "naming NVDA" in body
        and 'value="NVDA"' in body
        and '<option value="signal" selected' in body
    )
    assert "Nothing matches" in get(web, "/results/log?symbol=AAPL").body
    assert "Nothing matches" in get(web, "/results/log?from=2027-01-01").body
    # nonsense is ignored, not an error
    for q in ("kind=<x>", "symbol=<x>", "from=yesterday", "older=abc", "newer=-1"):
        assert get(web, f"/results/log?{q}").status == 200, q
    for q in ("older=%C2%B2", "newer=%D9%A3", f"older={10**30}", f"newer={10**30}"):
        assert get(web, f"/results/log?{q}").status == 200, q
    assert "&lt;x&gt;" not in get(web, "/results/log?kind=<x>").body


def test_journal_stays_fast_on_a_long_journal(tmp_path):
    """100,000 events: each page is a handful of indexed queries, not a scan."""
    import json
    import time
    from datetime import timedelta

    web, journal, _ = app(tmp_path)
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    kinds = ["model_turn", "note", "memo", "order_note", "mark"]
    rows = [
        (
            (t0 + timedelta(minutes=i)).isoformat(),
            "s",
            kinds[i % 5],
            None,
            f"t-{i // 5}",
            None,
            json.dumps({"symbol": "RARE" if i % 997 == 0 else "AAPL", "tool_calls": []}),
        )
        for i in range(100_000)
    ]
    with journal._db:
        journal._db.executemany(
            "INSERT INTO events (ts, session_id, kind, account_ref, ticket_id, order_id, payload)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    get(web, "/results/log?symbol=RARE")  # the first symbol query notes every event's symbols
    statements = []
    journal._db.set_trace_callback(statements.append)
    pages = [
        "/results/log",
        "/results/log?older=50000",
        "/results/log?newer=50000",
        "/results/log?symbol=RARE",
        "/results/log?symbol=AAPL&older=60000",
        "/results/log?kind=memo&from=2026-02-01&to=2026-02-10",
        "/results/log?all=1&older=1000",
    ]
    for path in pages:
        statements.clear()
        start = time.perf_counter()
        body = get(web, path).body
        took = time.perf_counter() - start
        assert "<table" in body, path
        assert len(statements) <= 12, (path, statements)
        assert took < 0.5, (path, took)
    journal._db.set_trace_callback(None)


# -- the theme and the login key --------------------------------------------------------------


def test_theme_cookie_sets_the_page_theme(tmp_path):
    web, _, _ = app(tmp_path)
    page = get(web, "/").body
    assert page.startswith('<!doctype html><html lang="en"><head>')  # auto: follow the OS
    assert "prefers-color-scheme: dark" in page and ':root[data-theme="dark"]' in page
    assert 'value="auto" aria-pressed="true"' in page
    resp = post(web, "/theme", "theme=dark&back=/journal")
    assert resp.status == 303 and dict(resp.headers)["Location"] == "/results/log"
    cookie = dict(resp.headers)["Set-Cookie"]
    assert cookie.startswith("opentrader_theme=dark;") and "SameSite=Strict" in cookie
    dark = web.handle(
        "GET", "/results/log", {**HOST, "cookie": "opentrader_ui_8700=k3y; opentrader_theme=dark"}
    )
    assert dark.body.startswith('<!doctype html><html lang="en" data-theme="dark">')
    assert 'value="dark" aria-pressed="true"' in dark.body
    # the locked page is drawn in it too; nonsense is ignored
    locked = web.handle("GET", "/", {**HOST, "cookie": "opentrader_theme=light"})
    assert locked.status == 401 and 'data-theme="light"' in locked.body
    odd = web.handle(
        "GET", "/", {**HOST, "cookie": 'opentrader_ui_8700=k3y; opentrader_theme="><x'}
    )
    assert odd.body.startswith('<!doctype html><html lang="en"><head>')
    assert "Max-Age=0" in dict(post(web, "/theme", "theme=auto").headers)["Set-Cookie"]
    assert "Set-Cookie" not in dict(post(web, "/theme", "theme=pink").headers)
    # a form post from another site is refused, as for every other action
    assert post(web, "/theme", "theme=dark", origin="https://evil.example").status == 403
    assert "Appearance" in get(web, "/settings").body


def test_locked_tabs_say_how_to_get_the_link(tmp_path):
    web, _, _ = app(tmp_path)
    body = get(web, "/", cookie=False).body
    assert "run <code>opentrader ui</code>" in body and "--new-key" in body


def test_login_key_is_kept_private_and_stable(tmp_path):
    import os

    from opentrader.surfaces.web import login_key

    path = tmp_path / "home" / "ui.key"
    key, note = login_key(path)
    assert len(key) >= 32 and "saved in" in note
    assert owner_only(path)
    assert login_key(path) == (key, "")  # the next run: same key, nothing to say
    rotated, note = login_key(path, new=True)
    assert rotated != key and "new login key" in note and login_key(path)[0] == rotated
    if MODES_APPLY:  # a POSIX file mode; Windows has none
        os.chmod(path, 0o644)  # readable by others: not used
        loose, note = login_key(path)
        assert loose != rotated and "read by others" in note
        assert owner_only(path)
    path.write_text("short")
    os.chmod(path, 0o600)
    assert "didn't hold a key" in login_key(path)[1]
    path.unlink()
    path.symlink_to(tmp_path / "elsewhere")
    assert "a link" in login_key(path)[1] and not path.is_symlink()
    assert [p.name for p in path.parent.iterdir()] == ["ui.key"]  # no temp files left


def test_ui_uses_the_saved_key(monkeypatch, tmp_path, isolated_home, capsys):
    from opentrader.surfaces import web as web_module

    started = []

    class Server:
        def __init__(self, app, port):
            self.app = app
            self.login_url = f"http://127.0.0.1:{port}/login?key={app.key}"
            started.append(app.key)

        def start(self):
            raise KeyboardInterrupt  # stop at once

        def stop(self):
            pass

    monkeypatch.setattr(web_module, "WebServer", Server)
    argv = ["ui", "--journal", str(tmp_path / "j.db"), "--no-browser", "--no-signals"]
    for extra in ([], [], ["--new-key"]):
        try:
            cli.main([*argv, *extra])
        except KeyboardInterrupt:
            pass
    assert started[0] == started[1] != started[2]
    assert (isolated_home / "ui.key").read_text().strip() == started[2]
    out = capsys.readouterr().out
    assert "made a new login key" in out


# -- results: curves, the calendar and symbols ------------------------------------------------


def _traded_journal(journal, snapshots=True):
    """Two AAPL trades (a win and a loss) and an MSFT win, closed on two days, with equity
    snapshots: the way the gate records them."""
    from datetime import timedelta

    from opentrader.core import Order, OrderStatus
    from opentrader.journal import trade_results

    clock = {"now": NOW - timedelta(days=3)}
    journal._clock = lambda: clock["now"]
    n = 0

    def fill(symbol, side, qty, price):
        nonlocal n
        n += 1
        intent = OrderIntent("paper:main", Instrument(symbol), side, D(qty))
        order = Order(f"o-{n}", intent, OrderStatus.FILLED, D(qty), D(price))
        journal.record("order", {"order": order}, order_id=f"o-{n}", account_ref="paper:main")
        journal.record(
            "fill",
            {"quantity": str(qty), "price": str(price)},
            order_id=f"o-{n}",
            account_ref="paper:main",
        )

    def snap(equity):
        if snapshots:
            journal.record("equity_snapshot", {"equity": equity}, account_ref="paper:main")

    snap("10000")
    fill("AAPL", Side.BUY, 10, 100)
    fill("AAPL", Side.SELL, 10, 110)  # +100
    fill("MSFT", Side.BUY, 5, 200)
    clock["now"] = NOW - timedelta(days=1)
    snap("10100")
    fill("MSFT", Side.SELL, 5, 210)  # +50
    fill("AAPL", Side.BUY, 10, 100)
    fill("AAPL", Side.SELL, 10, 97)  # -30
    clock["now"] = NOW
    snap("10120")
    return trade_results(journal)


def test_results_show_curves_a_calendar_and_symbols(tmp_path):
    import re

    web, journal, _ = app(tmp_path)
    results = _traded_journal(journal)
    assert {k: (g.trades, g.pnl) for k, g in results.by_symbol().items()} == {
        "AAPL": (2, D(70)),
        "MSFT": (1, D(50)),
    }
    body = get(web, "/results").body
    assert 'aria-label="equity of paper:main"' in body and "$10,100.00" in body
    assert 'aria-label="realized P&amp;L, added up"' in body and "break-even" in body
    assert body.count(' wide" viewBox') == 2 and body.count(' narrow" viewBox') == 2
    assert "data-points=" in body  # hover values for the script
    # the calendar: this month, with the two days' P&L
    month = datetime.now(MARKET_TZ).strftime("%B %Y")
    assert f"<caption>{month}" in body
    days = results.by_day(MARKET_TZ)
    assert sorted(days.values()) == [D(20), D(100)]
    assert 'class="day good' in body and "$100.00" in body
    # by symbol: trades, won, win rate and P&L, best first
    table = body.split("<h2>By symbol</h2>")[1].split("</table>")[0]
    rows = re.findall(r"<tr>(.*?)</tr>", table)
    assert "AAPL" in rows[1] and "50%" in rows[1] and "+$70.00" in rows[1]
    assert "MSFT" in rows[2] and "100%" in rows[2]


def test_results_window_and_the_month_grid(tmp_path):
    from opentrader.surfaces.charts import pnl_calendar

    web, journal, _ = app(tmp_path)
    _traded_journal(journal)
    web.journal = journal
    body = get(web, "/results?days=7").body
    assert "Equity · paper:main" in body
    cal = pnl_calendar(2026, 2, {})
    assert "<caption>February 2026" in cal and cal.count("<tr>") == 6  # head and 5 weeks
    web, journal, _ = app(tmp_path)
    _traded_journal(journal, snapshots=False)
    body = get(web, "/results").body
    assert "No equity snapshots in this window" in body and "Realized P&amp;L" in body
    from datetime import date

    cal = pnl_calendar(2026, 2, {date(2026, 2, 3): D("-5.25")})
    assert ">-$5</span>" in cal and 'title="-$5.25"' in cal


# -- the symbol page: ranges, intraday bars, live price -------------------------------------


class Feed:
    """Daily bars for 30 sessions and 5-minute bars for the last two, like Yahoo or Alpaca."""

    def __init__(self, intraday=True):
        from datetime import timedelta

        from opentrader.core import Bar, Timeframe

        self.intraday = intraday
        self.asked = []
        day0 = datetime(2026, 9, 1, 20, tzinfo=UTC)
        self.daily = [
            Bar(
                Instrument("NVDA"), Timeframe.D1, day0 + timedelta(days=i), *(D(100 + i),) * 4, D(1)
            )
            for i in range(30)
        ]
        last = self.daily[-1].ts.astimezone(MARKET_TZ).replace(hour=9, minute=30)
        self.minutes = [
            Bar(
                Instrument("NVDA"),
                Timeframe.M5,
                (last - timedelta(days=d)) + timedelta(minutes=5 * i),
                *(D(129) + D(i) / 10,) * 4,
                D(1),
            )
            for d in (1, 0)
            for i in range(78)
        ]

    def quote(self, instrument):
        return Quote(instrument, None, None, D("131.50"), self.daily[-1].ts)

    def bars(self, instrument, timeframe, start, end):
        from opentrader.core import Timeframe

        self.asked.append(timeframe)
        if timeframe is Timeframe.D1:
            return [b for b in self.daily if start <= b.ts <= end]
        if not self.intraday:
            raise ValueError("daily bars only")
        return self.minutes


def test_read_symbol_ranges_and_intraday():
    from opentrader.core import Timeframe
    from opentrader.surfaces.web import read_symbol

    now = Feed().daily[-1].ts
    feed = Feed()
    one = read_symbol(feed, "NVDA", "1D", now)
    assert one.intraday and len(one.bars) == 78 and one.note is None
    assert one.prev_close == D(128)  # the day before the quote's
    assert Timeframe.M5 in feed.asked
    assert len(read_symbol(Feed(), "NVDA", "5D", now).bars) == 156  # both days it has
    assert len(read_symbol(Feed(), "NVDA", "1M", now).bars) == 22
    assert read_symbol(Feed(), "NVDA", "nonsense", now).span == "6M"
    daily_only = Feed(intraday=False)
    one = read_symbol(daily_only, "NVDA", "1D", now)
    assert not one.intraday and len(one.bars) == 22 and "daily bars only" in one.note
    assert daily_only.asked == [Timeframe.D1]  # it didn't ask a feed that said it can't
    failing = Feed()
    failing.minutes = []
    assert "No intraday bars came" in read_symbol(failing, "NVDA", "1D", now).note


def test_symbol_page_has_ranges_hover_and_a_live_price(tmp_path):
    from opentrader.surfaces.web import read_symbol

    feed = Feed()
    now = feed.daily[-1].ts
    web, _, _ = app(tmp_path, snapshot=desk_snapshot)
    web.symbol_data = lambda s, span: read_symbol(feed, s, span, now)
    web.live_quote = lambda s: read_symbol(feed, s, "1M", now)
    body = get(web, "/symbol?s=NVDA").body
    assert '<strong class="chosen" aria-current="true">6M</strong>' in body
    assert 'href="/symbol?s=NVDA&amp;range=1D"' in body
    assert 'class="quote" data-quote="NVDA"' in body and "+3.50 (+2.73%)" in body
    assert "data-points=" in body and '<g class="hover" visibility="hidden">' in body
    day = get(web, "/symbol?s=NVDA&range=1D").body
    assert "NVDA price chart, 1D" in day and ">09:30</text>" in day and ">15:55</text>" in day
    feed.intraday = False
    day = get(web, "/symbol?s=NVDA&range=1D").body
    assert "daily bars only" in day and "last month of daily closes" in day
    poll = get(web, "/symbol/poll?s=nvda")
    assert poll.content_type == "application/json" and "131.50" in poll.body
    assert "+3.50" in poll.body
    assert get(web, "/symbol/poll?s=<x>").status == 404
    assert get(web, "/symbol/poll?s=NVDA", cookie=False).status == 401
    # no script: the same chart, without the hover values
    from opentrader.surfaces.charts import price_chart

    plain = price_chart([now, now], [D(1), D(2)])
    assert "data-points" not in plain and "<polyline" in plain


@pytest.mark.usefixtures("old_quotes_ok")
def test_csv_feed_says_it_has_no_intraday_chart(monkeypatch, tmp_path):
    web, _ = ui(monkeypatch, tmp_path, [])
    body = get(web, "/symbol?s=ABC&range=5D").body
    assert "daily bars only" in body and "10.50" in body
    assert "10.50" in get(web, "/symbol/poll?s=ABC").body


def test_the_notifications_page_lists_destinations_and_sends_tests(tmp_path):
    web, journal, _ = app(tmp_path)
    path = tmp_path / "automation.toml"
    web.automation_path = str(path)
    assert "no automation file yet" in get(web, "/settings/notify").body.lower()
    path.write_text(
        '[[notify]]\nref = "telegram:main"\nchat = "123456789"\nbrief = "09:00"\n\n'
        '[[notify]]\nref = "slack:desk"\nalerts = ["tickets", "fills"]\n\n'
        '[[notify]]\nref = "email:me"\nto = "you@example.com"\n'
    )
    page = get(web, "/settings/notify").body
    assert '<strong class="chosen" aria-current="page">Notifications</strong>' in page
    assert "telegram:main" in page and "chat 123456789" in page
    assert "slack:desk" in page and "the webhook&#x27;s channel" in page
    assert "you@example.com" in page and "09:00 New York time, market days" in page
    assert "tickets waiting in the inbox; orders that filled" in page
    assert "Only Telegram has Approve buttons" in page
    assert "Send test" not in page  # no sender in this UI: the CLI command instead
    assert "opentrader notify test" in page

    sent = []

    def notify_test(ref):
        sent.append(ref)
        if ref == "email:me":
            return [("email:me", "the server refused the user name or password")]
        return [(r, None) for r in ([ref] if ref else ["telegram:main", "slack:desk"])]

    web.notify_test = notify_test
    page = get(web, "/settings/notify").body
    assert page.count('<button class="small">Send test</button>') == 3
    assert '<input type="hidden" name="ref" value="slack:desk">' in page
    assert "Send a test to all" in page
    assert "Sent a test to slack:desk." in location(
        post(web, "/settings/notify/test", "ref=slack:desk")
    )
    said = location(post(web, "/settings/notify/test", "ref=email:me"))
    assert "email:me: couldn't send, the server refused" in said
    assert "Sent a test to telegram:main. Sent a test to slack:desk." in location(
        post(web, "/settings/notify/test", "")
    )
    assert sent == ["slack:desk", "email:me", None]

    journal.record(
        "notify_failed",
        {"kind": "test", "ref": "email:me", "error": "token=abcdefghijklmnopqrstuvwxyz123456"},
    )
    journal.record("notify_sent", {"kind": "fills", "ref": "slack:desk", "title": "Filled: AAPL"})
    page = get(web, "/settings/notify").body
    assert "Recent" in page and "Filled: AAPL" in page and "failed:" in page
    assert "abcdefghijklmnopqrstuvwxyz123456" not in page
    assert "k3y" not in page  # the login key is never in a link
    assert "/settings/notify" in get(web, "/settings").body
    assert "Notifications</a>" in get(web, "/settings/automation").body


def test_a_send_test_that_raises_is_shown_not_crashed(tmp_path):
    web, _, _ = app(tmp_path)
    path = tmp_path / "automation.toml"
    path.write_text('[[notify]]\nref = "slack:desk"\n')
    web.automation_path = str(path)

    def broken(ref):
        raise ValueError("bad file")

    web.notify_test = broken
    assert "Not sent: bad file" in location(post(web, "/settings/notify/test", "ref=slack:desk"))


def test_crypto_pairs_get_the_order_ticket_and_stop_limit_stops(monkeypatch, tmp_path):
    risk = tmp_path / "crypto-risk.toml"
    risk.write_text(
        'check_quote_age = false\nasset_classes = ["equity", "crypto"]\nmax_crypto_pct = 50\n'
    )
    monkeypatch.setenv("OPENTRADER_RISK", str(risk))
    web, journal = ui(monkeypatch, tmp_path, [], str(tmp_path / "paper.json"))
    (tmp_path / "BTC").mkdir()  # CSV data names a file by its symbol: BTC/USD.csv
    (tmp_path / "BTC" / "USD.csv").write_text(
        "date,open,high,low,close,volume\n2026-10-14,60000,61000,59000,60000,1\n"
    )
    page = get(web, "/symbol?s=BTC/USD").body
    assert "Trade BTC/USD" in page and 'name="quantity" inputmode="decimal"' in page
    assert "may not fill" in page and 'name="take_profit"' not in page

    def crypto(**fields):
        return ticket(web, page="BTC/USD", **fields)

    token = review_token(crypto(quantity="0.1", take_profit="70000"))
    assert "Crypto takes no target" in get(web, f"/symbol?s=BTC/USD&review={token}").body
    token = review_token(crypto(quantity="0.1", stop_loss="57000"))
    page = get(web, f"/symbol?s=BTC/USD&review={token}").body
    assert "The stop is a stop-limit sell" in page and "a sell limit at 55860.00" in page
    assert "<dt>At risk</dt><dd>$414.00</dd>" in page  # to the limit, not the stop
    text = flash(post(web, "/trade/confirm", f"review={token}"))
    assert "Bought 0.1 BTC/USD" in text, text
    _, orders = paper_orders(tmp_path)
    [stop] = [o for o in orders if o.status.value == "open"]
    assert stop.intent.order_type.value == "stop_limit"
    assert (stop.intent.stop_price, stop.intent.limit_price) == (D(57000), D("55860.00"))
    # the Desk shows the stop, with Change stop; the symbol page's form says what it is
    desk = get(web, "/").body
    assert f'exit=stop&amp;order={stop.order_id}#exit">Change stop' in desk
    page = get(web, f"/symbol?s=BTC/USD&exit=stop&order={stop.order_id}").body
    assert "A stop-limit sell for 0.1 coins" in page and "may not fill" in page
    form = f"kind=exit&page=BTC/USD&what=stop&order={stop.order_id}&price=58000"
    token = review_token(post(web, "/trade/preview", form))
    text = flash(post(web, "/trade/confirm", f"review={token}"))
    assert "is open" in text and "It replaces" in text, text
    _, orders = paper_orders(tmp_path)
    [new] = [o for o in orders if o.status.value == "open"]
    assert (new.intent.stop_price, new.intent.limit_price) == (D(58000), D("56840.00"))


def test_the_desk_warns_of_a_crypto_stop_that_wasnt_placed(tmp_path):
    from opentrader.core import resolve_instrument

    btc = resolve_instrument("BTC/USD")
    snap = Snapshot(
        Account("paper:main", "USD", D(50_000), D(56_000), D(50_000)),
        [Position("paper:main", btc, D("0.1"), D(60000))],
        {"BTC/USD": Quote(btc, D(59995), D(60005), D(60000), NOW)},
    )
    web, journal, _ = app(tmp_path, snapshot=lambda: snap)
    failed = {
        "symbol": "BTC/USD",
        "stop_price": "57000",
        "limit_price": "55860.00",
        "state": "failed",
        "error": "ConnectionError: broker unreachable",
    }
    journal.record("protective_stop", failed, account_ref="paper:main", order_id="o-1")
    body = get(web, "/").body
    assert "BTC/USD has no stop.</strong> Its buy filled" in body
    assert "broker unreachable" in body
    assert 'href="/symbol?s=BTC/USD&amp;exit=stop#exit">Add stop' in body
    sold = Snapshot(snap.account, [], snap.quotes)  # sold since: nothing to warn of
    web.snapshot = lambda: sold
    assert "has no stop" not in get(web, "/").body
