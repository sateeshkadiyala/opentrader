"""`opentrader notify`, `brief --send`, `connect slack:/email:`, `doctor` and `run` with
several [[notify]] destinations."""

import smtplib
from datetime import UTC, datetime

import pytest

from opentrader import cli
from opentrader.core import SendResult
from opentrader.journal import Journal

CSV = "date,open,high,low,close,volume\n2026-10-14,10,11,9,10.5,100\n"
WEBHOOK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
CONFIG = """
[[notify]]
ref = "telegram:main"
chat = "555"
brief = "09:00"

[[notify]]
ref = "slack:desk"
alerts = ["tickets", "fills"]
brief = "08:30"

[[notify]]
ref = "email:me"
to = "you@example.com"
alerts = []
"""


class FakeNotifier:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def send(self, notification):
        self.sent.append(notification)
        if not self.ok:
            return SendResult(False, error="refused, password=hunter2hunter2")
        return SendResult(True, "1")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    config = tmp_path / "automation.toml"
    config.write_text(CONFIG)
    fakes = {"telegram:main": FakeNotifier(), "slack:desk": FakeNotifier(), "email:me": None}

    def open_destination(n, feeds=()):
        fake = fakes[n.ref]
        if fake is None:
            raise RuntimeError("email needs Password (OPENTRADER_EMAIL_PASSWORD)")
        return fake

    monkeypatch.setattr(cli.alerts, "open_destination", open_destination)
    journal = str(tmp_path / "journal.db")
    return config, journal, fakes


