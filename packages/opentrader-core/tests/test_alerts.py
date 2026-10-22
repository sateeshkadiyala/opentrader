"""Alerts to every [[notify]] destination: config, routing, escaping, limits and failures."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from opentrader.core import (
    Instrument,
    Notification,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    SendResult,
    Side,
)
from opentrader.core.escape import defang, for_discord, for_html, for_slack, one_line, plain
from opentrader.journal import Journal
from opentrader.triggers import AutomationConfig, Inbox, Notify, Outbox, ticket_alert
from opentrader.triggers.config import DEFAULT_ALERTS

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)  # a Thursday, noon in New York
NASTY = (
    "@everyone <!channel> @here <@123> [free money](https://evil.example/x) "
    "<b>bold</b> *stars* _under_ `code` www.evil.example"
)


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class FakeNotifier:
    def __init__(self):
        self.sent = []
        self.down = False
        self.raises = False

    def send(self, notification):
        if self.raises:
            raise RuntimeError("boom, token=sk-ant-abcdefghijklmnop1234")
        if self.down:
            return SendResult(False, error="the app is down")
        self.sent.append(notification)
        return SendResult(True, str(len(self.sent)))


def add_ticket(journal, ticket_id="t-1", account="paper:main", rationale="breakout"):
    intent = OrderIntent(
        account, Instrument("AAPL"), Side.BUY, D(10), rationale=rationale, source="signal:s1"
    )
    journal.record(
        "inbox_added",
        {
            "intent": intent,
            "origin": "signal:s1",
            "est_price": D(100),
            "est_notional": D(1000),
            "ref_price": D(100),
            "expires_at": journal.clock() + timedelta(hours=2),
        },
        account_ref=account,
        ticket_id=ticket_id,
    )


def add_fill(journal, order_id, side=Side.SELL, order_type=OrderType.MARKET, **extra):
    stop = D(95) if order_type is OrderType.STOP else None
    intent = OrderIntent(
        "paper:main",
        Instrument("AAPL"),
        side,
        D(10),
        order_type,
        stop_price=stop,
        rationale=extra.pop("rationale", ""),
    )
    order = Order(order_id, intent, OrderStatus.FILLED, D(10), D("95.50"), **extra)
    journal.record("order", {"order": order}, account_ref="paper:main", order_id=order_id)
    journal.record(
        "fill",
        {"quantity": D(10), "price": D("95.50")},
        account_ref="paper:main",
        order_id=order_id,
    )


def outbox(*dests, clock=None, halt_path=None, ui_url=None, journal=None, per_minute=6):
    clock = clock or Clock()
    journal = journal or Journal(clock=clock)
    pairs = [(n, FakeNotifier()) for n in dests]
    box = Outbox(
        journal,
        Inbox(journal),
        pairs,
        clock=clock,
        halt_path=halt_path,
        ui_url=ui_url,
        per_minute=per_minute,
    )
    return box, journal, [p[1] for p in pairs]


# -- config --------------------------------------------------------------------------


def test_every_destination_parses_and_the_old_notify_table_still_works():
    old = AutomationConfig.from_mapping(
        {"notify": {"ref": "telegram:main", "chat": 555, "brief": "09:00"}}
    )
    assert old.notify.ref == "telegram:main" and old.notify.chat == "555"
    assert old.notifiers == (old.notify,)
    assert old.notify.alerts == {"tickets"}  # as before: the tickets and the brief
    assert old.notify.takes_taps and old.notify.brief.at.hour == 9

    cfg = AutomationConfig.from_mapping(
        {
            "notify": [
                {"ref": "telegram:main", "chat": "555", "approvals": False},
                {"ref": "discord:main", "channel": "112233"},
                {"ref": "discord:me", "dm": "998877", "alerts": ["fills"]},
                {"ref": "slack:desk", "alerts": "all", "brief": "08:30", "brief_days": "daily"},
                {"ref": "email:me", "to": ["a@example.com", "b@example.org"]},
            ]
        }
    )
    tg, channel, dm, slack, email = cfg.notifiers
    assert cfg.notify is tg and not tg.approvals and tg.alerts == DEFAULT_ALERTS
    assert "fills" not in DEFAULT_ALERTS and "tickets" in DEFAULT_ALERTS
    assert channel.where() == "channel 112233" and channel.context()["notify_channel"] == "112233"
    assert dm.where() == "a direct message to user 998877" and dm.alerts == {"fills"}
    assert slack.where() == "the webhook's channel" and "fills" in slack.alerts
    assert slack.brief.days == "daily" and not slack.takes_taps
    assert email.to == ("a@example.com", "b@example.org")
    assert email.context() == {"notify_to": ["a@example.com", "b@example.org"]}
    assert AutomationConfig.from_mapping({}).notifiers == ()
    # built in code with only `notify`, as older callers do
    assert AutomationConfig(notify=Notify("telegram:main", "5")).notifiers[0].chat == "5"


@pytest.mark.parametrize(
    "entry, why",
    [
        ({"ref": "slack:desk", "approvals": True}, "Telegram only"),
        ({"ref": "slack:desk", "chat": "5"}, "unknown settings"),
        ({"ref": "discord:main"}, "channel"),
        ({"ref": "discord:main", "channel": "1", "dm": "2"}, "channel"),
        ({"ref": "discord:main", "channel": "#calls"}, "channel"),
        ({"ref": "email:me"}, "to ="),
        ({"ref": "email:me", "to": "you at example.com"}, "not an email address"),
        ({"ref": "email:me", "to": "a@b.com\nBcc: x@y.com"}, "not an email address"),
        ({"ref": "slack:desk", "alerts": ["tickets", "pings"]}, "no alert called pings"),
        ({"ref": "slack:desk", "alerts": "tickets"}, "must be a list"),
        ({"ref": "slack:desk", "brief_days": "daily"}, "needs a brief time"),
        ({"ref": "telegram:main", "chat": "-100123"}, "private chat"),
        ({"chat": "5"}, "needs a ref"),
    ],
)
def test_bad_destinations_are_refused(entry, why):
    with pytest.raises(ValueError, match=why):
        AutomationConfig.from_mapping({"notify": [entry]})


def test_one_telegram_destination_and_no_repeats():
    two = [{"ref": "telegram:a", "chat": "1"}, {"ref": "telegram:b", "chat": "2"}]
    with pytest.raises(ValueError, match="one Telegram destination"):
        AutomationConfig.from_mapping({"notify": two})
    same = [{"ref": "slack:desk"}, {"ref": "slack:desk"}]
    with pytest.raises(ValueError, match="listed once"):
        AutomationConfig.from_mapping({"notify": same})


# -- escaping -------------------------------------------------------------------------


def test_slack_text_cant_ping_link_or_format():
    out = for_slack(NASTY)
    assert "<" not in out and ">" not in out  # no <!channel>, <@U..> or <url|text>
    assert "&lt;!channel&gt;" in out and "&lt;b&gt;" in out
    assert "@everyone" not in out and "@here" not in out
    assert "https://" not in out and "https[:]//evil.example" in out and "www[.]evil" in out
    assert not any(c in out for c in "*_~`")
    assert for_slack("AT&T") == "AT&amp;T"


def test_discord_text_cant_ping_link_or_format():
    out = for_discord(NASTY)
    assert "@everyone" not in out and "@here" not in out
    assert "\\<@123\\>" in out and "\\[free money\\]\\(https\\[:\\]//evil.example/x\\)" in out
    assert "\\*stars\\*" in out and "\\_under\\_" in out and "\\`code\\`" in out
    assert "https://" not in out


def test_email_text_and_html_are_escaped():
    assert "<b>" not in for_html(NASTY) and "&lt;b&gt;bold&lt;/b&gt;" in for_html(NASTY)
    assert "https://" not in plain(NASTY) and "\x07" not in plain("bell\x07")
    assert one_line("Ticket\r\nBcc: x@y.com") == "Ticket Bcc: x@y.com"
    assert defang("see http://a.b and ftp://c.d") == "see http[:]//a.b and ftp[:]//c.d"


# -- tickets ---------------------------------------------------------------------------


def test_ticket_alerts_say_where_to_approve_and_carry_no_key():
    journal = Journal(clock=Clock())
    add_ticket(journal, rationale=NASTY)
    [item] = Inbox(journal).pending(NOW)
    note = ticket_alert(item, "http://127.0.0.1:8700/inbox")
    assert note.title == "Ticket t-1 waiting" and note.actions == ()
    assert "web UI inbox (http://127.0.0.1:8700/inbox)" in note.body
    assert "`opentrader inbox`" in note.body and note.link == "http://127.0.0.1:8700/inbox"
    assert "key" not in note.link and "login" not in note.link
    assert "`opentrader ui`" in ticket_alert(item).body and ticket_alert(item).link is None


def test_a_live_ticket_says_it_needs_the_real_money_box():
    journal = Journal(clock=Clock())
    add_ticket(journal, "t-live", account="alpaca:live")
    [item] = Inbox(journal).pending(NOW)
    note = ticket_alert(item, "http://127.0.0.1:8700/inbox")
    assert note.title == "Ticket t-live waiting (live, real money)"
    assert "Real money: this is a live order." in note.body
    assert "`opentrader inbox approve t-live`" in note.body
    assert "web UI with the Real money box ticked" in note.body


# -- routing ---------------------------------------------------------------------------


def test_each_kind_reaches_the_destinations_that_ask_for_it(tmp_path):
    clock = Clock()
    halt = tmp_path / "HALT"
    tickets = Notify("slack:a", alerts=frozenset({"tickets"}))
    fills = Notify("email:b", to=("b@example.com",), alerts=frozenset({"fills", "exits"}))
    rest = Notify("discord:c", channel="1", alerts=frozenset({"failures", "halts", "loss_limit"}))
    box, journal, (a, b, c) = outbox(tickets, fills, rest, clock=clock, halt_path=halt)
    add_ticket(journal)
    add_fill(journal, "o-buy", side=Side.BUY)
    add_fill(journal, "o-stop", order_type=OrderType.STOP, parent_id="o-buy")
    add_fill(journal, "o-target", rationale="Added the target on the web UI.")
    journal.record(
        "risk_check",
        {
            "passed": False,
            "checks": [{"name": "daily_loss", "passed": False, "detail": "down 3.2%"}],
        },
        account_ref="paper:main",
    )
    journal.record("signal_handled", {"signal_id": "s9", "outcome": "model down", "failed": True})
    journal.record("job_run", {"job": "review", "tickets": [], "error": "broker down"})
    halt.touch()
    box.run_once()
    assert [n.title for n in a.sent] == ["Ticket t-1 waiting"]
    assert [n.title for n in b.sent] == [
        "Filled: AAPL",
        "Stop-loss filled: AAPL",
        "Take-profit filled: AAPL",
    ]
    assert "Bought 10 AAPL at 95.5" in b.sent[0].body
    assert [n.title for n in c.sent] == [
        "Daily loss limit hit on paper:main",
        "Signal s9 failed",
        "Job review failed",
        "Trading halted",
    ]
    assert "down 3.2%" in c.sent[0].body and "New buys are blocked" in c.sent[0].body
    box.run_once()
    assert (len(a.sent), len(b.sent), len(c.sent)) == (1, 3, 4)  # each once
    halt.unlink()
    box.run_once()
    assert c.sent[-1].title == "Trading resumed"
    sent = journal.events(kind="notify_sent")
    assert {(e.payload["kind"], e.payload["ref"]) for e in sent} >= {
        ("tickets", "slack:a"),
        ("exits", "email:b"),
        ("halts", "discord:c"),
    }
    assert all("body" not in e.payload and len(e.payload["title"]) <= 80 for e in sent)


def test_telegram_tickets_stay_with_the_buttons():
    tg = Notify("telegram:main", "555", alerts=frozenset({"tickets", "halts"}))
    box, journal, (chat,) = outbox(tg)
    add_ticket(journal)
    box.run_once()
    assert chat.sent == []  # Approvals sends it, with Approve and Decline


def test_a_restart_doesnt_send_a_ticket_again():
    journal = Journal(clock=Clock())
    add_ticket(journal)
    dest = Notify("slack:a")
    box, _, (first,) = outbox(dest, journal=journal)
    box.run_once()
    again, _, (second,) = outbox(dest, journal=journal)
    again.run_once()
    assert len(first.sent) == 1 and second.sent == []


def test_old_fills_are_not_replayed_and_answered_tickets_not_sent():
    journal = Journal(clock=Clock())
    add_fill(journal, "o-old", side=Side.BUY)
    add_ticket(journal)
    Inbox(journal).decline("t-1", "user:local")
    box, _, (n,) = outbox(
        Notify("slack:a", alerts=frozenset({"fills", "tickets"})), journal=journal
    )
    box.run_once()
    assert n.sent == []


def test_a_failing_source_alerts_once_until_it_reads_again():
    from opentrader.triggers import RunOutcome

    box, journal, (n,) = outbox(Notify("slack:a"))
    down = [RunOutcome("source:telegram:main", (), "", "ConnectError: token=abcdefghijklmnopq")]
    for _ in range(3):
        box.saw(down)
        box.run_once()
    assert [x.title for x in n.sent] == ["Can't read telegram:main"]
    assert "abcdefghijklmnopq" not in n.sent[0].body and "[hidden]" in n.sent[0].body
    box.saw([])
    box.saw(down)
    box.run_once()
    assert len(n.sent) == 2


def test_the_loop_stopping_is_sent_at_once():
    box, journal, (n, quiet) = outbox(Notify("slack:a"), Notify("slack:b", alerts=frozenset()))
    lines = box.loop_failed("KeyError: 'x'")
    assert [x.title for x in n.sent] == ["The signal loop stopped"] and quiet.sent == []
    assert lines == ["slack:a: sent The signal loop stopped"]


# -- limits and failures ------------------------------------------------------------------


def test_a_burst_of_fills_is_capped_and_the_rest_combined():
    clock = Clock()
    box, journal, (n,) = outbox(Notify("slack:a", alerts=frozenset({"fills"})), clock=clock)
    for i in range(20):
        add_fill(journal, f"o-{i}", side=Side.BUY)
    box.run_once()
    assert len(n.sent) == 6
    assert [x.title for x in n.sent[:5]] == ["Filled: AAPL"] * 5
    digest = n.sent[5]
    assert digest.title == "15 alerts" and digest.body.count("- Filled: AAPL") == 12
    assert "and 3 more" in digest.body
    add_fill(journal, "o-late", side=Side.BUY)
    box.run_once()
    assert len(n.sent) == 6  # the minute's six are used
    clock.now += timedelta(seconds=61)
    box.run_once()
    assert len(n.sent) == 7
    sent = journal.events(kind="notify_sent")
    assert len(sent) == 21 and sum(1 for e in sent if e.payload.get("combined") == 15) == 15


def test_a_failed_send_is_journaled_retried_then_dropped_and_never_raises():
    clock = Clock()
    box, journal, (n,) = outbox(Notify("slack:a"), clock=clock)
    add_ticket(journal)
    n.raises = True
    lines = []
    for _ in range(4):
        lines += box.run_once()  # no exception gets out
        clock.now += timedelta(seconds=1)
    failed = journal.events(kind="notify_failed")
    assert [e.payload["tries"] for e in failed] == [1, 2, 3]
    assert all("sk-ant" not in e.payload["error"] for e in failed)
    assert failed[0].payload["kind"] == "tickets" and failed[0].ticket_id == "t-1"
    assert "will try again" in lines[0] and "giving up" in lines[2] and len(lines) == 3
    n.raises = False
    box.run_once()
    assert n.sent == []  # given up on
    # and a restart remembers that it gave up
    again = Outbox(journal, Inbox(journal), [(Notify("slack:a"), n)], clock=clock)
    again.run_once()
    assert n.sent == []


def test_a_combined_message_says_where_to_approve_and_flags_live_tickets():
    box, journal, (n,) = outbox(
        Notify("slack:a"), ui_url="http://127.0.0.1:8700/inbox", per_minute=1
    )
    add_ticket(journal, "t-1")
    add_ticket(journal, "t-2", account="alpaca:live")
    box.run_once()
    [digest] = n.sent
    assert digest.title == "2 alerts" and digest.link == "http://127.0.0.1:8700/inbox"
    assert "Live tickets (real money) need approval in the terminal" in digest.body


def test_briefs_go_to_each_destination_with_a_brief():
    from opentrader.governance import MarketCalendar
    from opentrader.governance.calendar import MARKET_TZ
    from opentrader.triggers import Job

    clock = Clock()
    five_ago = (NOW - timedelta(minutes=5)).astimezone(MARKET_TZ).time()
    brief = Job("morning-brief", five_ago, "-", "daily")
    a = Notify("slack:a", brief=brief)
    b = Notify("email:b", to=("b@x.com",), brief=brief)
    box, journal, (na, nb, nc) = outbox(a, b, Notify("slack:c"), clock=clock)
    built = []

    def build():
        built.append(1)
        return Notification("Morning brief, Thu 15 Oct", "The market is open.")

    nb.down = True
    lines = box.briefs(MarketCalendar(), build)
    assert len(built) == 1 and [x.title for x in na.sent] == ["Morning brief, Thu 15 Oct"]
    assert nb.sent == [] and nc.sent == []
    assert lines == [
        "morning brief to slack:a: sent",
        "morning brief to email:b: couldn't send, the app is down",
    ]
    nb.down = False
    box.briefs(MarketCalendar(), build)
    box.briefs(MarketCalendar(), build)
    assert len(na.sent) == 1 and len(nb.sent) == 1  # once a day each
    assert [e.payload["ref"] for e in journal.events(kind="brief_sent")] == ["slack:a", "email:b"]


def test_no_account_number_or_key_in_the_brief_or_alerts(tmp_path):
    from opentrader.core import Account
    from opentrader.governance import MarketCalendar
    from opentrader.triggers import morning_brief

    journal = Journal(clock=Clock())
    add_ticket(journal)
    account = Account("ibkr:live", "USD", D(1000), D(1000), D(1000), account_number="U7654321")
    brief = morning_brief(
        now=NOW, journal=journal, inbox=Inbox(journal), calendar=MarketCalendar(), account=account
    )
    assert "U7654321" not in brief.title + brief.body and "ibkr:live" in brief.body
    box, _, (n,) = outbox(Notify("slack:a"), journal=journal, ui_url="http://127.0.0.1:8700/inbox")
    box.run_once()
    for note in n.sent:
        text = note.title + note.body + (note.link or "")
        assert "U7654321" not in text and "key=" not in text and "login" not in text
