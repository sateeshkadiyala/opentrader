"""Telegram for opentrader: trade calls from groups and channels, as signals.

Two connectors, both serving the signals port:

- `telegram` reads through a bot you create with @BotFather, over the Bot API. The bot sees
  groups it is added to (with privacy mode off, or only messages that mention it), channels
  where it is an admin, and anything you forward to it in a private chat.
- `telegram-user` reads through your own Telegram account, over the MTProto API (Telethon),
  so it can read any group or channel you are a member of. It logs in once during
  `opentrader connect` and keeps the login in a session file only you can read.

Either way `opentrader run` reads only the chats listed in automation.toml, and only messages
that hold a clear trade call become signals.

The bot is also a notifier: with `[notify]` in automation.toml it sends inbox tickets, with
Approve and Decline buttons, other alerts and the morning brief to your private chat with
it. It never writes to any other chat, and the user-account connector never sends anything at all.
"""

from __future__ import annotations

import getpass
import json
import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from opentrader.connectors import AuthField, ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import ChatMessage, Notification, Port, Reply, SendResult
from opentrader.core.escape import plain
from opentrader.core.paths import home

API = "https://api.telegram.org"
TIMEOUT = 15.0
HISTORY_LIMIT = 50  # messages read per chat per poll, oldest first
BUFFER_LIMIT = 500  # messages kept for a feed nobody reads, when the bot only notifies
UPDATES = ["message", "channel_post", "callback_query"]
UNCHANGED = ("message is not modified", "message to edit not found", "message can't be edited")
START_GRACE = timedelta(seconds=60)  # messages sent this long before the feed opened


class TelegramError(Exception):
    pass


# -- the Bot API -------------------------------------------------------------------------


