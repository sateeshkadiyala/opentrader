"""Email: alerts and the morning brief sent over SMTP, with the standard library only.

`opentrader connect email:<name>` asks for the server, the port, the user name and the
address mail comes from, then the password without showing it; all of it goes to the OS
keychain, never a file. Where mail goes is `to = "you@example.com"` under `[[notify]]`.

The connection is always encrypted before the password is sent: STARTTLS on port 587 or TLS
from the start on port 465, with the server's certificate checked. Any other port, or a 587
server that doesn't offer STARTTLS, is refused: nothing is ever sent in plain text. Checking
the connector (`connect`, `doctor`) logs in and out without sending anything.

Each message has a plain-text part and an HTML part. Text from signals or models is escaped
in both and its links defanged, so a rationale can't add markup or a link to tap; only our own
link (the web UI's inbox) is one.
"""

from __future__ import annotations

import html
import re
import smtplib
import ssl
from collections.abc import Callable, Mapping, Sequence
from email.message import EmailMessage
from typing import Any

from ..connectors.descriptor import AuthField, ConnectorDescriptor, Mode, ValidationResult
from ..core.escape import for_html, one_line, plain
from ..core.ports import Notification, Port, SendResult

TIMEOUT = 10.0  # seconds to connect, and for each command after: a server down costs this
STARTTLS_PORT = 587
TLS_PORT = 465
_ADDRESS = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[A-Za-z]{2,}")
_HTML = """<!doctype html>
<html><body style="font-family: -apple-system, Segoe UI, sans-serif; font-size: 15px;
line-height: 1.45; color: #1d1d1f">
<p><strong>{title}</strong></p>
<p>{body}</p>{link}
<p style="color: #6e6e73; font-size: 13px">Sent by opentrader. It never asks for a password
or a key by email.</p>
</body></html>
"""


class EmailError(Exception):
    pass


def settings_problem(credentials: Mapping[str, str]) -> str | None:
    """What is wrong with the saved server settings, or None."""
    if not credentials.get("host", "").strip():
        return "no SMTP server"
    port = credentials.get("port", "").strip()
    if port not in (str(STARTTLS_PORT), str(TLS_PORT)):
        return (
            f"use port {STARTTLS_PORT} (STARTTLS) or {TLS_PORT} (TLS): opentrader never sends "
            "mail unencrypted"
        )
    if not _ADDRESS.fullmatch(credentials.get("from_address", "").strip()):
        return "the from address isn't an email address"
    return None


def _smtp_error(exc: BaseException) -> str:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "the server refused the user name or password"
    if isinstance(exc, smtplib.SMTPResponseException):
        raw = exc.smtp_error
        said = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        return f"the server said {exc.smtp_code} {' '.join(said.split())[:120]}".strip()
    if isinstance(exc, ssl.SSLError | ssl.CertificateError):
        return f"TLS failed ({type(exc).__name__}): check the server name and port"
    if isinstance(exc, OSError):
        return f"can't reach the server ({type(exc).__name__})"
    return f"{type(exc).__name__}: {exc}"


