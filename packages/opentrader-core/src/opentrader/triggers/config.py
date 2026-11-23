"""What `opentrader run` does unattended, from `~/.opentrader/automation.toml`:

```toml
[signals]
playbook = "swing"          # the playbook that looks at each signal (optional)
team = "swing-team"         # or a team: its lead consults its specialists (optional)

[inbox]
ttl_minutes = 120           # an unapproved ticket expires after this long

[run]
token_budget = 200000       # per signal or job, so one runaway run can't spend a fortune

[filter]                    # your criteria for every idea (see triggers.filters)
skip_symbols = ["GME"]      # also symbols, sides, keywords, skip_keywords, min/max_price

[[sources]]                 # chat groups to read trade calls from
ref = "telegram:main"       # a connector added with `opentrader connect`
chats = ["-1001234567890"]  # only these chats or channels are read
authors = ["@caller"]       # optional: only these usernames or numeric user ids
crypto = true               # optional: a bare $BTC or ETH here is the coin, not a stock
keywords = ["entry"]        # optional: the [filter] keys, for this source alone

[[notify]]                  # where alerts and the morning brief go; repeat for each
ref = "telegram:main"       # a Telegram bot connector
chat = "123456789"          # your private chat with the bot (`opentrader chats telegram:main`)
approvals = true            # Approve and Decline buttons on every new ticket (default true)
brief = "09:00"             # a morning brief at this New York time (optional)
brief_days = "market"       # market, weekdays or daily (default market)
alerts = ["tickets", "exits", "expiries", "failures", "halts", "loss_limit"]   # the default

[[notify]]
ref = "discord:main"        # the Discord bot: channel = "<channel id>" or dm = "<user id>"
channel = "112233445566778899"

[[notify]]
ref = "slack:desk"          # an incoming webhook (`opentrader connect slack:desk`)
alerts = ["tickets", "fills", "exits"]

[[notify]]
ref = "email:me"            # SMTP over TLS (`opentrader connect email:me`)
to = "you@example.com"
brief = "08:30"

[[scans]]                   # a backtest rule run on your symbols daily (see triggers.scans)
name = "breakouts"
rule = "breakout"           # sma-cross, breakout or rsi-dip
watchlist = "techs"         # or symbols = ["AAPL", "MSFT"]
at = "16:15"                # New York time

[[news]]                    # headlines about your symbols (see triggers.news)
name = "wire"
from = "alpaca"             # alpaca, rss (url = ...) or sec (forms, user_agent)
watchlist = "techs"         # or symbols = [...]; the [filter] keys work here too

[[jobs]]
name = "morning-review"
at = "09:45"                # New York time
days = "market"             # market (trading days), weekdays, daily, or fridays and the like
playbook = "swing"
prompt = "Review my open positions against their plans. Propose exits where a plan broke."
watchlist = "techs"         # optional: its symbols are added to the prompt
# plugin = "starter" and automation = "..." mark a job `opentrader automations add` wrote;
# the job is skipped while that plugin is off this desk
```

A single `[notify]` table, as older files have, still works: it is one destination, and with
no `alerts` it gets the tickets only, as it always did. Each `[[notify]]` entry gets the
default alerts unless it lists its own. Only Telegram takes Approve and Decline taps, and
only one Telegram destination may be listed: its chat is the one taps count from.

A job, and the brief, runs once per day at its time. If `opentrader run` was not running
then, it is skipped for that day rather than run hours late; a missed morning review is stale
by noon.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from ..governance.calendar import MARKET_TZ, MarketCalendar
from .filters import FILTER_KEYS, SignalFilter, parse_filter
from .news import News, parse_news
from .scans import Scan, parse_scan

# market (trading days), weekdays, daily, or one weekday's trading days, such as fridays
Days = str
WEEKLY = ("mondays", "tuesdays", "wednesdays", "thursdays", "fridays")
DAYS = ("market", "weekdays", "daily", *WEEKLY)


def days_words(days: str) -> str:
    """`days` in words: "market days", or "Fridays" for a weekly job."""
    if days in WEEKLY:
        return days.capitalize()
    return {"market": "market days", "weekdays": "weekdays", "daily": "every day"}.get(days, days)


LATE_START = timedelta(minutes=30)  # how late a job may still start


@dataclass(frozen=True)
class Job:
    name: str
    at: time
    prompt: str
    days: Days = "market"
    playbook: str | None = None
    model: str | None = None
    watchlist: str | None = None  # its symbols are added to the prompt when it runs
    plugin: str | None = None  # the plugin whose automation added it (`automations add`)
    automation: str | None = None  # that automation's name

    def scheduled_for(self, now: datetime, calendar: MarketCalendar) -> datetime | None:
        """Today's run time in New York, or None when the job does not run today."""
        local = now.astimezone(MARKET_TZ)
        day = local.date()
        if self.days == "weekdays" and day.weekday() >= 5:
            return None
        if self.days in WEEKLY and day.weekday() != WEEKLY.index(self.days):
            return None
        if self.days in ("market", *WEEKLY) and calendar.closure(day):
            return None
        return datetime.combine(day, self.at, MARKET_TZ)

    def due(self, now: datetime, last_run: datetime | None, calendar: MarketCalendar) -> bool:
        when = self.scheduled_for(now, calendar)
        if when is None or now < when or now - when > LATE_START:
            return False
        return last_run is None or last_run < when


