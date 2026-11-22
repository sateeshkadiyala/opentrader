"""What the pages share: the snapshot and request types, and small formatting helpers."""

from __future__ import annotations

import hmac
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from ...core.models import (
    Account,
    Bar,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    Signal,
    Timeframe,
)
from ...core.options import (
    resolve_instrument,
)
from ...core.spreads import describe_intent, limit_words
from ...governance.calendar import MARKET_TZ
from ...journal import Journal
from ..chat import (
    shorten,
)
from ..trading import Preview

COOKIE = "opentrader_ui"


THEME_COOKIE = "opentrader_theme"  # light, dark, or none: follow the OS


THEMES = ("auto", "light", "dark")


MAX_FORM = 8 * 1024
_NO_PAGE = '<p>No such page. <a href="/">Back to the Desk</a></p>'


# a ticker (BRK.B, or BRK-B as Yahoo writes it), or a crypto pair such as BTC/USD
SYMBOL = re.compile(r"^(?:[A-Z][A-Z0-9.-]{0,9}|[A-Z0-9]{2,10}/USD)$")


REPORT_DAYS = {"7": 7, "30": 30, "0": 0, "all": 0}


SIDEBAR_CHATS = 30  # the sidebar lists the newest; the Chats page has the rest


REVIEW_FOR = timedelta(minutes=15)  # how long an order ticket's review can wait for Approve


MAX_SHARES = 1_000_000


JOURNAL_PAGE = 100  # events on one page of the Journal


# what looks like a key or token, to blank out of settings shown on a page: a Telegram bot
# token, a long run of letters and digits, or anything after key=, token= and the like
_SECRET = re.compile(
    r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"
    r"|\b(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{24,}\b"
    r"|(?i:(?:api[_-]?key|token|secret|password|passwd)\s*[=:]\s*)\S+"
)


QUIET_KINDS = {"model_turn", "tool_run", "session_start", "equity_snapshot"}


EXPIRY_DAYS, EXPIRY_ROWS = 7, 8  # the Desk lists options settled this recently, this many


# what the broker hooks say about an order, to put in words from the journal's record of it
_ORDER_IS = re.compile(r"(?:Placed: |Closing \S+: )?[Oo]rder (\S+) is ([a-z_]+)\.")


_ORDER_DONE = re.compile(r"^(?:Bought|Sold|Order to|Cancelled the order|The broker rejected)")


_CLOSED = (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED)


@dataclass(frozen=True)
class Snapshot:
    """What the broker says right now. `error` explains a missing account."""

    account: Account | None = None
    positions: Sequence[Position] = ()
    quotes: dict[str, Quote] = field(default_factory=dict)
    open_orders: Sequence[Order] = ()
    error: str | None = None


@dataclass(frozen=True)
class Step:
    """One first-run step on the Get started page. `detail` is HTML."""

    title: str
    done: bool
    detail: str
    ask: str = ""  # a message the Ask button sends to the chat


@dataclass(frozen=True)
class SymbolData:
    """A quote and bars for one symbol's page. `error` explains what's missing; `note` what
    the chart shows instead (daily closes when the feed has no intraday bars). `prev_close`
    is the last close before the quote's day, for the change."""

    quote: Quote | None = None
    bars: Sequence[Bar] = ()
    error: str | None = None
    prev_close: Decimal | None = None
    span: str = "6M"
    intraday: bool = False
    note: str | None = None


# The symbol page's chart ranges: the bars asked for, and how far back. 1D and 5D are
# intraday when the feed has intraday bars (a feed says it hasn't with `intraday = False`).
SPANS = ("1D", "5D", "1M", "6M", "1Y")


DEFAULT_SPAN = "6M"


_DAILY = {"1M": 22, "6M": 130, "1Y": 260}  # sessions shown


_INTRADAY = {"1D": (Timeframe.M5, 1), "5D": (Timeframe.M15, 5)}  # bar size, sessions