class EmailSender:
    def __init__(
        self,
        credentials: Mapping[str, str],
        to: Sequence[str],
        smtp: Callable[..., Any],
        smtp_ssl: Callable[..., Any],
        tls: Callable[[], ssl.SSLContext],
    ) -> None:
        self._creds = dict(credentials)
        self.to = [a.strip() for a in to]
        self._smtp = smtp
        self._smtp_ssl = smtp_ssl
        self._tls = tls

    def login(self) -> Any:
        """A logged-in connection, encrypted before the password goes over it."""
        problem = settings_problem(self._creds)
        if problem:
            raise EmailError(problem)
        host, port = self._creds["host"].strip(), int(self._creds["port"])
        context = self._tls()
        if port == TLS_PORT:
            server = self._smtp_ssl(host, port, timeout=TIMEOUT, context=context)
        else:
            server = self._smtp(host, port, timeout=TIMEOUT)
            try:
                server.ehlo()
                if not server.has_extn("starttls"):
                    raise EmailError(
                        f"{host} doesn't offer STARTTLS on port {port}, so nothing was sent; "
                        f"try port {TLS_PORT}"
                    )
                server.starttls(context=context)
                server.ehlo()
            except BaseException:
                _close(server)
                raise
        try:
            if self._creds.get("username"):
                server.login(self._creds["username"], self._creds.get("password", ""))
        except BaseException:
            _close(server)
            raise
        return server

    def send(self, notification: Notification) -> SendResult:
        if not self.to:
            return SendResult(False, error='nowhere to send; set to = "you@example.com"')
        msg = EmailMessage()
        msg["Subject"] = one_line(f"opentrader: {notification.title}")
        msg["From"] = self._creds.get("from_address", "").strip()
        msg["To"] = ", ".join(self.to)
        msg["Auto-Submitted"] = "auto-generated"
        text = f"{plain(notification.title)}\n\n{plain(notification.body)}"
        if notification.link:
            text += f"\n\n{notification.link}"
        msg.set_content(text + "\n")
        link = ""
        if notification.link:
            href = html.escape(notification.link, quote=True)  # ours: not defanged
            link = f'\n<p><a href="{href}">{href}</a></p>'
        msg.add_alternative(
            _HTML.format(
                title=for_html(notification.title), body=for_html(notification.body), link=link
            ),
            subtype="html",
        )
        try:
            server = self.login()
        except EmailError as exc:
            return SendResult(False, error=str(exc))
        except Exception as exc:
            return SendResult(False, error=_smtp_error(exc))
        try:
            server.send_message(msg)
        except Exception as exc:
            return SendResult(False, error=_smtp_error(exc))
        finally:
            _close(server)
        return SendResult(True, msg.get("Message-ID"))


def _close(server: Any) -> None:
    try:
        server.quit()
    except Exception:
        pass  # already gone


class EmailConnector:
    descriptor = ConnectorDescriptor(
        id="email",
        title="Email (SMTP)",
        ports=frozenset({Port.NOTIFIER}),
        auth_fields=(
            AuthField("host", "SMTP server", help="such as smtp.gmail.com or smtp.fastmail.com"),
            AuthField(
                "port",
                "Port",
                help=f"{STARTTLS_PORT} (STARTTLS) or {TLS_PORT} (TLS)",
                kind="number",
                default=str(STARTTLS_PORT),
            ),
            AuthField("username", "User name", help="often your email address"),
            AuthField("from_address", "From address", help="the address mail comes from"),
            AuthField(
                "password",
                "Password",
                secret=True,
                help="an app password if your provider has them (Gmail and iCloud do)",
                env=("OPENTRADER_SMTP_PASSWORD",),
            ),
        ),
        description="Alerts and the morning brief by email, over an encrypted connection.",
    )

    def __init__(
        self,
        smtp: Callable[..., Any] | None = None,
        smtp_ssl: Callable[..., Any] | None = None,
        tls: Callable[[], ssl.SSLContext] | None = None,
    ) -> None:
        # tests inject a fake server here; by default smtplib's, looked up when used
        self._smtp = smtp
        self._smtp_ssl = smtp_ssl
        self._tls = tls

    def _sender(self, credentials: Mapping[str, str], to: Sequence[str]) -> EmailSender:
        return EmailSender(
            credentials,
            to,
            self._smtp or smtplib.SMTP,
            self._smtp_ssl or smtplib.SMTP_SSL,
            self._tls or ssl.create_default_context,
        )

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> EmailSender:
        problem = settings_problem(credentials)
        if problem:
            raise EmailError(problem)
        return self._sender(credentials, context.get("notify_to") or ())

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        """Log in over TLS and out again; nothing is sent."""
        problem = settings_problem(credentials)
        if problem:
            return ValidationResult(ok=False, error=problem)
        try:
            _close(self._sender(credentials, ()).login())
        except EmailError as exc:
            return ValidationResult(ok=False, error=str(exc))
        except Exception as exc:
            return ValidationResult(ok=False, error=_smtp_error(exc))
        host, port = credentials["host"].strip(), credentials["port"].strip()
        how = "STARTTLS" if port == str(STARTTLS_PORT) else "TLS"
        who = credentials.get("username") or credentials["from_address"]
        return ValidationResult(ok=True, identity=f"logged in to {host}:{port} ({how}) as {who}")