@dataclass(frozen=True)
class Source:
    ref: str
    chats: frozenset[str]
    authors: frozenset[str] = frozenset()  # usernames or user ids; empty reads everyone
    crypto: bool = False  # a crypto group: a bare coin ticker ($BTC, ETH) means the coin
    filter: SignalFilter = SignalFilter()  # your criteria for this source's calls

    def accepts(self, chat_id: str, author_handle: str | None) -> bool:
        """`author_handle` is the poster's username or id as the app gives it, never a
        display name: anyone can call themselves "BigCaller"."""
        if chat_id not in self.chats:
            return False
        if not self.authors:
            return True
        return (author_handle or "").lower().lstrip("@") in self.authors


# The kinds of alert a destination can get, in words for `opentrader notify list`.
ALERT_KINDS = {
    "tickets": "tickets waiting in the inbox",
    "fills": "orders that filled",
    "exits": "stop-losses and take-profits that filled",
    "expiries": "options exercised, assigned or expired",
    "failures": "signals, jobs, scans, the signal loop and crypto stop-losses failing",
    "halts": "trading halted or resumed",
    "loss_limit": "the daily loss limit blocking buys",
    "usage": "the monthly model usage cap nearly or fully used",
}
# Fills are off by default: you placed the order, and a busy day would be a stream of them.
DEFAULT_ALERTS = frozenset(ALERT_KINDS) - {"fills"}
# what each connector's destination takes, beyond ref, brief, brief_days and alerts
_TARGETS = {"telegram": {"chat", "approvals"}, "discord": {"channel", "dm"}, "email": {"to"}}
_ADDRESS = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[A-Za-z]{2,}")


@dataclass(frozen=True)
class Notify:
    """One destination for alerts and the brief. Which fields it uses depends on the
    connector: `chat` and `approvals` for Telegram, `channel` or `dm` for Discord, `to` for
    email; a Slack webhook needs none (it posts where it was made for)."""

    ref: str
    chat: str = ""
    approvals: bool = True  # Telegram only: Approve and Decline buttons on tickets
    brief: Job | None = None  # the morning brief, scheduled like a job
    alerts: frozenset[str] = DEFAULT_ALERTS
    channel: str = ""  # Discord: a channel id
    dm: str = ""  # Discord: a user id, for a direct message
    to: tuple[str, ...] = ()  # email: the addresses

    @property
    def connector(self) -> str:
        return self.ref.split(":", 1)[0]

    @property
    def takes_taps(self) -> bool:
        """Telegram's ticket messages carry the buttons; no other destination's do."""
        return self.connector == "telegram" and "tickets" in self.alerts

    def where(self) -> str:
        """Where it sends, in words. Never a key: those are in the keychain."""
        if self.connector == "telegram":
            return f"chat {self.chat}"
        if self.channel:
            return f"channel {self.channel}"
        if self.dm:
            return f"a direct message to user {self.dm}"
        if self.to:
            return ", ".join(self.to)
        if self.connector == "slack":
            return "the webhook's channel"
        return self.ref

    def context(self) -> dict[str, Any]:
        """What the connector is opened with to send here."""
        if self.connector == "telegram":
            return {"notify_chat": self.chat}
        if self.connector == "discord":
            return {"notify_channel": self.channel or None, "notify_dm": self.dm or None}
        if self.connector == "email":
            return {"notify_to": list(self.to)}
        return {}


