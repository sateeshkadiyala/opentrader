import json
import stat
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from opentrader_telegram import (
    TelegramBotConnector,
    TelegramError,
    TelegramUserConnector,
    session_path,
)

from opentrader.connectors import ConnectorRegistry, check_ports

TOKEN = "123:SECRET-token"


def update(uid, chat_id=-100, text="BUY NVDA @ 215", kind="message", **extra):
    msg = {
        "message_id": uid * 10,
        "date": 1_760_886_000,
        "chat": {"id": chat_id, "title": "Calls", "type": "supergroup"},
        "text": text,
        "from": {"id": 7, "username": "caller"},
        **extra,
    }
    return {"update_id": uid, kind: msg}


class FakeBotApi:
    def __init__(self):
        self.updates = []
        self.offsets = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith(f"/bot{TOKEN}/")
        method = request.url.path.rsplit("/", 1)[1]
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"username": "my_calls_bot"}})
        if method == "getUpdates":
            offset = int(request.url.params.get("offset", 0))
            self.offsets.append(offset)
            pending = [u for u in self.updates if u["update_id"] >= offset]
            return httpx.Response(200, json={"ok": True, "result": pending})
        return httpx.Response(404, json={"ok": False, "description": "Not Found"})


def bot(api):
    connector = TelegramBotConnector(transport=httpx.MockTransport(api))
    return connector, connector.open({"bot_token": TOKEN}, "paper", account="main")


def test_bot_feed_reads_messages_and_channel_posts_once():
    api = FakeBotApi()
    _, feed = bot(api)
    check_ports(feed, TelegramBotConnector.descriptor)
    api.updates = [
        update(1),
        update(2, text=None, caption="SELL TSLA", kind="channel_post", author_signature="Desk"),
        update(3, forward_origin={"type": "user", "sender_user": {"username": "guru"}}),
    ]
    api.updates[1]["channel_post"].pop("from")
    first = feed.poll()
    assert [(m.chat_id, m.message_id, m.text, m.author) for m in first] == [
        ("-100", "10", "BUY NVDA @ 215", "@caller"),
        ("-100", "20", "SELL TSLA", "Desk"),
        ("-100", "30", "BUY NVDA @ 215", "@guru"),  # a forward keeps its original author
    ]
    assert first[0].source == "telegram:main" and first[0].chat_title == "Calls"
    assert first[0].ts == datetime.fromtimestamp(1_760_886_000, UTC)
    assert feed.poll() == [] and api.offsets[-1] == 4  # confirmed, not read again


def test_bot_chats_and_validate():
    api = FakeBotApi()
    connector, feed = bot(api)
    api.updates = [update(1), update(2, chat_id=42, kind="message")]
    api.updates[1]["message"]["chat"] = {"id": 42, "type": "private", "first_name": "Sam"}
    assert feed.chats() == [("-100", "Calls"), ("42", "Sam")]
    assert (
        connector.validate({"bot_token": TOKEN}, "paper").identity == "Telegram bot @my_calls_bot"
    )


def test_bot_errors_never_show_the_token():
    def down(request):
        raise httpx.ConnectError(f"failed to reach {request.url}")

    _, feed = bot(down)
    with pytest.raises(TelegramError) as exc:
        feed.poll()
    assert TOKEN not in str(exc.value) and "can't reach Telegram" in str(exc.value)

    def refused(request):
        return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})

    connector, feed = bot(refused)
    result = connector.validate({"bot_token": TOKEN}, "paper")
    assert not result.ok and "Unauthorized" in result.error and TOKEN not in result.error


def test_registry_finds_both_telegram_connectors():
    registry = ConnectorRegistry()
    registry.discover()
    ids = {d.id for d in registry.descriptors()}
    assert {"telegram", "telegram-user"} <= ids


class FakeClient:
    """The few Telethon calls the user feed makes."""

    def __init__(self, authorized=True):
        self.authorized = authorized
        self.history = {}
        self.started = None
        self.connected = False

    def connect(self):
        self.connected = True

    def disconnect(self):
        self.connected = False

    def is_user_authorized(self):
        return self.authorized

    def start(self, phone, code_callback, password):
        self.started = (phone(), code_callback())
        self.authorized = True

    def get_me(self):
        return SimpleNamespace(username="sateesh", first_name="S")

    def get_entity(self, ref):
        return SimpleNamespace(id=ref, title="Paid Calls" if ref == -1001 else None)

    def get_messages(self, entity, limit, min_id=0):
        found = [m for m in self.history.get(entity.id, []) if m.id > min_id]
        return sorted(found, key=lambda m: -m.id)[:limit]

    def get_dialogs(self, limit):
        return [
            SimpleNamespace(id=-1001, name="Paid Calls", is_group=False, is_channel=True),
            SimpleNamespace(id=5, name="Mom", is_group=False, is_channel=False),
        ]


def message(mid, text, username="caller"):
    sender = SimpleNamespace(username=username)
    return SimpleNamespace(
        id=mid, message=text, date=datetime(2026, 10, 19, 15, mid), sender=sender
    )


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path))
    return tmp_path


def user_connector(client, answers=("+15550100", "12345")):
    it = iter(answers)
    return TelegramUserConnector(
        client_factory=lambda creds, account: client,
        ask=lambda prompt: next(it),
        ask_secret=lambda prompt: "pw",
    )


CREDS = {"api_id": "1234", "api_hash": "abcd"}


def test_user_feed_reads_only_new_messages(home):
    client = FakeClient()
    client.history[-1001] = [message(1, "old call: BUY AMD @ 150")]
    feed = user_connector(client).open(CREDS, "paper", account="me", chats=["-1001"])
    assert feed.poll() == []  # the first poll only notes where the chat is
    client.history[-1001] += [message(3, "BUY NVDA @ 215", "guru"), message(2, "")]
    [new] = feed.poll()
    assert (new.source, new.chat_id, new.message_id, new.author) == (
        "telegram-user:me",
        "-1001",
        "3",
        "@guru",
    )
    assert new.chat_title == "Paid Calls" and new.ts.tzinfo is UTC
    assert feed.poll() == []
    assert feed.chats() == [("-1001", "Paid Calls")]  # groups and channels, not people


def test_user_login_happens_at_connect_and_stays_private(home):
    client = FakeClient(authorized=False)
    connector = user_connector(client)
    with pytest.raises(TelegramError, match="connect telegram-user:me"):
        connector.open(CREDS, "paper", account="me", chats=[])
    check = connector.validate(CREDS, "paper", account="me", interactive=False)
    assert not check.ok and "not logged in" in check.error and client.started is None
    path = session_path("me")
    path.parent.mkdir(parents=True)
    path.write_text("session")
    result = connector.validate(CREDS, "paper", account="me")
    assert result.ok and result.identity == "Telegram account @sateesh"
    assert client.started == ("+15550100", "12345")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert connector.forget("me") == [f"Deleted the Telegram login at {path}."]
    assert not path.exists() and connector.forget("me") == []


def test_bot_updates_shape_is_json_safe():
    # allowed_updates goes as a JSON list, as the Bot API expects
    seen = {}

    def api(request):
        seen.update(request.url.params)
        return httpx.Response(200, json={"ok": True, "result": []})

    _, feed = bot(api)
    feed.poll()
    assert json.loads(seen["allowed_updates"]) == ["message", "channel_post"]
