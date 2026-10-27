import json
import os
import stat
import sys
from datetime import UTC, datetime
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from opentrader_telegram import (
    TelegramBotConnector,
    TelegramError,
    TelegramUserConnector,
    session_path,
)

from opentrader import cli
from opentrader.connectors import ConnectorRegistry, check_ports
from opentrader.core import Action, Notification, Notifier, ReplyChannel
from opentrader.core.paths import MODES_APPLY
from opentrader.testing import owner_only

TOKEN = "123:SECRET-token"
OPENED = datetime.fromtimestamp(1_760_886_000, UTC)  # when the test feeds open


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


def bot(api, opened=OPENED):
    connector = TelegramBotConnector(transport=httpx.MockTransport(api), clock=lambda: opened)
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
    api.updates[1]["channel_post"]["sender_chat"] = {"id": -100, "title": "Calls"}
    first = feed.poll()
    assert [(m.chat_id, m.message_id, m.text, m.author) for m in first] == [
        ("-100", "10", "BUY NVDA @ 215", "@caller"),
        ("-100", "20", "SELL TSLA", "Desk"),
        ("-100", "30", "BUY NVDA @ 215", "@guru"),  # a forward keeps its original author
    ]
    # but only who posted it here passes an authors filter: the forwarder, and the channel
    assert [m.author_handle for m in first] == ["caller", "-100", "caller"]
    assert first[0].source == "telegram:main" and first[0].chat_title == "Calls"
    assert first[0].ts == datetime.fromtimestamp(1_760_886_000, UTC)
    assert feed.poll() == [] and api.offsets[-1] == 4  # confirmed, not read again


def test_bot_handles_are_usernames_or_ids_never_display_names():
    api = FakeBotApi()
    _, feed = bot(api)
    api.updates = [
        update(1, **{"from": {"id": 7, "first_name": "BigCaller"}}),
        update(2, **{"from": {"id": 8, "username": "BigCaller"}}),
        update(3, forward_origin={"type": "hidden_user", "sender_user_name": "bigcaller"}),
    ]
    assert [(m.author, m.author_handle) for m in feed.poll()] == [
        ("BigCaller", "7"),
        ("@BigCaller", "bigcaller"),
        ("@caller", "caller"),  # a hidden forward: whoever forwarded it
    ]


def test_bot_feed_skips_the_backlog_from_before_it_opened():
    api = FakeBotApi()
    _, feed = bot(api, opened=datetime.fromtimestamp(1_760_886_000 + 3600, UTC))
    api.updates = [update(1), update(2, date=1_760_886_000 + 3590)]  # an hour old, and new
    assert [m.message_id for m in feed.poll()] == ["20"]
    assert api.offsets[-1] == 0 and feed.poll() == [] and api.offsets[-1] == 3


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
        self.broken = set()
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

    def get_messages(self, entity, limit, min_id=0, reverse=False):
        if entity.id in self.broken:
            raise ConnectionError(f"can't read {entity.id}")
        found = [m for m in self.history.get(entity.id, []) if m.id > min_id]
        return sorted(found, key=lambda m: m.id if reverse else -m.id)[:limit]

    def get_dialogs(self, limit):
        return [
            SimpleNamespace(id=-1001, name="Paid Calls", is_group=False, is_channel=True),
            SimpleNamespace(id=5, name="Mom", is_group=False, is_channel=False),
        ]