class TelegramBotFeed:
    """Messages a bot receives, read with getUpdates (short polls, so `run` never waits), and
    the notifications it sends to `notify_chat`, with the taps on their buttons."""

    def __init__(
        self,
        token: str,
        source: str,
        transport: httpx.BaseTransport | None = None,
        notify_chat: str | None = None,
        started: datetime | None = None,
    ) -> None:
        self._token = token
        # Telegram keeps up to a day of updates for a bot; messages from before the feed
        # opened are old calls, not new ones, so poll() leaves them out.
        self._since = (started or datetime.now(UTC)) - START_GRACE
        self.source = source
        self.notify_chat = notify_chat
        self._http = httpx.Client(base_url=API, timeout=TIMEOUT, transport=transport)
        self._offset: int | None = None
        # One getUpdates stream carries both messages and taps, and reading it confirms
        # everything in it, so whichever is read first keeps the other for its reader.
        self._messages: list[ChatMessage] = []
        self._taps: list[Reply] = []
        self._texts: dict[str, str] = {}  # what each notification said, to edit it later

    def poll(self) -> list[ChatMessage]:
        self._fetch()
        messages, self._messages = self._messages, []
        return [m for m in messages if m.ts >= self._since]

    def replies(self) -> list[Reply]:
        self._fetch()
        taps, self._taps = self._taps, []
        return taps

    def send(self, notification: Notification) -> SendResult:
        if not self.notify_chat:
            return SendResult(False, error="no chat to send to; set chat under [notify]")
        # plain text (no parse_mode), so a call's or a model's text can't add markup, and
        # defanged, so only our own link is one to tap; no previews of it either
        title, body = plain(notification.title), plain(notification.body)
        text = f"{title}\n\n{body}" if body else title
        if notification.link:
            text += f"\n\n{notification.link}"
        params: dict[str, Any] = {
            "chat_id": self.notify_chat,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if notification.actions:
            params["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": a.label, "callback_data": a.value} for a in notification.actions]
                ]
            }
        try:
            sent = self._call("sendMessage", params, post=True)
        except TelegramError as exc:
            return SendResult(False, error=str(exc))
        message_id = str(sent["message_id"])
        self._texts[message_id] = text
        return SendResult(True, message_id)

    def answer(self, reply: Reply, text: str, keep_buttons: bool = False) -> None:
        if reply.reply_id:
            # a pop-up when the buttons stay, so the reason isn't missed; a toast otherwise
            try:
                self._call(
                    "answerCallbackQuery",
                    {
                        "callback_query_id": reply.reply_id,
                        "text": text[:200],
                        "show_alert": keep_buttons,
                    },
                    post=True,
                )
            except TelegramError:
                pass  # a tap answered too late; the edit below still says what happened
        if not keep_buttons:
            self.close(reply.message_id, text)

    def close(self, message_id: str, text: str) -> None:
        try:
            self._close(message_id, text)
        except TelegramError as exc:
            # the user deleted the message, or it already says this: nothing left to change
            if not any(gone in str(exc).lower() for gone in UNCHANGED):
                raise

    def _close(self, message_id: str, text: str) -> None:
        chat = self.notify_chat
        original = self._texts.pop(message_id, None)
        if original is not None:
            edit = {"chat_id": chat, "message_id": int(message_id), "text": f"{original}\n\n{text}"}
            self._call("editMessageText", edit, post=True)  # no reply_markup: the buttons go
            return
        # sent before a restart: take the buttons off and answer underneath
        self._call(
            "editMessageReplyMarkup",
            {
                "chat_id": chat,
                "message_id": int(message_id),
                "reply_markup": {"inline_keyboard": []},
            },
            post=True,
        )
        self._call(
            "sendMessage",
            {"chat_id": chat, "text": text, "reply_parameters": {"message_id": int(message_id)}},
            post=True,
        )

    def _fetch(self) -> None:
        params: dict[str, Any] = {"timeout": 0, "allowed_updates": json.dumps(UPDATES)}
        if self._offset is not None:
            params["offset"] = self._offset
        for update in self._call("getUpdates", params):
            self._offset = max(self._offset or 0, int(update["update_id"]) + 1)
            msg = update.get("message") or update.get("channel_post")
            if msg:
                self._messages.append(self._message(msg))
            tap = update.get("callback_query")
            if tap:
                self._taps.append(self._tap(tap))
        del self._messages[:-BUFFER_LIMIT]
        del self._taps[:-BUFFER_LIMIT]

    def _tap(self, tap: dict[str, Any]) -> Reply:
        msg = tap.get("message") or {}
        message_id = str(msg.get("message_id", ""))
        if msg.get("text") and message_id not in self._texts:
            self._texts[message_id] = str(msg["text"])
        return Reply(
            str(tap.get("data") or ""),
            str((tap.get("from") or {}).get("id", "")),
            str((msg.get("chat") or {}).get("id", "")),
            message_id,
            str(tap.get("id", "")),
        )

    def chats(self) -> list[tuple[str, str]]:
        """Chats the bot has pending messages from, to find the ids to list in the config.
        Reading them this way does not mark them read."""
        seen: dict[str, str] = {}
        for update in self._call("getUpdates", {"timeout": 0}):
            msg = update.get("message") or update.get("channel_post") or {}
            chat = msg.get("chat")
            if chat:
                seen[str(chat["id"])] = _chat_title(chat)
        return sorted(seen.items(), key=lambda kv: kv[1].lower())

    def identity(self) -> str:
        me = self._call("getMe", {})
        return f"Telegram bot @{me.get('username', '?')}"

    def _message(self, msg: dict[str, Any]) -> ChatMessage:
        chat = msg["chat"]
        return ChatMessage(
            self.source,
            str(chat["id"]),
            str(msg["message_id"]),
            msg.get("text") or msg.get("caption") or "",
            datetime.fromtimestamp(int(msg["date"]), UTC),
            _bot_author(msg),
            _chat_title(chat),
            _bot_handle(msg),
        )

    def _call(self, method: str, params: dict[str, Any], post: bool = False) -> Any:
        url = f"/bot{self._token}/{method}"
        try:
            resp = self._http.post(url, json=params) if post else self._http.get(url, params=params)
        except httpx.HTTPError as exc:
            # httpx puts the URL, and so the token, in its messages; keep it out of logs
            raise TelegramError(f"can't reach Telegram ({type(exc).__name__})") from None
        try:
            body = resp.json()
        except ValueError:
            raise TelegramError(f"Telegram answered {resp.status_code}") from None
        if not body.get("ok"):
            raise TelegramError(body.get("description") or f"Telegram answered {resp.status_code}")
        return body["result"]


def _chat_title(chat: Mapping[str, Any]) -> str:
    if chat.get("title"):
        return str(chat["title"])
    if chat.get("username"):
        return "@" + str(chat["username"])
    name = " ".join(str(chat[k]) for k in ("first_name", "last_name") if chat.get(k))
    return name or str(chat.get("id"))


def _bot_author(msg: Mapping[str, Any]) -> str | None:
    """Who wrote it, for display. For a forward, the original author; an `authors` list
    goes by `_bot_handle`, the account that posted it here."""
    origin = msg.get("forward_origin") or {}
    user = origin.get("sender_user") or msg.get("from") or {}
    if user.get("username"):
        return "@" + str(user["username"])
    for name in (
        origin.get("sender_user_name"),
        (origin.get("chat") or {}).get("title"),
        msg.get("author_signature"),
        user.get("first_name"),
        (msg.get("sender_chat") or {}).get("title"),
    ):
        if name:
            return str(name)
    return None


