"""Discord for opentrader: trade calls from server channels, as signals, and alerts to you.

Reads through a bot you create in the Discord developer portal and invite to the server, over
the REST API: each poll asks every listed channel for messages after the last one seen. The
first poll of a channel only notes where it is, so old calls are not replayed. The bot needs
the Message Content intent turned on in the portal, and permission to view the channels and
read their history.

It is also a notifier: with a `[[notify]]` entry in automation.toml it sends alerts and the
morning brief to one channel (`channel = "<id>"`, where it needs Send Messages) or to you in a
direct message (`dm = "<your user id>"`). It sends nowhere else. The text is escaped for
Discord's markdown and sent with no mentions allowed, so a trade call that says @everyone
pings nobody. There are no buttons: tickets are approved in the web UI or the terminal.
The bot's own messages are never read as trade calls, so an alert ("Sold 10 AAPL") posted
where it also reads can't come back as a signal; the config refuses that channel anyway.

Only bots: reading Discord with your own account's token breaks Discord's terms and can get
the account banned, so this connector does not offer it.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

import httpx

from opentrader.connectors import AuthField, ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import ChatMessage, Notification, Port, SendResult
from opentrader.core.escape import for_discord

API = "https://discord.com/api/v10"
TIMEOUT = 15.0
HISTORY_LIMIT = 50
TEXT_CHANNELS = {0, 5}  # text and announcement channels
MAX_CONTENT = 2000  # Discord's limit on one message
SUPPRESS_EMBEDS = 1 << 2  # no link previews under the message


class DiscordError(Exception):
    pass


class DiscordFeed:
    def __init__(
        self,
        token: str,
        source: str,
        channels: list[str],
        transport: httpx.BaseTransport | None = None,
        notify_channel: str | None = None,
        notify_dm: str | None = None,
    ) -> None:
        self.source = source
        self._channels = channels
        self.notify_channel = notify_channel
        self.notify_dm = notify_dm  # a user id: the bot opens a direct message with them
        self._http = httpx.Client(
            base_url=API,
            timeout=TIMEOUT,
            transport=transport,
            headers={"Authorization": f"Bot {token}", "User-Agent": "opentrader"},
        )
        self._last: dict[str, str] = {}
        self._titles: dict[str, str] = {}
        self._me: str | None = None  # the bot's own user id, once asked
        self.last_errors: list[str] = []  # channels the last poll could not read

    def poll(self) -> list[ChatMessage]:
        """New messages from every channel that could be read. When some channels fail, the
        others' messages are still returned and `last_errors` names the failures; when
        nothing could be read, it raises."""
        out: list[ChatMessage] = []
        errors: list[str] = []
        self.last_errors = []
        for channel in self._channels:
            try:
                out += self._poll_channel(channel)
            except Exception as exc:  # one bad channel must not hold up the others
                errors.append(f"channel {channel}: {exc}")
        if errors and not out:
            raise DiscordError("; ".join(errors))
        self.last_errors = errors
        return out

    def _poll_channel(self, channel: str) -> list[ChatMessage]:
        if channel not in self._last:
            info = self._get(f"/channels/{channel}")
            self._titles[channel] = "#" + str(info.get("name") or channel)
            newest = self._get(f"/channels/{channel}/messages", {"limit": 1})
            self._last[channel] = newest[0]["id"] if newest else "0"
            return []
        batch = self._get(
            f"/channels/{channel}/messages",
            {"after": self._last[channel], "limit": HISTORY_LIMIT},
        )
        out = []
        last = self._last[channel]
        me = self._my_id() if batch else ""
        for msg in sorted(batch, key=lambda m: int(m["id"])):  # Discord sends newest first
            last = msg["id"]
            text = _text(msg)
            if text and str((msg.get("author") or {}).get("id") or "") != me:
                out.append(
                    ChatMessage(
                        self.source,
                        channel,
                        str(msg["id"]),
                        text,
                        datetime.fromisoformat(msg["timestamp"]),
                        _author(msg),
                        self._titles.get(channel),
                        _handle(msg),
                    )
                )
        self._last[channel] = last  # only once the whole batch is read
        return out

    def _my_id(self) -> str:
        """The bot's user id: its own messages (the alerts it posts) aren't trade calls."""
        if self._me is None:
            self._me = str(self._get("/users/@me").get("id") or "")
        return self._me

    def chats(self) -> list[tuple[str, str]]:
        """Text channels in the servers the bot is in, to find the ids for the config."""
        found = []
        for guild in self._get("/users/@me/guilds"):
            for ch in self._get(f"/guilds/{guild['id']}/channels"):
                if ch.get("type") in TEXT_CHANNELS:
                    found.append((str(ch["id"]), f"{guild.get('name', '?')} #{ch.get('name')}"))
        return found

    def identity(self) -> str:
        me = self._get("/users/@me")
        return f"Discord bot {me.get('username', '?')}"

    def send(self, notification: Notification) -> SendResult:
        """Post to the channel or the direct message from `[[notify]]`. Everything but the
        link is escaped, and no mention is allowed to ping anyone."""
        try:
            channel = self._notify_target()
            text = f"**{for_discord(notification.title)}**"
            if notification.body:
                text += "\n" + for_discord(notification.body)
            link = f"\n<{notification.link}>" if notification.link else ""
            if len(text) + len(link) > MAX_CONTENT:
                text = text[: MAX_CONTENT - len(link) - 1].rstrip("\\") + "…"
            sent = self._request(
                "POST",
                f"/channels/{channel}/messages",
                json={
                    "content": text + link,
                    "allowed_mentions": {"parse": []},
                    "flags": SUPPRESS_EMBEDS,
                },
            )
        except DiscordError as exc:
            return SendResult(False, error=str(exc))
        return SendResult(True, str(sent.get("id", "")))

    def _notify_target(self) -> str:
        if self.notify_channel:
            return self.notify_channel
        if not self.notify_dm:
            raise DiscordError("nowhere to send; set channel or dm under [[notify]]")
        dm = self._request("POST", "/users/@me/channels", json={"recipient_id": self.notify_dm})
        self.notify_channel = str(dm["id"])  # the same direct message every time
        return self.notify_channel

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params)

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise DiscordError(f"can't reach Discord ({type(exc).__name__})") from None
        if resp.status_code == 429:
            wait = resp.json().get("retry_after", "?") if _is_json(resp) else "?"
            raise DiscordError(f"Discord is rate limiting; retry after {wait}s")
        if resp.status_code in (401, 403):
            raise DiscordError(
                "Discord refused the bot"
                + (
                    " (check its token)"
                    if resp.status_code == 401
                    else " (it can't post in that channel or message you there)"
                    if method == "POST"
                    else " (it can't see that channel or read its history)"
                )
            )
        if resp.status_code == 404:
            raise DiscordError(f"Discord has nothing at {path}; check the channel id")
        if resp.status_code >= 400:
            raise DiscordError(f"Discord answered {resp.status_code}")
        return resp.json()


def _is_json(resp: httpx.Response) -> bool:
    return resp.headers.get("content-type", "").startswith("application/json")


def _text(msg: Mapping[str, Any]) -> str:
    """The message and its embeds: signal bots often post the call as an embed."""
    parts = [str(msg.get("content") or "")]
    for embed in msg.get("embeds") or ():
        parts += [str(embed.get(k) or "") for k in ("title", "description")]
        for f in embed.get("fields") or ():
            parts.append(f"{f.get('name', '')}: {f.get('value', '')}")
    return "\n".join(p for p in parts if p.strip())


def _author(msg: Mapping[str, Any]) -> str | None:
    user = msg.get("author") or {}
    name = user.get("username")
    return f"@{name}" if name else None


def _handle(msg: Mapping[str, Any]) -> str | None:
    """The poster's username, or their id: Discord usernames are unique, but a bot's name
    (one with a discriminator) is not, and a webhook can post under any name."""
    user = msg.get("author") or {}
    if msg.get("webhook_id") or not user:
        return None
    if user.get("username") and str(user.get("discriminator") or "0") == "0":
        return str(user["username"]).lower()
    return str(user["id"]) if user.get("id") else None


class DiscordConnector:
    descriptor = ConnectorDescriptor(
        id="discord",
        title="Discord (bot)",
        ports=frozenset({Port.SIGNALS, Port.NOTIFIER}),
        auth_fields=(
            AuthField(
                "bot_token",
                "Bot token from the developer portal",
                secret=True,
                env=("DISCORD_BOT_TOKEN",),
            ),
        ),
        description="Trade calls from channels your bot reads; alerts to a channel or a DM.",
        docs_url="https://discord.com/developers/applications",
    )

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport  # tests inject a fake Discord here

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> DiscordFeed:
        account = context.get("account") or "default"
        channels = [str(c) for c in context.get("chats") or ()]
        return DiscordFeed(
            credentials["bot_token"],
            f"discord:{account}",
            channels,
            self._transport,
            context.get("notify_channel"),
            context.get("notify_dm"),
        )

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        try:
            return ValidationResult(ok=True, identity=self.open(credentials, mode).identity())
        except Exception as exc:
            return ValidationResult(ok=False, error=f"{type(exc).__name__}: {exc}")


__all__ = ["DiscordConnector", "DiscordError", "DiscordFeed"]