@dataclass(frozen=True)
class AutomationConfig:
    signal_playbook: str | None = None
    signal_model: str | None = None
    signal_team: str | None = None  # a team handles each signal; its tickets still queue
    inbox_ttl: timedelta = timedelta(hours=2)
    token_budget: int = 200_000
    jobs: tuple[Job, ...] = field(default_factory=tuple)
    sources: tuple[Source, ...] = field(default_factory=tuple)
    notify: Notify | None = None  # the Telegram destination, whose chat takes the taps
    notifiers: tuple[Notify, ...] = ()  # every destination, Telegram's too
    filter: SignalFilter = SignalFilter()  # your criteria for every idea from any source
    scans: tuple[Scan, ...] = ()  # backtest rules run on your symbols once a day
    news: tuple[News, ...] = ()  # headlines about your symbols

    def __post_init__(self) -> None:
        # either may be given: a config built in code with only `notify` sends there
        if self.notify is not None and not self.notifiers:
            object.__setattr__(self, "notifiers", (self.notify,))
        if self.notify is None:
            telegram = [n for n in self.notifiers if n.connector == "telegram"]
            object.__setattr__(self, "notify", telegram[0] if telegram else None)

    @classmethod
    def load(cls, path: Path | None) -> AutomationConfig:
        if path is None or not path.exists():
            return cls()
        with path.open("rb") as fh:
            return cls.from_mapping(tomllib.load(fh))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> AutomationConfig:
        sections = {"signals", "inbox", "run", "jobs", "sources", "notify", "filter", "scans"}
        sections.add("news")
        unknown = set(data) - sections
        if unknown:
            raise ValueError(f"unknown sections: {', '.join(sorted(unknown))}")
        signals = _table(data, "signals", {"playbook", "model", "team", "desk"})
        inbox = _table(data, "inbox", {"ttl_minutes"})
        run = _table(data, "run", {"token_budget"})
        ttl = _number(inbox.get("ttl_minutes", 120), "inbox.ttl_minutes")
        budget = _number(run.get("token_budget", 200_000), "run.token_budget")
        jobs = tuple(_job(j) for j in data.get("jobs", []))
        names = [j.name for j in jobs]
        if len(names) != len(set(names)):
            raise ValueError("job names must be unique")
        sources = tuple(_source(s) for s in data.get("sources", []))
        refs = [s.ref for s in sources]
        if len(refs) != len(set(refs)):
            raise ValueError("list each source once, with all its chats")
        criteria = _table(data, "filter", set(FILTER_KEYS))
        raw_scans = data.get("scans", [])
        if not isinstance(raw_scans, list):
            raise ValueError("scans must be [[scans]] entries")
        scans = tuple(parse_scan(s) for s in raw_scans)
        scan_names = [s.name for s in scans]
        if len(scan_names) != len(set(scan_names)):
            raise ValueError("scan names must be unique")
        raw_news = data.get("news", [])
        if not isinstance(raw_news, list):
            raise ValueError("news must be [[news]] entries")
        news = tuple(parse_news(n) for n in raw_news)
        if len({n.name for n in news}) != len(news):
            raise ValueError("news feed names must be unique")
        return cls(
            scans=scans,
            news=news,
            filter=parse_filter(criteria, "[filter]"),
            signal_playbook=_text(signals, "playbook"),
            signal_model=_text(signals, "model"),
            # `desk` is what it was called before teams were renamed
            signal_team=_text(signals, "team") or _text(signals, "desk"),
            inbox_ttl=timedelta(minutes=ttl),
            token_budget=int(budget),
            jobs=jobs,
            sources=sources,
            notifiers=_echo_free(_notifiers(data.get("notify")), sources),
        )