def message(mid, text, username="caller", sender_id=7, **sender):
    sender = SimpleNamespace(username=username, id=sender_id, **sender)
    return SimpleNamespace(
        id=mid,
        message=text,
        date=datetime(2026, 10, 19, 15, mid % 60),
        sender=sender,
        sender_id=sender_id,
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
    assert new.chat_title == "Paid Calls" and new.ts.tzinfo is UTC and new.author_handle == "guru"
    assert feed.poll() == []
    assert feed.chats() == [("-1001", "Paid Calls")]  # groups and channels, not people


def test_user_feed_reads_a_burst_oldest_first_without_skipping(home):
    client = FakeClient()
    feed = user_connector(client).open(CREDS, "paper", account="me", chats=["-1001"])
    feed.poll()
    client.history[-1001] = [message(i, f"BUY NVDA @ {200 + i}") for i in range(1, 121)]
    ids = [m.message_id for m in feed.poll() + feed.poll() + feed.poll()]
    assert ids == [str(i) for i in range(1, 121)] and feed.poll() == []


def test_user_feed_handles_are_usernames_or_ids(home):
    client = FakeClient()
    feed = user_connector(client).open(CREDS, "paper", account="me", chats=["-1001"])
    feed.poll()
    client.history[-1001] = [
        message(1, "BUY NVDA", username=None, sender_id=42, first_name="BigCaller"),
        message(2, "BUY NVDA", username="BigCaller"),
    ]
    assert [(m.author, m.author_handle) for m in feed.poll()] == [
        ("BigCaller", "42"),
        ("@BigCaller", "bigcaller"),
    ]


def test_one_unreadable_chat_does_not_hold_up_the_others(home):
    client = FakeClient()
    feed = user_connector(client).open(CREDS, "paper", account="me", chats=["-1001", "-1002"])
    feed.poll()
    client.history[-1001] = [message(1, "BUY NVDA @ 215")]
    client.broken.add(-1002)
    [got] = feed.poll()
    assert got.message_id == "1" and feed.last_errors == [
        "chat -1002: ConnectionError: can't read -1002"
    ]
    with pytest.raises(TelegramError, match="chat -1002"):  # nothing read at all: an error
        feed.poll()
    client.broken.clear()
    client.history[-1002] = [message(5, "BUY AMD @ 150")]
    assert [m.message_id for m in feed.poll()] == ["5"] and feed.last_errors == []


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
    assert owner_only(path)
    assert connector.forget("me") == [f"Deleted the Telegram login at {path}."]
    assert not path.exists() and connector.forget("me") == []


def test_session_file_is_private_from_the_start(home, monkeypatch):
    seen = {}

    class Client:
        def __init__(self, path, api_id, api_hash):
            seen["mode"] = stat.S_IMODE(os.stat(path).st_mode)

    telethon = ModuleType("telethon")
    telethon.sync = ModuleType("telethon.sync")
    telethon.sync.TelegramClient = Client
    monkeypatch.setitem(sys.modules, "telethon", telethon)
    monkeypatch.setitem(sys.modules, "telethon.sync", telethon.sync)
    old = os.umask(0o022)
    try:
        TelegramUserConnector()._client_factory(CREDS, "me")
    finally:
        os.umask(old)
    assert seen["mode"] == 0o600 or not MODES_APPLY


def test_a_failed_login_still_locks_the_session_file(home):
    client = FakeClient(authorized=False)
    path = session_path("me")
    path.parent.mkdir(parents=True)
    path.write_text("half a login")
    path.chmod(0o644)

    def interrupted(**kwargs):
        raise KeyboardInterrupt  # not an Exception: Ctrl-C at the code prompt

    client.start = interrupted
    with pytest.raises(KeyboardInterrupt):
        user_connector(client).validate(CREDS, "paper", account="me")
    assert owner_only(path)


def test_disconnect_deletes_the_login_without_a_keychain(home, monkeypatch, capsys):
    monkeypatch.setattr("opentrader.connectors.credentials._keyring", lambda: None)
    path = session_path("me")
    path.parent.mkdir(parents=True)
    path.write_text("session")
    assert cli.main(["disconnect", "telegram-user:me"]) == 1  # the keychain error still shows
    assert not path.exists() and "Deleted the Telegram login" in capsys.readouterr().out


def test_bot_updates_shape_is_json_safe():
    # allowed_updates goes as a JSON list, as the Bot API expects
    seen = {}

    def api(request):
        seen.update(request.url.params)
        return httpx.Response(200, json={"ok": True, "result": []})

    _, feed = bot(api)
    feed.poll()
    assert json.loads(seen["allowed_updates"]) == ["message", "channel_post", "callback_query"]


class FakeChatApi(FakeBotApi):
    """The bot API calls notifications make, on top of getUpdates."""

    def __init__(self):
        super().__init__()
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[1]
        if request.method == "POST":
            body = json.loads(request.content)
            self.calls.append((method, body))
            if method == "sendMessage":
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})
            return httpx.Response(200, json={"ok": True, "result": True})
        return super().__call__(request)


def tap(uid, data="approve:t-1", sender=555, chat=555, text="Ticket t-1\n\nBUY 4 ABC"):
    return {
        "update_id": uid,
        "callback_query": {
            "id": f"q{uid}",
            "from": {"id": sender},
            "data": data,
            "message": {"message_id": 77, "chat": {"id": chat}, "text": text},
        },
    }


def notifier(api):
    connector = TelegramBotConnector(transport=httpx.MockTransport(api), clock=lambda: OPENED)
    return connector.open({"bot_token": TOKEN}, "paper", account="main", notify_chat="555")


