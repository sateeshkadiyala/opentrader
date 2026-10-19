"""Telegram for opentrader: trade calls from groups and channels, as signals.

Two connectors, both serving the signals port:

- `telegram` reads through a bot you create with @BotFather, over the Bot API. The bot sees
  groups it is added to (with privacy mode off, or only messages that mention it), channels
  where it is an admin, and anything you forward to it in a private chat.
- `telegram-user` reads through your own Telegram account, over the MTProto API (Telethon),
  so it can read any group or channel you are a member of. It logs in once during
  `opentrader connect` and keeps the login in a session file only you can read.

Either way `opentrader run` reads only the chats listed in automation.toml, and only messages
that hold a clear trade call become signals. Nothing here can send a message or place an order.
"""

from __future__ import annotations

import getpass
import json
import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from opentrader.connectors import AuthField, ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import ChatMessage, Port

API = "https://api.telegram.org"
TIMEOUT = 15.0
HISTORY_LIMIT = 50  # newest messages read per chat per poll


class TelegramError(Exception):
    pass


# -- the Bot API -------------------------------------------------------------------------


class TelegramBotFeed:
    """Messages a bot receives, read with getUpdates (short polls, so `run` never waits)."""

    def __init__(
        self, token: str, source: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._token = token
        self.source = source
        self._http = httpx.Client(base_url=API, timeout=TIMEOUT, transport=transport)
        self._offset: int | None = None

    def poll(self) -> list[ChatMessage]:
        params: dict[str, Any] = {
            "timeout": 0,
            "allowed_updates": json.dumps(["message", "channel_post"]),
        }
        if self._offset is not None:
            params["offset"] = self._offset
        updates = self._call("getUpdates", params)
        messages = []
        for update in updates:
            self._offset = max(self._offset or 0, int(update["update_id"]) + 1)
            msg = update.get("message") or update.get("channel_post")
            if msg:
                messages.append(self._message(msg))
        return messages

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
        )

    def _call(self, method: str, params: dict[str, Any]) -> Any:
        try:
            resp = self._http.get(f"/bot{self._token}/{method}", params=params)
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
    """Who wrote it. For a message forwarded to the bot, the original author, so an
    `authors` list can still pick out the group's caller."""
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


class TelegramBotConnector:
    descriptor = ConnectorDescriptor(
        id="telegram",
        title="Telegram (bot)",
        ports=frozenset({Port.SIGNALS}),
        auth_fields=(
            AuthField(
                "bot_token",
                "Bot token from @BotFather",
                secret=True,
                env=("TELEGRAM_BOT_TOKEN",),
            ),
        ),
        description="Trade calls from groups your bot is in, or that you forward to it.",
        docs_url="https://core.telegram.org/bots/tutorial",
    )

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport  # tests inject a fake Telegram here

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> TelegramBotFeed:
        account = context.get("account") or "default"
        return TelegramBotFeed(credentials["bot_token"], f"telegram:{account}", self._transport)

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        try:
            return ValidationResult(ok=True, identity=self.open(credentials, mode).identity())
        except Exception as exc:
            return ValidationResult(ok=False, error=f"{type(exc).__name__}: {exc}")


# -- your own account (MTProto, through Telethon) ----------------------------------------


def session_path(account: str) -> Path:
    base = Path(os.environ.get("OPENTRADER_HOME") or "~/.opentrader").expanduser()
    return base / "telegram" / f"{account}.session"


def _client(credentials: Mapping[str, str], account: str) -> Any:
    from telethon.sync import TelegramClient  # imported here: it is slow to load

    path = session_path(account)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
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

    def poll(self) -> list[ChatMessage]:
        out: list[ChatMessage] = []
        for chat in self._wanted:
            entity = self._entity(chat)
            last = self._last.get(chat)
            if last is None:
                newest = self._client.get_messages(entity, limit=1)
                self._last[chat] = newest[0].id if newest else 0
                continue
            batch = self._client.get_messages(entity, min_id=last, limit=HISTORY_LIMIT)
            for msg in sorted(batch, key=lambda m: m.id):
                self._last[chat] = max(self._last[chat], msg.id)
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
                        )
                    )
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


class TelegramUserConnector:
    descriptor = ConnectorDescriptor(
        id="telegram-user",
        title="Telegram (your account)",
        ports=frozenset({Port.SIGNALS}),
        auth_fields=(
            AuthField("api_id", "API ID from my.telegram.org", env=("TELEGRAM_API_ID",)),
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
            _lock_down(account)
        except Exception as exc:
            return ValidationResult(ok=False, error=f"{type(exc).__name__}: {exc}")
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