def test_notify_list_shows_each_destination_and_what_it_gets(setup, capsys):
    config, journal, _ = setup
    assert cli.main(["notify", "list", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "telegram:main, to chat 555" in out and "tickets with Approve and Decline" in out
    assert "slack:desk, to the webhook's channel" in out
    assert "gets tickets waiting in the inbox; orders that filled" in out
    assert "approve them in the web UI or with `opentrader inbox`" in out
    assert "email:me, to you@example.com" in out and "gets no alerts" in out
    assert "morning brief at 08:30 New York time, market days" in out
    assert cli.main(["notify", "--config", str(config)]) == 0  # list is the default


def test_notify_test_sends_to_each_or_one_and_journals_it(setup, capsys):
    config, journal, fakes = setup
    assert cli.main(["notify", "test", "--config", str(config), "--journal", journal]) == 1
    out = capsys.readouterr().out
    assert "telegram:main: sent a test message" in out and "slack:desk: sent" in out
    assert "email:me: couldn't send: can't open it: email needs Password" in out
    note = fakes["slack:desk"].sent[0]
    assert note.title == "Test from opentrader" and "slack:desk works" in note.body
    events = Journal(journal).events()
    assert [(e.kind, e.payload["ref"]) for e in events] == [
        ("notify_sent", "telegram:main"),
        ("notify_sent", "slack:desk"),
        ("notify_failed", "email:me"),
    ]
    assert cli.summarize(events[1]) == "test message sent to slack:desk"
    assert cli.summarize(events[2]).startswith("test message to email:me failed: can't open")

    assert (
        cli.main(["notify", "test", "slack:desk", "--config", str(config), "--journal", journal])
        == 0
    )
    assert len(fakes["slack:desk"].sent) == 2 and len(fakes["telegram:main"].sent) == 1
    assert cli.main(["notify", "test", "nope:x", "--config", str(config)]) == 2
    assert "no [[notify]] destination nope:x" in capsys.readouterr().err


def test_a_failed_test_is_redacted(setup, capsys):
    config, journal, fakes = setup
    fakes["slack:desk"].ok = False
    assert (
        cli.main(["notify", "test", "slack:desk", "--config", str(config), "--journal", journal])
        == 1
    )
    out = capsys.readouterr().out
    assert "hunter2" not in out and "password=[hidden]" in out
    [failed] = Journal(journal).events(kind="notify_failed")
    assert "hunter2" not in failed.payload["error"]


def test_brief_send_goes_to_every_destination_with_a_brief(setup, capsys, tmp_path):
    config, journal, fakes = setup
    desk = ["--data", "csv", "--data-dir", str(tmp_path), "--paper-state", ""]
    argv = ["brief", "--send", "--config", str(config), "--journal", journal, *desk]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "sent to telegram:main" in out and "sent to slack:desk" in out
    assert "email:me" not in out  # it has no brief
    for ref in ("telegram:main", "slack:desk"):
        [brief] = fakes[ref].sent
        assert brief.title.startswith("Main · PAPER · Morning brief, ")
    sent = Journal(journal).events(kind="brief_sent")
    assert [e.payload["ref"] for e in sent] == ["telegram:main", "slack:desk"]


def test_no_destinations_says_so(tmp_path, capsys):
    empty = tmp_path / "none.toml"
    assert cli.main(["notify", "list", "--config", str(empty)]) == 0
    assert "no [[notify]] destinations" in capsys.readouterr().out
    assert cli.main(["notify", "test", "--config", str(empty)]) == 2


def answers(monkeypatch, *values):
    it = iter(values)
    asked = []

    def ask(prompt=""):
        asked.append(prompt)
        return next(it)

    hidden = []

    def secret(prompt=""):
        hidden.append(prompt)
        return next(it)

    monkeypatch.setattr("builtins.input", ask)
    monkeypatch.setattr("getpass.getpass", secret)
    return asked, hidden


def test_connect_slack_keeps_the_webhook_in_the_keychain(monkeypatch, capsys, memory_keychain):
    asked, hidden = answers(monkeypatch, WEBHOOK)
    assert cli.main(["connect", "slack:desk"]) == 0
    out = capsys.readouterr().out
    assert asked == [] and hidden == ["  Incoming webhook URL: "]  # never echoed
    assert memory_keychain.saved == {("opentrader", "slack:desk:webhook_url"): WEBHOOK}
    assert WEBHOOK not in out and "XXXX" not in out
    assert "Checked: a Slack incoming webhook (not posted to)" in out
    assert 'ref = "slack:desk"' in out and "opentrader notify test slack:desk" in out


def test_connect_slack_refuses_other_urls(monkeypatch, capsys, memory_keychain):
    answers(monkeypatch, "https://evil.example/services/T/B/X")
    assert cli.main(["connect", "slack:desk"]) == 1
    err = capsys.readouterr().err
    assert "starts with https://hooks.slack.com/" in err and "nothing was saved" in err
    assert memory_keychain.saved == {}


class FakeServer:
    logins = []

    def __init__(self, host, port, timeout=None, context=None):
        self.secure = context is not None

    def ehlo(self):
        pass

    def has_extn(self, name):
        return True

    def starttls(self, context=None):
        self.secure = True

    def login(self, user, password):
        assert self.secure, "a password over a plain connection"
        FakeServer.logins.append((user, password))

    def send_message(self, msg):
        raise AssertionError("connect and doctor never send")

    def quit(self):
        pass


def test_connect_email_asks_for_the_server_and_hides_the_password(
    monkeypatch, capsys, memory_keychain
):
    monkeypatch.setattr(smtplib, "SMTP", FakeServer)
    FakeServer.logins = []
    asked, hidden = answers(
        monkeypatch, "smtp.example.com", "587", "me@example.com", "me@example.com", "app-pass"
    )
    assert cli.main(["connect", "email:me"]) == 0
    out = capsys.readouterr().out
    assert [a.strip() for a in asked] == [
        "SMTP server:",
        "Port (Enter for 587):",
        "User name:",
        "From address:",
    ]
    assert hidden == ["  Password: "]
    assert FakeServer.logins == [("me@example.com", "app-pass")]
    assert "logged in to smtp.example.com:587 (STARTTLS)" in out and "app-pass" not in out
    assert memory_keychain.saved[("opentrader", "email:me:password")] == "app-pass"
    assert memory_keychain.saved[("opentrader", "email:me:port")] == "587"

    answers(monkeypatch, "smtp.example.com", "25", "me", "me@example.com", "app-pass")
    assert cli.main(["connect", "email:other"]) == 1
    assert "never sends mail unencrypted" in capsys.readouterr().err
    assert not any(user.startswith("email:other") for _, user in memory_keychain.saved)


def test_doctor_checks_destinations_without_sending(monkeypatch, capsys, tmp_path, memory_keychain):
    monkeypatch.setattr(smtplib, "SMTP", FakeServer)
    memory_keychain.saved[("opentrader", "slack:desk:webhook_url")] = WEBHOOK
    for key, value in {
        "host": "smtp.example.com",
        "port": "587",
        "username": "me@example.com",
        "from_address": "me@example.com",
        "password": "app-pass",
    }.items():
        memory_keychain.saved[("opentrader", f"email:me:{key}")] = value
    config = tmp_path / "automation.toml"
    config.write_text(
        '[[notify]]\nref = "slack:desk"\n\n[[notify]]\nref = "email:me"\nto = "you@example.com"\n'
    )
    (tmp_path / "AAPL.csv").write_text(CSV)
    argv = ["doctor", "--data", "csv", "--data-dir", str(tmp_path), "--symbol", "AAPL"]
    assert cli.main([*argv, "--skip-model", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "notify slack:desk, to the webhook's channel" in out
    assert "check: ok, a Slack incoming webhook (not posted to)" in out
    assert "ok    notify slack:desk ready for tickets waiting in the inbox" in out
    assert "ok    notify email:me ready" in out and "(no message sent)" in out
    assert WEBHOOK not in out and "app-pass" not in out

    del memory_keychain.saved[("opentrader", "slack:desk:webhook_url")]
    assert cli.main([*argv, "--skip-model", "--config", str(config)]) == 1
    assert "FAIL  notify slack:desk did not pass its check" in capsys.readouterr().out


def test_run_sends_alerts_to_each_destination(monkeypatch, capsys, tmp_path):
    """A pass of `opentrader run`: a signal's ticket goes to Slack, with where to approve
    it, while Telegram's copy is the one with the buttons."""
    from opentrader.models import AssistantTurn, ToolCall
    from opentrader.triggers import Inbox

    turns = [
        AssistantTurn(
            None,
            (ToolCall("c1", "propose_order", {"symbol": "ABC", "side": "buy", "quantity": 4}, ""),),
        ),
        AssistantTurn("Proposed."),
    ]

    class Gateway:
        def complete(self, **kwargs):
            return turns.pop(0)

    risk = tmp_path / "risk.toml"
    risk.write_text("check_quote_age = false\n")
    config = tmp_path / "automation.toml"
    config.write_text(
        '[[notify]]\nref = "telegram:main"\nchat = "555"\n\n[[notify]]\nref = "slack:desk"\n'
    )
    chat, slack = FakeNotifier(), FakeNotifier()
    fakes = {"telegram:main": chat, "slack:desk": slack}
    monkeypatch.setattr(cli.alerts, "open_destination", lambda n, feeds=(): fakes[n.ref])
    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    monkeypatch.setenv(cli.UI_PORT_ENV, "8711")
    (tmp_path / "ABC.csv").write_text(CSV)
    journal = str(tmp_path / "journal.db")
    desk = ["--data", "csv", "--data-dir", str(tmp_path), "--paper-state", "", "--risk", str(risk)]
    assert cli.main(["signal", "buy", "abc", "--journal", journal]) == 0
    run = ["run", "--once", "--config", str(config), "--journal", journal, *desk]
    assert cli.main(run) == 0
    out = capsys.readouterr().out
    [item] = Inbox(Journal(journal)).pending(datetime.now(UTC))
    assert "alerts to slack:desk (the webhook's channel): tickets, exits" in out
    assert "slack:desk: sent Main · PAPER · Buy 4 ABC, about $44. Approve?" in out
    [note] = slack.sent
    assert note.link == "http://127.0.0.1:8711/signals" and note.actions == ()
    assert "in Signals in the web UI (http://127.0.0.1:8711/signals)" in note.body
    [telegram] = chat.sent  # Telegram's own copy: the same question
    assert telegram.title == note.title
    assert cli.main(run) == 0
    assert len(slack.sent) == 1  # once


def test_the_fill_check_tries_the_broker_again_after_a_failed_open(monkeypatch):
    """A broker that can't be opened once (a keychain locked at boot) isn't given up on."""
    import argparse

    from opentrader.triggers import AutomationConfig

    config = AutomationConfig.from_mapping({"notify": [{"ref": "slack:desk"}]})
    opened, synced = [], []

    class Gate:
        def __init__(self, *args):
            pass

        def sync(self):
            synced.append(1)

    def open_connectors(*args, **kw):
        opened.append(1)
        return (None, None) if len(opened) == 1 else ("data", "broker")

    now = [1000.0]
    monkeypatch.setattr(cli.automation, "open_connectors", open_connectors)
    monkeypatch.setattr(cli.automation, "OrderGate", Gate)
    monkeypatch.setattr(cli.clock, "monotonic", lambda: now[0])
    args = argparse.Namespace(data=None, data_dir=None, paper_state=None, broker="alpaca:paper")
    sync = cli.order_sync(args, Journal(), config)
    for _ in range(3):
        sync()
        now[0] += cli.SYNC_EVERY + 1
    assert len(opened) == 2 and len(synced) == 2
