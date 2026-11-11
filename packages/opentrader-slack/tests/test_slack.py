import json

import httpx
import pytest
from opentrader_slack import SlackConnector, SlackError, webhook_problem

from opentrader.connectors import check_ports
from opentrader.core import Notification
from opentrader.testing import ConnectorContract, NotifierContract

URL = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"


class FakeSlack:
    def __init__(self):
        self.posts = []
        self.status = 200
        self.body = "ok"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == URL
        self.posts.append(json.loads(request.content))
        return httpx.Response(self.status, text=self.body)


def webhook(api):
    connector = SlackConnector(transport=httpx.MockTransport(api))
    return connector, connector.open({"webhook_url": URL}, "paper", account="desk")


def test_posts_escaped_text_and_only_our_link():
    api = FakeSlack()
    connector, hook = webhook(api)
    check_ports(hook, connector.descriptor)
    note = Notification(
        "Ticket t-1 waiting",
        "Why: <!channel> @here <https://evil.example|click> *now* & <@U123>",
        link="http://127.0.0.1:8700/inbox",
    )
    assert hook.send(note).ok
    [post] = api.posts
    text = post["text"]
    assert text.startswith("*Ticket t-1 waiting*\n")
    assert "<!channel>" not in text and "<@U123>" not in text and "@here" not in text
    assert "&lt;https[:]//evil[.]example|click&gt;" in text and "&amp;" in text
    assert "*now*" not in text
    assert text.endswith("\n<http://127.0.0.1:8700/inbox>")  # ours, as a link
    assert post["unfurl_links"] is False


def test_errors_never_show_the_url():
    api = FakeSlack()
    _, hook = webhook(api)
    api.status, api.body = 404, "no_service"
    result = hook.send(Notification("x", "y"))
    assert not result.ok and "deleted" in result.error and "XXXX" not in result.error
    api.status, api.body = 429, ""
    assert "rate limiting" in hook.send(Notification("x", "y")).error

    def down(request):
        raise httpx.ConnectError(f"can't connect to {request.url}")

    _, hook = webhook(down)
    result = hook.send(Notification("x", "y"))
    assert result.error == "can't reach Slack (ConnectError)"


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.slack.com/services/T/B/X",
        "https://hooks.slack.com.evil.example/services/T/B/X",
        "https://evil.example/services/T/B/X",
        "https://user@hooks.slack.com/services/T/B/X",
        "https://hooks.slack.com:8443/services/T/B/X",
        "https://hooks.slack.com/services/T000",
        "not a url",
    ],
)
def test_only_slack_webhook_urls_are_taken(url):
    connector = SlackConnector()
    assert webhook_problem(url)
    result = connector.validate({"webhook_url": url}, "paper")
    assert not result.ok and url not in (result.error or "")
    with pytest.raises(SlackError):
        connector.open({"webhook_url": url}, "paper")


def test_validate_checks_the_form_without_posting():
    api = FakeSlack()
    connector = SlackConnector(transport=httpx.MockTransport(api))
    result = connector.validate({"webhook_url": URL}, "paper")
    assert result.ok and "not posted to" in result.identity and URL not in result.identity
    assert api.posts == []


class TestSlackConnectorContract(ConnectorContract):
    def make_connector(self):
        return SlackConnector(transport=httpx.MockTransport(FakeSlack()))


class TestSlackNotifierContract(NotifierContract):
    def make_notifier(self):
        self.api = FakeSlack()
        return webhook(self.api)[1]

    def sent(self, notifier):
        return [post["text"] for post in self.api.posts]

    def break_it(self, notifier):
        self.api.status, self.api.body = 404, "no_service"