def read_symbol(
    data: Any, symbol: str, span: str = DEFAULT_SPAN, now: datetime | None = None
) -> SymbolData:
    """A symbol page's quote and bars for one range, from a market data feed. A feed that
    can't give intraday bars gets the last month of daily closes for 1D and 5D, with a note
    saying so."""
    span = span if span in SPANS else DEFAULT_SPAN
    now = now or datetime.now(UTC)
    instrument = resolve_instrument(symbol)
    quote = None
    daily: list[Bar] = []
    try:
        quote = data.quote(instrument)
    except Exception:
        pass
    back = {"1M": 40, "6M": 200, "1Y": 380}.get(span, 45)
    try:
        daily = list(data.bars(instrument, Timeframe.D1, now - timedelta(days=back), now))
    except Exception:
        pass
    prev = _prev_close(daily, quote)
    bars: list[Bar] = []
    intraday, note = False, None
    if span in _INTRADAY:
        size, sessions = _INTRADAY[span]
        if getattr(data, "intraday", True):
            try:
                found = data.bars(instrument, size, now - timedelta(days=sessions + 6), now)
            except Exception:
                found = []
            days = sorted({b.ts.astimezone(MARKET_TZ).date() for b in found})[-sessions:]
            bars = [b for b in found if b.ts.astimezone(MARKET_TZ).date() in days]
            if not bars:
                note = "No intraday bars came from the data feed"
        else:
            note = "This data feed has daily bars only, so there's no intraday chart"
        if bars:
            intraday = True
        else:
            bars = daily[-_DAILY["1M"] :]
            note = f"{note}; the chart shows the last month of daily closes."
    else:
        bars = daily[-_DAILY[span] :]
    if quote is None and not bars:
        return SymbolData(error=f"No data for {symbol}. Check the symbol.", span=span)
    error = None
    if quote is None:
        error = "No live quote right now; the chart shows the last close."
    elif not bars:
        error = "No price history for a chart."
    return SymbolData(quote, bars, error, prev, span, intraday, note)


def _prev_close(daily: Sequence[Bar], quote: Quote | None) -> Decimal | None:
    """The last daily close before the day of the quote (or of the last bar)."""
    if not daily:
        return None
    day = (quote.ts if quote is not None else daily[-1].ts).astimezone(MARKET_TZ).date()
    before = [b for b in daily if b.ts.astimezone(MARKET_TZ).date() < day]
    return before[-1].close if before else None


@dataclass(frozen=True)
class BacktestRequest:
    """A backtest asked for on the Backtest page, checked and ready to run."""

    strategy: str
    symbols: Sequence[str]
    start: date
    end: date
    equity: Decimal
    settings: str
    playbook: str | None
    signals: Sequence[Signal] | None = None


@dataclass(frozen=True)
class Draft:
    """An order filled in on a symbol's page and waiting on its review: the preview (its
    ticket and risk checks), the exit orders it replaces, and what was typed, for Edit."""

    symbol: str  # the page it belongs to (an option's underlying)
    kind: str  # order, exit or option
    preview: Preview
    form: dict[str, str]
    title: str
    created: datetime
    cancels: tuple[Order, ...] = ()
    replaced: str = ""  # why the cancels go, in words


