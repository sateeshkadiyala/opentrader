import httpx
import pytest
from opentrader_discord import DiscordConnector, DiscordError

from opentrader.connectors import check_ports

TOKEN = "bot-token"


def message(mid, content="", author="caller", embeds=(), **extra):
    return {
        "id": str(mid),
        "content": content,
        "timestamp": "2026-10-19T15:00:00.000000+00:00",
        "author": {"id": f"9{mid}", "username": author, "discriminator": "0"},
        "embeds": list(embeds),
        **extra,
    }


class FakeDiscord:
    def __init__(self):
        self.messages = {"111": [message(1, "old: BUY AMD @ 150")]}
        self.status = 200
        self.broken = set()  # channels that answer 403

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bot {TOKEN}"
        if self.status != 200:
            return httpx.Response(self.status, json={"retry_after": 1.5})
        path = request.url.path.removeprefix("/api/v10")
        if path == "/users/@me":
            return httpx.Response(200, json={"id": "777", "username": "calls-bot"})
        if path == "/users/@me/guilds":
            return httpx.Response(200, json=[{"id": "9", "name": "Traders"}])
        if path == "/guilds/9/channels":
            return httpx.Response(
                200,
                json=[
                    {"id": "111", "name": "calls", "type": 0},
                    {"id": "112", "name": "voice", "type": 2},
                ],
            )
        channel = path.split("/")[2] if path.startswith("/channels/") else None
        if channel in self.broken:
            return httpx.Response(403, json={"message": "Missing Access"})
        if channel in self.messages and path == f"/channels/{channel}":
            return httpx.Response(200, json={"id": channel, "name": f"calls-{channel}"})
        if channel in self.messages and path == f"/channels/{channel}/messages":
            after = int(request.url.params.get("after", 0))
            limit = int(request.url.params["limit"])
            found = [m for m in self.messages[channel] if int(m["id"]) > after]
            return httpx.Response(200, json=sorted(found, key=lambda m: -int(m["id"]))[:limit])
        return httpx.Response(404, json={"message": "Unknown Channel"})


def feed(api, channels=("111",)):
    connector = DiscordConnector(transport=httpx.MockTransport(api))
    return connector, connector.open(
        {"bot_token": TOKEN}, "paper", account="main", chats=list(channels)
    )


def test_feed_reads_new_messages_and_embeds():
    api = FakeDiscord()
    connector, f = feed(api)
    check_ports(f, connector.descriptor)
    assert f.poll() == []  # the first poll only notes where the channel is
    api.messages["111"] += [
        message(3, embeds=[{"title": "BUY NVDA", "fields": [{"name": "SL", "value": "208"}]}]),
        message(2, "SELL TSLA @ 250", author="guru"),
        message(4, ""),  # an image, say: nothing to read
    ]
    got = f.poll()
    assert [(m.message_id, m.text, m.author) for m in got] == [
        ("2", "SELL TSLA @ 250", "@guru"),
        ("3", "BUY NVDA\nSL: 208", "@caller"),
    ]
    assert got[0].source == "discord:main" and got[0].chat_title == "#calls-111"
    assert [m.author_handle for m in got] == ["guru", "caller"]
    assert got[0].ts.tzinfo is not None
    assert f.poll() == []


def test_the_bots_own_messages_are_not_read():
    """An alert the bot posted where it reads ("Sold 10 AAPL") is no trade call."""
    api = FakeDiscord()
    _, f = feed(api)
    f.poll()
    own = message(2, "**Filled: AAPL**\nSold 10 AAPL at 190.")
    own["author"] = {"id": "777", "username": "calls-bot", "bot": True}
    api.messages["111"] += [own, message(3, "BUY NVDA @ 215")]
    assert [m.message_id for m in f.poll()] == ["3"]


def test_handles_are_usernames_or_ids_and_webhooks_get_none():
    api = FakeDiscord()
    _, f = feed(api)
    f.poll()
    api.messages["111"] += [
        message(2, "BUY NVDA", author="BigCaller", webhook_id="55"),  # any name it likes
        message(3, "BUY NVDA", author="bigcaller"),
        message(4, "BUY NVDA", author="BigCaller"),
    ]
    api.messages["111"][2]["author"]["discriminator"] = "1234"  # a bot's name, not unique
    assert [(m.author, m.author_handle) for m in f.poll()] == [
        ("@BigCaller", None),
        ("@bigcaller", "93"),
        ("@BigCaller", "bigcaller"),
    ]


