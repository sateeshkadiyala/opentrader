"""Signals: one list, one fate per signal, Change on a waiting ticket, and notifications that
start with the strategy and PAPER or LIVE."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import Instrument, OrderIntent, Quote, Side
from opentrader.governance import OrderGate, RiskLimits
from opentrader.journal import Journal
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.triggers import Inbox, SignalQueue, manual_signal
from opentrader.triggers.fates import ENDS, ideas
from opentrader.triggers.notify import headed, headline, ticket_ask, ticket_notice

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)  # a Thursday, noon in New York


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


def signal(queue: SignalQueue, sid: str, symbol: str = "AAPL") -> None:
    queue.submit(manual_signal(sid, symbol, Side.BUY, NOW, entry=D(100), stop=D(95)))


def gate(journal, inbox, limits=None):
    data = Prices()
    limits = limits or RiskLimits(market_gap_pct=D(0))
    return OrderGate(PaperBroker(data), data, journal, limits, queue=inbox.add, clock=journal.clock)


def buy(source: str, qty: str = "10", stop: str | None = "95") -> OrderIntent:
    return OrderIntent(
        "paper:main",
        Instrument("AAPL"),
        Side.BUY,
        D(qty),
        stop_loss=D(stop) if stop else None,
        rationale="breakout",
        source=source,
    )


def fates(journal, now=NOW):
    return {i.key: (i.fate, i.reason) for i in ideas(journal, now)}


def test_every_signal_has_one_fate_said_in_a_sentence():
    journal = Journal(clock=Clock())
    queue, inbox = SignalQueue(journal), Inbox(journal)
    g = gate(journal, inbox)
    for sid in ("new", "passed", "failed", "capped", "blocked", "waits", "ok", "no", "late"):
        signal(queue, sid)
    s = {sid: manual_signal(sid, "AAPL", Side.BUY, NOW) for sid in ("passed", "failed", "capped")}
    queue.mark_handled(s["passed"], "handled", [], reason="Too extended:\n  4% past entry")
    queue.mark_handled(s["failed"], "ConnectionError: ollama down", [], failed=True)
    queue.mark_handled(s["capped"], "skipped: cap", [], failed=True, skipped=True)
    # the guardrails refused the agent's order for this one
    tight = gate(journal, inbox, RiskLimits(market_gap_pct=D(0), max_order_notional=D(50)))
    assert tight.propose(buy("signal:blocked")).outcome == "blocked"
    queue.mark_handled(manual_signal("blocked", "AAPL", Side.BUY, NOW), "handled", [])
    tickets = {sid: g.propose(buy(f"signal:{sid}")).ticket_id for sid in ("waits", "ok", "no")}
    g.propose(buy("signal:late"))
    for sid in ("waits", "ok", "no", "late"):
        queue.mark_handled(manual_signal(sid, "AAPL", Side.BUY, NOW), "handled", [])
    inbox.claim(tickets["ok"], "web:local")
    inbox.resolve(tickets["ok"], "approved", "web:local", "placed as t-x")
    inbox.decline(tickets["no"], "telegram:main:555")
    job = g.propose(buy("job:friday-review")).ticket_id
    seen = fates(journal, NOW + timedelta(hours=3))  # two hours pass with nobody deciding
    assert seen["new"] == ("working", "The signal loop hands it to the agent next.")
    assert seen["passed"] == ("skipped", "The agent passed: Too extended: 4% past entry.")
    assert seen["failed"] == (
        "skipped",
        "The agent couldn't finish it: ConnectionError: ollama down.",
    )
    assert seen["capped"][0] == "skipped" and "usage cap" in seen["capped"][1]
    assert seen["blocked"][0] == "skipped"
    assert seen["blocked"][1].startswith("Blocked by your guardrails: ")
    assert seen["ok"] == ("ordered", "You approved it.")
    assert seen["no"] == ("rejected", "You rejected it on telegram:main.")
    assert seen["late"] == ("expired", "Expired: nobody approved it within 2 hours.")
    assert seen["waits"][0] == "expired"  # it waited too, for 2 hours
    assert seen[job][0] == "expired"
    now = fates(journal)
    assert now["waits"] == ("waiting", "Waiting for you to approve, change or reject it.")
    assert now[job][0] == "waiting"
    listed = ideas(journal, NOW)
    by_key = {i.key: i for i in listed}
    assert by_key[job].source == "job friday-review" and by_key[job].call.startswith("buy 10 AAPL")
    assert by_key["failed"].retry and not by_key["passed"].retry
    assert by_key["new"].call == "buy AAPL entry 100 stop 95"


def test_after_the_loop_no_signal_is_left_without_an_end():
    """The spec's measure: every signal ends Ordered, Skipped, Rejected or Expired."""
    clock = Clock()
    journal = Journal(clock=clock)
    queue, inbox = SignalQueue(journal), Inbox(journal)
    g = gate(journal, inbox)
    for sid in ("a", "b", "c"):
        signal(queue, sid)
        ticket = g.propose(buy(f"signal:{sid}")).ticket_id
        queue.mark_handled(manual_signal(sid, "AAPL", Side.BUY, NOW), "handled", [ticket])
    signal(queue, "d")
    queue.mark_handled(manual_signal("d", "AAPL", Side.BUY, NOW), "handled", [], reason="No.")
    first, second, _third = (i.ticket_id for i in inbox.pending(NOW))
    inbox.claim(first, "web:local")
    inbox.resolve(first, "approved", "web:local", "placed")
    inbox.decline(second, "web:local")
    ended = ideas(journal, NOW + timedelta(hours=3))  # the third expires
    assert {i.fate for i in ended} <= ENDS and len(ended) == 4