@dataclass(frozen=True)
class _JournalFilter:
    """The Log page's filters, from its query string: one kind, a symbol, a range of
    market-time days, and whether model turns and tool runs show."""

    kind: str | None = None
    symbol: str | None = None
    start: date | None = None
    end: date | None = None
    everything: bool = False
    kinds: Sequence[str] = ()

    @classmethod
    def read(cls, query: dict[str, str], kinds: Sequence[str]) -> _JournalFilter:
        kind = query.get("kind", "").strip()
        symbol = query.get("symbol", "").strip().upper()

        def day(name: str) -> date | None:
            try:
                return date.fromisoformat(query.get(name, "").strip()[:10])
            except ValueError:
                return None

        start, end = day("from"), day("to")
        if start and end and end < start:
            start, end = end, start
        return cls(
            kind if kind in kinds else None,
            symbol if SYMBOL.match(symbol) else None,
            start,
            end,
            query.get("all") == "1",
            kinds,
        )

    @property
    def active(self) -> bool:
        return bool(self.kind or self.symbol or self.start or self.end)

    def bounds(self, journal: Journal) -> tuple[int, int | None]:
        """The ids the dates allow: after `low`, before `high` (None: no upper bound)."""
        low, high = 0, None
        if self.start is not None:
            first = journal.first_id_since(_market_midnight(self.start))
            low = first - 1 if first is not None else journal.last_id()
        if self.end is not None:
            high = journal.first_id_since(_market_midnight(self.end + timedelta(days=1)))
        return low, high

    def describe(self) -> str:
        bits = []
        if self.kind:
            bits.append(f"{self.kind} events")
        if self.symbol:
            bits.append(f"naming {self.symbol}")
        if self.start and self.end:
            bits.append(f"from {self.start:%b %d, %Y} to {self.end:%b %d, %Y}")
        elif self.start:
            bits.append(f"since {self.start:%b %d, %Y}")
        elif self.end:
            bits.append(f"up to {self.end:%b %d, %Y}")
        return "Showing " + ", ".join(bits) + " (New York days)." if bits else ""

    def query(self, **extra: str) -> str:
        values = {
            "kind": self.kind or "",
            "symbol": self.symbol or "",
            "from": self.start.isoformat() if self.start else "",
            "to": self.end.isoformat() if self.end else "",
            "all": "1" if self.everything else "",
            **extra,
        }
        return "&".join(f"{k}={quote(v)}" for k, v in values.items() if v)

    def pager(self, newer: int | None, older: int | None) -> str:
        if newer is None and older is None:
            return ""
        links = [
            f'<a href="/results/log?{self.query(newer=str(newer))}" rel="prev">&larr; Newer</a>'
            if newer is not None
            else '<span class="muted">&larr; Newer</span>',
            f'<a href="/results/log?{self.query()}">Newest</a>' if newer is not None else "",
            f'<a href="/results/log?{self.query(older=str(older))}" rel="next">Older &rarr;</a>'
            if older is not None
            else '<span class="muted">Older &rarr;</span>',
        ]
        return (
            f'<nav class="pager" aria-label="Journal pages">{" ".join(x for x in links if x)}</nav>'
        )

    def form(self) -> str:
        options = '<option value="">every kind</option>' + "".join(
            f'<option value="{escape(k)}"{" selected" * (k == self.kind)}>'
            f"{escape(_event_name(k))}</option>"
            for k in self.kinds
        )
        checked = " checked" if self.everything else ""
        clear = ' <a href="/results/log">Clear</a>' if self.active or self.everything else ""
        return (
            '<form method="get" action="/results/log" class="filters">'
            f'<label>Kind <select name="kind">{options}</select></label>'
            f'<label>Symbol <input name="symbol" value="{escape(self.symbol or "")}" '
            'maxlength="20" placeholder="any" autocomplete="off"></label>'
            f'<label>From <input type="date" name="from" value="{self.start or ""}"></label>'
            f'<label>To <input type="date" name="to" value="{self.end or ""}"></label>'
            f'<label class="check"><input type="checkbox" name="all" value="1"{checked}> '
            "The agent's steps</label>"
            f'<button class="primary">Filter</button>{clear}</form>'
        )


def _market_midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=MARKET_TZ)


@dataclass(frozen=True)
class Response:
    status: int
    body: str
    headers: tuple[tuple[str, str], ...] = ()
    content_type: str = "text/html; charset=utf-8"


def _link_ticket(ticket_id: str | None) -> str:
    t = escape(ticket_id or "")
    return f'<a href="/trades/story?ticket={quote(ticket_id or "")}">{t}</a>'


_EVENT_NAMES = {
    "approval": "approved",
    "inbox_added": "added to inbox",
    "inbox_resolved": "inbox answer",
    "inbox_sending": "sending",
    "order_checked": "order looked up",
    "order_error": "order failed",
    "protective_stop": "stop plan",
    "settlement_stops": "stops checked",
    "equity_snapshot": "equity",
}


def _event_name(kind: str) -> str:
    """A journal event's kind as a reader says it: inbox_added is "added to inbox"."""
    return _EVENT_NAMES.get(kind, kind.replace("_", " "))


def _when(ts: datetime) -> str:
    return ts.astimezone(MARKET_TZ).strftime("%b %d %H:%M")


def _money(value: Decimal) -> str:
    return f"${value:,.2f}"


def _signed(value: Decimal, colored: bool = False) -> str:
    text = f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"
    if colored:
        return f'<span class="{"good" if value >= 0 else "bad"}">{text}</span>'
    return text


