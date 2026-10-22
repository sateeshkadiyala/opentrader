"""Text from signals and models, made safe to show in a chat app or an email.

A trade call, a model's rationale or an error can say anything, including `@everyone`,
`<!channel>`, a masked link or HTML. A notifier sends the title and body of a notification as
plain text: each function here escapes it for one format, so it can't ping a channel, turn
into a link or change the markup around it. Only `Notification.link`, which is ours, is shown
as a link.
"""

from __future__ import annotations

import html
import re

ZWSP = "\u200b"  # zero-width space: breaks a mention or a link without showing
_URL = re.compile(r"(?i)\b(?:([a-z][a-z0-9+.-]{1,15}):(?=//)|(mailto|tel|sms|callto):)")
# a bare name such as evil.example/approve, which chat apps link too: dots before a TLD
_DOMAIN = re.compile(r"(?i)\b(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}\b")
_MENTION = re.compile(r"(?i)@(everyone|here|channel|group)\b")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_DISCORD_SPECIAL = re.compile(r"([\\*_~`|>#\-\[\]()<])")
# Slack's mrkdwn has no escape character: its markup characters become look-alikes
_SLACK_LOOKALIKES = str.maketrans({"*": "∗", "_": "ˍ", "~": "∼", "`": "ˋ"})


def defang(text: str) -> str:
    """`https://x.com` as `https[:]//x[.]com`, `x.com/a` as `x[.]com/a` and `mailto:` as
    `mailto[:]`: still readable, but no app turns it into a link to tap."""
    text = _URL.sub(lambda m: f"{m[1] or m[2]}[:]", text)
    return _DOMAIN.sub(lambda m: m[0].replace(".", "[.]"), text)


def plain(text: str) -> str:
    """No control characters (but newlines and tabs) and no links: an email's text part."""
    return defang(_CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n")))


def one_line(text: str, limit: int = 200) -> str:
    """For an email subject: one line, so no header can be slipped in after it."""
    flat = " ".join(plain(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def for_slack(text: str) -> str:
    """Slack mrkdwn: `&`, `<` and `>` escaped (so no `<!channel>`, `<@U123>` or `<url|text>`),
    @channel and the like broken up, links defanged and the markup characters swapped."""
    text = plain(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = _MENTION.sub(lambda m: f"@{ZWSP}{m[1]}", text)
    return text.translate(_SLACK_LOOKALIKES)


def for_discord(text: str) -> str:
    """Discord markdown: every markup character backslash-escaped (no masked links, no
    `<@id>` mentions, no headings or code), @everyone and @here broken up, links defanged.
    The bot also sends with no mentions allowed, so even a missed one pings nobody."""
    text = _DISCORD_SPECIAL.sub(r"\\\1", plain(text))
    return _MENTION.sub(lambda m: f"@{ZWSP}{m[1]}", text)


def for_html(text: str) -> str:
    """An email's HTML part: escaped, links defanged, line breaks kept."""
    return html.escape(plain(text), quote=True).replace("\n", "<br>\n")
