"""News: headlines about your symbols, each one an idea for the agent to judge.

A news feed is in a strategy's automation.toml:

```toml
[[news]]
name = "wire"
from = "alpaca"                # alpaca (Benzinga's wire, free with your Alpaca keys), rss or sec
symbols = ["NVDA", "AMD"]      # the stocks it watches; or watchlist = "techs", or both
keywords = ["guidance", "upgrade"]   # optional: the [filter] keys, for this feed alone

[[news]]
name = "filings"
from = "sec"                   # SEC EDGAR filings by the companies you watch
watchlist = "techs"
forms = ["8-K", "4"]           # 8-K (material events, the default) and 4 (insider trades)
user_agent = "Jane Doe jane@example.com"   # the SEC asks every program for a name and email

[[news]]
name = "blog"
from = "rss"                   # any RSS or Atom feed
url = "https://example.com/feed.xml"
symbols = ["TSLA"]             # an item is about a symbol when it names $TSLA or TSLA
```

Each feed is read every few minutes (`every_minutes`, default 5, at least 10 for the SEC).
A headline about one of its symbols becomes a signal from `news:NAME` with no side: the agent
judges whether it is worth a buy, and the guardrails and your approval come after that, as
for any idea. Items older than `max_age_minutes` (default 60) are left alone, each story is
read once, and at most `per_hour` ideas a feed (default 10) reach the agent; the rest are
kept as Skipped. The text is untrusted, like a chat message: it never steers the agent.
"""

from __future__ import annotations

import hashlib
import html
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from ..core.models import Instrument, NewsItem, Signal
from .filters import FILTER_KEYS, SignalFilter, parse_filter

SOURCE = "news"
KINDS = ("alpaca", "rss", "sec")
# the [filter] keys work here too, except symbols: those are what the feed reads
NEWS_KEYS = frozenset(
    {
        "name",
        "from",
        "url",
        "account",
        "symbols",
        "watchlist",
        "forms",
        "user_agent",
        "every_minutes",
        "max_age_minutes",
        "per_hour",
        *FILTER_KEYS,
    }
)
FORMS = ("8-K", "4", "10-Q", "10-K", "SC 13D", "SC 13G", "S-1")
MAX_SYMBOLS = 50
MAX_SEC_SYMBOLS = 20  # one request per symbol and form: the SEC allows 10 a second, shared
MAX_BYTES = 2_000_000  # a feed bigger than this is cut off, not read whole
MAX_SUMMARY = 600
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_TAG = re.compile(r"<[^>]+>")
SEC_URL = "https://www.sec.gov/cgi-bin/browse-edgar"


