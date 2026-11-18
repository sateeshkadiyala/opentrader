from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import (
    Account,
    Instrument,
    OrderIntent,
    OrderType,
    Position,
    Quote,
    Reply,
    SendResult,
    Side,
)
from opentrader.governance import MarketCalendar, OrderGate
from opentrader.journal import Journal
from opentrader.models import AssistantTurn, ToolCall
from opentrader.triggers import Approvals, AutomationConfig, Inbox, morning_brief, ticket_notice
from opentrader.triggers.notify import drifted

D = Decimal
CSV = "date,open,high,low,close,volume\n2026-10-14,10,11,9,10.5,100\n"
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)  # a Thursday, noon in New York


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


def queued_gate(clock):
    data = Prices()
    journal = Journal(clock=clock)
    inbox = Inbox(journal)
    gate = OrderGate(PaperBroker(data, clock=clock), data, journal, clock=clock, queue=inbox.add)
    return gate, journal, inbox


def buy(qty="10"):
    return OrderIntent(
        "paper:main",
        Instrument("AAPL"),
        Side.BUY,
        D(qty),
        OrderType.MARKET,
        stop_loss=D(95),
        rationale="breakout",
        source="signal:s1",
    )


class FakeChat:
    """A notifier with buttons, like the Telegram bot."""

    def __init__(self):
        self.sent, self.taps, self.answers, self.closed = [], [], [], []
        self.down = False

    def send(self, notification):
        if self.down:
            return SendResult(False, error="Telegram is down")
        self.sent.append(notification)
        return SendResult(True, str(len(self.sent)))

    def replies(self):
        taps, self.taps = self.taps, []
        return taps

    def answer(self, reply, text, keep_buttons=False):
        self.answers.append((reply.value, text, keep_buttons))

    def close(self, message_id, text):
        self.closed.append((message_id, text))


def tap(value, sender="555", chat="555"):
    return Reply(value, sender, chat, "1", "q1")


def approvals(clock=None, place=None):
    clock = clock or Clock()
    gate, journal, inbox = queued_gate(clock)
    chat = FakeChat()
    placed = []

    def default_place(item, by):
        if inbox.claim(item.ticket_id, by) is None:
            return "Nothing done: it is being placed or declined elsewhere."
        placed.append((item.ticket_id, by))
        inbox.resolve(item.ticket_id, "approved", by, "placed as t-x")
        return "Placed."

    a = Approvals(
        journal,
        inbox,
        chat,
        ref="telegram:main",
        chat="555",
        place=place or default_place,
        clock=clock,
    )
    return a, gate, inbox, chat, placed


def test_notify_config_needs_a_private_chat():
    cfg = AutomationConfig.from_mapping(
        {"notify": {"ref": "telegram:main", "chat": 555, "brief": "09:00"}}
    )
    assert cfg.notify.ref == "telegram:main" and cfg.notify.chat == "555"
    assert cfg.notify.approvals and cfg.notify.brief.at.hour == 9
    assert cfg.notify.brief.days == "market"
    assert AutomationConfig.from_mapping({}).notify is None
    bad = [
        {"notify": {"chat": "555"}},
        {"notify": {"ref": "telegram:main", "chat": "-100123"}},  # a group: anyone could tap
        {"notify": {"ref": "telegram:main", "chat": "@me"}},
        {"notify": {"ref": "telegram:main", "chat": "5", "approvals": "yes"}},
        {"notify": {"ref": "telegram:main", "chat": "5", "brief": "9am"}},
        {"notify": {"ref": "telegram:main", "chat": "5", "brief_days": "daily"}},
        {"notify": {"ref": "telegram:main", "chat": "5", "to": "x"}},
    ]
    for mapping in bad:
        with pytest.raises(ValueError):
            AutomationConfig.from_mapping(mapping)


def test_each_ticket_is_sent_once_with_buttons():
    a, gate, inbox, chat, _ = approvals()
    gate.propose(buy())
    assert a.run_once() == [f"{inbox.pending(NOW)[0].ticket_id}: sent to telegram:main"]
    assert a.run_once() == []  # not again
    [note] = chat.sent
    ticket = inbox.pending(NOW)[0].ticket_id
    # the lock screen says the strategy, PAPER, the order and its risk to the stop
    assert note.title == "Main · PAPER · Buy 10 AAPL, risk $50. Approve?"
    assert "BUY 10 AAPL market, about $1,000.00" in note.body
    assert "stop-loss 95" in note.body and "From signal:s1" in note.body
    assert "Why: breakout" in note.body and f"Ticket {ticket}, expires at" in note.body
    assert [x.label for x in note.actions] == ["Approve", "Reject"]
    assert [x.value for x in note.actions] == [f"approve:{ticket}", f"reject:{ticket}"]