def _table(data: Mapping[str, Any], name: str, keys: set[str]) -> Mapping[str, Any]:
    table = data.get(name, {})
    if not isinstance(table, Mapping):
        raise ValueError(f"[{name}] must be a table")
    unknown = set(table) - keys
    if unknown:
        raise ValueError(f"unknown settings in [{name}]: {', '.join(sorted(unknown))}")
    return table


def _text(table: Mapping[str, Any], key: str) -> str | None:
    value = table.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{key} must be text")
    return value or None


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        raise ValueError(f"{name} must be a number above zero")
    return float(value)


def _job(raw: Any) -> Job:
    if not isinstance(raw, Mapping):
        raise ValueError("each [[jobs]] entry must be a table")
    allowed = {"name", "at", "prompt", "days", "playbook", "model", "watchlist"}
    allowed |= {"plugin", "automation"}  # written by `opentrader automations add`
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"unknown job settings: {', '.join(sorted(unknown))}")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("every job needs a name")
    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError(f"job {name} needs a prompt")
    try:
        at = time.fromisoformat(str(raw.get("at", "")))
    except ValueError:
        raise ValueError(f"job {name}: at must be HH:MM, New York time") from None
    days = raw.get("days", "market")
    if days not in DAYS:
        raise ValueError(
            f"job {name}: days must be market, weekdays, daily, or a weekday such as fridays"
        )
    return Job(
        name.strip(),
        at,
        prompt.strip(),
        days,
        _text(raw, "playbook"),
        _text(raw, "model"),
        _text(raw, "watchlist"),
        _text(raw, "plugin"),
        _text(raw, "automation"),
    )


def _source(raw: Any) -> Source:
    if not isinstance(raw, Mapping):
        raise ValueError("each [[sources]] entry must be a table")
    unknown = set(raw) - {"ref", "chats", "authors", "crypto", *FILTER_KEYS}
    if unknown:
        raise ValueError(f"unknown source settings: {', '.join(sorted(unknown))}")
    ref = raw.get("ref")
    if not isinstance(ref, str) or ":" not in ref:
        raise ValueError("every source needs a ref such as telegram:main")
    chats = _names(raw.get("chats"), f"source {ref}: chats")
    if not chats:
        raise ValueError(f"source {ref} needs the chats to read, so it never reads them all")
    authors = _names(raw.get("authors", []), f"source {ref}: authors")
    crypto = raw.get("crypto", False)
    if not isinstance(crypto, bool):
        raise ValueError(f"source {ref}: crypto must be true or false")
    return Source(
        ref,
        frozenset(chats),
        frozenset(a.lower().lstrip("@") for a in authors),
        crypto,
        parse_filter(raw, f"source {ref}"),
    )


def _names(value: Any, what: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str | int) for v in value):
        raise ValueError(f"{what} must be a list of names or ids")
    return [str(v).strip() for v in value if str(v).strip()]


def _notifiers(raw: Any) -> tuple[Notify, ...]:
    if raw is None:
        return ()
    found: tuple[Notify, ...]
    if isinstance(raw, Mapping):  # a single [notify], as files had before [[notify]]
        found = (_notify(raw, "[notify]", legacy=True),)
    elif isinstance(raw, list):
        found = tuple(_notify(n, f"[[notify]] {i + 1}") for i, n in enumerate(raw))
    else:
        raise ValueError("[notify] must be a table, or [[notify]] a list of them")
    telegram = [n for n in found if n.connector == "telegram"]
    if len(telegram) > 1:
        raise ValueError(
            "list one Telegram destination: its chat is the one Approve taps count from"
        )
    seen = [(n.ref, n.where()) for n in found]
    if len(seen) != len(set(seen)):
        raise ValueError("each [[notify]] destination must be listed once")
    return found