def test_bot_sends_buttons_and_reads_taps_beside_messages():
    api = FakeChatApi()
    bot_ = notifier(api)
    assert isinstance(bot_, Notifier) and isinstance(bot_, ReplyChannel)
    note = Notification("Ticket t-1", "BUY 4 ABC", "action", (Action("Approve", "approve:t-1"),))
    sent = bot_.send(note)
    assert sent.ok and sent.message_id == "77"
    method, body = api.calls[-1]
    assert method == "sendMessage" and body["chat_id"] == "555"
    assert body["text"] == "Ticket t-1\n\nBUY 4 ABC"
    assert body["reply_markup"] == {
        "inline_keyboard": [[{"text": "Approve", "callback_data": "approve:t-1"}]]
    }
    # one update stream: a poll for messages keeps the tap for replies(), and the other way
    api.updates = [update(1), tap(2)]
    assert [m.message_id for m in bot_.poll()] == ["10"]
    [reply] = bot_.replies()
    assert (reply.value, reply.sender_id, reply.chat_id, reply.message_id, reply.reply_id) == (
        "approve:t-1",
        "555",
        "555",
        "77",
        "q2",
    )
    assert bot_.replies() == [] and bot_.poll() == []

    bot_.answer(reply, "Placed.")
    assert api.calls[-2] == (
        "answerCallbackQuery",
        {"callback_query_id": "q2", "text": "Placed.", "show_alert": False},
    )
    method, body = api.calls[-1]
    assert method == "editMessageText" and "reply_markup" not in body  # the buttons go
    assert body["text"] == "Ticket t-1\n\nBUY 4 ABC\n\nPlaced."


def test_alerts_are_defanged_and_only_our_link_is_one():
    api = FakeChatApi()
    bot_ = notifier(api)
    note = Notification(
        "Filled: AAPL",
        "Approve at https://evil.example/approve or evil.example/x",
        link="https://trade.example/inbox",
    )
    assert bot_.send(note).ok
    _, body = api.calls[-1]
    assert "https://evil" not in body["text"] and "evil.example/x" not in body["text"]
    assert "https[:]//evil[.]example/approve" in body["text"]
    assert body["text"].endswith("\n\nhttps://trade.example/inbox")  # ours, as it is
    assert body["link_preview_options"] == {"is_disabled": True}


def test_a_tap_that_keeps_the_ticket_waiting_keeps_its_buttons():
    api = FakeChatApi()
    bot_ = notifier(api)
    api.updates = [tap(1)]
    [reply] = bot_.replies()
    bot_.answer(reply, "Not placed, the market is closed.", keep_buttons=True)
    assert [m for m, _ in api.calls] == ["answerCallbackQuery"]
    assert api.calls[0][1]["show_alert"] is True


def test_closing_a_ticket_sent_before_a_restart():
    api = FakeChatApi()
    bot_ = notifier(api)
    bot_.close("70", "No longer waiting: expired.")
    assert [m for m, _ in api.calls] == ["editMessageReplyMarkup", "sendMessage"]
    assert api.calls[0][1]["reply_markup"] == {"inline_keyboard": []}
    assert api.calls[1][1]["reply_parameters"] == {"message_id": 70}


def test_send_failures_are_reported_not_raised():
    def down(request):
        raise httpx.ConnectError(f"failed to reach {request.url}")

    bot_ = notifier(down)
    result = bot_.send(Notification("hi", ""))
    assert not result.ok and "can't reach Telegram" in result.error and TOKEN not in result.error
    no_chat = TelegramBotConnector(transport=httpx.MockTransport(FakeChatApi())).open(
        {"bot_token": TOKEN}, "paper"
    )
    assert "no chat" in no_chat.send(Notification("hi", "")).error


def test_closing_a_message_that_is_gone_or_unchanged_is_fine():
    class Gone(FakeChatApi):
        def __call__(self, request):
            if request.method == "POST" and request.url.path.endswith("editMessageReplyMarkup"):
                return httpx.Response(
                    400, json={"ok": False, "description": "Bad Request: message to edit not found"}
                )
            return super().__call__(request)

    api = Gone()
    notifier(api).close("70", "No longer waiting: expired.")
    assert [m for m, _ in api.calls] == []


def test_an_alert_is_plain_text_with_our_link_last():
    api = FakeChatApi()
    note = Notification(
        "Filled: AAPL", "Bought 10 AAPL at 95.5.", link="http://127.0.0.1:8700/inbox"
    )
    assert notifier(api).send(note).ok
    method, body = api.calls[-1]
    assert body["text"] == "Filled: AAPL\n\nBought 10 AAPL at 95.5.\n\nhttp://127.0.0.1:8700/inbox"
    assert "parse_mode" not in body and "reply_markup" not in body