def test_approve_and_decline_taps():
    a, gate, inbox, chat, placed = approvals()
    gate.propose(buy())
    gate.propose(buy(qty="2"))
    first, second = (i.ticket_id for i in inbox.pending(NOW))
    a.run_once()
    # Reject; an older message's Decline button (decline:) still works, see below
    chat.taps = [tap(f"approve:{first}"), tap(f"reject:{second}")]
    lines = a.run_once()
    assert placed == [(first, "telegram:main:555")]
    assert chat.answers == [
        (f"approve:{first}", "Placed.", False),
        (f"reject:{second}", "Rejected.", False),
    ]
    assert inbox.get(second, NOW).status == "declined"
    assert f"{first}: approve on telegram:main: Placed." in lines
    chat.taps = [tap(f"approve:{second}")]  # a second tap on a finished ticket does nothing
    a.run_once()
    assert chat.answers[-1][1] == "Nothing done: the ticket is declined." and len(placed) == 1
    assert chat.closed == []  # each answer already took its buttons off


def test_only_the_owners_taps_count():
    a, gate, inbox, chat, placed = approvals()
    gate.propose(buy())
    ticket = inbox.pending(NOW)[0].ticket_id
    a.run_once()
    chat.taps = [tap(f"approve:{ticket}", sender="999"), tap(f"approve:{ticket}", chat="-100")]
    lines = a.run_once()
    assert placed == [] and chat.answers == [] and inbox.get(ticket, NOW).status == "pending"
    assert lines == [
        "ignored a tap from 999 on telegram:main: only your own chat counts",
        "ignored a tap from 555 on telegram:main: only your own chat counts",
    ]
    assert len(a.journal.events(kind="notice_refused")) == 2


def test_a_ticket_that_stays_pending_keeps_its_buttons():
    a, gate, inbox, chat, _ = approvals(place=lambda item, by: "Not placed, market closed.")
    gate.propose(buy())
    ticket = inbox.pending(NOW)[0].ticket_id
    a.run_once()
    chat.taps = [tap(f"approve:{ticket}")]
    a.run_once()
    assert chat.answers == [(f"approve:{ticket}", "Not placed, market closed.", True)]
    assert a.journal.events(kind="notice_closed") == []


def test_buttons_come_off_tickets_that_expire_or_are_handled_in_the_terminal():
    clock = Clock()
    a, gate, inbox, chat, _ = approvals(clock)
    gate.propose(buy())
    gate.propose(buy(qty="2"))
    first, second = (i.ticket_id for i in inbox.pending(NOW))
    a.run_once()
    inbox.resolve(first, "declined", "user:local")
    a.run_once()
    assert chat.closed == [("1", "No longer waiting: declined.")]
    clock.now = NOW + timedelta(hours=3)
    a.run_once()
    assert chat.closed[-1] == ("2", "No longer waiting: expired.")
    a.run_once()
    assert len(chat.closed) == 2


def test_a_failed_send_is_retried_then_given_up():
    a, gate, inbox, chat, _ = approvals()
    gate.propose(buy())
    chat.down = True
    lines = [a.run_once() for _ in range(4)]
    assert "will try again" in lines[0][0] and "giving up" in lines[2][0] and lines[3] == []


def test_a_notice_without_buttons():
    a, gate, inbox, chat, _ = approvals()
    gate.propose(buy())
    item = inbox.pending(NOW)[0]
    assert ticket_notice(item, buttons=False).actions == ()


def test_drift_guard():
    assert drifted(D(100), D(101.9)) is None
    assert drifted(None, D(5)) is None and drifted(D(100), None) is None
    why = drifted(D(100), D(103))
    assert "moved 3.0%" in why and "opentrader inbox approve" in why


