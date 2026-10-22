"""Slack for opentrader: alerts and the morning brief, posted through an incoming webhook.

An incoming webhook posts to the one channel it was made for, and the URL is all it takes to
post there, so it is a secret: `opentrader connect slack:<name>` asks for it without showing
it and keeps it in the OS keychain, and it never appears in a message, a log or the journal.
Only `https://hooks.slack.com/` URLs are taken. Checking one (`connect`, `doctor`) looks at
its form only: Slack has no way to test a webhook without posting to the channel.

The text is escaped for Slack's mrkdwn, so a trade call or a model's rationale can't ping the
channel (`<!channel>`, `@here`), mention someone or post a link. It only posts: there are no
buttons, and tickets are approved in the web UI or the terminal.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

from opentrader.connectors import AuthField, ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import Notification, Port, SendResult
from opentrader.core.escape import for_slack

HOST = "hooks.slack.com"
TIMEOUT = 15.0
MAX_TEXT = 3000  # Slack takes more, but a phone's preview is short anyway


class SlackError(Exception):
    pass


def webhook_problem(url: str) -> str | None:
    """Why `url` isn't a Slack incoming webhook URL, or None when it looks like one. Says
    nothing of the URL itself: it is the secret."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return "that isn't a URL"
    if parts.scheme != "https" or parts.hostname != HOST or parts.netloc != HOST or port:
        return f"an incoming webhook URL starts with https://{HOST}/"
    if len(parts.path.strip("/").split("/")) < 3 or parts.query or parts.fragment:
        return f"that's not a whole webhook URL; copy it again (https://{HOST}/services/...)"
    return None


class SlackWebhook:
    def __init__(self, url: str, transport: httpx.BaseTransport | None = None) -> None:
        self._url = url.strip()
        self._http = httpx.Client(timeout=TIMEOUT, transport=transport)

    def send(self, notification: Notification) -> SendResult:
        problem = webhook_problem(self._url)
        if problem:
            return SendResult(False, error=f"the saved webhook won't do: {problem}")
        text = f"*{for_slack(notification.title)}*"
        if notification.body:
            text += "\n" + for_slack(notification.body)
        link = f"\n<{notification.link}>" if notification.link else ""
        if len(text) + len(link) > MAX_TEXT:
            text = text[: MAX_TEXT - len(link) - 1] + "…"
        payload = {"text": text + link, "unfurl_links": False, "unfurl_media": False}
        try:
            resp = self._http.post(self._url, json=payload)
        except httpx.HTTPError as exc:
            # httpx puts the URL, and so the secret, in its messages; keep it out
            return SendResult(False, error=f"can't reach Slack ({type(exc).__name__})")
        if resp.status_code == 200:
            return SendResult(True)
        said = resp.text.strip()[:60] if resp.text else ""
        if resp.status_code in (403, 404, 410) or said in ("no_service", "invalid_token"):
            return SendResult(
                False,
                error=f"Slack refused the webhook ({said or resp.status_code}): it was deleted or "
                "its app removed; make a new one and `opentrader connect` it again",
            )
        if resp.status_code == 429:
            return SendResult(False, error="Slack is rate limiting; it is tried again later")
        return SendResult(False, error=f"Slack answered {resp.status_code} {said}".strip())


class SlackConnector:
    descriptor = ConnectorDescriptor(
        id="slack",
        title="Slack (incoming webhook)",
        ports=frozenset({Port.NOTIFIER}),
        auth_fields=(
            AuthField(
                "webhook_url",
                "Incoming webhook URL",
                secret=True,
                help=f"from your Slack app's Incoming Webhooks page; starts https://{HOST}/",
                env=("SLACK_WEBHOOK_URL",),
            ),
        ),
        description="Alerts and the morning brief posted to one Slack channel.",
        docs_url="https://api.slack.com/messaging/webhooks",
    )

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport  # tests inject a fake Slack here

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> SlackWebhook:
        problem = webhook_problem(credentials["webhook_url"])
        if problem:
            raise SlackError(problem)
        return SlackWebhook(credentials["webhook_url"], self._transport)

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        """The URL's form only: posting is the one way to test a webhook, and a check must
        not post to the channel. `opentrader notify test` does that, when you ask."""
        problem = webhook_problem(credentials.get("webhook_url", ""))
        if problem:
            return ValidationResult(ok=False, error=problem)
        return ValidationResult(ok=True, identity="a Slack incoming webhook (not posted to)")


__all__ = ["SlackConnector", "SlackError", "SlackWebhook", "webhook_problem"]