def _echo_free(notifiers: tuple[Notify, ...], sources: tuple[Source, ...]) -> tuple[Notify, ...]:
    """Refuse a Discord channel that gets alerts and is read as a source by the same bot:
    its "Sold 10 AAPL" would come back as a trade call."""
    read = {(s.ref, chat) for s in sources for chat in s.chats}
    for n in notifiers:
        if n.connector == "discord" and n.channel and (n.ref, n.channel) in read:
            raise ValueError(
                f"[[notify]] {n.ref} sends alerts to channel {n.channel}, which [[sources]] "
                f"{n.ref} reads trade calls from; its alerts would come back as calls. Send "
                "them to another channel, or to you (dm = your user id)"
            )
    return notifiers


def _notify(raw: Any, name: str, legacy: bool = False) -> Notify:
    if not isinstance(raw, Mapping):
        raise ValueError(f"each {name} entry must be a table")
    ref = raw.get("ref")
    if not isinstance(ref, str) or ":" not in ref:
        raise ValueError(f"{name} needs a ref such as telegram:main or slack:desk")
    connector = ref.split(":", 1)[0]
    if "approvals" in raw and connector != "telegram":
        raise ValueError(
            f"{name}: approvals are Telegram only; {ref} gets tickets to read, and you "
            "approve them in the web UI or with `opentrader inbox approve`"
        )
    keys = {"ref", "brief", "brief_days", "alerts"} | _TARGETS.get(connector, set())
    table = _table({name: raw}, name, keys)
    brief = None
    if "brief" in table:
        brief = _job(
            {
                "name": "morning-brief",
                "at": table["brief"],
                "days": table.get("brief_days", "market"),
                "prompt": "-",
            }
        )
    elif "brief_days" in table:
        raise ValueError(f"{name} brief_days needs a brief time")
    # an old [notify] got the tickets only; it still does unless it lists more
    alerts = _alerts(table.get("alerts"), name, frozenset({"tickets"}) if legacy else None)
    notify = Notify(ref, brief=brief, alerts=alerts)
    if connector == "telegram":
        chat = str(table.get("chat", "")).strip()
        # Taps are only taken from this chat's own user, so it must be a private chat: in a
        # group, anyone could press Approve.
        if not chat.isdigit():
            raise ValueError(
                f"{name} chat must be the id of your private chat with the bot (a positive "
                f"number); `opentrader chats {ref}` lists it after you send the bot a message"
            )
        approvals = table.get("approvals", True)
        if not isinstance(approvals, bool):
            raise ValueError(f"{name} approvals must be true or false")
        return replace(notify, chat=chat, approvals=approvals)
    if connector == "discord":
        channel, dm = (str(table.get(k, "")).strip() for k in ("channel", "dm"))
        if bool(channel) == bool(dm) or not (channel or dm).isdigit():
            raise ValueError(
                f"{name}: give the Discord bot channel = a channel id or dm = your user id "
                "(a number; turn on Developer Mode in Discord and copy it)"
            )
        return replace(notify, channel=channel, dm=dm)
    if connector == "email":
        to = table.get("to")
        addresses = [to] if isinstance(to, str) else to
        if not isinstance(addresses, list) or not addresses:
            raise ValueError(f'{name} needs to = "you@example.com", where the email goes')
        for address in addresses:
            if not isinstance(address, str) or not _ADDRESS.fullmatch(address.strip()):
                raise ValueError(f"{name}: {address!r} is not an email address")
        return replace(notify, to=tuple(a.strip() for a in addresses))
    return notify


def _alerts(value: Any, name: str, default: frozenset[str] | None) -> frozenset[str]:
    if value is None:
        return default if default is not None else DEFAULT_ALERTS
    if value == "all":
        return frozenset(ALERT_KINDS)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f'{name} alerts must be a list, such as ["tickets", "exits"]')
    unknown = set(value) - set(ALERT_KINDS)
    if unknown:
        raise ValueError(
            f"{name}: no alert called {', '.join(sorted(unknown))}; "
            f"the kinds are {', '.join(ALERT_KINDS)}"
        )
    return frozenset(value)