def test_morning_brief():
    gate, journal, inbox = queued_gate(Clock())
    gate.propose(buy())
    journal.record("signal", {"signal": {"signal_id": "x"}})
    position = Position("paper:main", Instrument("NVDA"), D(40), D(200))
    quote = Quote(Instrument("NVDA"), D(209), D(211), D(210), NOW)
    brief = morning_brief(
        now=NOW,
        journal=journal,
        inbox=inbox,
        calendar=MarketCalendar(),
        account=Account("paper:main", "USD", D(50000), D(58400), D(50000)),
        positions=[position],
        quotes={"NVDA": quote},
        halted=True,
    )
    assert brief.title == "Main · PAPER · Morning brief, Thu 15 Oct"
    body = brief.body
    assert "The market is open 9:30 to 16:00." in body
    assert "kill switch is on" in body
    assert "paper:main: equity $58,400.00, cash $50,000.00" in body
    assert "NVDA 40 @ 200, now 210.00, +$400.00 (+5.0%)" in body
    assert "Waiting for you (1):" in body and "BUY 10 AAPL from signal:s1" in body
    assert "Last 24 hours: 1 signal, 1 ticket, 0 orders placed, 0 fills." in body
    assert "Last 30 days: no closed trades." in body

    weekend = morning_brief(
        now=datetime(2026, 10, 17, 13, 0, tzinfo=UTC),
        journal=Journal(),
        inbox=Inbox(Journal()),
        calendar=MarketCalendar(),
        account=None,
    )
    assert "closed today for the weekend" in weekend.body and "No broker" in weekend.body
    assert "Nothing waiting" in weekend.body


@pytest.mark.usefixtures("old_quotes_ok")
def test_a_ticket_is_approved_from_telegram(monkeypatch, capsys, tmp_path):
    args = {"symbol": "ABC", "side": "buy", "quantity": 4, "stop_loss": 9}
    turns = [
        AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)),
        AssistantTurn("Proposed."),
    ]

    class Gateway:
        def complete(self, **kwargs):
            return turns.pop(0)

    chat = FakeChat()
    config = tmp_path / "automation.toml"
    config.write_text('[notify]\nref = "telegram:main"\nchat = "555"\n')
    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    monkeypatch.setattr(cli.alerts, "open_destination", lambda n, feeds=(): chat)
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("nobody is there"))
    (tmp_path / "ABC.csv").write_text(CSV)
    journal = str(tmp_path / "journal.db")
    desk = ["--data", "csv", "--data-dir", str(tmp_path), "--paper-state", ""]
    run = ["run", "--once", "--config", str(config), "--journal", journal, *desk]
    assert cli.main(["signal", "buy", "abc", "--stop", "9", "--journal", journal]) == 0
    assert cli.main(run) == 0
    out = capsys.readouterr().out
    assert "sending tickets to telegram:main with Approve and Decline buttons" in out
    [item] = Inbox(Journal(journal)).pending(datetime.now(UTC))
    assert f"{item.ticket_id}: sent to telegram:main" in out
    assert chat.sent[0].title == "Main · PAPER · Buy 4 ABC, risk $6.00. Approve?"
    assert f"Ticket {item.ticket_id}," in chat.sent[0].body

    chat.taps = [tap(f"approve:{item.ticket_id}")]
    assert cli.main(run) == 0
    out = capsys.readouterr().out
    [(value, text, keep)] = chat.answers
    assert text.startswith("Placed: order ") and not keep
    approved = Inbox(Journal(journal)).get(item.ticket_id, datetime.now(UTC))
    assert approved.status == "approved"
    [approval] = Journal(journal).events(kind="approval")
    assert approval.payload["approval"]["approved_by"] == "telegram:main:555"

    assert cli.main(["jobs", "--config", str(config)]) == 0
    assert "sends tickets to chat 555 on telegram:main" in capsys.readouterr().out


def test_brief_command(capsys, tmp_path):
    journal = str(tmp_path / "journal.db")
    desk = ["--data", "csv", "--data-dir", str(tmp_path), "--paper-state", ""]
    assert cli.main(["brief", "--journal", journal, *desk]) == 0
    out = capsys.readouterr().out
    assert (
        out.startswith("Main · PAPER · Morning brief, ")
        and "paper" in out
        and "No open positions." in out
    )
    none = str(tmp_path / "none.toml")
    assert cli.main(["brief", "--send", "--config", none, "--journal", journal, *desk]) == 2
    assert "needs a [[notify]] destination with a brief time" in capsys.readouterr().err