def _wrong_side(
    side: Side, entry: Decimal | None, stop: Decimal | None, targets: Sequence[Decimal]
) -> str | None:
    """Why a plan makes no sense, or None: a buy's stop goes below the entry and its targets
    above; a sell the other way round. Without an entry, the stop and targets still can't
    cross."""
    buy = side == Side.BUY
    word, low, high = ("buy", "below", "above") if buy else ("sell", "above", "below")
    if entry is not None:
        if stop is not None and (stop >= entry if buy else stop <= entry):
            return f"For a {word}, the stop goes {low} the entry ({entry}), not at {stop}."
        bad = [t for t in targets if (t <= entry if buy else t >= entry)]
        if bad:
            return f"For a {word}, targets go {high} the entry ({entry}), not at {bad[0]}."
    elif stop is not None:
        bad = [t for t in targets if (t <= stop if buy else t >= stop)]
        if bad:
            return f"For a {word}, targets go {high} the stop ({stop}), not at {bad[0]}."
    return None


def _price(text: str | None) -> Decimal | None:
    text = (text or "").strip().lstrip("$")
    if not text:
        return None
    if not re.fullmatch(r"\d+(\.\d+)?|\.\d+", text):
        raise ValueError(f"{text!r} is not a price")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"{text!r} is not a price") from None
    if value <= 0 or value > 1_000_000:
        raise ValueError(f"{text} is not a usable price")
    return value


def _same(given: str, key: str) -> bool:
    """`given` is the key, compared in constant time; any text, non-ASCII included."""
    return hmac.compare_digest(given.encode("utf-8", "surrogatepass"), key.encode())


def _cookie(header: str, wanted: str = COOKIE) -> str:
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == wanted:
            return value
    return ""


def _for_fetch(resp: Response, headers: dict[str, str]) -> Response:
    """The chat script posts in the background: no page to load, just the note."""
    if headers.get("x-opentrader") == "fetch" and resp.status == 303:
        location = dict(resp.headers).get("Location", "")
        note = parse_qs(urlsplit(location).query).get("msg", [""])[-1]
        return Response(200, json.dumps({"msg": note}), (), "application/json")
    return resp


def _back(path: str, message: str) -> Response:
    joiner = "&" if "?" in path else "?"
    location = f"{path}{joiner}msg={quote(message)}" if message else path
    return Response(303, "", (("Location", location),))


def _placed(path: str, said: str) -> str:
    """`path` with the order a result placed ("Placed: order X is filled."), for the page to
    say where it shows now (`WebApp._where`)."""
    m = _ORDER_IS.search(said)
    if m is None:
        return path
    return f"{path}{'&' if '?' in path else '?'}placed={quote(m.group(1))}"


def _count(n: int, noun: str) -> str:
    """ "1 ticket", "2 tickets"."""
    return f"{n} {noun}{'s' * (n != 1)}"


def _clipped(text: str, limit: int) -> str:
    """`text` shortened at a word, with all of it in a tooltip."""
    short = shorten(text, limit)
    if short == " ".join(text.split()):
        return escape(short)
    return f'<span title="{escape(text)}">{escape(short)}</span>'


def _order_sentence(o: Order) -> str:
    """An order in a sentence: "Bought 5 MSFT at 462.54.", "Order to sell 4 ABC (stop 9)
    is open."."""
    i = o.intent
    buy = i.side == Side.BUY
    qty = f"{i.quantity.normalize():f}"
    what = f"{qty} {describe_intent(i)}"
    price = f"{o.avg_fill_price:,.2f}" if o.avg_fill_price is not None else None
    if o.status == OrderStatus.FILLED:
        at = f" at {price}" if price else ""
        return f"{'Bought' if buy else 'Sold'} {what}{at}."
    if o.status == OrderStatus.PARTIALLY_FILLED:
        done = f"{o.filled_quantity.normalize():f}"
        at = f", at {price}" if price else ""
        verb = "Bought" if buy else "Sold"
        return f"{verb} {done} of {what} so far{at}; the rest is still open."
    how = {
        OrderType.LIMIT: f" ({limit_words(i)})",
        OrderType.STOP: f" (stop {i.stop_price})",
        OrderType.STOP_LIMIT: f" (stop {i.stop_price} limit {i.limit_price})",
    }.get(i.order_type, "")
    order = f"the order to {i.side.value} {what}{how}"
    if o.status == OrderStatus.CANCELED:
        return f"Cancelled {order}."
    if o.status == OrderStatus.REJECTED:
        return f"The broker rejected {order}."
    if o.status == OrderStatus.EXPIRED:
        return f"{order[0].upper()}{order[1:]} expired."
    return f"Order to {i.side.value} {what}{how} is {o.status.value}."