def _bot_handle(msg: Mapping[str, Any]) -> str | None:
    """The account that posted the message in this chat: for a forward, whoever forwarded
    it, not the original author, which anyone can forward."""
    # sender_chat: a channel post, or a message sent as a channel or an anonymous admin
    poster = msg.get("sender_chat") or msg.get("from") or {}
    return _handle(poster.get("username"), poster.get("id"))


def _handle(username: Any, user_id: Any) -> str | None:
    if username:
        return str(username).lower().lstrip("@")
    return str(user_id) if user_id is not None else None


class TelegramBotConnector:
    descriptor = ConnectorDescriptor(
        id="telegram",
        title="Telegram (bot)",
        ports=frozenset({Port.SIGNALS, Port.NOTIFIER}),
        auth_fields=(
            AuthField(
                "bot_token",
                "Bot token from @BotFather",
                secret=True,
                env=("TELEGRAM_BOT_TOKEN",),
            ),
        ),
        description="Trade calls from groups your bot is in; tickets and briefs sent to you.",
        docs_url="https://core.telegram.org/bots/tutorial",
    )

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._transport = transport  # tests inject a fake Telegram here
        self._clock = clock

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> TelegramBotFeed:
        account = context.get("account") or "default"
        notify_chat = context.get("notify_chat")
        return TelegramBotFeed(
            credentials["bot_token"],
            f"telegram:{account}",
            self._transport,
            str(notify_chat) if notify_chat else None,
            self._clock(),
        )

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        try:
            return ValidationResult(ok=True, identity=self.open(credentials, mode).identity())
        except Exception as exc:
            return ValidationResult(ok=False, error=f"{type(exc).__name__}: {exc}")


# -- your own account (MTProto, through Telethon) ----------------------------------------


def session_path(account: str) -> Path:
    return home() / "telegram" / f"{account}.session"


def _client(credentials: Mapping[str, str], account: str) -> Any:
    from telethon.sync import TelegramClient  # imported here: it is slow to load

    path = session_path(account)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Telethon would create the file with the umask (often world-readable) and keep it so
    # if the login fails; create it private first.
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    path.chmod(0o600)
    client = TelegramClient(str(path), int(credentials["api_id"]), credentials["api_hash"])
    return client


def _lock_down(account: str) -> None:
    """The session file is a login to the account: only its owner may read it."""
    path = session_path(account)
    if path.exists():
        path.chmod(0o600)


class TelegramUserFeed:
    """New messages in the listed chats, read as you with GetHistory on each poll. The first
    poll of a chat only notes where it is, so old calls are not replayed."""

    def __init__(self, client: Any, source: str, chats: list[str]) -> None:
        self._client = client
        self.source = source
        self._wanted = chats
        self._entities: dict[str, Any] = {}
        self._titles: dict[str, str] = {}
        self._last: dict[str, int] = {}
        self.last_errors: list[str] = []  # chats the last poll could not read

    def poll(self) -> list[ChatMessage]:
        """New messages from every chat that could be read. When some chats fail, the others'
        messages are still returned and `last_errors` names the failures; when nothing
        could be read, it raises."""
        out: list[ChatMessage] = []
        errors: list[str] = []
        self.last_errors = []
        for chat in self._wanted:
            try:
                out += self._poll_chat(chat)
            except Exception as exc:  # one bad chat must not hold up the others
                errors.append(f"chat {chat}: {type(exc).__name__}: {exc}")
        if errors and not out:
            raise TelegramError("; ".join(errors))
        self.last_errors = errors
        return out

    def _poll_chat(self, chat: str) -> list[ChatMessage]:
        entity = self._entity(chat)
        last = self._last.get(chat)
        if last is None:
            newest = self._client.get_messages(entity, limit=1)
            self._last[chat] = newest[0].id if newest else 0
            return []
        # oldest first, so a burst of more than HISTORY_LIMIT is read over the next polls
        batch = self._client.get_messages(entity, min_id=last, limit=HISTORY_LIMIT, reverse=True)
        out = []
        for msg in sorted(batch, key=lambda m: m.id):
            last = max(last, msg.id)
            text = getattr(msg, "message", None) or ""
            if text:
                out.append(
                    ChatMessage(
                        self.source,
                        chat,
                        str(msg.id),
                        text,
                        _aware(msg.date),
                        _user_author(msg),
                        self._titles.get(chat),
                        _user_handle(msg),
                    )
                )
        self._last[chat] = last  # only once the whole batch is read
        return out

    def chats(self) -> list[tuple[str, str]]:
        """Your groups and channels, newest activity first, to find the ids for the config."""
        found = []
        for dialog in self._client.get_dialogs(limit=100):
            if getattr(dialog, "is_group", False) or getattr(dialog, "is_channel", False):
                found.append((str(dialog.id), str(dialog.name)))
        return found

    def _entity(self, chat: str) -> Any:
        if chat not in self._entities:
            ref: Any = int(chat) if chat.lstrip("-").isdigit() else chat
            entity = self._client.get_entity(ref)
            self._entities[chat] = entity
            self._titles[chat] = str(getattr(entity, "title", None) or chat)
        return self._entities[chat]


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _user_author(msg: Any) -> str | None:
    sender = getattr(msg, "sender", None)
    if sender is not None:
        if getattr(sender, "username", None):
            return "@" + str(sender.username)
        for attr in ("title", "first_name"):
            if getattr(sender, attr, None):
                return str(getattr(sender, attr))
    return getattr(msg, "post_author", None)