def test_a_double_tap_places_once():
    a, gate, inbox, chat, placed = approvals()
    gate.propose(buy())
    ticket = inbox.pending(NOW)[0].ticket_id
    a.run_once()
    chat.taps = [tap(f"approve:{ticket}"), tap(f"approve:{ticket}"), tap(f"decline:{ticket}")]
    a.run_once()
    assert len(placed) == 1 and inbox.get(ticket, NOW).status == "approved"
    assert [text for _, text, _ in chat.answers] == [
        "Placed.",
        "Nothing done: the ticket is approved.",
        "Nothing done: the ticket is approved.",
    ]
    assert [keep for _, _, keep in chat.answers] == [False, True, True]  # the result stays shown


def test_a_failing_tap_does_not_lose_the_others():
    a, gate, inbox, chat, _ = approvals()
    gate.propose(buy())
    gate.propose(buy(qty="2"))
    first, second = (i.ticket_id for i in inbox.pending(NOW))
    a.run_once()
    answers = []

    def flaky(reply, text, keep_buttons=False):
        if not answers:
            answers.append("boom")
            raise RuntimeError("message to edit not found")
        answers.append(text)

    chat.answer = flaky
    chat.taps = [tap(f"decline:{first}"), tap(f"decline:{second}")]
    lines = a.run_once()
    assert "couldn't handle a tap, RuntimeError" in lines[0]
    assert inbox.get(first, NOW).status == inbox.get(second, NOW).status == "declined"
    assert answers == ["boom", "Rejected."]
    a.run_once()
    assert chat.closed == []  # both were marked closed before the network calls


def test_closing_carries_on_past_a_message_that_cannot_be_edited():
    a, gate, inbox, chat, _ = approvals()
    gate.propose(buy())
    gate.propose(buy(qty="2"))
    first, second = (i.ticket_id for i in inbox.pending(NOW))
    a.run_once()
    inbox.decline(first, "user:local")
    inbox.decline(second, "user:local")
    calls = []

    def close(message_id, text):
        calls.append(message_id)
        if message_id == "1":
            raise RuntimeError("deleted")

    chat.close = close
    lines = a.run_once()
    assert calls == ["1", "2"] and "couldn't update the message" in lines[0]
    a.run_once()
    assert calls == ["1", "2"]  # not retried every pass


def test_taps_with_approvals_off_are_answered_not_acted_on():
    a, gate, inbox, chat, placed = approvals()
    a.buttons = False
    gate.propose(buy())
    ticket = inbox.pending(NOW)[0].ticket_id
    a.run_once()
    assert chat.sent[0].actions == ()
    chat.taps = [tap(f"approve:{ticket}")]
    a.run_once()
    assert placed == [] and "off" in chat.answers[0][1]
    inbox.decline(ticket, "user:local")
    a.run_once()
    assert chat.closed == []  # it never had buttons to take off


def test_short_positions_in_the_brief():
    gate, journal, inbox = queued_gate(Clock())
    short = Position("paper:main", Instrument("AAPL"), D(-10), D(100))
    quote = Quote(Instrument("AAPL"), D(109), D(110), None, NOW)
    brief = morning_brief(
        now=NOW,
        journal=journal,
        inbox=inbox,
        calendar=MarketCalendar(),
        account=Account("paper:main", "USD", D(1000), D(1000), D(1000)),
        positions=[short],
        quotes={"AAPL": quote},
    )
    assert "AAPL -10 @ 100, now 110.00, -$100.00 (-10.0%)" in brief.body


def test_a_failed_brief_is_sent_again_later(tmp_path):
    import argparse

    from opentrader.governance.calendar import MARKET_TZ
    from opentrader.triggers import Job, Notify

    journal = Journal()
    inbox = Inbox(journal)
    chat = FakeChat()
    chat.down = True
    at = (datetime.now(MARKET_TZ) - timedelta(minutes=1)).time()
    brief = Job("morning-brief", at, "-", "daily")
    config = AutomationConfig(notify=Notify("telegram:main", "555", True, brief))
    a = Approvals(
        journal, inbox, chat, ref="telegram:main", chat="555", place=None, clock=journal.clock
    )
    args = argparse.Namespace(
        data="csv", data_dir=str(tmp_path), paper_state="", broker="paper", risk=None
    )
    cli.notify_pass(args, journal, inbox, config, a, MarketCalendar())
    assert journal.count("brief_failed") == 1 and chat.sent == []
    chat.down = False
    cli.notify_pass(args, journal, inbox, config, a, MarketCalendar())
    cli.notify_pass(args, journal, inbox, config, a, MarketCalendar())
    assert len(chat.sent) == 1 and chat.sent[0].title.startswith("Main · PAPER · Morning brief")