def test_an_ordered_signal_says_how_its_order_went():
    journal = Journal(clock=Clock())
    queue, inbox = SignalQueue(journal), Inbox(journal)
    signal(queue, "s1")
    ticket = gate(journal, inbox).propose(buy("signal:s1")).ticket_id
    queue.mark_handled(manual_signal("s1", "AAPL", Side.BUY, NOW), "handled", [ticket])
    placer = gate(journal, inbox)
    placer.queue = None
    placer.approver = lambda t: True
    placer.inbox_ticket = ticket
    item = inbox.get(ticket, NOW)
    result = placer.propose(item.intent)
    inbox.claim(ticket, "web:local")
    inbox.resolve(ticket, "approved", "web:local", f"placed as {result.ticket_id}")
    fate, reason = fates(journal)["s1"]
    assert fate == "ordered"
    assert reason == "You approved it, filled at 100."


def test_change_checks_the_changed_order_and_it_waits_as_a_new_ticket(monkeypatch):
    journal = Journal(clock=Clock())
    queue, inbox = SignalQueue(journal), Inbox(journal)
    signal(queue, "s1")
    ticket = gate(journal, inbox).propose(buy("signal:s1")).ticket_id
    queue.mark_handled(manual_signal("s1", "AAPL", Side.BUY, NOW), "handled", [ticket])
    checker = gate(journal, inbox, RiskLimits(market_gap_pct=D(0), max_order_notional=D(1500)))
    monkeypatch.setattr(cli.automation, "_inbox_gate", lambda args, journal, item: checker)
    change = cli.automation.ticket_changer(SimpleNamespace(), journal, inbox)
    item = inbox.get(ticket, NOW)
    # too big for the guardrails: refused, and the ticket waits as it was
    text = change(item, buy("signal:s1", qty="20"), "web:local")
    assert text.startswith("Not changed, blocked by risk checks") and "waits as it was" in text
    assert inbox.get(ticket, NOW).status == "pending"
    text = change(item, buy("signal:s1", qty="5", stop="97"), "web:local")
    assert text.startswith("Changed: the new order passed every check and waits as ticket t-")
    old = inbox.get(ticket, NOW)
    [new] = inbox.pending(NOW)
    assert old.status == "changed" and old.note == f"changed to {new.ticket_id}"
    assert new.intent.quantity == 5 and new.intent.stop_loss == 97
    assert new.expires_at == item.expires_at  # a change doesn't buy it more time
    assert new.origin == "signal:s1"  # still the signal's: its fate follows the new ticket
    [idea] = ideas(journal, NOW)
    assert idea.fate == "waiting" and [t.ticket_id for t in idea.waiting] == [new.ticket_id]
    assert change(old, buy("signal:s1", qty="4"), "web:local").startswith("Nothing done")


def web(tmp_path, journal, change=None):
    return WebApp(
        journal,
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        change=change,
        key="k3y",
        port=8700,
    )