def _user_handle(msg: Any) -> str | None:
    """The account that posted it (for a forward, the forwarder), never a display name or
    a channel post's signature."""
    sender = getattr(msg, "sender", None)
    username = getattr(sender, "username", None) if sender is not None else None
    sender_id = getattr(msg, "sender_id", None)
    if sender_id is None and sender is not None:
        sender_id = getattr(sender, "id", None)
    return _handle(username, sender_id)


class TelegramUserConnector:
    descriptor = ConnectorDescriptor(
        id="telegram-user",
        title="Telegram (your account)",
        ports=frozenset({Port.SIGNALS}),
        auth_fields=(
            AuthField(
                "api_id", "API ID from my.telegram.org", env=("TELEGRAM_API_ID",), kind="number"
            ),
            AuthField(
                "api_hash", "API hash from my.telegram.org", secret=True, env=("TELEGRAM_API_HASH",)
            ),
        ),
        description="Trade calls from any group or channel you are in, read as you.",
        docs_url="https://my.telegram.org/apps",
    )

    def __init__(
        self,
        client_factory: Callable[[Mapping[str, str], str], Any] = _client,
        ask: Callable[[str], str] = input,
        ask_secret: Callable[[str], str] = getpass.getpass,
    ) -> None:
        self._client_factory = client_factory  # tests inject a fake Telethon client
        self._ask = ask
        self._ask_secret = ask_secret

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> TelegramUserFeed:
        account = context.get("account") or "default"
        client = self._client_factory(credentials, account)
        client.connect()
        if not client.is_user_authorized():
            client.disconnect()
            raise TelegramError(
                f"not logged in; run `opentrader connect telegram-user:{account}` first"
            )
        _lock_down(account)
        chats = [str(c) for c in context.get("chats") or ()]
        return TelegramUserFeed(client, f"telegram-user:{account}", chats)

    def forget(self, account: str) -> list[str]:
        """`opentrader disconnect` also deletes the login, so the account is really out."""
        path = session_path(account)
        if not path.exists():
            return []
        path.unlink()
        return [f"Deleted the Telegram login at {path}."]

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        """Log in, asking for the phone number and the code Telegram sends (and the two-step
        password if the account has one). The session file keeps the login afterwards."""
        account = context.get("account") or "default"
        try:
            client = self._client_factory(credentials, account)
            if not context.get("interactive", True):
                client.connect()
                if not client.is_user_authorized():
                    client.disconnect()
                    return ValidationResult(
                        ok=False,
                        error=f"not logged in; run `opentrader connect telegram-user:{account}`",
                    )
            client.start(
                phone=lambda: self._ask("Phone number, with country code: "),
                code_callback=lambda: self._ask("Login code Telegram just sent you: "),
                password=lambda: self._ask_secret("Two-step verification password: "),
            )
            me = client.get_me()
            client.disconnect()
        except Exception as exc:
            return ValidationResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        finally:
            _lock_down(account)  # a failed or interrupted login leaves a file too
        name = f"@{me.username}" if getattr(me, "username", None) else str(me.first_name)
        return ValidationResult(ok=True, identity=f"Telegram account {name}")


__all__ = [
    "TelegramBotConnector",
    "TelegramBotFeed",
    "TelegramError",
    "TelegramUserConnector",
    "TelegramUserFeed",
    "session_path",
]
