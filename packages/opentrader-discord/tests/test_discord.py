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
            return httpx.Response(200, json={"username": "calls-bot"})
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