HEAD = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


def get(app, path):
    return app.handle("GET", path, HEAD).body


def post(app, path, body):
    resp = app.handle("POST", path, {**HEAD, "origin": "http://127.0.0.1:8700"}, body.encode())
    return dict(resp.headers)["Location"]


def test_signals_is_one_list_waiting_on_top_then_each_fate(tmp_path):
    journal = Journal(check_same_thread=False)  # the page reads today by the real clock
    queue, inbox = SignalQueue(journal), Inbox(journal)
    now = datetime.now(UTC)
    queue.submit(manual_signal("s1", "AAPL", Side.BUY, now, note="AAPL over 100, stop 95"))
    queue.submit(manual_signal("s2", "MSFT", Side.BUY, now))
    queue.mark_handled(manual_signal("s2", "MSFT", Side.BUY, now), "handled", [], reason="Late.")
    data = Prices()
    g = OrderGate(
        PaperBroker(data), data, journal, RiskLimits(market_gap_pct=D(0)), queue=inbox.add
    )
    ticket = g.propose(buy("signal:s1")).ticket_id
    app = web(tmp_path, journal)
    page = get(app, "/signals")
    assert ">Waiting for you 1</a>" in page and ">Skipped 1</a>" in page
    card = page.split('<div class="tk inboxcard">', 1)[1].split("</div>\n</div>", 1)[0]
    assert 'manual · <span class="said">"AAPL over 100, stop 95"</span>' in card
    assert ">Approve</button>" in card and ">Reject</button>" in card
    assert "<summary>Change</summary>" in card and 'name="qty" value="10"' in card
    assert "<h2>Earlier today</h2>" in page
    assert '<span class="fate skipped">Skipped</span> The agent passed: Late.' in page
    skipped = get(app, "/signals?show=skipped")
    assert 'class="tk inboxcard' not in skipped and "The agent passed: Late." in skipped
    assert "The agent passed" not in get(app, "/signals?show=all").split("Everything</h2>")[0]
    # the inbox's old address shows the same list
    resp = app.handle("GET", "/inbox", HEAD)
    assert resp.status == 301 and dict(resp.headers)["Location"] == "/signals"
    # Change, without a changer: says so; with bad numbers: says what
    assert "can%27t%20change" in post(app, "/inbox/change", f"ticket={ticket}&qty=5&stop=95")
    seen = []
    app = web(tmp_path, journal, change=lambda item, intent, by: seen.append(intent) or "ok.")
    assert "Not%20changed" in post(app, "/inbox/change", f"ticket={ticket}&qty=0&stop=95")
    assert "below%20its%20price" in post(app, "/inbox/change", f"ticket={ticket}&qty=5&stop=120")
    assert "Nothing%20changed" in post(app, "/inbox/change", f"ticket={ticket}&qty=10&stop=95")
    assert "Keep%20a%20stop" in post(app, "/inbox/change", f"ticket={ticket}&qty=5&stop=")
    assert seen == []
    post(app, "/inbox/change", f"ticket={ticket}&qty=5&stop=96")
    assert [(i.quantity, i.stop_loss) for i in seen] == [(5, 96)]
    resp = post(app, "/inbox/decline", f"ticket={ticket}")
    assert resp.startswith("/signals?msg=Rejected%20BUY%2010%20AAPL")


def test_a_ticket_notification_can_be_decided_from_the_lock_screen():
    journal = Journal(clock=Clock())
    inbox = Inbox(journal)
    gate(journal, inbox).propose(buy("signal:s1"))
    [item] = inbox.pending(NOW)
    assert ticket_ask(item) == "Buy 10 AAPL, risk $50. Approve?"
    note = headed(ticket_notice(item, buttons=True), "swing", live=False)
    assert note.title == "Swing · PAPER · Buy 10 AAPL, risk $50. Approve?"
    assert [a.label for a in note.actions] == ["Approve", "Reject"]
    assert headline("long-term", live=True) == "Long term · LIVE · REAL MONEY"
    assert headed(note, "swing", live=True) is note  # never twice
    no_stop = gate(journal, inbox).propose(buy("job:x", stop=None))
    assert ticket_ask(inbox.get(no_stop.ticket_id, NOW)) == "Buy 10 AAPL, about $1,000. Approve?"