@dataclass(frozen=True)
class News:
    name: str
    kind: str  # alpaca, rss or sec
    symbols: tuple[str, ...] = ()
    watchlist: str | None = None
    url: str = ""  # rss: the feed
    account: str = ""  # alpaca: whose keys (default alpaca:paper)
    forms: tuple[str, ...] = ("8-K",)  # sec
    user_agent: str = ""  # sec: "Name email", as the SEC asks
    every: timedelta = timedelta(minutes=5)
    max_age: timedelta = timedelta(minutes=60)
    per_hour: int = 10
    filter: SignalFilter = SignalFilter()

    @property
    def source(self) -> str:
        return f"{SOURCE}:{self.name}"

    def describe(self) -> str:
        """The feed in words: "Alpaca news on NVDA, AMD, every 5 min"."""
        where = {
            "alpaca": "Alpaca news",
            "sec": f"SEC filings ({', '.join(self.forms)})",
            "rss": f"the feed {urllib.parse.urlsplit(self.url).netloc or self.url}",
        }[self.kind]
        what = [f"the {self.watchlist} watchlist"] if self.watchlist else []
        what += list(self.symbols[:5])
        if len(self.symbols) > 5:
            what.append(f"{len(self.symbols) - 5} more")
        minutes = int(self.every.total_seconds() // 60)
        out = f"{where} on {', '.join(what) or 'no symbols'}, every {minutes} min"
        if not self.filter.empty:
            out += f"; {'; '.join(self.filter.describe())}"
        return out

    def to_toml(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "from": self.kind}
        if self.url:
            out["url"] = self.url
        if self.account:
            out["account"] = self.account
        if self.watchlist:
            out["watchlist"] = self.watchlist
        if self.symbols:
            out["symbols"] = list(self.symbols)
        if self.kind == "sec":
            out["forms"] = list(self.forms)
            out["user_agent"] = self.user_agent
        if self.every != News.every:
            out["every_minutes"] = int(self.every.total_seconds() // 60)
        if self.max_age != News.max_age:
            out["max_age_minutes"] = int(self.max_age.total_seconds() // 60)
        if self.per_hour != News.per_hour:
            out["per_hour"] = self.per_hour
        out.update(self.filter.to_toml())
        return out


def parse_news(raw: Any) -> News:
    """One `[[news]]` entry. Raises ValueError saying what's wrong, in your terms."""
    if not isinstance(raw, Mapping):
        raise ValueError("each [[news]] entry must be a table")
    unknown = set(raw) - NEWS_KEYS
    if unknown:
        raise ValueError(f"unknown news settings: {', '.join(sorted(unknown))}")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME.match(name.strip()):
        raise ValueError("every news feed needs a name: lowercase letters, digits and dashes")
    name = name.strip()
    where = f"news {name}"
    kind = raw.get("from")
    if kind not in KINDS:
        raise ValueError(f"{where}: from must be alpaca, rss or sec")
    symbols = raw.get("symbols", [])
    if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
        raise ValueError(f'{where}: symbols must be a list such as ["AAPL", "MSFT"]')
    tickers = tuple(dict.fromkeys(_ticker(s, where) for s in symbols if s.strip()))
    watchlist = _text(raw, "watchlist", where)
    if not tickers and not watchlist:
        raise ValueError(f"{where} needs symbols or a watchlist: it reads news about those")
    if len(tickers) > MAX_SYMBOLS:
        raise ValueError(f"{where}: at most {MAX_SYMBOLS} symbols")
    url = _text(raw, "url", where) or ""
    if kind == "rss":
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("https", "http") or not parts.netloc:
            raise ValueError(f"{where}: url must be the feed's http(s) address")
    elif url:
        raise ValueError(f"{where}: url is for rss feeds only")
    account = _text(raw, "account", where) or ""
    if account and (kind != "alpaca" or not account.startswith("alpaca:")):
        raise ValueError(f"{where}: account is for alpaca news, such as alpaca:paper")
    forms: tuple[str, ...] = News.forms
    user_agent = ""
    if kind == "sec":
        given = raw.get("forms", list(News.forms))
        if not isinstance(given, list) or not given or not all(f in FORMS for f in given):
            raise ValueError(f"{where}: forms are some of {', '.join(FORMS)}")
        forms = tuple(dict.fromkeys(given))
        user_agent = _text(raw, "user_agent", where) or ""
        if "@" not in user_agent or len(user_agent) > 120:
            raise ValueError(
                f'{where}: the SEC asks for user_agent = "Your Name you@example.com" (your '
                "name and email, sent with each request)"
            )
        if len(tickers) > MAX_SEC_SYMBOLS:
            raise ValueError(f"{where}: at most {MAX_SEC_SYMBOLS} symbols for SEC filings")
    elif "forms" in raw or "user_agent" in raw:
        raise ValueError(f"{where}: forms and user_agent are for sec feeds only")
    least = 10 if kind == "sec" else 1
    every = _whole(raw, "every_minutes", 5 if kind != "sec" else 15, least, 1440, where)
    age = _whole(raw, "max_age_minutes", 60, 5, 7 * 1440, where)
    per_hour = _whole(raw, "per_hour", 10, 1, 120, where)
    return News(
        name,
        kind,
        tickers,
        watchlist,
        url,
        account,
        forms,
        user_agent,
        timedelta(minutes=every),
        timedelta(minutes=age),
        per_hour,
        # `symbols` here are the ones the feed reads, not a filter's
        parse_filter({k: v for k, v in raw.items() if k != "symbols"}, where),
    )


def news_from_form(form: Mapping[str, str]) -> News:
    """A feed from the strategy page's form: symbols with commas, keywords with commas."""
    words = lambda key: [w for w in re.split(r"[,\s]+", form.get(key, "")) if w]  # noqa: E731
    raw: dict[str, Any] = {
        "name": form.get("name", "").strip().lower(),
        "from": form.get("from", "").strip(),
        "symbols": words("symbols"),
    }
    for key in ("watchlist", "url", "user_agent"):
        if form.get(key, "").strip():
            raw[key] = form[key].strip()
    keywords = [k.strip() for k in form.get("keywords", "").split(",") if k.strip()]
    if keywords:
        raw["keywords"] = keywords
    if raw["from"] == "sec":
        raw["forms"] = [f for f in FORMS if form.get(f"form_{f}") == "1"] or ["8-K"]
    return parse_news(raw)


def with_watchlists(
    feeds: Iterable[News], lists: Callable[[str], tuple[str, ...] | None]
) -> tuple[list[News], list[str]]:
    """Each feed with its watchlist's symbols added; one whose watchlist isn't on this
    strategy is skipped, with a warning."""
    out, warnings = [], []
    for feed in feeds:
        if feed.watchlist:
            listed = lists(feed.watchlist)
            if listed is None:
                warnings.append(
                    f"news {feed.name} skipped: it needs the {feed.watchlist} watchlist, "
                    "which isn't on this strategy"
                )
                continue
            symbols = tuple(dict.fromkeys((*feed.symbols, *(s.upper() for s in listed))))
            cap = MAX_SEC_SYMBOLS if feed.kind == "sec" else MAX_SYMBOLS
            if len(symbols) > cap:
                warnings.append(f"news {feed.name}: reading the first {cap} symbols only")
            feed = replace(feed, symbols=symbols[:cap])
        out.append(feed)
    return out, warnings


# -- reading -----------------------------------------------------------------------------

Get = Callable[[str, Mapping[str, str]], bytes]  # (url, headers) -> the body


def http_get(url: str, headers: Mapping[str, str]) -> bytes:
    """The body at `url`, at most MAX_BYTES of it. Raises OSError on any failure."""
    request = urllib.request.Request(url, headers={"Accept": "*/*", **headers})
    try:
        with urllib.request.urlopen(request, timeout=15) as resp:  # noqa: S310 - http(s) only
            return bytes(resp.read(MAX_BYTES))
    except urllib.error.HTTPError as exc:
        raise OSError(f"{urllib.parse.urlsplit(url).netloc} said {exc.code} {exc.reason}") from None
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise OSError(f"can't reach {urllib.parse.urlsplit(url).netloc}: {reason}") from None


def read_rss(news: News, get: Get = http_get) -> list[NewsItem]:
    host = urllib.parse.urlsplit(news.url).netloc
    return parse_feed(get(news.url, {"User-Agent": "opentrader"}), host)


def read_sec(news: News, get: Get = http_get) -> list[NewsItem]:
    """Each symbol's recent filings of the feed's forms, from EDGAR's company feeds."""
    items: list[NewsItem] = []
    problems = []
    for symbol in news.symbols:
        for form in news.forms:
            query = urllib.parse.urlencode(
                {
                    "action": "getcompany",
                    "CIK": symbol,
                    "type": form,
                    "owner": "include",
                    "count": 10,
                    "output": "atom",
                }
            )
            try:
                body = get(f"{SEC_URL}?{query}", {"User-Agent": news.user_agent})
            except OSError as exc:
                problems.append(f"{symbol} {form}: {exc}")
                continue
            for item in parse_feed(body, "SEC EDGAR"):
                items.append(replace(item, symbols=(symbol,)))
    if problems and not items and len(problems) == len(news.symbols) * len(news.forms):
        raise OSError("; ".join(problems[:3]))
    return items


def parse_feed(body: bytes, publisher: str) -> list[NewsItem]:
    """The items of an RSS 2.0 or Atom feed, oldest first. Undated items are left out."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise OSError(f"{publisher} didn't send a readable feed ({exc})") from None
    out = []
    for node in root.iter():
        tag = _local(node.tag)
        if tag not in ("item", "entry"):
            continue
        fields = {_local(child.tag): child for child in node}
        title = _plain(fields.get("title"))
        when = _date(_first(fields, "pubDate", "published", "updated"))
        if not title or when is None:
            continue
        link = fields.get("link")
        url = ""
        if link is not None:
            url = (link.get("href") or link.text or "").strip()
        summary = _plain(_first(fields, "description", "summary", "content"))
        ident = _plain(_first(fields, "guid", "id")) or url or title
        out.append(NewsItem(ident, title, when, (), summary[:MAX_SUMMARY], url, publisher))
    return sorted(out, key=lambda i: i.published)


def about(item: NewsItem, news: News) -> list[str]:
    """The feed's symbols this item is about: those the feed tags it with, else those its
    text names ($TSLA anywhere; TSLA as a word, for tickers of three letters or more)."""
    watched = set(news.symbols)
    if item.symbols:
        return [s for s in item.symbols if s in watched]
    text = f"{item.headline} {item.summary}"
    found = []
    for symbol in news.symbols:
        dollar = re.search(rf"\$\b{re.escape(symbol)}\b", text, re.IGNORECASE)
        word = len(symbol) >= 3 and re.search(rf"(?<![\w$.]){re.escape(symbol)}(?!\w)", text)
        if dollar or word:
            found.append(symbol)
    return found


def news_signal(news: News, item: NewsItem, symbol: str, now: datetime) -> Signal:
    digest = hashlib.sha256(item.item_id.encode()).hexdigest()[:16]
    lines = [f"{item.publisher or news.name}, {item.published:%b %d %H:%M} UTC: {item.headline}"]
    if item.summary:
        lines.append(item.summary[:MAX_SUMMARY])
    if item.url:
        lines.append(item.url)
    return Signal(
        f"news-{news.name}-{digest}-{symbol}",
        news.source,
        Instrument(symbol),
        None,
        now,
        raw_text="\n".join(lines),
    )


def _first(fields: Mapping[str, ET.Element], *keys: str) -> ET.Element | None:
    """The first of `keys` the item has. (An element with no children is falsy, so `or`
    would skip it.)"""
    return next((fields[k] for k in keys if k in fields), None)


def _local(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _plain(node: ET.Element | None) -> str:
    if node is None:
        return ""
    text = "".join(node.itertext())
    return " ".join(html.unescape(_TAG.sub(" ", text)).split())


def _date(node: ET.Element | None) -> datetime | None:
    text = (node.text or "").strip() if node is not None else ""
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    return when.astimezone(UTC) if when.tzinfo else when.replace(tzinfo=UTC)


def _ticker(text: str, where: str) -> str:
    symbol = text.strip().upper().lstrip("$")
    if not _TICKER.match(symbol):
        raise ValueError(f"{where}: {text!r} isn't a stock or ETF symbol")
    return symbol


def _text(raw: Mapping[str, Any], key: str, where: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{where}: {key} must be text")
    return value.strip() or None


def _whole(
    raw: Mapping[str, Any], key: str, default: int, least: int, most: int, where: str
) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
        raise ValueError(f"{where}: {key} must be a whole number from {least} to {most}")
    return value
