"""Email alerts over SMTP: always encrypted, escaped, and no secrets in them."""

import smtplib
import ssl

import pytest

from opentrader.builtin import EmailConnector
from opentrader.connectors import check_ports
from opentrader.core import Notification

CREDS = {
    "host": "smtp.example.com",
    "port": "587",
    "username": "me@example.com",
    "from_address": "me@example.com",
    "password": "hunter2-app-password",
}


class FakeSMTP:
    """smtplib.SMTP and SMTP_SSL as a fake server: records what is called, in order."""

    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None, context=None, starttls=True, refuse=False):
        self.host, self.port, self.context = host, port, context
        self.calls = [("connect", "tls" if context is not None else "plain")]
        self.offers_starttls = starttls
        self.refuse = refuse
        self.sent = []
        FakeSMTP.instances.append(self)

    def ehlo(self):
        self.calls.append(("ehlo",))

    def has_extn(self, name):
        return name == "starttls" and self.offers_starttls

    def starttls(self, context=None):
        assert isinstance(context, ssl.SSLContext)
        self.calls.append(("starttls",))

    def login(self, user, password):
        self.calls.append(("login", user))
        if self.refuse:
            raise smtplib.SMTPAuthenticationError(
                535, b"5.7.8 bad credentials " + password.encode()
            )

    def send_message(self, msg):
        self.calls.append(("send",))
        self.sent.append(msg)

    def quit(self):
        self.calls.append(("quit",))


def connector(**fake):
    FakeSMTP.instances = []

    def plain(host, port, timeout=None):
        return FakeSMTP(host, port, timeout, **fake)

    def wrapped(host, port, timeout=None, context=None):
        return FakeSMTP(host, port, timeout, context, **fake)

    return EmailConnector(smtp=plain, smtp_ssl=wrapped)


def test_sends_over_starttls_with_text_and_html_escaped():
    c = connector()
    sender = c.open(CREDS, "paper", notify_to=["you@example.com"])
    check_ports(sender, c.descriptor)
    note = Notification(
        "Ticket t-1 waiting\r\nBcc: spy@evil.example",
        "Why: <script>alert(1)</script> see https://evil.example now",
        link="http://127.0.0.1:8700/inbox",
    )
    assert sender.send(note).ok
    [server] = FakeSMTP.instances
    assert [c[0] for c in server.calls] == [
        "connect",
        "ehlo",
        "starttls",
        "ehlo",
        "login",
        "send",
        "quit",
    ]
    [msg] = server.sent
    assert msg["Subject"] == "opentrader: Ticket t-1 waiting Bcc: spy@evil[.]example"
    assert msg["To"] == "you@example.com" and msg["Bcc"] is None
    text = msg.get_body(("plain",)).get_content()
    html = msg.get_body(("html",)).get_content()
    assert "https://evil.example" not in text and "https[:]//evil[.]example" in text
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert '<a href="http://127.0.0.1:8700/inbox">' in html  # only ours is a link
    assert "hunter2" not in msg.as_string()


def test_port_465_is_tls_from_the_start():
    c = connector()
    assert (
        c.open({**CREDS, "port": "465"}, "paper", notify_to=["you@example.com"])
        .send(Notification("x", "y"))
        .ok
    )
    [server] = FakeSMTP.instances
    assert server.calls[0] == ("connect", "tls") and ("starttls",) not in server.calls


def test_no_plain_text_ever():
    for port in ("25", "2525", "", "abc"):
        result = connector().validate({**CREDS, "port": port}, "paper")
        assert not result.ok and "never sends mail unencrypted" in result.error
    c = connector(starttls=False)  # a 587 server that won't encrypt
    result = c.open(CREDS, "paper", notify_to=["you@example.com"]).send(Notification("x", "y"))
    assert not result.ok and "doesn't offer STARTTLS" in result.error
    [server] = FakeSMTP.instances
    assert ("login", "me@example.com") not in server.calls and ("send",) not in server.calls
    assert server.calls[-1] == ("quit",)


def test_validate_logs_in_without_sending_and_errors_hold_no_password():
    c = connector()
    result = c.validate(CREDS, "paper")
    assert result.ok and result.identity == (
        "logged in to smtp.example.com:587 (STARTTLS) as me@example.com"
    )
    [server] = FakeSMTP.instances
    assert ("send",) not in server.calls
    refused = connector(refuse=True).validate(CREDS, "paper")
    assert not refused.ok and "refused the user name or password" in refused.error
    assert "hunter2" not in refused.error
    assert not connector().validate({**CREDS, "from_address": "nope"}, "paper").ok


def test_nowhere_to_send_is_an_error_not_a_crash():
    result = connector().open(CREDS, "paper").send(Notification("x", "y"))
    assert not result.ok and "to =" in result.error


@pytest.mark.parametrize("problem", ["host", "from_address"])
def test_open_refuses_bad_settings(problem):
    from opentrader.builtin.smtp import EmailError

    with pytest.raises(EmailError):
        connector().open({**CREDS, problem: ""}, "paper")