def test_one_unreadable_channel_does_not_hold_up_the_others():
    api = FakeDiscord()
    api.messages["222"] = []
    _, f = feed(api, channels=("111", "222"))
    f.poll()
    api.messages["111"].append(message(2, "BUY NVDA @ 215"))
    api.broken.add("222")
    [got] = f.poll()
    assert got.message_id == "2" and f.last_errors == [
        "channel 222: Discord refused the bot (it can't see that channel or read its history)"
    ]
    with pytest.raises(DiscordError, match="channel 222"):  # nothing read at all
        f.poll()
    api.broken.clear()
    api.messages["222"].append(message(7, "SELL TSLA"))
    assert [m.message_id for m in f.poll()] == ["7"] and f.last_errors == []


def test_chats_lists_text_channels_and_validate_names_the_bot():
    connector, f = feed(FakeDiscord())
    assert f.chats() == [("111", "Traders #calls")]
    assert connector.validate({"bot_token": TOKEN}, "paper").identity == "Discord bot calls-bot"


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "check its token"),
        (403, "can't see that channel"),
        (404, "check the channel id"),
        (429, "retry after 1.5s"),
        (500, "answered 500"),
    ],
)
def test_errors_say_what_to_fix(status, reason):
    api = FakeDiscord()
    api.status = status
    _, f = feed(api)
    with pytest.raises(DiscordError, match=reason):
        f.poll()


def test_unreachable_discord_does_not_leak_the_token():
    def down(request):
        raise httpx.ConnectError(f"no route to {request.url} with {request.headers}")

    connector, f = feed(down)
    result = connector.validate({"bot_token": TOKEN}, "paper")
    assert not result.ok and TOKEN not in result.error and "can't reach Discord" in result.error


class FakeDiscordPost:
    """Discord's side of sending: channel messages and opening a direct message."""

    def __init__(self):
        self.posts = []
        self.dms = 0
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import json

        assert request.headers["Authorization"] == f"Bot {TOKEN}"
        assert request.method == "POST"
        path = request.url.path.removeprefix("/api/v10")
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "Missing Permissions"})
        body = json.loads(request.content)
        if path == "/users/@me/channels":
            self.dms += 1
            assert body == {"recipient_id": "777"}
            return httpx.Response(200, json={"id": "dm-1", "type": 1})
        self.posts.append((path, body))
        return httpx.Response(200, json={"id": str(len(self.posts))})


def notifier(api, **target):
    connector = DiscordConnector(transport=httpx.MockTransport(api))
    return connector, connector.open({"bot_token": TOKEN}, "paper", account="main", **target)


def test_sends_escaped_text_to_a_channel_with_no_mentions_allowed():
    from opentrader.core import Notification

    api = FakeDiscordPost()
    connector, f = notifier(api, notify_channel="555")
    check_ports(f, connector.descriptor)
    note = Notification(
        "Ticket t-1 waiting",
        "Why: @everyone [win](https://evil.example) <@123> **now**",
        link="http://127.0.0.1:8700/inbox",
    )
    result = f.send(note)
    assert result.ok and result.message_id == "1"
    [(path, body)] = api.posts
    assert path == "/channels/555/messages"
    assert body["allowed_mentions"] == {"parse": []} and body["flags"] == 4
    text = body["content"]
    assert text.startswith("**Ticket t\\-1 waiting**\n")
    assert "@everyone" not in text and "](https" not in text and "<@123>" not in text
    assert "\\*\\*now\\*\\*" in text
    assert text.endswith("\n<http://127.0.0.1:8700/inbox>")


def test_a_direct_message_opens_the_channel_once():
    from opentrader.core import Notification

    api = FakeDiscordPost()
    _, f = notifier(api, notify_dm="777")
    assert f.send(Notification("a", "b")).ok and f.send(Notification("c", "")).ok
    assert api.dms == 1 and [p for p, _ in api.posts] == ["/channels/dm-1/messages"] * 2


def test_a_long_message_is_cut_to_discords_limit_and_errors_name_no_token():
    from opentrader.core import Notification

    api = FakeDiscordPost()
    _, f = notifier(api, notify_channel="555")
    assert f.send(Notification("long", "x" * 5000, link="http://127.0.0.1:8700/inbox")).ok
    content = api.posts[0][1]["content"]
    assert len(content) <= 2000 and content.endswith("<http://127.0.0.1:8700/inbox>")
    api.status = 403
    result = f.send(Notification("x", "y"))
    assert not result.ok and "can't post in that channel" in result.error
    assert TOKEN not in result.error
    _, nowhere = notifier(api)
    assert "set channel or dm" in nowhere.send(Notification("x", "y")).error
