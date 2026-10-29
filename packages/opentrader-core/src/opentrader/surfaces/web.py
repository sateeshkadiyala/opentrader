"""The local web UI: `opentrader ui` serves the desk to a browser on this machine.

Three panes, like a chat app: pages on the left, the open page in the middle, and a chat with
the agent on the right. The pages cover the account and positions, the inbox (approve or
decline tickets), signals, the journal, results and settings (doctor, standing rules,
automation.toml and risk limits). Nothing here can do more than the CLI can: approving a
ticket goes through the same claim, re-check and price-drift guard as a Telegram tap, new
and retried signals wait for `opentrader run` like ones from `opentrader signal`, rules and
risk limits go through the same checks and hard caps as `opentrader rules` and risk.toml
(loosening a limit needs a ticked confirm, and live trading is turned on only in the
terminal), and the chat is `opentrader chat`, with its order prompts as buttons. Orders
the user enters on a symbol's page (the order ticket, Add or Change stop and target, an
option's Close) are reviewed and then placed through the order gate (see `trading.py`).

By default it listens on 127.0.0.1 only, and every request needs the key from the link that
`opentrader ui` prints (kept in ~/.opentrader/ui.key, so it survives a restart; see
`login_key`), held in a strict same-site cookie. Requests whose Host header isn't
this machine are refused, so a web page can't reach the UI by rebinding a domain name to
127.0.0.1. On your own server (remote mode, see `remote.py`) the key link is off: you sign in
with a password and a two-factor code, over TLS only, every form carries a CSRF token, and a
live approval or a looser limit also wants a fresh code. The pages are plain HTML from the
standard library, and work without scripts; one small script of our own (no others may load)
keeps the chat live, counts waiting tickets in the tab's title and, if asked, shows a browser
notification for each new one.
"""

from __future__ import annotations

import hmac
import io
import json
import os
import re
import secrets
import socket
import socketserver
import ssl
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from ..backtest import STRATEGIES, BacktestError, BacktestStore, journal_signals, symbols_from
from ..core.crypto import QUANTITY_STEP, floor_quantity
from ..core.models import (
    Account,
    AssetClass,
    Bar,
    Instrument,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    Signal,
    Timeframe,
    TimeInForce,
)
from ..core.options import (
    EXPIRY_EVENTS,
    OptionQuote,
    describe_contract,
    is_option_symbol,
    multiplier,
    resolve_instrument,
    underlying_of,
)
from ..core.paths import home, open_no_follow
from ..core.serialize import instrument_from_json, order_from_json
from ..core.spreads import describe_intent, describe_legs, limit_words
from ..desks.loader import DeskLibrary, load_desks
from ..governance import riskfile
from ..governance.calendar import MARKET_TZ, MarketCalendar
from ..governance.live import LiveAccounts, is_live_ref
from ..governance.risk import HARD_LIMITS, MAX_CRYPTO_STOP_LIMIT_PCT, REVIEWER_KEYS, RiskLimits
from ..governance.standing import HARD_MAX_AUTO_NOTIONAL, StandingRules
from ..governance.tools import option_intent, stock_intent
from ..governance.usage import (
    DEFAULT_WARN_PCT,
    Tally,
    UsageMeter,
    hosted,
    month_name,
    save_caps,
)
from ..journal import Journal, JournalEvent, Results, review_summary, trade_results
from ..journal.challenges import Score as ChallengeScore
from ..journal.challenges import challenges, score, start_challenge, stop_challenge
from ..playbooks import Library, load_library
from ..playbooks.packs import (
    PackConflict,
    PackError,
    conflicts,
    fetch_pack,
    install_pack,
    installed_packs,
    read_pack,
    remove_pack,
)
from ..tools.registry import Tier
from ..triggers.config import ALERT_KINDS, AutomationConfig, Notify
from ..triggers.inbox import Inbox, InboxItem
from ..triggers.notify import PlaceTicket
from ..triggers.signals import SignalQueue, manual_signal, refused_kind, signal_instrument
from .charts import pnl_calendar, responsive_chart, sparkline
from .chat import (
    ChatState,
    ChatSummary,
    Entry,
    WebChat,
    missing_key,
    order_card,
    redact,
    shorten,
)
from .connectors_ui import CALLBACK, ConnectorsPanel
from .markdown import render as markdown
from .mcp_ui import McpPanel, ServerView
from .remote import RemoteAuth, Session
from .runner import RunnerState, SignalRunner
from .trading import OptionsView, Preview, UiTrader

COOKIE = "opentrader_ui"
THEME_COOKIE = "opentrader_theme"  # light, dark, or none: follow the OS
THEMES = ("auto", "light", "dark")
MAX_FORM = 8 * 1024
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
    """The Journal page's filters, from its query string: one kind, a symbol, a range of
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
            f'<a href="/journal?{self.query(newer=str(newer))}" rel="prev">&larr; Newer</a>'
            if newer is not None
            else '<span class="muted">&larr; Newer</span>',
            f'<a href="/journal?{self.query()}">Newest</a>' if newer is not None else "",
            f'<a href="/journal?{self.query(older=str(older))}" rel="next">Older &rarr;</a>'
            if older is not None
            else '<span class="muted">Older &rarr;</span>',
        ]
        return (
            f'<nav class="pager" aria-label="Journal pages">{" ".join(x for x in links if x)}</nav>'
        )

    def form(self) -> str:
        options = '<option value="">every kind</option>' + "".join(
            f'<option value="{escape(k)}"{" selected" * (k == self.kind)}>{escape(k)}</option>'
            for k in self.kinds
        )
        checked = " checked" if self.everything else ""
        clear = ' <a href="/journal">Clear</a>' if self.active or self.everything else ""
        return (
            '<form method="get" action="/journal" class="filters">'
            f'<label>Kind <select name="kind">{options}</select></label>'
            f'<label>Symbol <input name="symbol" value="{escape(self.symbol or "")}" '
            'maxlength="20" placeholder="any" autocomplete="off"></label>'
            f'<label>From <input type="date" name="from" value="{self.start or ""}"></label>'
            f'<label>To <input type="date" name="to" value="{self.end or ""}"></label>'
            f'<label class="check"><input type="checkbox" name="all" value="1"{checked}> '
            "Model turns and tool runs</label>"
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


class WebApp:
    """The pages and actions, as a plain function from request to response, so tests need
    no sockets. `snapshot` and `place` reach the broker; the CLI supplies both, and
    `broker_mode` says which account that is (paper or live; None when there's no broker).

    Requests run side by side: the journal guards its own connection, and a slow broker or
    price feed holds up only the pages that wait for it."""

    def __init__(
        self,
        journal: Journal,
        *,
        snapshot: Callable[[], Snapshot],
        place: PlaceTicket,
        halt_path: Path,
        limits: Callable[[], dict[str, str]],
        describe: Callable[[JournalEvent], str],
        calendar: MarketCalendar | None = None,
        chat: WebChat | None = None,
        symbol_data: Callable[[str, str], SymbolData] | None = None,  # (symbol, range)
        live_quote: Callable[[str], SymbolData] | None = None,  # a quote and prev_close
        cancel: Callable[[str], str] | None = None,
        close: Callable[..., str] | None = None,  # close(symbol, live_ok=False)
        models: Sequence[str] = (),
        playbooks: Sequence[str] = (),
        desks: Sequence[str] = (),
        runner: SignalRunner | None = None,
        backtest: Callable[[BacktestRequest], str] | None = None,
        backtests: BacktestStore | None = None,
        broker_mode: Callable[[], str | None] | None = None,
        automation_path: str | None = None,
        risk_path: Path | None = None,
        usage_path: Path | None = None,
        on_risk_saved: Callable[[RiskLimits], None] | None = None,
        doctor: Callable[[bool, str | None], Sequence[tuple[str, str]]] | None = None,
        notify_test: Callable[[str | None], Sequence[tuple[str, str | None]]] | None = None,
        keys: Callable[[], Sequence[tuple[str, str, str]]] | None = None,
        trading: UiTrader | None = None,
        mcp: McpPanel | None = None,
        connectors: ConnectorsPanel | None = None,
        key: str | None = None,
        port: int = 0,
        remote: RemoteAuth | None = None,
    ) -> None:
        self.journal = journal
        # remote mode: sign-in, sessions and codes (None: the loopback key link)
        self.remote = remote
        if remote is not None and remote.record is None:
            remote.record = journal.record
        self.chat = chat
        self.symbol_data = symbol_data
        self.live_quote = live_quote
        self.cancel = cancel
        self.close = close
        self.models = models
        self.playbooks = playbooks
        self.desks = desks
        self.runner = runner
        self.backtest = backtest
        self.backtests = backtests
        self.broker_mode = broker_mode
        self.automation_path = automation_path
        self.risk_path = risk_path  # None: risk limits are read-only here
        self.usage_path = usage_path  # usage.toml; None: no caps, and none set here
        self.usage = UsageMeter.of(journal, usage_path)
        self.on_risk_saved = on_risk_saved
        self.doctor = doctor  # (skip_model, model) -> `opentrader doctor`'s lines
        # (ref or None for all) -> (ref, error or None): `opentrader notify test`
        self.notify_test = notify_test
        self._notify_lock = threading.Lock()
        self.keys = keys  # () -> (connector or provider, key, where it's read from)
        self.rules = StandingRules(journal)
        self.trading = trading  # the order ticket, stops and option closes; None: none here
        self.mcp = mcp  # the MCP page; None: off here
        self.connectors = connectors  # the Connectors page and its sign-ins; None: off here
        self._drafts: dict[str, Draft] = {}  # orders under review, by a one-off token
        self._drafts_lock = threading.Lock()  # pages and actions read and change them side by side
        self._doctor_lock = threading.Lock()
        self._doctor_last: tuple[datetime, bool, Sequence[tuple[str, str]]] | None = None
        # risk changes waiting for a confirm (they loosen a limit), and what was typed into
        # a form that was refused, so it can be shown again; both by a one-off token
        self._risk_reviews: dict[str, riskfile.RiskPlan] = {}
        self._risk_drafts: dict[str, dict[str, str]] = {}
        self.inbox = Inbox(journal)
        self.signals = SignalQueue(journal)
        self.snapshot = snapshot
        self.place = place
        self.halt_path = halt_path
        self.limits = limits
        self.describe = describe
        self.calendar = calendar or MarketCalendar()
        self.key = key or secrets.token_urlsafe(24)
        self.port = port

    # -- requests ------------------------------------------------------------------------
    def handle(
        self, method: str, target: str, headers: dict[str, str], body: bytes = b"", peer: str = ""
    ) -> Response:
        """One request. `peer` is the address it came from (a proxy's, behind one)."""
        if self.remote is not None:
            resp = self._handle_remote(method, target, headers, body, peer)
            if self.remote.plan.https:  # the browser only ever comes back over https
                hsts = ("Strict-Transport-Security", "max-age=31536000")
                resp = replace(resp, headers=(*resp.headers, hsts))
        else:
            resp = self._handle(method, target, headers, body)
        if resp.content_type.startswith("text/html") and resp.body.startswith(_HTML_OPEN):
            # the theme the user picked, in the page itself: the right colours from the start
            theme = _cookie(headers.get("cookie", ""), THEME_COOKIE)
            if theme in ("light", "dark"):
                html = f'{_HTML_OPEN[:-1]} data-theme="{theme}">'
                resp = replace(resp, body=html + resp.body[len(_HTML_OPEN) :])
        return resp

    def _handle(
        self, method: str, target: str, headers: dict[str, str], body: bytes = b""
    ) -> Response:
        url = urlsplit(target)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        if not self._local_host(headers.get("host", "")):
            return Response(403, "this UI only answers to 127.0.0.1 or localhost")
        if url.path == "/login":
            if _same(query.get("key", ""), self.key):
                cookie = f"{self.cookie}={self.key}; HttpOnly; SameSite=Strict; Path=/"
                return Response(303, "", (("Location", "/"), ("Set-Cookie", cookie)))
            return Response(401, _page("Locked", _LOCKED))
        if url.path == CALLBACK and method == "GET":
            return self._oauth_callback(query)  # no cookie: see connectors_ui
        if not _same(_cookie(headers.get("cookie", ""), self.cookie), self.key):
            return Response(401, _page("Locked", _LOCKED))
        if method == "GET":
            # which theme button shows as chosen (the cookie, never the address)
            query["_theme"] = _cookie(headers.get("cookie", ""), THEME_COOKIE)
            return self._get(url.path, query)
        if method != "POST":
            return Response(405, "method not allowed")
        origin = headers.get("origin")
        if origin and not self._local_host(urlsplit(origin).netloc):
            return Response(403, "cross-site form refused")
        if len(body) > MAX_FORM:
            return Response(413, "form too large")
        form = {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        return self._dispatch(url.path, form, headers)

    def _dispatch(self, path: str, form: dict[str, str], headers: dict[str, str]) -> Response:
        resp = self._run_backtest(form) if path == "/backtest/run" else self._post(path, form)
        return _for_fetch(resp, headers)

    # -- remote mode -----------------------------------------------------------------------
    def _handle_remote(
        self, method: str, target: str, headers: dict[str, str], body: bytes, peer: str
    ) -> Response:
        """Remote mode's requests: through the proxy (if any), to an allowed name, signed in
        with a live session, and a form with that session's CSRF token. Then as on 127.0.0.1,
        except that a live approval or a looser setting also wants a fresh code."""
        remote = self.remote
        assert remote is not None
        url = urlsplit(target)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        ip, why = remote.client(peer, headers)
        if ip is None:
            return Response(403, why)
        if not remote.host_allowed(headers.get("host", "")):
            return Response(403, f"this UI only answers at {remote.plan.url(self.port)}")
        sid = _cookie(headers.get("cookie", ""), self.cookie)
        if url.path == "/login":
            if method == "POST":
                return self._sign_in(headers, body, sid, ip)
            if method != "GET":
                return Response(405, "method not allowed")
            if remote.session(sid) is not None:
                return Response(303, "", (("Location", "/"),))
            return Response(200, _page("Sign in", _sign_in_form(remote.login() is not None)))
        if url.path == CALLBACK and method == "GET":
            return self._oauth_callback(query)  # no session: see connectors_ui
        session = remote.request_session(sid, headers)
        if session is None:
            if method == "GET" and headers.get("x-opentrader") != "fetch":
                return Response(303, "", (("Location", "/login"),))
            return Response(401, _page("Signed out", _SIGNED_OUT))
        if method == "GET":
            query["_theme"] = _cookie(headers.get("cookie", ""), THEME_COOKIE)
            return self._remote_page(self._get(url.path, query), session)
        if method != "POST":
            return Response(405, "method not allowed")
        refused = self._cross_site(headers)
        if refused is not None:
            return refused
        if len(body) > MAX_FORM:
            return Response(413, "form too large")
        form = {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        if not hmac.compare_digest(form.get("_csrf", "").encode(), session.csrf.encode()):
            return Response(403, _page("Refused", _STALE_FORM))
        if url.path in ("/logout", "/logout/all"):
            if url.path == "/logout":
                remote.sign_out(sid)
            else:
                remote.sign_out_everywhere(ip)
            gone = f"{self.cookie}=; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
            return Response(303, "", (("Location", "/login"), ("Set-Cookie", gone)))
        refused = self._second_factor(url.path, form, ip)
        if refused is not None:
            return _for_fetch(refused, headers)
        return self._remote_page(self._dispatch(url.path, form, headers), session)

    def _cross_site(self, headers: dict[str, str]) -> Response | None:
        assert self.remote is not None
        origin = headers.get("origin")
        if origin and not self.remote.origin_allowed(origin):
            return Response(403, "cross-site form refused")
        if headers.get("sec-fetch-site", "") == "cross-site":
            return Response(403, "cross-site form refused")
        return None

    def _sign_in(self, headers: dict[str, str], body: bytes, sid: str, ip: str) -> Response:
        assert self.remote is not None
        refused = self._cross_site(headers)
        if refused is not None:
            return refused
        if len(body) > MAX_FORM:
            return Response(413, "form too large")
        form = {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        name = form.get("username", "").strip()[:64]
        result = self.remote.sign_in(
            name, form.get("password", "")[:1024], form.get("code", "")[:20], ip
        )
        if result.sid is None or result.session is None:
            page = _sign_in_form(self.remote.login() is not None, result.message, name)
            return Response(401, _page("Sign in", page))
        if sid:
            self.remote.sign_out(sid)  # a new id at every sign-in; the old one is void
        age = self.remote.cookie_age(result.session)
        cookie = (
            f"{self.cookie}={result.sid}; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age={age}"
        )
        return Response(303, "", (("Location", "/"), ("Set-Cookie", cookie)))

    def _remote_page(self, resp: Response, session: Session) -> Response:
        """The session's CSRF token in every form that posts (and a meta tag the script
        sends from), and a code box beside each Real money box and loosening confirm."""
        if resp.content_type.startswith("text/html"):
            return replace(resp, body=_remote_html(resp.body, session.csrf))
        if resp.content_type == "application/json" and '"html"' in resp.body:
            data = json.loads(resp.body)  # the chat log, with its Approve forms
            if isinstance(data.get("html"), str):
                data["html"] = _remote_html(data["html"], session.csrf)
                return replace(resp, body=json.dumps(data))
        return resp

    def _second_factor(self, path: str, form: dict[str, str], ip: str) -> Response | None:
        """In remote mode, a fresh code for: a live approval (any form with Real money
        ticked: the inbox, the order ticket, Close, the chat), a tool call the chat asks
        about (an MCP tool, which may trade outside the order gate), a looser risk limit
        or MCP tier, lifting the kill switch, and cancelling a live order (it may be a
        position's stop). None when none is needed or the code is good."""
        assert self.remote is not None
        if form.get("real_money") == "1":
            what = "live approval"
        elif form.get("confirm") == "1" and path in _LOOSENING:
            what = "looser setting"
        elif path == "/chat/answer" and form.get("yes") == "1" and self._tool_ask(form):
            what = "tool approval"
        elif path == "/resume":
            what = "resume trading"
        elif path == "/orders/cancel" and self._live_order(form.get("order", "")[:100]):
            what = "live cancel"
        else:
            return None
        why = self.remote.check_code(form.get("code", "")[:20], ip, what)
        if why is None:
            return None
        nothing = "Nothing saved" if path.startswith("/settings/") else "Nothing placed"
        nothing = {"/resume": "Still halted", "/orders/cancel": "Not cancelled"}.get(path, nothing)
        text = f"{nothing}: {why[:1].lower()}{why[1:]}"
        token = form.get("review", "")[:40]
        if path == "/settings/risk/confirm":
            return _back(f"/settings/risk?review={token}", text)
        if path == "/settings/mcp/tier":
            return _back("/settings/mcp", text)
        if path == "/inbox/approve":
            return _back("/inbox", text)
        if path == "/positions/close":
            symbol = form.get("symbol", "").strip().upper()
            return _back(f"/symbol?s={symbol}" if SYMBOL.match(symbol) else "/", text)
        if path == "/trade/confirm":
            with self._drafts_lock:
                draft = self._drafts.get(token)  # still under review: type the code again
            back = self._safe_back(form["back"]) if form.get("back") else ""
            back = back or (f"/symbol?s={draft.symbol}" if draft else "/symbol")
            again = f"{back}&review={token}" if back.startswith("/symbol?") and draft else back
            return _back(again, text)
        return _back(self._safe_back(form.get("back", "/")), text)

    def _live_order(self, order_id: str) -> bool:
        """Whether a Cancel is for a live account's order: True too when that can't be
        told (no account, or the order isn't listed), so the code is asked for, not skipped."""
        snap = self.snapshot()
        order = next((o for o in snap.open_orders if o.order_id == order_id), None)
        if order is not None:
            return is_live_ref(order.intent.account_ref)
        return snap.account is None or is_live_ref(snap.account.account_ref)

    def _tool_ask(self, form: dict[str, str]) -> bool:
        """Whether the chat's question is about a tool call (not an order ticket)."""
        if self.chat is None:
            return False
        ask = form.get("ask", "")
        entry = next((e for e in self.chat.state().entries if e.ask_id == ask), None)
        return entry is not None and entry.role == "ask" and not entry.card

    @property
    def cookie(self) -> str:
        """The login cookie's name. Browsers keep cookies per host, not per port, so a second
        UI on another port has its own: one login never replaces, or sees, the other's key.
        In remote mode it is a `__Host-` cookie: only ever set over https, for this host."""
        name = f"{COOKIE}_{self.port}" if self.port else COOKIE
        return f"__Host-{name}" if self.remote is not None else name

    def _local_host(self, host: str) -> bool:
        name, _, port = host.rpartition(":") if ":" in host else (host, "", "")
        if name not in ("127.0.0.1", "localhost"):
            return False
        return not self.port or port == str(self.port)

    def _pages(self) -> dict[str, Callable[[dict[str, str]], tuple[str, str]]]:
        return {
            "/": self._dashboard,
            "/start": self._start_page,
            "/inbox": self._inbox,
            "/signals": self._signals,
            "/journal": self._journal,
            "/report": self._report,
            "/report/challenges": self._challenges,
            "/risk": self._risk,
            "/symbol": self._symbol,
            "/activity": self._activity,
            "/backtest": self._backtest,
            "/chats": self._chats,
            "/settings": self._settings,
            "/settings/doctor": self._doctor_page,
            "/settings/rules": self._rules_page,
            "/settings/automation": self._automation_page,
            "/settings/notify": self._notify_page,
            "/settings/risk": self._risk,
            "/settings/usage": self._usage_page,
            "/settings/mcp": self._mcp_page,
            "/settings/library": self._library_page,
            "/settings/connectors": self._connectors_page,
        }

    def _safe_back(self, back: str) -> str:
        """Where a form returns to: one of our pages, never another site."""
        url = urlsplit(back or "/")
        if url.scheme or url.netloc or url.path not in self._pages():
            return "/"
        symbol = parse_qs(url.query).get("s", [""])[-1]
        return f"/symbol?s={symbol}" if url.path == "/symbol" and SYMBOL.match(symbol) else url.path

    def _get(self, path: str, query: dict[str, str]) -> Response:
        if path == "/app.js":
            return Response(200, _SCRIPT, (), "text/javascript; charset=utf-8")
        if path == "/chat/log":
            if self.chat is None:
                return Response(404, "{}", (), "application/json")
            state = self.chat.state()
            data = {
                "v": state.version,
                "busy": state.busy,
                "stopping": state.stopping,
                "model": state.uses or state.model,
                "nokey": missing_key(state.uses or state.model),
                "html": _chat_log(state),
                "halted": self.halt_path.exists(),  # so every page learns of a halt
            }
            return Response(200, json.dumps(data), (), "application/json")
        if path == "/symbol/poll":
            # the symbol page's price, every few seconds while it shows
            symbol = query.get("s", "").strip().upper()
            if self.live_quote is None or not SYMBOL.match(symbol):
                return Response(404, "{}", (), "application/json")
            found = self.live_quote(symbol)
            last = _quote_price(found.quote)
            if last is None:
                return Response(200, json.dumps({"html": None}), (), "application/json")
            html = _quote_inner(last, found.prev_close, found.quote)
            return Response(200, json.dumps({"html": html}), (), "application/json")
        if path == "/inbox/poll":
            # every page asks: the count goes in the tab's title, and new tickets can notify
            # the user's own reviews count, but never notify: they were just made on this UI
            now = datetime.now(UTC)
            pending = self.inbox.pending(now)
            tickets = [
                {"id": i.ticket_id, "what": f"{_order_text(i)}, from {i.origin}"} for i in pending
            ]
            n = len(pending) + len(self.open_reviews(now))
            return Response(200, json.dumps({"n": n, "tickets": tickets}), (), "application/json")
        page = self._pages().get(path)
        if page is None:
            return Response(404, _page("Not found", "<p>No such page.</p>"))
        title, html = page(query)
        flash = query.get("msg")
        if flash:
            where = self._where(query.get("placed", "")[:100])
            html = f'<p class="flash">{escape(flash)}{where}</p>' + html
        halted = self.halt_path.exists()
        if halted:
            html = _HALTED + html
        here = self._safe_back(f"{path}?s={query.get('s', '')}") if path == "/symbol" else path
        waiting = self._waiting(datetime.now(UTC))
        chats: list[ChatSummary] = []
        older = 0
        chat = ""
        if self.chat is not None:
            state = self.chat.state()
            every = self.chat.chats(None)
            chats, older = every[:SIDEBAR_CHATS], max(len(every) - SIDEBAR_CHATS, 0)
            chat = _chat_pane(
                state,
                here,
                self.models,
                self.playbooks,
                _chat_items(chats, self.chat, here, sheet=True) + _more_chats(older, len(chats)),
                self.desks,
            )
        live = path in ("/", "/inbox", "/activity", "/settings/mcp")
        loop = self.runner.state() if self.runner is not None else None
        mode = self.broker_mode() if self.broker_mode is not None else None
        side = _side(
            path, waiting, halted, chats, self.chat, here, loop, mode, older, query["_theme"]
        )
        return Response(200, _page(title, html, side=side, chat=chat, live=live, waiting=waiting))

    def _order_words(self, text: str) -> str:
        """A result in words: "Placed: order paper-1f2e is filled." becomes "Bought 5 MSFT
        at 462.54.", from the order the journal recorded. Unchanged when it isn't known."""
        m = _ORDER_IS.search(text)
        if m is None:
            return text
        try:
            events = self.journal.events(
                kind="order", order_id=m.group(1), newest_first=True, limit=1
            )
            words = _order_sentence(order_from_json(events[0].payload["order"]))
        except (IndexError, KeyError, TypeError, ValueError):
            return text
        return text[: m.start()] + words + text[m.end() :]

    def _post(self, path: str, form: dict[str, str]) -> Response:
        if path in ("/inbox/approve", "/inbox/decline"):
            ticket = form.get("ticket", "")
            item = self.inbox.get(ticket, self.journal.clock())
            if item is None:
                return _back("/inbox", "That ticket isn't in the inbox.")
            what = _order_text(item)
            if item.status != "pending":
                return _back("/inbox", f"Nothing done: that ticket ({what}) is {item.status}.")
            if path == "/inbox/decline":
                done = self.inbox.decline(ticket, "web:local")
                text = (
                    f"Declined {what}." if done else "Nothing done: it is being placed elsewhere."
                )
                return _back("/inbox", text)
            live = is_live_ref(item.intent.account_ref)
            extra = {"live_ok": form.get("real_money") == "1"} if live else {}
            said = self.place(item, "web:local", **extra)
            text = self._order_words(said)
            back = _placed("/inbox", said)
            return _back(back, text if _ORDER_DONE.match(text) else f"{what}: {text}")
        if path == "/theme":
            theme = form.get("theme", "")
            if theme not in THEMES:
                return _back(self._safe_back(form.get("back", "/")), "")
            # not a secret, so not HttpOnly; kept a year, and cleared for auto
            age = "0" if theme == "auto" else str(365 * 86400)
            cookie = f"{THEME_COOKIE}={theme}; SameSite=Strict; Path=/; Max-Age={age}"
            back = self._safe_back(form.get("back", "/"))
            return Response(303, "", (("Location", back), ("Set-Cookie", cookie)))
        if path == "/halt":
            self.halt_path.parent.mkdir(parents=True, exist_ok=True)
            self.halt_path.touch()
            self.journal.record("halted", {"by": "web:local"})
            return _back("/", "Trading halted: every new order is blocked.")
        if path == "/resume":
            if self.halt_path.exists():
                self.halt_path.unlink()
                self.journal.record("resumed", {"by": "web:local"})
            return _back("/", "Trading resumed.")
        if path == "/start/hide":
            self.journal.record("onboarding_hidden", {})
            return _back("/", "Hidden. Get started is still under Settings.")

        if path == "/challenges/start":
            return self._start_challenge(form)
        if path == "/challenges/stop":
            try:
                stop_challenge(self.journal, form.get("name", "")[:60], datetime.now(UTC))
            except ValueError as exc:
                return _back("/report/challenges", str(exc).capitalize() + ".")
            return _back("/report/challenges", "Challenge stopped. It's scored as it stood.")
        if path == "/signals/new":
            return self._new_signal(form)
        if path == "/signals/retry":
            return self._retry_signal(form.get("signal", "")[:100])
        if path.startswith("/settings/"):
            return self._post_settings(path, form)
        if path.startswith("/trade/") and self.trading is not None:
            return self._post_trade(path, form)
        back = self._safe_back(form.get("back", "/"))
        if path in ("/signals/start", "/signals/stop") and self.runner is not None:
            said = self.runner.start() if path == "/signals/start" else self.runner.stop()
            return _back("/activity", said)
        if path == "/orders/cancel" and self.cancel is not None:
            return _back(back, self._order_words(self.cancel(form.get("order", "")[:100])))
        if path == "/positions/close" and self.close is not None:
            symbol = form.get("symbol", "").strip().upper()
            if not SYMBOL.match(symbol):
                return _back(back, "That isn't a symbol.")
            extra = {"live_ok": True} if form.get("real_money") == "1" else {}
            said = self.close(symbol, **extra)
            return _back(_placed(f"/symbol?s={symbol}", said), self._order_words(said))
        if path.startswith("/chat/") and self.chat is not None:
            chat = self.chat
            if path == "/chat/send":
                return _back(back, chat.send(form.get("text", "")) or "")
            if path == "/chat/answer":
                return _back(
                    back,
                    chat.answer(
                        form.get("ask", ""),
                        form.get("yes") == "1",
                        real_money=form.get("real_money") == "1",
                    ),
                )
            if path == "/chat/stop":
                return _back(back, chat.stop())
            if path == "/chat/new":
                return _back(back, chat.reset())
            if path == "/chat/open":
                return _back(back, chat.open(form.get("id", "")))
            if path == "/chat/delete":
                return _back(back, chat.delete(form.get("id", "")))
            if path == "/chat/rename":
                return _back(back, chat.rename(form.get("id", ""), form.get("title", "")))
            if path == "/chat/settings":
                playbook = form.get("playbook") or None
                if playbook is not None and playbook not in self.playbooks:
                    return _back(back, "That playbook isn't installed.")
                desk = form.get("desk") or None
                if desk is not None and desk not in self.desks:
                    return _back(back, "That desk isn't installed.")
                return _back(back, chat.configure(form.get("model"), playbook, desk))
        return Response(404, _page("Not found", "<p>No such action.</p>"))

    # -- the user's own orders -------------------------------------------------------------
    def _post_trade(self, path: str, form: dict[str, str]) -> Response:
        """Review an order (every risk check, nothing sent), then place it on Approve, through
        the order gate. A review is good for one Approve, for REVIEW_FOR."""
        assert self.trading is not None
        if path == "/trade/preview":
            return self._preview_trade(form)
        token = form.get("review", "")[:40]
        if path not in ("/trade/discard", "/trade/confirm"):
            return Response(404, _page("Not found", "<p>No such action.</p>"))
        with self._drafts_lock:  # one Approve per review, from any page, even on a double click
            draft = self._drafts.pop(token, None)
        # back to the page the button was on: the inbox, or the symbol's page
        back = self._safe_back(form["back"]) if form.get("back") else ""
        if draft is None:
            gone = (
                "Nothing discarded: that review was already gone."
                if path == "/trade/discard"
                else "Nothing placed: that review is gone (placed or discarded). Fill it in again."
            )
            return _back(back or "/symbol", gone)
        back = back or f"/symbol?s={draft.symbol}"
        if path == "/trade/discard":
            return _back(back, "Discarded. Nothing was sent or recorded.")
        p = draft.preview
        if datetime.now(UTC) - draft.created > REVIEW_FOR:
            return _back(
                back, "Nothing placed: that review is over 15 minutes old. Review it again."
            )
        if not p.passed or p.intent is None or p.ticket is None:
            return _back(back, "Nothing placed: the risk checks blocked that order.")
        if p.ticket.review is not None and p.ticket.review.blocks:
            return _back(back, "Nothing placed: the reviewer blocked that order.")
        live = p.ticket.mode != "paper" or is_live_ref(p.intent.account_ref)
        live_ok = live and form.get("real_money") == "1"
        if live and not live_ok:
            with self._drafts_lock:  # still under review: tick the box and approve again
                self._drafts[token] = draft
            again = f"{back}&review={token}" if back.startswith("/symbol?") else back
            return _back(again, "Nothing placed: tick Real money to approve a live order.")
        text = self.trading.place(
            p.intent,
            seen=p.ticket.ref_price or p.ticket.est_price,
            live_ok=live_ok,
            cancel_first=[o.order_id for o in draft.cancels],
            reviewed=p.ticket.review,
        )
        return _back(_placed(back, text), self._order_words(text))

    def open_reviews(self, now: datetime) -> list[tuple[str, Draft]]:
        """The order ticket's reviews still waiting for Approve or Discard, oldest first, by
        their token: unused, under REVIEW_FOR old, and with a ticket (a form that made no
        sense has nothing to approve). Read-only; the inbox lists them."""
        with self._drafts_lock:
            drafts = list(self._drafts.items())
        return [
            (token, d)
            for token, d in drafts
            if d.preview.ticket is not None and now - d.created <= REVIEW_FOR
        ]

    def _waiting(self, now: datetime) -> int:
        """What waits for the user in the inbox: queued tickets and open order reviews."""
        return len(self.inbox.pending(now)) + len(self.open_reviews(now))

    def _where(self, order_id: str) -> str:
        """Where a placed order shows now, with links, from the order the journal recorded:
        " It's on the Desk under Positions and in the Journal." "" when it isn't known."""
        if not order_id:
            return ""
        try:
            [event] = self.journal.events(
                kind="order", order_id=order_id, newest_first=True, limit=1
            )
            o = order_from_json(event.payload["order"])
        except (KeyError, TypeError, ValueError):
            return ""
        i = o.intent
        journal = (
            f"/journal?ticket={quote(event.ticket_id)}"
            if event.ticket_id
            else f"/journal?symbol={quote(i.instrument.symbol)}"
        )
        in_journal = f'the <a href="{escape(journal)}">Journal</a>'
        desk = '<a href="/">Desk</a>'
        exits = i.stop_loss is not None or i.take_profit is not None
        if o.status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED) and i.side == Side.BUY:
            under = "Positions"
            if o.status == OrderStatus.PARTIALLY_FILLED:
                under += " and Open orders"
            elif exits:
                under += " (its exits under Open orders)"
            return f" It's on the {desk} under {under} and in {in_journal}."
        if o.status in _CLOSED:
            return f" It's in {in_journal}."
        return f" It's on the {desk} under Open orders and in {in_journal}."

    def _preview_trade(self, form: dict[str, str]) -> Response:
        assert self.trading is not None
        page = form.get("page", "").strip().upper()
        if not SYMBOL.match(page):
            return _back("/symbol", "That isn't a symbol.")
        kind = form.get("kind", "")
        if kind not in ("order", "exit", "option"):
            return _back(f"/symbol?s={page}", "That isn't an order form.")
        typed = {k: v[:300] for k, v in form.items()}
        snap = self.snapshot()
        cancels: tuple[Order, ...] = ()
        replaced = ""
        risk = None
        title = {"order": f"Order ticket · {page}", "exit": "New stop or target"}.get(
            kind, "Option ticket"
        )
        if snap.account is None:
            preview = Preview(error=f"No account: {snap.error or 'no broker'}.")
        else:
            account = snap.account.account_ref
            try:
                if kind == "order":
                    intent, risk = _order_form(page, account, form)
                elif kind == "exit":
                    title, intent, cancels, replaced = _exit_form(page, account, form, snap)
                else:
                    intent = _option_form(page, account, form)
            except ValueError as exc:
                preview = Preview(error=str(exc))
            else:
                preview = self.trading.preview(intent, risk, [o.order_id for o in cancels])
        draft = Draft(page, kind, preview, typed, title, datetime.now(UTC), cancels, replaced)
        with self._drafts_lock:
            token = _remember(self._drafts, draft)
        return _back(f"/symbol?s={page}&review={token}", "")

    def _retry_signal(self, signal_id: str) -> Response:
        """Put a signal the loop gave up on back in the queue, for the loop to handle again
        with every check. Refused for one that put a ticket in the inbox."""
        try:
            signal = self.signals.retry(signal_id, "web:local")
        except ValueError as exc:
            return _back("/signals", str(exc))
        what = f"{signal.side.value if signal.side else 'idea'} {signal.instrument.symbol}"
        text = f"Queued {what} again. The signal loop hands it to the agent on its next pass."
        if self.runner is not None and not self.runner.state().running:
            text += " The loop isn't running: start it on Activity."
        return _back("/signals", text)

    def _post_settings(self, path: str, form: dict[str, str]) -> Response:
        if path in ("/settings/connectors/connect", "/settings/connectors/disconnect"):
            return self._post_connectors(path, form)
        if path == "/settings/library/install":
            return self._install_pack(form)
        if path == "/settings/library/remove":
            back = "/settings/library"
            try:
                removed, kept = remove_pack(form.get("name", "")[:64], home())
            except PackError as exc:
                return _back(back, f"Nothing removed: {exc}.")
            said = f"Removed {len(removed)} item{'s' * (len(removed) != 1)}."
            if kept:
                said += (
                    f" Kept {', '.join(kept)}: you changed or added files there since the "
                    "install, so they're yours now."
                )
            return _back(back, said)
        if path == "/settings/doctor/run":
            return self._run_doctor(form.get("model") == "1")
        if path == "/settings/notify/test":
            return self._send_test(form.get("ref") or None)
        if path == "/settings/rules/add":
            if form.get("playbook") and form["playbook"] not in self.playbooks:
                return _back("/settings/rules", "That playbook isn't installed.")
            try:
                rule = self.rules.add_from_text(
                    form.get("max_notional", "")[:30],
                    days=form.get("days", "")[:30] or None,
                    side=form.get("side") or None,
                    symbols=[form.get("symbols", "")[:500]],
                    account_ref=form.get("account", "").strip()[:100] or None,
                    playbook=form.get("playbook") or None,
                    max_per_day=form.get("per_day", "")[:30] or None,
                    note=form.get("note", "").strip()[:200],
                    by="web:local",
                )
            except ValueError as exc:
                return _back("/settings/rules", f"Not added: {exc}.")
            return _back(
                "/settings/rules",
                f"Added {rule.rule_id}: {rule.describe()}. Orders it covers are placed without "
                "asking, once every risk check passes.",
            )
        if path == "/settings/rules/revoke":
            try:
                rule = self.rules.revoke(form.get("rule", "")[:40], by="web:local")
            except KeyError as exc:
                return _back("/settings/rules", f"Nothing revoked: {exc.args[0]}.")
            return _back("/settings/rules", f"Revoked {rule.rule_id}. Those orders ask you again.")
        if path.startswith("/settings/mcp/"):
            return self._post_mcp(path, form)
        if path == "/settings/usage/save":
            return self._save_usage(form)
        if path == "/settings/risk/save":
            return self._save_risk(form)
        if path == "/settings/risk/confirm":
            return self._confirm_risk(form)
        return Response(404, _page("Not found", "<p>No such action.</p>"))

    # -- connectors and their sign-ins ------------------------------------------------------
    def _base_url(self) -> str:
        """This UI's own address, which the broker sends the browser back to."""
        if self.remote is not None:
            return self.remote.plan.url(self.port)
        return f"http://127.0.0.1:{self.port}"

    def _post_connectors(self, path: str, form: dict[str, str]) -> Response:
        back = "/settings/connectors"
        if self.connectors is None:
            return _back(back, "The Connectors page is off in this UI.")
        ref = form.get("ref", "")[:80]
        if path == "/settings/connectors/disconnect":
            return _back(back, self.connectors.disconnect(ref))
        state, why = self.connectors.start(ref, self._base_url() + CALLBACK)
        if state is None:
            return _back(back, why)
        # on to a page of ours with a link: the CSP's form-action keeps a form here
        return _back(f"{back}?go={quote(state)}", "")

    def _oauth_callback(self, query: dict[str, str]) -> Response:
        if self.connectors is None:
            return Response(404, _page("Not found", "<p>No such page.</p>"))
        ok, said = self.connectors.finish(query)
        tone = "good" if ok else "bad"
        body = (
            f'<p class="{tone}">{escape(said)}</p>'
            '<p><a href="/settings/connectors">Back to Settings, Connectors</a></p>'
        )
        return Response(200 if ok else 400, _page("Connectors", body))

    def _connectors_page(self, query: dict[str, str]) -> tuple[str, str]:
        parts = [_settings_tabs("/settings/connectors")]
        if self.connectors is None:
            parts.append(_empty("The Connectors page is off in this UI."))
            return "Connectors", "\n".join(parts)
        go = self.connectors.url_for(query.get("go", ""))
        if go is not None:
            parts.append(
                '<div class="card"><p>Sign in at Alpaca and allow access; it then sends you '
                "back here.</p>"
                f'<p><a href="{escape(go)}" rel="noreferrer"><strong>Continue to Alpaca'
                "</strong></a></p></div>"
            )
        try:
            views = self.connectors.views()
        except Exception as exc:
            parts.append(f'<p class="bad">Can\'t read the connectors: {escape(str(exc))}</p>')
            views = []
        if not views:
            parts.append(_empty("No account here signs in with a broker; see Doctor for keys."))
        for v in views:
            ref = escape(v.ref)
            buttons = ""
            if v.problem:
                buttons += f'<p class="muted">{escape(v.problem)}</p>'
            elif not v.signed_in:
                buttons += (
                    '<form method="post" action="/settings/connectors/connect" class="inline">'
                    f'<input type="hidden" name="ref" value="{ref}">'
                    f'<button class="primary">Connect with {escape(v.title)}</button></form> '
                )
            if v.signed_in:
                buttons += (
                    '<form method="post" action="/settings/connectors/disconnect" '
                    f'class="inline"><input type="hidden" name="ref" value="{ref}">'
                    '<button class="danger">Disconnect</button></form>'
                )
            parts.append(
                f'<div class="card"><strong>{ref}</strong><div class="muted">{escape(v.how)}'
                f"</div>{buttons}</div>"
            )
        parts.append(
            '<p class="muted">Connect with Alpaca signs you in at Alpaca: no API keys to copy, '
            "and the agent never sees the sign-in. A live account signs in here only once "
            "<code>opentrader live enable</code> is on for it, from a terminal.</p>"
        )
        return "Connectors", "\n".join(parts)

    def _post_mcp(self, path: str, form: dict[str, str]) -> Response:
        if self.mcp is None:
            return _back("/settings/mcp", "The MCP page is off in this UI.")
        server = form.get("server", "")[:40]
        if path == "/settings/mcp/reconnect":
            return _back("/settings/mcp", self.mcp.reconnect(server))
        if path == "/settings/mcp/login":
            return _back("/settings/mcp", self.mcp.sign_in(server))
        if path == "/settings/mcp/tier":
            tool = form.get("tool", "")[:100]
            try:
                change = self.mcp.set_tier(
                    server,
                    tool,
                    form.get("tier", "")[:20],
                    form.get("confirm") == "1",
                    form.get("seen", "")[:80],
                )
            except (ValueError, OSError) as exc:
                return _back("/settings/mcp", f"Not changed: {exc}.")
            if change.old == change.new:
                return _back("/settings/mcp", f"{tool} is already {change.new.value}.")
            self.journal.record(
                "mcp_tier_changed",
                {
                    "by": "web:local",
                    "server": server,
                    "tool": tool,
                    "old": change.old.value,
                    "new": change.new.value,
                    "looser": change.looser,
                },
            )
            how = (
                "it asks before every call"
                if change.new is Tier.TRADE
                else "it runs without asking"
            )
            return _back(
                "/settings/mcp",
                f"{server} {tool} is now {change.new.value}: {how}. Saved in mcp.toml.",
            )
        return Response(404, _page("Not found", "<p>No such action.</p>"))

    def _mcp_page(self, query: dict[str, str]) -> tuple[str, str]:
        parts = [_settings_tabs("/settings/mcp")]
        if self.mcp is None:
            parts.append(_empty("The MCP page is off in this UI. Use `opentrader mcp list`."))
            return "MCP servers", "\n".join(parts)
        views, seen, problem = self.mcp.views()
        where = escape(str(self.mcp.path))
        if problem:
            parts.append(
                f'<p class="bad">{escape(_mask(problem))}</p><p class="muted">Fix '
                f"<code>{where}</code>, then reload this page.</p>"
            )
            return "MCP servers", "\n".join(parts)
        if not views:
            parts.append(
                _empty(f"No MCP servers in {self.mcp.path}.")
                + '<div class="card hint"><p>Add one there, such as:</p><pre>'
                '[servers.research]\ncommand = "uvx"\nargs = ["some-mcp-server"]\n'
                'tiers = { search_news = "read" }</pre><p>or run <code>opentrader mcp add '
                "robinhood</code>, then reload this page.</p></div>"
            )
            return "MCP servers", "\n".join(parts)
        soon = ' data-soon="1"' if self.mcp.busy() else ""
        parts.append(
            f'<p class="muted"{soon}>From <code>{where}</code>. A tool without a tier asks '
            "before every call (trade); read, analyze and notify tools run without asking. "
            "Here you can make a tool stricter; making one looser needs a ticked box, and a "
            "tool the server hides stays hidden. Changes are saved in mcp.toml and apply to "
            "open chats at once when they make a tool stricter.</p>"
        )
        login = self.mcp.login
        if login is not None:
            parts.append(_mcp_login_note(login))
        for v in views:
            parts.append(_mcp_server(v, seen))
        return "MCP servers", "\n".join(parts)

    def _run_doctor(self, with_model: bool) -> Response:
        if self.doctor is None:
            return _back("/settings/doctor", "The checks are off in this UI.")
        if not self._doctor_lock.acquire(blocking=False):
            return _back("/settings/doctor", "The checks are already running.")
        try:
            model = None
            if self.chat is not None:
                state = self.chat.state()
                model = state.uses or state.model
            lines = self.doctor(not with_model, model)
        except Exception as exc:
            lines = [("fail", f"the checks stopped: {type(exc).__name__}: {exc}")]
        finally:
            self._doctor_lock.release()
        self._doctor_last = (datetime.now(UTC), with_model, list(lines))
        failed = sum(1 for level, _ in lines if level == "fail")
        self.journal.record("doctor_run", {"problems": failed, "model": with_model})
        return _back(
            "/settings/doctor",
            f"{_count(failed, 'problem')} found." if failed else "All good.",
        )

    def _usage_page(self, query: dict[str, str]) -> tuple[str, str]:
        parts = [_settings_tabs("/settings/usage")]
        meter = self.usage
        limits = None
        try:
            limits = meter.limits()
        except ValueError as exc:
            # hosted, the file is the provider's: not where it is on their server, nor its text
            where = (
                "your provider's usage caps"
                if hosted()
                else f"{escape(str(self.usage_path))}: {escape(str(exc))}"
            )
            parts.append(
                f'<p class="bad">Can\'t read {where}. '
                "Every model call is refused until it's fixed.</p>"
            )
        month = meter.month()
        cap = limits.monthly_tokens if limits is not None else 0
        used = month.total.tokens
        if cap:
            left = (
                "reached: model calls are refused until next month"
                if used >= cap
                else f"{cap - used:,} left ({used * 100 // cap}% used)"
            )
            head = f"<strong>{used:,}</strong> of {cap:,} tokens; {left}"
        else:
            head = f"<strong>{used:,}</strong> tokens; no monthly cap"
        parts.append(f"<p>{escape(month_name(month.start))} (New York time): {head}.</p>")

        def row(name: str, t: Tally, cost: Decimal | None = None) -> list[str]:
            unknown = f"{t.unknown:,}" if t.unknown else ""
            money = f"${cost:,.2f}" if cost is not None else ""
            return [
                escape(name),
                f"{t.calls:,}",
                f"{t.input_tokens:,}",
                f"{t.output_tokens:,}",
                unknown,
                money,
            ]

        head_row = ["Model", "Calls", "Tokens in", "Tokens out", "No count", "Est. cost"]
        rows = [
            row(m, t, limits.cost(m, t) if limits is not None else None)
            for m, t in sorted(month.by_model.items())
        ]
        parts.append(
            _table(head_row, rows, (1, 2, 3, 4, 5))
            if rows
            else _empty("No model calls yet this month.")
        )
        if month.by_surface:
            rows = [row(s, t)[:5] for s, t in sorted(month.by_surface.items())]
            parts.append(_table(["Where", *head_row[1:5]], rows, (1, 2, 3, 4)))
        parts.append(
            '<p class="muted">"No count" is calls whose provider reported no tokens (Ollama '
            "often doesn't); they don't count toward a cap. The cost is estimated from the "
            "prices usage.toml gives a model.</p>"
        )
        if hosted():
            parts.append("<p>Your provider sets the monthly cap; it can't be changed here.</p>")
        elif self.usage_path is not None and limits is not None:
            parts.append(
                '<form method="post" action="/settings/usage/save" class="riskform">'
                '<h2>Monthly cap</h2><div class="grid">'
                '<label>monthly tokens <input name="monthly_tokens" '
                f'value="{limits.monthly_tokens}" '
                'inputmode="numeric" maxlength="16"><span class="muted">every model together; '
                "0 for no cap</span></label>"
                f'<label>warn at <input name="warn_pct" value="{limits.warn_pct}" '
                'inputmode="numeric" maxlength="3"><span class="muted">percent of the cap; '
                "0 for no warning</span></label></div>"
                f'<p class="muted">Saved to <code>{escape(str(self.usage_path))}</code>, which '
                "also takes a cap and prices per model.</p>"
                '<p><button class="primary">Save cap</button></p></form>'
            )
        return "Model usage", "\n".join(parts)

    def _save_usage(self, form: dict[str, str]) -> Response:
        back = "/settings/usage"
        if hosted() or self.usage_path is None:
            return _back(back, "Not saved: the monthly cap can't be changed here.")
        try:
            tokens = int(form.get("monthly_tokens", "0").replace(",", "").strip()[:20] or 0)
            warn = int(form.get("warn_pct", "").strip()[:5] or DEFAULT_WARN_PCT)
        except ValueError:
            return _back(back, "Not saved: type whole numbers.")
        try:
            save_caps(self.usage_path, tokens, warn)
        except (ValueError, OSError) as exc:
            return _back(back, f"Not saved: {exc}.")
        self.journal.record(
            "usage_cap_changed", {"by": "web:local", "monthly_tokens": tokens, "warn_pct": warn}
        )
        return _back(back, "Saved. The next model call is checked against it.")

    def _save_risk(self, form: dict[str, str]) -> Response:
        if self.risk_path is None:
            return _back("/settings/risk", "Risk limits are read-only in this UI.")
        typed = {k: form[k][:500] for k in riskfile.editable() if k in form}
        if "reviewer_mode" in form and "reviewer_model" not in form:
            typed["reviewer_model"] = ""  # the box was emptied (a blank field isn't sent)
        try:
            plan = riskfile.plan_change(self.risk_path, typed)
        except (ValueError, OSError) as exc:
            token = _remember(self._risk_drafts, typed)
            return _back(f"/settings/risk?draft={token}", f"Not saved: {exc}.")
        if not plan.changes:
            return _back("/settings/risk", "Nothing changed.")
        if plan.loosens:
            token = _remember(self._risk_reviews, plan)
            return _back(f"/settings/risk?review={token}", "")
        return self._write_risk(plan)

    def _confirm_risk(self, form: dict[str, str]) -> Response:
        token = form.get("review", "")[:40]
        plan = self._risk_reviews.pop(token, None)  # one save per review, even on a double click
        if plan is None:
            return _back("/settings/risk", "That change is gone. Make it again.")
        if form.get("confirm") != "1":
            self._risk_reviews[token] = plan  # still under review: tick the box and save again
            return _back(
                f"/settings/risk?review={token}",
                "Nothing saved: tick the box to loosen these limits.",
            )
        return self._write_risk(plan)

    def _write_risk(self, plan: riskfile.RiskPlan) -> Response:
        assert self.risk_path is not None
        try:
            kept = riskfile.save(self.risk_path, plan)
        except (ValueError, OSError) as exc:
            return _back("/settings/risk", f"Not saved: {exc}")
        if self.on_risk_saved is not None:
            self.on_risk_saved(plan.limits)
        self.journal.record(
            "risk_changed",
            {
                "by": "web:local",
                "path": str(self.risk_path),
                "changes": [
                    {"name": c.name, "old": c.old, "new": c.new, "looser": c.looser}
                    for c in plan.changes
                ],
            },
        )
        what = "; ".join(
            f"{c.name.replace('_', ' ')} {c.old or 'none'} to {c.new or 'none'}"
            for c in plan.changes
        )
        note = "" if kept else " Its comments couldn't be kept, so it was written out fresh."
        return _back(
            "/settings/risk",
            f"Saved to {self.risk_path}: {what}. The next order is checked against it.{note}",
        )

    def _run_backtest(self, form: dict[str, str]) -> Response:
        if self.backtest is None or self.backtests is None:
            return _back("/backtest", "Backtests are off in this UI.")
        strategy = form.get("strategy", "")
        try:
            if strategy not in STRATEGIES and strategy != "signals":
                raise BacktestError("Pick a strategy.")
            symbols = symbols_from(form.get("symbols", ""))
            today = datetime.now(UTC).date()
            start = _form_day(form.get("start"), today - timedelta(days=3 * 365))
            end = min(_form_day(form.get("end"), today), today)
            equity = _price(form.get("equity")) or Decimal(100000)
            playbook = form.get("playbook") or None
            if playbook is not None and playbook not in self.playbooks:
                raise BacktestError("That playbook isn't installed.")
            signals = None
            if strategy == "signals":
                signals = journal_signals(self.journal, form.get("source", "")[:100] or None)
            elif not symbols:
                raise BacktestError("Name at least one symbol, such as AAPL.")
            run_id = self.backtest(
                BacktestRequest(
                    strategy,
                    symbols,
                    start,
                    end,
                    equity,
                    form.get("settings", "")[:300],
                    playbook,
                    signals,
                )
            )
        except ValueError as exc:  # BacktestError and StrategyError included
            return _back("/backtest", str(exc))
        except Exception as exc:
            return _back("/backtest", f"The backtest failed: {type(exc).__name__}: {exc}")
        return _back(f"/backtest?run={run_id}", "")

    def _new_signal(self, form: dict[str, str]) -> Response:
        try:
            symbol = signal_instrument(form.get("symbol", "")[:40]).symbol
        except ValueError as exc:
            return _back("/signals", str(exc))
        try:
            side = Side(form.get("side", "buy"))
            entry, stop = (_price(form.get(k)) for k in ("entry", "stop"))
            targets = tuple(
                p for t in form.get("targets", "").replace(",", " ").split() if (p := _price(t))
            )
        except ValueError as exc:
            return _back("/signals", str(exc))
        wrong = _wrong_side(side, entry, stop, targets)
        if wrong:
            return _back("/signals", wrong)
        signal = manual_signal(
            f"w-{uuid.uuid4().hex[:10]}",
            symbol,
            side,
            datetime.now(UTC),
            entry=entry,
            stop=stop,
            targets=targets[:5],
            note=form.get("note", "")[:500],
            source="web",
        )
        self.signals.submit(signal)
        refused = self._refused_kind(signal.instrument)
        return _back(
            "/signals",
            f"Queued {side.value} {symbol}. The signal loop hands it to the agent."
            + (f" {refused}." if refused else ""),
        )

    def _refused_kind(self, instrument: Instrument) -> str | None:
        """Why the risk checks will refuse any order for this kind of instrument, if they
        will: options or crypto left out of asset_classes in risk.toml."""
        if self.trading is None or instrument.asset_class is AssetClass.EQUITY:
            return None
        if self.trading.allows(instrument.asset_class):
            return None
        return refused_kind(instrument, frozenset())

    # -- pages ---------------------------------------------------------------------------
    def _dashboard(self, query: dict[str, str]) -> tuple[str, str]:
        now = datetime.now(UTC)
        session = self.calendar.session(now)
        market = "open" if session.open else "closed"
        why = f" ({escape(session.reason)})" if session.reason else ""
        halted = self.halt_path.exists()
        switch = (
            '<form method="post" action="/resume" class="switch"><span class="bad">Kill switch '
            f"on: no new orders.</span> {_RESUME_ASK}<button>Resume trading</button></form>"
            if halted
            else '<form method="post" action="/halt" class="switch"><span class="muted">Trading '
            'allowed.</span> <button class="danger">Halt all trading</button></form>'
        )
        dot = "good" if session.open else "muted"
        parts = [
            f'<div class="bar"><span><span class="dot {dot}"></span>The market is {market}'
            f"{why}.</span>{switch}</div>"
        ]
        snap = self.snapshot()
        if not (self.journal.count("onboarding_hidden") or self.journal.count("onboarding_done")):
            steps = self._onboarding(snap)
            done = sum(1 for st in steps if st.done)
            if done == len(steps):
                # Once every step is done the card stays gone, even if a later check fails.
                self.journal.record("onboarding_done", {})
            else:
                parts.append(
                    '<div class="card started"><strong>Get started</strong> <span '
                    f'class="muted">{done} of {len(steps)} done. Next: '
                    f"{escape(next(st.title for st in steps if not st.done))}.</span> "
                    '<a class="btn" href="/start">Continue</a>'
                    '<form method="post" action="/start/hide"><button>Hide</button></form></div>'
                )
        if snap.account is None:
            parts.append(f'<p class="bad">No account: {escape(snap.error or "no broker")}</p>')
        else:
            parts.append(self._tiles(snap, now))
            parts.append(self._stops_not_placed(snap, now))
            parts.append("<h2>Positions</h2>")
            trade = self.trading is not None
            parts.append(
                _positions(snap, trade) if snap.positions else _empty("No open positions.")
            )
            if snap.open_orders:
                parts.append("<h2>Open orders</h2>")
                parts.append(_orders(snap.open_orders, "/", _changeable(snap) if trade else {}))
        parts.append(self._expiries())
        waiting = self._waiting(now)
        if waiting:
            parts.append(
                f'<p class="flash"><a href="/inbox">{_count(waiting, "ticket")} waiting for '
                "you</a></p>"
            )
        month = trade_results(self.journal, since=now - timedelta(days=30)).summary
        rate = f", {month.win_rate:.0f}% won" if month.win_rate is not None else ""
        parts.append(
            f'<p class="muted">Last 30 days: {_count(month.trades, "closed trade")}{rate}, P&amp;L '
            f'{_signed(month.pnl)}. <a href="/report">Results</a></p>'
        )
        return "Desk", "\n".join(parts)

    def _stops_not_placed(self, snap: Snapshot, now: datetime) -> str:
        """A warning for each crypto buy whose stop-loss the gate couldn't place, while the
        coins are still held with no stop."""
        held = {p.instrument.symbol for p in snap.positions if p.quantity > 0}
        stopped = {
            o.intent.instrument.symbol
            for o in snap.open_orders
            if o.intent.side is Side.SELL and o.intent.stop_price is not None
        }
        latest: dict[str, JournalEvent] = {}
        for e in self.journal.events(kind="protective_stop", since=now - timedelta(days=30)):
            latest[e.order_id or ""] = e
        out = []
        for e in latest.values():
            p = e.payload
            symbol = str(p.get("symbol", ""))
            if p.get("state") != "failed" or symbol not in held or symbol in stopped:
                continue
            error = shorten(redact(str(p.get("error") or "no reason given")), 200)
            page = f"/symbol?s={quote(symbol)}&amp;exit=stop#exit"
            out.append(
                f'<div class="card confirm" role="alert"><p><strong>{escape(symbol)} has no '
                f"stop.</strong> Its buy filled, but its stop-loss (a stop-limit sell, stop "
                f"{escape(str(p.get('stop_price')))}, limit {escape(str(p.get('limit_price')))}) "
                f"wasn't placed: {escape(error)}</p>"
                f'<a class="btn" href="{page}">Add stop</a></div>'
            )
        return "".join(out)

    def _expiries(self) -> str:
        """Options exercised, assigned or expired in the last week, newest first ("" when
        none): what moved shares and cash without an order of yours."""
        since = self.journal.clock() - timedelta(days=EXPIRY_DAYS)
        events = sorted(
            (e for kind in EXPIRY_EVENTS for e in self.journal.events(kind=kind, since=since)),
            key=lambda e: e.id,
            reverse=True,
        )[:EXPIRY_ROWS]
        if not events:
            return ""
        rows = []
        for e in events:
            p = e.payload
            cash = p.get("cash")
            moved = _signed(Decimal(str(cash))) if cash not in (None, "") else ""
            rows.append(
                [
                    _when(e.ts),
                    escape(str(p.get("message") or p.get("symbol") or e.kind)),
                    escape(moved),
                ]
            )
        return (
            "<h2>At expiry</h2>"
            + _table(["When", "What happened", "Cash"], rows, num=(2,))
            + '<p class="muted">Options held past the close on their expiry day are exercised '
            "or assigned when a cent or more in the money, and expire worthless otherwise. "
            '<a href="/journal">Journal</a></p>'
        )

    def _tiles(self, snap: Snapshot, now: datetime) -> str:
        a = snap.account
        assert a is not None
        snaps = self.journal.events(
            kind="equity_snapshot", account_ref=a.account_ref, newest_first=True, limit=120
        )
        curve = [Decimal(str(e.payload["equity"])) for e in reversed(snaps)] + [a.equity]
        day = _today_tile(a, snaps, now)
        risk, bare = _open_risk(snap)
        risk_note = (
            f'<span class="bad">{bare} without a stop</span>'
            if bare
            else (f"{risk / a.equity:.2%} of equity at the stops" if a.equity else "")
        )
        return (
            '<div class="tiles">'
            + _tile(
                f"Equity · {escape(a.account_ref)}",
                _money(a.equity),
                sparkline(curve) if len(curve) > 2 else "",
            )
            + day
            + _tile("Open risk", _money(risk), risk_note)
            + _tile("Buying power", _money(a.buying_power), f"cash {_money(a.cash)}")
            + "</div>"
        )

    def _symbol(self, query: dict[str, str]) -> tuple[str, str]:
        symbol = query.get("s", "").strip().upper()
        if not SYMBOL.match(symbol):
            return "Symbols", (
                '<form method="get" action="/symbol" class="search wide"><input name="s" '
                'placeholder="Symbol, such as NVDA" maxlength="10" required autofocus>'
                '<button class="primary">Open</button></form>'
            )
        span = query.get("range", "").strip().upper()
        span = span if span in SPANS else DEFAULT_SPAN
        data = self.symbol_data(symbol, span) if self.symbol_data else SymbolData(error="no data")
        snap = self.snapshot()
        position = next((p for p in snap.positions if p.instrument.symbol == symbol), None)
        orders = [o for o in snap.open_orders if o.intent.instrument.symbol == symbol]
        # with its option contracts' orders, for the table
        listed = [o for o in snap.open_orders if underlying_of(o.intent.instrument) == symbol]
        parts = []
        draft = None
        token = query.get("review", "")[:40]
        if token and self.trading is not None:
            with self._drafts_lock:
                draft = self._drafts.get(token)
            if draft is not None and draft.symbol == symbol:
                parts.append(_review_card(token, draft, f"/symbol?s={symbol}"))
            else:
                draft = None
                parts.append(
                    '<p class="flash">That review is gone (placed, discarded or old). Fill the '
                    "order in again.</p>"
                )
        bars = list(data.bars)
        last = _quote_price(data.quote)
        if last is None and bars:
            last = bars[-1].close
        prev = data.prev_close
        if prev is None and not data.intraday and len(bars) >= 2 and last is not None:
            prev = bars[-2].close if bars[-1].close == last else bars[-1].close
        if last is not None:
            # kept current by the script while the tab shows (GET /symbol/poll)
            live = f' data-quote="{escape(symbol)}"' if self.live_quote is not None else ""
            parts.append(f'<div class="quote"{live}>{_quote_inner(last, prev, data.quote)}</div>')
        if data.error and last is None and not bars:
            parts.append(_empty(data.error))
        elif data.error:
            parts.append(f'<p class="muted">{escape(data.error)}</p>')
        levels: list[tuple[str, Decimal]] = []
        if position is not None:
            levels.append(("avg cost", position.avg_price))
        for o in orders:
            if o.intent.stop_price is not None:
                levels.append(("stop", o.intent.stop_price))
            elif o.intent.limit_price is not None:
                levels.append((f"{o.intent.side.value} limit", o.intent.limit_price))
        if bars or data.note:
            parts.append(_span_picker(symbol, span))
        if data.note:
            parts.append(f'<p class="muted">{escape(data.note)}</p>')
        if bars:
            if data.intraday:
                dates = [b.ts.astimezone(MARKET_TZ) for b in bars]
                stamp = "%H:%M" if span == "1D" else "%b %d"
                labels = [d.strftime("%b %d %H:%M") for d in dates]
            else:
                dates, stamp = [b.ts for b in bars], None
                labels = [_day_label(d) for d in dates]
            chart = responsive_chart(
                dates,
                [b.close for b in bars],
                levels[:5],
                stamp=stamp,
                labels=labels,
                name=f"{symbol} price chart, {span}",
            )
            parts.append(f'<div class="card chartbox">{chart}</div>')
        if self.chat is not None:
            ask = (
                f"What's your read on {symbol} right now? Look at the chart, my position and "
                "my open orders."
            )
            parts.append(
                '<form method="post" action="/chat/send" class="askform">'
                f'<input type="hidden" name="back" value="/symbol?s={symbol}">'
                f'<input type="hidden" name="text" value="{escape(ask)}">'
                f'<button class="primary">Ask the agent about {symbol}</button></form>'
            )
        if self.backtest is not None:
            parts.append(f'<p><a href="/backtest?s={symbol}">Backtest {symbol}</a></p>')
        trading = self.trading if snap.account is not None else None
        asset = resolve_instrument(symbol).asset_class
        stock = asset is AssetClass.EQUITY
        # crypto's stop-limit gap, from risk.toml: the ticket and the stop form say it
        pct = None
        if trading is not None and asset is AssetClass.CRYPTO:
            pct = trading.crypto_stop_limit_pct()
        tradable = stock or pct is not None
        if trading is not None and tradable:
            typed = draft.form if draft is not None and draft.kind == "order" else {}
            parts.append(_trade_form(symbol, typed, pct))
        parts.append("<h2>Position</h2>")
        if position is None:
            parts.append(_empty(f"You don't hold {symbol}."))
        else:
            parts.append(
                _positions(
                    Snapshot(snap.account, [position], snap.quotes, orders), trading is not None
                )
            )
            if query.get("confirm") == "close" and self.close is not None:
                exit_side = Side.SELL if position.quantity > 0 else Side.BUY
                n = sum(1 for o in orders if o.intent.side == exit_side)
                also = f" and cancels its {n} exit order{'s' * (n != 1)} first" if n else ""
                side = "Sell" if position.quantity > 0 else "Buy back"
                parts.append(
                    f'<div class="card confirm"><p><strong>{side} all '
                    f"{abs(position.quantity).normalize():f} {symbol} at market?</strong> This "
                    f"runs every risk check{also}. If the checks block the order, the "
                    "position stays open.</p>"
                    '<form method="post" action="/positions/close" class="inline">'
                    f'<input type="hidden" name="symbol" value="{symbol}">'
                    f"{_REAL_MONEY if is_live_ref(position.account_ref) else ''}"
                    f'<button class="danger">Yes, close {symbol}</button></form> '
                    f'<a href="/symbol?s={symbol}">Keep it</a></div>'
                )
            if trading is not None and position.quantity > 0 and tradable:
                parts.append(self._exit_part(symbol, position, snap, query, draft, pct))
        if listed:
            parts.append("<h2>Open orders</h2>")
            changes = _changeable(snap) if trading is not None else {}
            parts.append(_orders(listed, f"/symbol?s={symbol}", changes))
        if trading is not None and stock:
            parts.append(self._options_part(symbol, snap, query, draft))
        mentions = self.journal.events(
            symbol=symbol, exclude_kinds=sorted(QUIET_KINDS), newest_first=True, limit=16
        )
        parts.append("<h2>History</h2>")
        if mentions:
            parts.append(self._event_table(mentions[:15]))
            if len(mentions) > 15:
                parts.append(
                    f'<p><a href="/journal?symbol={quote(symbol)}">Everything about {symbol} '
                    "in the journal</a></p>"
                )
        else:
            parts.append(_empty(f"Nothing in the journal about {symbol} yet."))
        return symbol, "\n".join(parts)

    def _exit_part(
        self,
        symbol: str,
        position: Position,
        snap: Snapshot,
        query: dict[str, str],
        draft: Draft | None,
        crypto_pct: Decimal | None = None,
    ) -> str:
        """Add stop / Add target for a long position without one, and the form for a new or
        changed stop or target (from those links, Change on an open order, or a review).
        `crypto_pct`: for coins, how far below its stop a stop-limit's limit goes."""
        exits = _exit_orders(snap, symbol)
        has = {"stop": _STOPS, "target": (OrderType.LIMIT,)}
        links = [
            f'<a class="btn" href="/symbol?s={quote(symbol)}&amp;exit={what}#exit">Add {what}</a>'
            for what, kinds in has.items()
            # a target would have to cancel the stop for its shares; that is never offered
            if not any(o.intent.order_type in (*kinds, *_STOPS) for o in exits)
        ]
        typed: dict[str, str] = {}
        if draft is not None and draft.kind == "exit":
            typed = draft.form
        what = typed.get("what") or query.get("exit", "")
        out = f'<p class="exits">{" ".join(links)}</p>' if links else ""
        if what not in has:
            return out
        order_id = typed.get("order") if typed else query.get("order", "")
        old = next((o for o in exits if o.order_id == order_id), None)
        quantity = _remaining(old) if old is not None else _exit_quantity(position)
        return out + _exit_card(symbol, what, old, quantity, typed, crypto_pct)

    def _options_part(
        self, symbol: str, snap: Snapshot, query: dict[str, str], draft: Draft | None
    ) -> str:
        """Option contracts held on this stock, with Close and Roll, an option ticket, and a
        small chain when options are on and the feed serves chains."""
        assert self.trading is not None
        held = [
            p
            for p in snap.positions
            if p.instrument.option is not None and p.instrument.option.underlying == symbol
        ]
        view = self.trading.options(symbol)
        if not held and not view.enabled:
            return ""
        parts = ['<h2 id="options">Options</h2>']
        if held:
            parts.append(_held_options(symbol, held, snap.quotes))
        typed: dict[str, str] = {}
        roll = False
        if draft is not None and draft.kind == "option":
            typed = draft.form
            roll = typed.get("roll") == "1"
        else:
            typed, roll = self._option_choice(symbol, held, snap, view, query)
        if typed:
            parts.append(_option_ticket(symbol, {**typed, "roll": "1" if roll else ""}, roll))
        if view.note:
            parts.append(f'<p class="muted">{escape(view.note)}</p>')
        if view.expiries:
            parts.append(_chain(symbol, view))
        return "\n".join(parts)

    @staticmethod
    def _option_choice(
        symbol: str,
        held: Sequence[Position],
        snap: Snapshot,
        view: OptionsView,
        query: dict[str, str],
    ) -> tuple[dict[str, str], bool]:
        """The option ticket a Close, Roll, Buy or Sell link asks for, filled in: a held
        contract closes in full at the middle of its bid and ask."""
        contract = query.get("opt", "").strip().upper()
        act = query.get("act", "")
        if not is_option_symbol(contract) or act not in ("close", "roll", "buy", "sell"):
            return {}, False
        if underlying_of(resolve_instrument(contract)) != symbol:
            return {}, False
        position = next((p for p in held if p.instrument.symbol == contract), None)
        if act in ("close", "roll"):
            if position is None:
                return {}, False
            side = "sell" if position.quantity > 0 else "buy"
            mid = _mid(snap.quotes.get(contract))
            count = f"{abs(position.quantity).normalize():f}"
        else:
            side, count = act, "1"
            listed = [
                q
                for _, rows in view.expiries
                for r in rows
                for q in (r.call, r.put)
                if q is not None and q.instrument.symbol == contract
            ]
            mid = _mid(listed[0]) if listed else _mid(snap.quotes.get(contract))
        typed = {
            "contract": contract,
            "side": side,
            "contracts": count,
            "limit_price": "" if mid is None else f"{mid:f}",
        }
        return typed, act == "roll"

    def _activity(self, query: dict[str, str]) -> tuple[str, str]:
        if self.runner is None:
            return "Activity", (
                '<div class="empty">The signal loop is off in this UI (--no-signals). Run '
                "<code>opentrader run</code> in a terminal to turn signals into inbox tickets. "
                f"{_ORDERS_ELSEWHERE}</div>"
            )
        state = self.runner.state()
        if state.running:
            since = (
                state.started.astimezone(MARKET_TZ).strftime("%b %d %H:%M") if state.started else ""
            )
            failed = state.last_failure
            dot = "warn" if failed else "good"
            last = (
                f' <strong class="warn">The last pass failed: {escape(shorten(failed, 200))}'
                "</strong>"
                if failed
                else ""
            )
            head = (
                f'<div class="bar"><span><span class="dot {dot}"></span>The signal loop is '
                f"running (since {since} New York time). It reads your signal sources, hands "
                f"each signal to the agent and puts its orders in the inbox.{last}</span>"
                '<form method="post" action="/signals/stop" class="switch">'
                "<button>Stop the loop</button></form></div>"
            )
        else:
            head = (
                f'<div class="bar"><span><span class="dot muted"></span>The signal loop is '
                f"{escape(state.summary)}.</span>"
                '<form method="post" action="/signals/start" class="switch">'
                '<button class="primary">Start the loop</button></form></div>'
            )
        hint = ""
        if state.no_sources:
            where = escape(self.automation_path or str(home() / "automation.toml"))
            hint = (
                '<div class="card hint"><p><strong>No signal sources or jobs yet.</strong> The '
                'loop still handles ideas queued on <a href="/signals">Signals</a>, from '
                "<code>opentrader signal</code> and from TradingView alerts. To read trade calls "
                f"from a chat or run a daily review, add an entry to <code>{where}</code> and "
                'restart the loop:</p><pre>[[sources]]\nref = "telegram:main"\n'
                'chats = ["-1001234567890"]\n\n[[jobs]]\nname = "morning-review"\n'
                'at = "09:45"\nprompt = "Review my open positions."</pre>'
                '<p class="muted"><code>opentrader chats telegram:main</code> lists the chat ids '
                "a connector can read.</p></div>"
            )
        if not state.lines:
            # nothing logged yet: what this page is for
            return "Activity", head + (
                '<div class="empty">This is the signal loop\'s log: each pass reads your signal '
                "sources and puts the agent's orders in the inbox. Nothing logged yet. "
                f"{_ORDERS_ELSEWHERE}</div>"
            ) + hint
        lines = "\n".join(state.lines[-200:])
        zone = '<p class="muted">Times below are New York time.</p>'
        return "Activity", head + hint + zone + f'<pre class="console">{escape(lines)}</pre>'

    def _inbox(self, query: dict[str, str]) -> tuple[str, str]:
        now = datetime.now(UTC)
        items = self.inbox.items(now)
        pending = [i for i in items if i.status == "pending"]
        parts = [
            "<p>Approving checks every risk limit again on fresh prices, and refuses when the "
            "price moved more than 2% since the ticket.</p>"
        ]
        reviews = self.open_reviews(now) if self.trading is not None else []
        if reviews:
            parts.append("<h2>From the order ticket</h2>")
            parts.extend(_review_card(token, d, "/inbox", now) for token, d in reviews)
            if pending:
                parts.append("<h2>From signals and jobs</h2>")
        if not pending and not reviews:
            parts.append(
                _empty(
                    "Nothing waiting. Tickets from signals and jobs show up here, and so do "
                    "orders you review on a symbol's order ticket, for 15 minutes, until you "
                    "approve or discard them."
                )
            )
        for item in pending:
            parts.append(self._ticket_card(item, now))
        parts.append(_NOTIFY_CARD)
        done = [i for i in items if i.status != "pending"][-20:]
        if done:
            parts.append("<h2>Recent</h2>")
            parts.append(
                _table(
                    ["Ticket", "Order", "From", "Status"],
                    [
                        [
                            _link_ticket(i.ticket_id),
                            escape(_order_text(i)),
                            escape(i.origin),
                            escape(i.status + (f": {i.note}" if i.note else "")),
                        ]
                        for i in reversed(done)
                    ],
                )
            )
        return "Inbox", "\n".join(parts)

    def _ticket_card(self, item: InboxItem, now: datetime) -> str:
        """An inbox ticket as the chat shows tickets: price, cost, what it risks (also as a
        share of the equity last recorded) and the risk checks it passed, then Approve and
        Decline. Read from the journal only, so a slow broker can't hold up the inbox."""
        i = item.intent
        live = is_live_ref(i.account_ref)
        checks = self.journal.events(kind="risk_check", ticket_id=item.ticket_id, limit=1)
        equity_at = self.journal.events(
            kind="equity_snapshot", account_ref=i.account_ref, newest_first=True, limit=1
        )
        equity = None
        if equity_at:
            try:
                equity = Decimal(str(equity_at[0].payload["equity"]))
            except (KeyError, InvalidOperation):
                pass
        card = order_card(
            i,
            item.ticket_id,
            "live" if live else "paper",
            est_price=item.est_price,
            est_notional=item.est_notional,
            checks=len(checks[0].payload.get("checks") or []) if checks else None,
            equity=equity,
            playbook=item.playbook,
            review=item.review,
        )
        left = int((item.expires_at - now).total_seconds() // 60)
        expires = f"{left // 60}h {left % 60:02d}m" if left >= 60 else f"{left}m"
        ticket = escape(item.ticket_id)
        banner = (
            f'<div class="live">LIVE: real money in {escape(i.account_ref)}</div>' if live else ""
        )
        return f"""
<div class="tk inboxcard">{banner}{_card_body(card)}
  <div class="muted from">From {escape(item.origin)} · expires in {expires}</div>
  <div class="acts">
  <form method="post" action="/inbox/approve" class="inline">
    <input type="hidden" name="ticket" value="{ticket}">{_REAL_MONEY if live else ""}
    <button class="primary">Approve</button>
  </form>
  <form method="post" action="/inbox/decline" class="inline">
    <input type="hidden" name="ticket" value="{ticket}"><button>Decline</button>
  </form></div>
</div>"""

    def _signals(self, query: dict[str, str]) -> tuple[str, str]:
        handled = self.signals.handled()
        retryable = self.signals.retryable()
        retried = {e.payload["signal_id"] for e in self.journal.events(kind="signal_retry")}
        rows = []
        for e in self.journal.events(kind="signal", newest_first=True, limit=50):
            s = e.payload["signal"]
            done = handled.get(s["signal_id"])
            plan = " ".join(f"{k} {s[k]}" for k in ("entry", "stop") if s.get(k) is not None) + (
                f" targets {', '.join(map(str, s['targets']))}" if s.get("targets") else ""
            )
            sid = s["signal_id"]
            outcome = "waiting for the signal loop" + (" (retried)" if sid in retried else "")
            retry = ""
            if done:
                tickets = ", ".join(done.get("tickets") or [])
                outcome = f"tickets {tickets}" if tickets else str(done.get("outcome", ""))
                if sid in retryable:
                    outcome = f"Failed: {outcome}"
                    retry = (
                        '<form method="post" action="/signals/retry" class="inline">'
                        f'<input type="hidden" name="signal" value="{escape(sid)}">'
                        '<button class="small" title="Hand it to the agent again">Retry</button>'
                        "</form>"
                    )
            inst = instrument_from_json(s["instrument"])
            if not done:
                refused = self._refused_kind(inst)
                outcome += f". {refused}" if refused else ""
            rows.append(
                [
                    _when(e.ts),
                    escape(s.get("source", "")),
                    f"{escape(s.get('side') or 'idea')} {_symbol_link(inst.symbol)}",
                    escape(plan),
                    escape(s.get("author") or ""),
                    _clipped(outcome, 120),
                    retry,
                ]
            )
        form = """
<h2>Hand the agent a trade idea</h2>
<form method="post" action="/signals/new" class="grid">
  <label>Symbol <input name="symbol" required maxlength="21"
    placeholder="AAPL, BTC/USD or AAPL261120C00190000"></label>
  <label>Side <select name="side"><option>buy</option><option>sell</option></select></label>
  <label>Entry <input name="entry" inputmode="decimal"></label>
  <label>Stop <input name="stop" inputmode="decimal"></label>
  <label>Targets <input name="targets" placeholder="230 240"></label>
  <label>Note <input name="note" maxlength="500"></label>
  <button>Queue signal</button>
</form>"""
        table = (
            _table(["When", "Source", "Call", "Plan", "Author", "Outcome", ""], rows)
            if rows
            else _NO_SIGNALS
        )
        return "Signals", form + "<h2>Recent signals</h2>" + table

    def _journal(self, query: dict[str, str]) -> tuple[str, str]:
        ticket = query.get("ticket") or None
        if ticket:
            events = self.journal.events(ticket_id=ticket[:40])
            head = (
                f'<p>Everything for ticket {escape(ticket)}. <a href="/journal">All events</a></p>'
            )
            if not events:
                return "Journal", head + _empty(f"Nothing recorded for ticket {ticket}.")
            return "Journal", head + self._event_table(events)
        f = _JournalFilter.read(query, self.journal.kinds())
        # dates become id bounds (events are recorded in time order), so every page is a
        # walk down the primary key, or the symbol index, however long the journal is
        low, high = f.bounds(self.journal)
        newer, older = (_event_id(query.get(k, "")) for k in ("newer", "older"))
        args: dict[str, Any] = {
            "kind": f.kind,
            "symbol": f.symbol,
            "exclude_kinds": () if f.kind or f.everything else sorted(QUIET_KINDS),
        }
        if newer.isdigit():  # the page after an id, read upwards, shown newest first
            after = max(int(newer), low)
            events = self.journal.events(after=after, before=high, limit=JOURNAL_PAGE + 1, **args)
            more_newer = len(events) > JOURNAL_PAGE
            events = list(reversed(events[:JOURNAL_PAGE]))
            more_older = bool(events) and bool(
                self.journal.events(after=low, before=events[-1].id, limit=1, **args)
            )
        else:
            before = int(older) if older.isdigit() else None
            if high is not None:
                before = high if before is None else min(before, high)
            events = self.journal.events(
                after=low, before=before, newest_first=True, limit=JOURNAL_PAGE + 1, **args
            )
            more_older = len(events) > JOURNAL_PAGE
            events = events[:JOURNAL_PAGE]
            more_newer = (
                older.isdigit()
                and bool(events)
                and bool(self.journal.events(after=events[0].id, before=high, limit=1, **args))
            )
        parts = [f.form(), f'<p class="muted">{escape(f.describe())}</p>' if f.active else ""]
        if not events:
            parts.append(
                _empty(
                    "Nothing matches these filters."
                    if f.active
                    else "Nothing in the journal yet. Orders, signals, approvals and halts show "
                    "up here as they happen."
                )
            )
            return "Journal", "\n".join(parts)
        pager = f.pager(events[0].id if more_newer else None, events[-1].id if more_older else None)
        parts += [pager, self._event_table(events), pager]
        return "Journal", "\n".join(p for p in parts if p)

    def _event_table(self, events: Sequence[JournalEvent]) -> str:
        return _table(
            ["When", "What", "Ticket", "Detail"],
            [
                [
                    _when(e.ts),
                    escape(e.kind),
                    _link_ticket(e.ticket_id) if e.ticket_id else "",
                    escape(self.describe(e)),
                ]
                for e in events
            ],
        )

    def _report(self, query: dict[str, str]) -> tuple[str, str]:
        days = REPORT_DAYS.get(query.get("days", "30").strip().lower(), 30)
        since = datetime.now(UTC) - timedelta(days=days) if days > 0 else None
        results = trade_results(self.journal, since=since)
        s = results.summary
        rate = f"{s.win_rate:.0f}%" if s.win_rate is not None else "-"
        pf = f"{s.profit_factor:.2f}" if s.profit_factor is not None else "-"
        avg_r = f"{s.average_r:+.2f}R" if s.average_r is not None else "-"
        window = f"the last {days} days" if since else "all time"
        choices = " · ".join(
            f'<strong class="chosen" aria-current="page">{name}</strong>'
            if n == days
            else f'<a href="/report?days={n}">{name}</a>'
            for n, name in ((7, "7 days"), (30, "30 days"), (0, "all time"))
        )
        parts = [
            f'<p class="windows">Results for {window}. {choices}'
            ' · <a href="/report/challenges">Challenges</a></p>'
        ]
        reviewed = review_summary(self.journal, results, since=since).describe().capitalize()
        if reviewed:
            parts.append(f'<p class="muted reviewed">{escape(reviewed)}.</p>')
        if not s.trades:
            parts.append(
                _empty(
                    f"No closed trades yet in {window}. A trade counts here once its position "
                    "is closed."
                )
            )
            return "Results", "\n".join(parts)
        parts.append(
            _table(
                ["Trades", "Won", "Win rate", "P&L", "Profit factor", "Average R"],
                [[str(s.trades), str(s.wins), rate, _signed(s.pnl), pf, avg_r]],
            )
        )
        parts.append(self._result_charts(results, since))
        parts.append("<h2>Daily P&amp;L</h2>")
        parts.append(_calendars(results, since))
        symbols = results.by_symbol()
        parts.append("<h2>By symbol</h2>")
        parts.append(
            _table(
                ["Symbol", "Trades", "Won", "Win rate", "P&L", "Average R"],
                [
                    [
                        _symbol_link(name),
                        str(g.trades),
                        str(g.wins),
                        f"{g.win_rate:.0f}%" if g.win_rate is not None else "-",
                        _signed(g.pnl),
                        f"{g.average_r:+.2f}R" if g.average_r is not None else "-",
                    ]
                    for name, g in sorted(symbols.items(), key=lambda kv: (-kv[1].pnl, kv[0]))
                ],
                num=(1, 2, 3, 4, 5),
            )
        )
        groups = results.by_playbook()
        if groups:
            parts.append("<h2>By playbook</h2>")
            parts.append(
                _table(
                    ["Playbook", "Trades", "Win rate", "P&L"],
                    [
                        [
                            escape(name or "(none)"),
                            str(g.trades),
                            f"{g.win_rate:.0f}%" if g.win_rate is not None else "-",
                            _signed(g.pnl),
                        ]
                        for name, g in sorted(groups.items(), key=lambda kv: kv[0] or "")
                    ],
                )
            )
        desks = results.by_desk()
        if any(name is not None for name in desks):
            parts.append("<h2>By desk</h2>")
            parts.append(
                _table(
                    ["Desk", "Trades", "Win rate", "P&L"],
                    [
                        [
                            escape(name or "(none)"),
                            str(g.trades),
                            f"{g.win_rate:.0f}%" if g.win_rate is not None else "-",
                            _signed(g.pnl),
                        ]
                        for name, g in sorted(desks.items(), key=lambda kv: kv[0] or "")
                    ],
                )
            )
        if results.trades:
            parts.append("<h2>Recent trades</h2>")
            parts.append(
                _table(
                    ["Closed", "Symbol", "Shares", "Entry", "Exit", "P&L", "R", "Exit by"],
                    [
                        [
                            _when(t.closed_at),
                            escape(t.symbol),
                            f"{t.quantity.normalize():f}",
                            str(t.entry_price),
                            str(t.exit_price),
                            _signed(t.pnl),
                            f"{t.r_multiple:+.2f}" if t.r_multiple is not None else "",
                            escape(t.exit),
                        ]
                        for t in reversed(results.trades[-30:])
                    ],
                )
            )
        return "Results", "\n".join(parts)

    def _onboarding(self, snap: Snapshot) -> list[Step]:
        """The first-run steps, each done or not from the real state: the broker, the
        model, the checks, risk limits, a first trade idea and a first decision."""
        mode = self.broker_mode() if self.broker_mode is not None else None
        account = snap.account
        sim = account is not None and account.account_ref.split(":", 1)[0] == "paper"
        if account is None:
            broker = Step(
                "Connect a paper account",
                False,
                f"No account yet: {escape(snap.error or 'no broker')}. Add Alpaca paper keys with "
                "<code>opentrader connect alpaca:paper</code>, then start the UI with "
                "<code>--broker alpaca:paper</code>.",
            )
        elif mode == "live" or is_live_ref(account.account_ref):
            broker = Step(
                "Connect a paper account",
                False,
                "This desk runs a real-money account. Practise on paper first: start the UI with "
                "a paper broker, such as <code>--broker alpaca:paper</code>.",
            )
        else:
            note = (
                "You're on the built-in simulator. For real prices, add Alpaca paper keys with "
                "<code>opentrader connect alpaca:paper</code> and start with "
                "<code>--broker alpaca:paper</code>."
                if sim
                else f"Trading on {escape(account.account_ref)}, with paper money."
            )
            broker = Step("Connect a paper account", True, note)
        model = None
        if self.chat is not None:
            state = self.chat.state()
            model = state.uses or state.model
        key = missing_key(model)
        if self.chat is None:
            ai = Step("Pick a model", False, "The chat is off in this UI.")
        elif key:
            ai = Step(
                "Pick a model",
                False,
                f"{escape(model or '')} needs <code>{escape(key)}</code> set before starting "
                "the UI, or pick a local model in the chat's model menu, such as "
                "<code>ollama:qwen3.5</code>.",
            )
        else:
            local = (model or "").startswith("ollama:")
            tip = (
                " Local models need a bigger context window: start Ollama with "
                "<code>OLLAMA_CONTEXT_LENGTH=32768 ollama serve</code>."
                if local
                else ""
            )
            ai = Step("Pick a model", True, f"The chat uses {escape(model or '')}.{tip}")
        runs = self.journal.events(kind="doctor_run", newest_first=True, limit=1)
        ok = bool(runs) and not runs[0].payload.get("problems")
        checks = Step(
            "Check the setup",
            ok,
            "The last check found no problems."
            if ok
            else 'Run the checks in <a href="/settings/doctor">Settings → Doctor</a>: the '
            "broker, market data, keychain, journal and risk file, with real calls.",
        )
        risk = self._risk_step()
        idea = Step(
            "Ask for a first trade idea",
            bool(self.journal.count("proposal")),
            "Ask the agent for a plan. It looks at the chart, sizes the trade to your limits "
            "and proposes an order, which waits for you.",
            ask="Make a swing trade plan for AAPL with an entry, a stop-loss and a target, "
            "sized to my risk limits."
            if self.chat is not None
            else "",
        )
        decided = (
            any(
                not str(e.payload.get("approval", {}).get("approved_by", "")).startswith("rule:")
                for e in self.journal.events(kind="approval")
            )
            or any(e.payload.get("by") != "system" for e in self.journal.events(kind="decline"))
            or any(
                e.payload.get("status") == "declined"
                for e in self.journal.events(kind="inbox_resolved")
            )
        )
        decide = Step(
            "Approve or decline it",
            decided,
            "Nothing is placed without you. Each order shows its risk checks first: Approve "
            'places it on paper, Decline drops it. Tickets from signals wait in the <a href="'
            '/inbox">Inbox</a>.',
        )
        return [broker, ai, checks, risk, idea, decide]

    def _risk_step(self) -> Step:
        """Done once risk.toml holds limits the risk checks accept. A file that's empty or
        that they refuse doesn't count, and a broken one never breaks the page."""
        review = (
            '. Every order is checked against them: <a href="/settings/risk">review them in '
            "Settings → Risk limits</a>."
        )
        path = self.risk_path
        if path is not None and path.is_file():
            try:
                saved = riskfile.read_file(path)
                RiskLimits.from_mapping(saved)
            except Exception as exc:  # noqa: BLE001 - shown to the user, the page still works
                return Step(
                    "Set your risk limits",
                    False,
                    f"Can't read risk.toml ({escape(_mask(str(exc)))}), so every order is "
                    'refused until it\'s fixed: <a href="/settings/risk">fix it in Settings → '
                    "Risk limits</a>.",
                )
            if saved:
                return Step(
                    "Set your risk limits", True, "Your limits are saved in risk.toml" + review
                )
        try:
            limits = self.limits()
        except Exception:  # noqa: BLE001 - the defaults just aren't listed
            limits = {}
        shown = ", ".join(
            f"{k.replace('_', ' ')} {limits[k]}"
            for k in ("max_order_notional", "max_position_pct", "max_daily_loss_pct")
            if k in limits
        )
        return Step(
            "Set your risk limits",
            False,
            "You're on the defaults" + (f" ({escape(shown)})" if shown else "") + review,
        )

    def _start_page(self, query: dict[str, str]) -> tuple[str, str]:
        steps = self._onboarding(self.snapshot())
        done = sum(1 for st in steps if st.done)
        items = []
        for n, st in enumerate(steps, 1):
            mark = '<span class="good">Done</span>' if st.done else f"Step {n}"
            ask = (
                '<form method="post" action="/chat/send" class="askform">'
                '<input type="hidden" name="back" value="/start">'
                f'<input type="hidden" name="text" value="{escape(st.ask)}">'
                '<button class="primary">Ask the agent</button></form>'
                if st.ask and not st.done
                else ""
            )
            cls = "card step done" if st.done else "card step"
            items.append(
                f'<li class="{cls}"><p><strong>{escape(st.title)}</strong> '
                f'<span class="muted">· {mark}</span></p><p>{st.detail}</p>{ask}</li>'
            )
        parts = [
            f'<p class="muted">{done} of {len(steps)} done. Paper money only, until you choose '
            "otherwise.</p>",
            f'<ol class="steps">{"".join(items)}</ol>',
            "<h2>Then</h2><ul>"
            "<li>Pick a playbook or a desk in the chat's model menu: a persona with tighter "
            "limits, or a lead trader with specialists.</li>"
            '<li>Send trade calls from TradingView, Telegram or Discord in <a href="'
            '/settings/automation">Settings → Signal sources</a>; they wait in the Inbox.</li>'
            '<li>Test an idea on history in <a href="/backtest">Backtest</a>.</li>'
            '<li>Get alerts and a morning brief in <a href="/settings/notify">Settings → '
            "Notifications</a>.</li></ul>",
        ]
        if not self.journal.count("onboarding_hidden") and done < len(steps):
            parts.append(
                '<form method="post" action="/start/hide"><button>Hide this from the Desk'
                "</button></form>"
            )
        return "Get started", "\n".join(parts)

    def _library_page(self, query: dict[str, str]) -> tuple[str, str]:
        where = home()
        lib = load_library(where)
        desks = load_desks(where)
        parts = [
            '<p class="muted">A pack is a .zip of playbooks, skills and desks someone shares. '
            "Nothing in it runs as code, and a playbook can only tighten your risk limits, but "
            "its words steer the agent: check it before you install it. Make one with "
            "<code>opentrader pack export</code>.</p>"
        ]
        url = query.get("url", "").strip()[:500]
        parts.append(
            '<form method="get" action="/settings/library" class="grid">'
            f'<label>Pack link <input name="url" type="url" value="{escape(url)}" '
            'placeholder="https://.../my-pack.zip" required></label>'
            "<button>Check it</button></form>"
        )
        if url:
            parts.append(self._pack_preview(url, lib, desks, where))
        packs = installed_packs_safe(where)
        if packs:
            parts.append("<h2>Installed packs</h2>")
            rows = [
                [
                    escape(name),
                    escape(str(e.get("description", ""))),
                    escape(", ".join(e.get("paths", [])) or "(nothing left)"),
                    '<form method="post" action="/settings/library/remove">'
                    f'<input type="hidden" name="name" value="{escape(name)}">'
                    "<button>Remove</button></form>",
                ]
                for name, e in sorted(packs.items())
            ]
            parts.append(_table(["Pack", "What it's for", "Installed", ""], rows))
        shelves: tuple[tuple[str, dict[str, Any]], ...] = (
            ("Playbooks", lib.playbooks),
            ("Skills", lib.skills),
            ("Desks", desks.desks),
        )
        for title, found in shelves:
            parts.append(f"<h2>{title}</h2>")
            parts.append(
                _table(
                    ["Name", "What it does", "From"],
                    [
                        [escape(n), escape(x.description), escape(x.source)]
                        for n, x in sorted(found.items())
                    ],
                )
            )
        return "Playbooks, skills and packs", "\n".join(parts)

    def _pack_preview(self, url: str, lib: Library, desks: DeskLibrary, where: Path) -> str:
        try:
            data = fetch_pack(url, public_only=True)
            with read_pack(data, lib, desks, label=url) as pack:
                items = "".join(
                    f"<li><strong>{escape(i.kind)} {escape(i.name)}</strong>"
                    + (
                        f' <span class="warn">replaces '
                        f"{'the built-in one' if i.replaces == 'builtin' else 'yours'}</span>"
                        if i.replaces
                        else ""
                    )
                    + f": {escape(i.description)}"
                    + "".join(f'<br><span class="muted">{escape(d)}</span>' for d in i.details)
                    + "</li>"
                    for i in pack.items
                )
                flags = "".join(
                    f"<li><code>{escape(f.where)}:{f.line}</code> ({escape(f.why)}) "
                    f"{escape(f.text)}</li>"
                    for f in pack.flags
                )
                taken = conflicts(pack, where)  # what install would refuse to go over
                replace = (
                    f'<p class="warn">You already have {escape(", ".join(taken))}.</p>'
                    '<label class="check"><input type="checkbox" name="replace" value="1"> '
                    "Install over the ones I have (they're deleted for good; removing the "
                    "pack later won't bring them back)</label>"
                    if taken
                    else ""
                )
                return (
                    f'<section class="card pack"><h2>{escape(pack.name)}</h2>'
                    + (f"<p>{escape(pack.description)}</p>" if pack.description else "")
                    + f"<ul>{items}</ul>"
                    + (
                        f'<p class="warn">Read these lines before you trust it:</p><ul>{flags}</ul>'
                        if flags
                        else ""
                    )
                    + '<form method="post" action="/settings/library/install">'
                    f'<input type="hidden" name="url" value="{escape(url)}">'
                    f'<input type="hidden" name="sha256" value="{pack.sha256}">'
                    f'{replace}<button class="primary">Install {escape(pack.name)}</button>'
                    f'</form><p class="muted sha">sha256 {pack.sha256}</p></section>'
                )
        except PackError as exc:
            return f'<p class="bad">Can\'t use that pack: {escape(str(exc))}.</p>'

    def _install_pack(self, form: dict[str, str]) -> Response:
        url = form.get("url", "").strip()[:500]
        back = f"/settings/library?url={quote(url)}"
        where = home()
        try:
            data = fetch_pack(url, public_only=True)
            with read_pack(data, load_library(where), load_desks(where), label=url) as pack:
                if pack.sha256 != form.get("sha256", ""):
                    return _back(back, "The pack changed since you checked it. Check it again.")
                paths = install_pack(pack, where, source=url, replace=form.get("replace") == "1")
        except PackConflict as exc:
            return _back(
                back,
                f'Not installed: you already have {", ".join(exc.taken)}. Tick "Install over '
                'the ones I have" to replace them.',
            )
        except PackError as exc:
            return _back(back, f"Not installed: {exc}.")
        self.journal.record("pack_installed", {"name": pack.name, "source": url, "paths": paths})
        return _back(
            "/settings/library",
            f"Installed {pack.name}: {', '.join(paths)}. Restart the UI to pick its playbooks "
            "and desks in the chat menu.",
        )

    def _challenges(self, query: dict[str, str]) -> tuple[str, str]:
        now = datetime.now(UTC)
        every = challenges(self.journal)
        running = [c for c in every if not c.over(now)]
        snap = self.snapshot() if running else None
        equity = {snap.account.account_ref: snap.account.equity} if snap and snap.account else {}
        parts = [
            '<p class="muted">Practise on paper: set a goal and the rules to reach it by. '
            "Breaking a rule or falling past the drawdown limit fails the challenge at once; "
            "reaching the goal by the end passes it. Only trades opened during it count.</p>"
        ]
        for c in running:
            parts.append(_challenge_card(score(self.journal, c, now, equity.get(c.account_ref))))
        if not running:
            parts.append(self._challenge_form())
        past = [c for c in reversed(every) if c.over(now)]
        if past:
            parts.append("<h2>Past challenges</h2>")
            several = len({c.account_ref for c in every}) > 1
            rows = []
            for c in past:
                s = score(self.journal, c, now)
                result = (
                    f"{_CHALLENGE_WORDS[s.state]}, {s.return_pct:+.2f}% of "
                    f"+{c.goal_pct.normalize():f}%"
                )
                if s.why:
                    result += f'<br><span class="muted">{escape(s.why)}</span>'
                name = escape(c.name)
                if several:
                    name += f'<br><span class="muted">{escape(c.account_ref)}</span>'
                rows.append(
                    [
                        name,
                        f'<span class="nowrap">{_short_day(c.started_at)} to '
                        f"{_short_day(c.end)}</span>",
                        result,
                        f"{s.max_drawdown_pct:.2f}%",
                        str(s.trades.trades),
                    ]
                )
            parts.append(
                _table(["Name", "When", "Result", "Max drawdown", "Trades"], rows, num=(3, 4))
            )
        return "Challenges", "\n".join(parts)

    def _challenge_form(self) -> str:
        mode = self.broker_mode() if self.broker_mode is not None else None
        if mode != "paper":
            why = "a live account" if mode == "live" else "no broker"
            return (
                f'<div class="empty">Challenges run on a paper account, and this desk has {why}. '
                "Start the UI with a paper broker, such as <code>--broker alpaca:paper</code>, "
                "to start one.</div>"
            )
        playbooks = '<option value="">any</option>' + "".join(
            f'<option value="{escape(p)}">{escape(p)}</option>' for p in self.playbooks
        )
        return f"""<h2>Start a challenge</h2>
<form method="post" action="/challenges/start" class="grid">
  <label>Name <input name="name" placeholder="october-swing" maxlength="40" required></label>
  <label>Goal, % gain <input name="goal" inputmode="decimal" value="5"></label>
  <label>Days <input name="days" inputmode="numeric" value="30"></label>
  <label>Max drawdown, % <input name="max_drawdown" inputmode="decimal" value="5"></label>
  <label>Max risk per trade, % <input name="max_risk" inputmode="decimal" value="2"></label>
  <label>Playbook <select name="playbook">{playbooks}</select></label>
  <label class="check"><input type="checkbox" name="stop" value="1" checked> Every buy needs a
    stop-loss</label>
  <button class="primary">Start challenge</button>
</form>
<p class="muted">Leave a limit at 0 to drop that rule. It starts from the paper account's
equity now.</p>"""

    def _start_challenge(self, form: dict[str, str]) -> Response:
        back = "/report/challenges"
        if (self.broker_mode() if self.broker_mode is not None else None) != "paper":
            return _back(back, "Challenges run on a paper account only.")
        snap = self.snapshot()
        if snap.account is None or is_live_ref(snap.account.account_ref):
            return _back(back, f"Can't read the paper account: {snap.error or 'no account'}.")
        playbook = form.get("playbook", "").strip() or None
        if playbook is not None and playbook not in self.playbooks:
            return _back(back, "No such playbook.")
        numbers = "Check the numbers: whole days, percentages 0 to 100."
        try:
            days = int(form.get("days", "").strip())
        except ValueError:
            return _back(back, numbers)
        try:
            goal, drawdown, risk = (
                Decimal(form.get(k, "").strip().rstrip("%") or "0")
                for k in ("goal", "max_drawdown", "max_risk")
            )
            c = start_challenge(
                self.journal,
                name=form.get("name", "")[:60],
                account_ref=snap.account.account_ref,
                starting_equity=snap.account.equity,
                days=days,
                goal_pct=goal,
                max_drawdown_pct=drawdown or None,
                max_risk_pct=risk or None,
                require_stop=form.get("stop") == "1",
                playbook=playbook,
                now=datetime.now(UTC),
            )
        except (ValueError, ArithmeticError) as exc:
            text = str(exc) if isinstance(exc, ValueError) and str(exc)[:1].islower() else ""
            return _back(
                back,
                text.capitalize() + "." if text else numbers,
            )
        return _back(back, f"Started {c.name} from ${c.starting_equity:,.2f}.")

    def _result_charts(self, results: Results, since: datetime | None) -> str:
        """Equity from the journal's daily snapshots, per account, and the realized P&L
        of the closed trades added up, both over the window."""
        cards = []
        snaps = self.journal.events(kind="equity_snapshot", since=since)
        accounts: dict[str, list[JournalEvent]] = {}
        for e in snaps:
            accounts.setdefault(e.account_ref or "", []).append(e)
        for ref, events in sorted(accounts.items(), key=lambda kv: -len(kv[1]))[:2]:
            dates = [e.ts for e in events]
            values = [Decimal(str(e.payload["equity"])) for e in events]
            chart = responsive_chart(
                dates,
                values,
                unit="$",
                name=f"equity of {ref}",
                labels=[_day_label(d) for d in dates],
                empty="Not enough equity snapshots yet for a curve.",
            )
            cards.append(
                f'<div class="card chartbox"><div class="charthead">Equity · {escape(ref)}'
                f'<span class="muted">one snapshot a day the account traded</span></div>'
                f"{chart}</div>"
            )
        trades = sorted(results.trades, key=lambda t: t.closed_at)
        if trades:
            start = since or min(t.opened_at for t in trades)
            dates = [min(start, trades[0].closed_at)] + [t.closed_at for t in trades]
            running, values = Decimal(0), [Decimal(0)]
            for t in trades:
                running += t.pnl
                values.append(running)
            chart = responsive_chart(
                dates,
                values,
                [("break-even", Decimal(0))],
                unit="$",
                name="realized P&L, added up",
                labels=["start"] + [f"{_day_label(t.closed_at)} · {t.symbol}" for t in trades],
                empty="",
            )
            cards.append(
                '<div class="card chartbox"><div class="charthead">Realized P&amp;L'
                '<span class="muted">closed trades, added up</span></div>'
                f"{chart}</div>"
            )
        if not accounts:
            cards.append(
                '<p class="muted">No equity snapshots in this window yet: the order gate '
                "records the account's equity the first time it checks an order each day.</p>"
            )
        return '<div class="charts">' + "".join(cards) + "</div>"

    def _backtest(self, query: dict[str, str]) -> tuple[str, str]:
        if self.backtest is None or self.backtests is None:
            return "Backtest", _empty("Backtests are off in this UI.")
        parts = []
        run = self.backtests.load(query.get("run", "")) if query.get("run") else None
        if run is not None:
            parts.append(_backtest_result(run.data))
        symbol = query.get("s", "").strip().upper()
        last = run.data if run is not None else {}
        chosen = last.get("strategy") or "breakout"
        options = "".join(
            f'<option value="{n}"{" selected" * (n == chosen)}>{n}</option>'
            for n in [*STRATEGIES, "signals"]
        )
        playbooks = '<option value="">none</option>' + "".join(
            f'<option value="{escape(p)}">{escape(p)}</option>' for p in self.playbooks
        )
        symbols = symbol if SYMBOL.match(symbol) else " ".join(last.get("symbols") or [])
        today = datetime.now(UTC).date()
        start = last.get("start") or (today - timedelta(days=3 * 365)).isoformat()
        help_rows = "".join(
            f"<li><strong>{n}</strong>: {escape(cls.summary)} Settings: "
            + ", ".join(f"<code>{k}={d:g}</code> {escape(h)}" for k, (d, h) in cls.params.items())
            + "</li>"
            for n, cls in STRATEGIES.items()
        )
        parts.append(
            f"""<h2>{"Run another" if run else "Test a strategy on history"}</h2>
<p>Sized by your risk limits (and the playbook's, if you pick one), filled at the next day's
open with 5 bps slippage. History, not a forecast.</p>
<form method="post" action="/backtest/run" class="grid">
  <label>Strategy <select name="strategy">{options}</select></label>
  <label>Symbols <input name="symbols" value="{escape(symbols)}" placeholder="AAPL MSFT NVDA"
    maxlength="300"></label>
  <label>From <input name="start" type="date" value="{escape(start)}"></label>
  <label>To <input name="end" type="date" value="{today.isoformat()}"></label>
  <label>Starting equity <input name="equity" inputmode="decimal" value="100000"></label>
  <label>Playbook <select name="playbook">{playbooks}</select></label>
  <label>Settings <input name="settings" placeholder="fast=10 slow=30" maxlength="300"></label>
  <label>Signal source <input name="source" placeholder="for signals: telegram, a group"
    maxlength="100"></label>
  <button class="primary">Run backtest</button>
</form>
<details class="help"><summary>What the strategies do</summary><ul>{help_rows}
<li><strong>signals</strong>: replays the buy and sell calls in your journal (TradingView,
Telegram, Discord or typed in), filtered by source. Symbols may be left blank. Settings:
<code>entry_days=3</code> days a call's entry price may take to fill, <code>max_days=0</code>
sell after this many days.</li></ul></details>"""
        )
        saved = self.backtests.list()[:20]
        if saved:
            parts.append("<h2>Saved runs</h2>")
            parts.append(
                _table(
                    ["Run", "Strategy", "Symbols", "Period", "Return", "Max DD", "Trades"],
                    [
                        [
                            f'<a href="/backtest?run={r.run_id}">{_when(r.saved)}</a>',
                            escape(r.data.get("strategy", "")),
                            escape(_short_list(r.data.get("symbols") or [])),
                            escape(f"{r.data.get('start')} to {r.data.get('end')}"),
                            _pct_cell(r.data.get("return_pct")),
                            _pct_cell(r.data.get("max_drawdown_pct")),
                            str(r.data.get("trade_count", "")),
                        ]
                        for r in saved
                    ],
                    num=(4, 5, 6),
                )
            )
        return "Backtest", "\n".join(parts)

    # -- settings ------------------------------------------------------------------------
    def _settings(self, query: dict[str, str]) -> tuple[str, str]:
        about = {
            "/settings/doctor": "The checks <code>opentrader doctor</code> runs: the broker, "
            "the market data, the risk file, the journal and, if you ask, the model. Which "
            "keys are set (never their values).",
            "/settings/rules": "Paper orders you've agreed to approve in advance. Add or "
            "revoke them.",
            "/settings/automation": "Where the signal loop reads trade calls from, its "
            "scheduled jobs and where it sends tickets, from automation.toml.",
            "/settings/notify": "Where alerts and the morning brief go: Telegram, Discord, "
            "Slack or email, and which alerts each gets. Send each a test.",
            "/settings/risk": "The limits every order is checked against, from risk.toml. "
            "Change them here.",
            "/settings/usage": "This month's model calls and tokens, by model and by "
            "where they came from, and the monthly cap from usage.toml.",
            "/settings/mcp": "The MCP servers in mcp.toml: up or down, each tool's tier, "
            "sign-in, and making a tool stricter.",
            "/settings/library": "The playbooks, skills and desks you have, and packs: "
            "check one from a link before you install it, or take one out.",
            "/settings/connectors": "How the broker account is connected, and Connect with "
            "Alpaca: sign in there instead of pasting API keys.",
        }
        cards = "".join(
            f'<div class="card"><a href="{href}"><strong>{name}</strong></a>'
            f'<div class="muted">{about[href]}</div></div>'
            for href, name in _SETTINGS
        )
        appearance = (
            '<div class="card"><strong>Appearance</strong><div class="muted">Auto follows '
            "your computer's light or dark setting. The choice is kept in this browser.</div>"
            f"{_theme_switch(query.get('_theme', ''), '/settings')}</div>"
        )
        start = (
            '<div class="card"><a href="/start"><strong>Get started</strong></a><div '
            'class="muted">The first steps: a paper account, a model, the checks, your risk '
            "limits and a first trade idea.</div></div>"
        )
        return "Settings", self._signed_in_card() + start + cards + appearance + _NOTIFY_CARD

    def _signed_in_card(self) -> str:
        """Remote mode: who is signed in, Sign out, and Sign out everywhere."""
        if self.remote is None:
            return ""
        login = self.remote.login()
        who = escape(login.username) if login is not None else "nobody"
        return (
            f'<div class="card"><strong>Signed in as {who}</strong><div class="muted">On '
            f"your own server. A session ends after 12 hours unused, or 7 days. Sign out "
            "everywhere ends every session, on every device, this one too.</div>"
            '<div class="acts"><form method="post" action="/logout" class="inline">'
            '<button>Sign out</button></form> <form method="post" action="/logout/all" '
            'class="inline"><button class="danger">Sign out everywhere</button></form>'
            "</div></div>"
        )

    def _doctor_page(self, query: dict[str, str]) -> tuple[str, str]:
        parts = [_settings_tabs("/settings/doctor")]
        if self.doctor is None:
            parts.append(
                _empty("The checks are off in this UI. Run `opentrader doctor` in a terminal.")
            )
            return "Doctor", "\n".join(parts)
        model = None
        if self.chat is not None:
            state = self.chat.state()
            model = state.uses or state.model
        about = f"the model {escape(model)}" if model else "the default model"
        parts.append(
            '<form method="post" action="/settings/doctor/run" class="card">'
            "<p>Runs the same checks as <code>opentrader doctor</code>, with real calls: the "
            "risk file, the keychain, the journal, the broker (its keys and an account read), "
            "and a quote from the market data.</p>"
            f'<label class="check"><input type="checkbox" name="model" value="1"> Also check '
            f"{about}: one short call that uses a few tokens and can take a while</label>"
            '<p><button class="primary">Run the checks</button></p></form>'
        )
        last = self._doctor_last
        if last is not None:
            when, with_model, lines = last
            skipped = "" if with_model else " The model wasn't checked."
            parts.append(
                f'<h2>Last run</h2><p class="muted">{_when(when)} New York time.{skipped}</p>'
            )
            parts.append(_doctor_lines(lines))
        if self.keys is not None:
            try:
                rows = list(self.keys())
            except Exception as exc:
                rows = []
                parts.append(f'<p class="bad">Can\'t read the keys: {escape(str(exc))}</p>')
            if rows:
                parts.append("<h2>Keys</h2>")
                parts.append(
                    '<p class="muted">Where each connector\'s keys are read from: the '
                    "environment or the OS keychain. Values are never shown. Add a connector's "
                    "keys with <code>opentrader connect &lt;ref&gt;</code>; a model's from its "
                    "environment variable, set before starting <code>opentrader ui</code>.</p>"
                )
                parts.append(
                    _table(
                        ["For", "Key", "Where"],
                        [
                            [
                                escape(ref),
                                escape(name),
                                f'<span class="{_key_tone(where)}">{escape(where)}</span>',
                            ]
                            for ref, name, where in rows
                        ],
                    )
                )
        return "Doctor", "\n".join(parts)

    def _rules_page(self, query: dict[str, str]) -> tuple[str, str]:
        everything = query.get("all") == "1"
        records = [r for r in self.rules.records() if everything or r.status == "active"]
        parts = [
            _settings_tabs("/settings/rules"),
            "<p>A standing rule approves an order for you once every risk check has passed, "
            "in place of the Approve button. Rules cover paper accounts only, at most "
            f"${HARD_MAX_AUTO_NOTIONAL:,} an order, whatever they say. They never approve a live "
            "order, an option or crypto order, or an order from a signal, and unattended runs "
            "(signals and jobs) never use them: their tickets wait in the inbox.</p>",
        ]
        switch = (
            '<a href="/settings/rules">Show active rules only</a>'
            if everything
            else '<a href="/settings/rules?all=1">Show revoked and expired rules too</a>'
        )
        rows = []
        for r in reversed(records):
            rule = r.rule
            action = ""
            if r.status == "active":
                action = (
                    '<form method="post" action="/settings/rules/revoke" class="inline">'
                    f'<input type="hidden" name="rule" value="{escape(rule.rule_id)}">'
                    '<button class="small">Revoke</button></form>'
                )
            status = r.status + (f" by {r.changed_by}" if r.changed_by else "")
            rows.append(
                [
                    f'<span class="muted">{escape(rule.rule_id)}</span>',
                    escape(rule.describe()),
                    escape(rule.note),
                    escape(f"{_when(rule.created_at)} by {rule.created_by}"),
                    escape(status),
                    action,
                ]
            )
        parts.append(f"<h2>Rules</h2><p>{switch}</p>")
        parts.append(
            _table(["Rule", "Approves", "Note", "Added", "Status", ""], rows)
            if rows
            else _empty("No standing rules: every order asks you first.")
        )
        books = '<option value="">any or none</option>' + "".join(
            f'<option value="{escape(p)}">{escape(p)}</option>' for p in self.playbooks
        )
        parts.append(
            f"""<h2>Add a rule</h2>
<form method="post" action="/settings/rules/add" class="grid">
  <label>Up to, per order ($) <input name="max_notional" required inputmode="decimal"
    placeholder="500" maxlength="20"></label>
  <label>Symbols <input name="symbols" placeholder="any; or AAPL, MSFT" maxlength="500"></label>
  <label>Side <select name="side"><option value="">buys and sells</option>
    <option value="buy">buys only</option><option value="sell">sells only</option></select></label>
  <label>Account <input name="account" placeholder="any paper account" maxlength="100"></label>
  <label>Playbook <select name="playbook">{books}</select></label>
  <label>At most a day <input name="per_day" inputmode="numeric" placeholder="no limit"
    maxlength="6"></label>
  <label>Expires after (days) <input name="days" inputmode="decimal" placeholder="never"
    maxlength="10"></label>
  <label>Note <input name="note" maxlength="200"></label>
  <button class="primary">Add rule</button>
</form>
<p class="muted">The same as <code>opentrader rules add</code>; every rule added or revoked
stays on record in the journal.</p>"""
        )
        return "Standing rules", "\n".join(parts)

    def _automation_page(self, query: dict[str, str]) -> tuple[str, str]:
        where = self.automation_path or str(home() / "automation.toml")
        path = Path(where).expanduser()
        parts = [_settings_tabs("/settings/automation")]
        how = (
            f'<div class="card hint"><p>Read from <code>{escape(where)}</code>. To change them, '
            "edit that file in a text editor, then stop and start the signal loop on "
            '<a href="/activity">Activity</a> so it reads the file again. Keys and tokens '
            "never go in this file: connectors keep theirs in the OS keychain or the "
            "environment (<code>opentrader connect &lt;ref&gt;</code>). "
            "<code>opentrader jobs</code> lists the jobs and when they last ran; "
            "<code>opentrader chats &lt;ref&gt;</code> lists the chat ids a connector can read."
            "</p></div>"
        )
        if not path.exists():
            parts.append(how)
            parts.append(_empty("There's no automation file yet, so no sources or jobs."))
            return "Signal sources and jobs", "\n".join(parts)
        try:
            config = AutomationConfig.load(path)
        except (ValueError, OSError) as exc:
            parts.append(how)
            parts.append(
                f'<p class="bad">The signal loop can\'t read this file: {escape(_mask(str(exc)))}'
                "</p>"
            )
            return "Signal sources and jobs", "\n".join(parts)
        parts.append(how)
        parts.append("<h2>[signals]</h2>")
        ttl = int(config.inbox_ttl.total_seconds() // 60)
        parts.append(
            _table(
                ["Setting", "Value"],
                [
                    ["playbook", escape(_mask(config.signal_playbook or "none"))],
                    ["desk", escape(_mask(config.signal_desk or "none"))],
                    ["model", escape(_mask(config.signal_model or "the default"))],
                    ["inbox ttl", f"{ttl} minutes"],
                    ["token budget", f"{config.token_budget:,} per signal or job"],
                ],
            )
        )
        parts.append("<h2>[[sources]]</h2>")
        parts.append(
            _table(
                ["Connector", "Chats", "Authors"],
                [
                    [
                        escape(_mask(src.ref)),
                        escape(_mask(", ".join(sorted(src.chats)))),
                        escape(_mask(", ".join(sorted(src.authors)) or "everyone")),
                    ]
                    for src in config.sources
                ],
            )
            if config.sources
            else _empty("No sources: the loop reads no chat groups.")
        )
        parts.append("<h2>[[jobs]]</h2>")
        parts.append(
            _table(
                ["Job", "At (New York)", "Days", "Playbook", "Model", "Prompt"],
                [
                    [
                        escape(_mask(j.name)),
                        j.at.strftime("%H:%M"),
                        escape(j.days),
                        escape(_mask(j.playbook or "")),
                        escape(_mask(j.model or "")),
                        _clipped(_mask(j.prompt), 120),
                    ]
                    for j in config.jobs
                ],
            )
            if config.jobs
            else _empty("No scheduled jobs.")
        )
        parts.append("<h2>[[notify]]</h2>")
        if not config.notifiers:
            parts.append(_empty("Nothing is sent to you: tickets wait here and in the terminal."))
        for n in config.notifiers:
            brief = f"{n.brief.at:%H:%M} New York time, {n.brief.days} days" if n.brief else "none"
            rows = [["connector", escape(_mask(n.ref))], ["sends to", escape(_mask(n.where()))]]
            if n.takes_taps:
                rows.append(["Approve and Decline buttons", "yes" if n.approvals else "no"])
            rows.append(["alerts", escape(", ".join(k for k in ALERT_KINDS if k in n.alerts))])
            rows.append(["morning brief", escape(brief)])
            parts.append(_table(["Setting", "Value"], rows))
        if config.notifiers:
            parts.append(
                '<p class="muted">Send each a test on <a href="/settings/notify">Notifications'
                "</a>.</p>"
            )
        return "Signal sources and jobs", "\n".join(parts)

    def _notify_page(self, query: dict[str, str]) -> tuple[str, str]:
        where = self.automation_path or str(home() / "automation.toml")
        parts = [_settings_tabs("/settings/notify")]
        parts.append(
            f'<div class="card hint"><p>Read from the <code>[[notify]]</code> entries in '
            f"<code>{escape(where)}</code>; edit that file to change them, then restart the "
            'signal loop on <a href="/activity">Activity</a>. Keys, tokens, webhook URLs and '
            "passwords are never in that file or on this page: <code>opentrader connect "
            "&lt;ref&gt;</code> keeps them in the OS keychain. Only Telegram has Approve "
            "buttons; Discord, Slack and email say where to approve: this inbox or "
            "<code>opentrader inbox</code>. A live (real-money) ticket is approved here with "
            "the Real money box ticked, or in the terminal.</p></div>"
        )
        path = Path(where).expanduser()
        if not path.exists():
            parts.append(_empty("There's no automation file yet, so nothing is sent to you."))
            return "Notifications", "\n".join(parts)
        try:
            config = AutomationConfig.load(path)
        except (ValueError, OSError) as exc:
            parts.append(
                f'<p class="bad">The signal loop can\'t read this file: {escape(_mask(str(exc)))}'
                "</p>"
            )
            return "Notifications", "\n".join(parts)
        if not config.notifiers:
            parts.append(
                _empty("No [[notify]] destinations: tickets wait here and in the terminal.")
            )
            return "Notifications", "\n".join(parts)
        can_test = self.notify_test is not None
        if can_test and len(config.notifiers) > 1:
            parts.append(
                '<form method="post" action="/settings/notify/test"><p>'
                '<button class="small">Send a test to all</button></p></form>'
            )
        elif not can_test:
            parts.append(
                '<p class="muted">Run <code>opentrader notify test</code> to try them.</p>'
            )
        for n in config.notifiers:
            parts.append(_notify_card(n, can_test))
        recent = self.journal.events(kind="notify_failed", newest_first=True, limit=200)
        recent += self.journal.events(kind="notify_sent", newest_first=True, limit=200)
        recent = sorted(recent, key=lambda e: e.id, reverse=True)[:15]
        if recent:
            parts.append("<h2>Recent</h2>")
            parts.append(
                _table(
                    ["When", "Destination", "What", "Result"],
                    [
                        [
                            escape(_when(e.ts)),
                            escape(_mask(str(e.payload.get("ref", "?")))),
                            escape(_mask(str(e.payload.get("title") or e.payload.get("kind")))),
                            (
                                f'<span class="bad">failed: '
                                f"{escape(_mask(str(e.payload.get('error') or '')))}</span>"
                                if e.kind == "notify_failed"
                                else "sent"
                            ),
                        ]
                        for e in recent
                    ],
                )
            )
        return "Notifications", "\n".join(parts)

    def _send_test(self, ref: str | None) -> Response:
        if self.notify_test is None:
            return _back("/settings/notify", "Tests are off in this UI.")
        if not self._notify_lock.acquire(blocking=False):
            return _back("/settings/notify", "A test is already being sent.")
        try:
            results = list(self.notify_test(ref))
        except Exception as exc:
            return _back("/settings/notify", f"Not sent: {_mask(str(exc))}"[:300])
        finally:
            self._notify_lock.release()
        if not results:
            return _back("/settings/notify", "No such destination in automation.toml.")
        said = [
            f"{r}: couldn't send, {_mask(error)}" if error else f"Sent a test to {r}."
            for r, error in results
        ]
        return _back("/settings/notify", " ".join(said)[:600])

    def _risk(self, query: dict[str, str]) -> tuple[str, str]:
        if self.risk_path is None:
            try:
                limits = self.limits()
            except Exception as exc:
                return "Risk limits", (
                    _settings_tabs("/settings/risk")
                    + f'<p class="bad">Can\'t read the risk settings: {escape(str(exc))}</p>'
                )
            rows = [[escape(k.replace("_", " ")), escape(v)] for k, v in limits.items()]
            note = (
                "<p>Change these in risk.toml; the hard caps in `opentrader risk` still apply.</p>"
            )
            return "Risk limits", (
                _settings_tabs("/settings/risk") + note + _table(["Limit", "Value"], rows)
            )
        parts = [_settings_tabs("/settings/risk")]
        try:
            current = RiskLimits.from_mapping(riskfile.read_file(self.risk_path))
        except (ValueError, OSError) as exc:
            parts.append(
                f'<p class="bad">Can\'t read {escape(str(self.risk_path))}: '
                f"{escape(str(exc))}. Fix it in a text editor; until then every order is "
                "refused.</p>"
            )
            return "Risk limits", "\n".join(parts)
        review = self._risk_reviews.get(query.get("review", ""))
        typed = self._risk_drafts.get(query.get("draft", ""), {})
        if review is not None:
            parts.append(_risk_review(query["review"], review))
            # the form below holds the change under review, to adjust and save again
            typed = {n: riskfile.form_value(review.limits, n) for n in riskfile.editable()}
        source = str(self.risk_path) if self.risk_path.exists() else "defaults (no file yet)"
        parts.append(
            f"<p>Every order is checked against these, from <code>{escape(source)}</code>. "
            "Saving writes that file (its comments stay), and the next order is checked "
            "against it. A change that loosens a limit asks you to confirm first. The hard "
            "caps can't be passed, here or in the file.</p>"
        )
        parts.append(_risk_form(current, typed))
        live = LiveAccounts(self.journal).all()
        parts.append("<h2>Live accounts</h2>")
        parts.append(
            _table(
                ["Account", "Since"],
                [[escape(a.describe()), _when(a.enabled_at)] for a in live],
            )
            if live
            else _empty("Live trading is off for every account.")
        )
        parts.append(
            '<p class="muted">Live trading is turned on and off in the terminal only: '
            "<code>opentrader live enable &lt;ref&gt;</code> shows the account and asks you to "
            "type its number; <code>opentrader live disable &lt;ref&gt;</code> turns it off. "
            "<code>allow_live = false</code> above turns it off for every account.</p>"
        )
        return "Risk limits", "\n".join(parts)

    def _chats(self, query: dict[str, str]) -> tuple[str, str]:
        if self.chat is None:
            return "Chats", _empty("The chat is off in this UI.")
        chats = self.chat.chats(None)
        current = self.chat.state().chat_id
        parts = []
        doomed = next((c for c in chats if c.chat_id == query.get("delete")), None)
        if doomed is not None and doomed.chat_id != current:
            parts.append(
                f'<div class="card confirm"><p><strong>Delete "{escape(doomed.title)}"?</strong> '
                "The conversation is gone for good; orders and tickets from it stay in the "
                "journal.</p>"
                '<form method="post" action="/chat/delete" class="inline">'
                f"{_back_field('/chats')}"
                f'<input type="hidden" name="id" value="{escape(doomed.chat_id)}">'
                '<button class="danger">Yes, delete it</button></form> '
                '<a href="/chats">Keep it</a></div>'
            )
        if not chats:
            parts.append(_empty("No saved chats yet."))
            return "Chats", "\n".join(parts)

        def rows(group: Sequence[ChatSummary]) -> list[list[str]]:
            out = []
            for c in group:
                cid = escape(c.chat_id)
                opener = (
                    '<form method="post" action="/chat/open" class="inline">'
                    f'{_back_field("/chats")}<input type="hidden" name="id" value="{cid}">'
                    f'<button class="link" title="Open it">{escape(c.title)}</button></form>'
                )
                rename = (
                    '<form method="post" action="/chat/rename" class="inline rename">'
                    f'{_back_field("/chats")}<input type="hidden" name="id" value="{cid}">'
                    f'<input name="title" value="{escape(c.title)}" maxlength="80" required '
                    f'aria-label="New name for {escape(c.title)}">'
                    '<button class="small">Rename</button></form>'
                )
                delete = (
                    '<span class="muted">open now</span>'
                    if c.chat_id == current
                    else f'<a href="/chats?delete={quote(c.chat_id)}">Delete</a>'
                )
                out.append([opener, _when(c.updated), escape(c.model or ""), rename, delete])
            return out

        head = ["Chat", "Last used", "Model", "Name", ""]
        parts.append(
            "<p>The sidebar lists the newest 30. The open chat can't be deleted: "
            "start a new chat first.</p>"
        )
        parts.append(
            _table(head, rows(chats[:SIDEBAR_CHATS])).replace(
                '<td data-label=""><a href="/chats?delete=',
                '<td class="act" data-label=""><a href="/chats?delete=',
            )
        )
        if len(chats) > SIDEBAR_CHATS:
            parts.append(f'<h2 id="older">Older chats ({len(chats) - SIDEBAR_CHATS})</h2>')
            parts.append(
                _table(head, rows(chats[SIDEBAR_CHATS:])).replace(
                    '<td data-label=""><a href="/chats?delete=',
                    '<td class="act" data-label=""><a href="/chats?delete=',
                )
            )
        return "Chats", "\n".join(parts)


# -- the login key ------------------------------------------------------------------------

_KEY_TEXT = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def login_key(path: Path, new: bool = False) -> tuple[str, str]:
    """The UI's login key, kept in `path` (~/.opentrader/ui.key) so the link, and the tabs
    signed in with it, keep working when the UI restarts. Made on first use, or when `new`
    (`opentrader ui --new-key`): random, written to a private file (0600) in one step, so a
    second UI starting at the same moment reads the same key. A key file anyone else could
    read, a link or one that isn't ours is not used, and is replaced with a new key. Returns
    the key and a note for the terminal ("" when the saved key was used)."""
    why = "made a new login key" if new else ""
    if not new:
        key, problem = _read_key(path)
        if key:
            return key, ""
        why = problem
    key = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ui-key-", dir=path.parent)  # mkstemp: mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if new or why:
            os.replace(tmp, path)  # rotate, or replace a file that can't be used
        else:
            try:
                os.link(tmp, path)  # never over a key another UI just wrote
            except FileExistsError:
                theirs, _ = _read_key(path)
                if theirs:
                    return theirs, ""
                os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return key, (why or "made a login key") + f", saved in {path}"


def _read_key(path: Path) -> tuple[str | None, str]:
    """The saved key, or None and why it can't be used ("" when there's no file)."""
    try:
        fd = open_no_follow(path)
    except FileNotFoundError:
        return None, ""
    except OSError:
        return None, f"{path} can't be read (a link?), so made a new login key"
    with os.fdopen(fd, encoding="utf-8") as fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None, f"{path} isn't a file, so made a new login key"
        if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            return None, f"{path} could be read by others, so made a new login key"
        text = fh.read(200).strip()
    if not _KEY_TEXT.match(text):
        return None, f"{path} didn't hold a key, so made a new login key"
    return text, ""


# -- the server ---------------------------------------------------------------------------


def tls_context(cert: str, key: str) -> ssl.SSLContext:
    """A server context for `--tls-cert`/`--tls-key`: TLS 1.2 or newer, the stdlib's
    default ciphers. Raises OSError or ssl.SSLError when the files can't be used."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


# Remote mode's limits on connections: this many at once (one more is hung up on at once,
# not given a thread), and overall deadlines for the TLS handshake and for each request (its
# line, headers and body). A timeout on each read isn't one: a byte every 29 seconds would
# hold a thread for ever. On 127.0.0.1 none of these apply.
MAX_CONNECTIONS = 64
HANDSHAKE_SECONDS = 10.0
REQUEST_SECONDS = 15.0


class _Server(ThreadingHTTPServer):
    """ThreadingHTTPServer, on IPv6 when the address is one, with the TLS handshake made on
    the request's own thread (so a slow or silent client holds up only itself). `slots`
    caps the connections served at once (None: no cap)."""

    daemon_threads = True
    tls: ssl.SSLContext | None = None
    slots: threading.BoundedSemaphore | None = None

    def process_request(self, request: Any, client_address: Any) -> None:
        if self.slots is not None and not self.slots.acquire(blocking=False):
            self.shutdown_request(request)  # full: hang up rather than start a thread
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            if self.slots is not None:
                self.slots.release()  # its thread never started
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            if self.slots is not None:
                self.slots.release()

    def finish_request(self, request: Any, client_address: Any) -> None:
        if self.tls is None:
            return super().finish_request(request, client_address)
        request.settimeout(HANDSHAKE_SECONDS)  # for the whole handshake, not each read
        try:
            wrapped = self.tls.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return  # not TLS, or it gave up; the socket is closed for us
        try:
            super().finish_request(wrapped, client_address)
        finally:
            wrapped.close()


class _Server6(_Server):
    address_family = socket.AF_INET6


class _UnixServer(_Server):
    address_family = getattr(socket, "AF_UNIX", socket.AF_INET)  # WebServer checks it's there
    allow_reuse_address = False

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)  # a path: no host name or port to look up
        self.server_name, self.server_port = "localhost", 0


class _Paced(io.RawIOBase):
    """A socket's reads, all due by `end` (a time.monotonic() time; none when it's None)."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.end: float | None = None

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if self.end is not None:
            left = self.end - time.monotonic()
            if left <= 0:
                raise TimeoutError("the request took too long")
            self.sock.settimeout(min(left, 30))
        return self.sock.recv_into(buffer)


class WebServer:
    def __init__(
        self,
        app: WebApp,
        port: int = 8700,
        host: str = "127.0.0.1",
        tls: ssl.SSLContext | None = None,
        unix: str | None = None,
    ) -> None:
        """Serve `app` on host:port: 127.0.0.1 unless remote mode allowed another address
        (see `remote.server_plan`), over TLS when `tls` is given. Or on the unix socket
        `unix` instead (a hosted customer's UI, see `remote.InstanceAuth`): made 0600, in a
        folder that should be its user's alone."""
        self.app = app
        self.tls = tls
        self.unix = unix
        paced = app.remote is not None

        class Handler(BaseHTTPRequestHandler):
            timeout = 30

            def setup(self) -> None:
                super().setup()
                self.paced: _Paced | None = None
                if paced:
                    self.rfile.close()  # the socket's own reader: its file is released
                    self.paced = _Paced(self.connection)
                    self.rfile = io.BufferedReader(self.paced)

            def handle_one_request(self) -> None:
                if self.paced is not None:  # the line, headers and body, by this time
                    self.paced.end = time.monotonic() + REQUEST_SECONDS
                super().handle_one_request()

            def version_string(self) -> str:  # no Python version in the Server header
                return "opentrader"

            def _serve(self, method: str) -> None:
                raw = (self.headers.get("Content-Length") or "0").strip()
                if not re.fullmatch(r"[0-9]{1,12}", raw):
                    # a body we can't measure: answer, then hang up (it may still be coming)
                    self.close_connection = True
                    self._send(Response(400, _page("Bad request", "<p>Bad Content-Length.</p>")))
                    return
                length = int(raw)
                body = self.rfile.read(min(length, MAX_FORM + 1)) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                # a unix socket's peer has no address
                peer = self.client_address[0] if isinstance(self.client_address, tuple) else ""
                try:
                    resp = app.handle(method, self.path, headers, body, peer)
                except Exception as exc:  # show it, don't drop the connection
                    if paced:  # a remote browser gets no internals; the server's log does
                        ref = secrets.token_hex(4)
                        print(f"error {ref}: {type(exc).__name__}: {exc}", file=sys.stderr)
                        text = f"<p>Something went wrong (error {ref}).</p>"
                    else:
                        text = f"<p>{escape(type(exc).__name__)}: {escape(str(exc))}</p>"
                    resp = Response(500, _page("Error", text))
                self._send(resp)

            def _send(self, resp: Response) -> None:
                data = resp.body.encode()
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                # same-origin, not no-referrer: with no-referrer the browser sends "Origin: null"
                self.send_header("Referrer-Policy", "same-origin")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; "
                    "connect-src 'self'; form-action 'self'; base-uri 'none'",
                )
                for name, value in resp.headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802 (http.server's naming)
                self._serve("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._serve("POST")

            def log_message(self, format: str, *args: Any) -> None:
                pass  # the URL carries the login key; keep it out of the terminal

        if unix is not None:
            if not hasattr(socket, "AF_UNIX"):
                raise OSError("a unix socket needs Linux or macOS (the hosted gateway's setup)")
            path = Path(unix)
            if path.is_socket():
                path.unlink()  # left by a UI that stopped
            # an AF_UNIX server's address is its path; typeshed only knows TCP's (host, port)
            self.httpd: _Server = _UnixServer(
                unix,  # type: ignore[arg-type]
                Handler,
                bind_and_activate=False,
            )
        else:
            server = _Server6 if ":" in host else _Server
            self.httpd = server((host.strip("[]"), port), Handler, bind_and_activate=False)
        self.httpd.tls = tls
        if paced:
            self.httpd.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
            self.httpd.request_queue_size = MAX_CONNECTIONS
        try:
            self.httpd.server_bind()
            if unix is not None:
                os.chmod(unix, 0o600)
            self.httpd.server_activate()
        except BaseException:
            self.httpd.server_close()
            raise
        app.port = self.port

    @property
    def port(self) -> int:
        if self.unix is not None:
            return 0
        return int(self.httpd.server_address[1])

    @property
    def login_url(self) -> str:
        """The link to open: with the key on 127.0.0.1; the sign-in page in remote mode."""
        if self.app.remote is not None:
            return self.app.remote.plan.url(self.port) + "/login"
        return f"http://127.0.0.1:{self.port}/login?key={quote(self.app.key)}"

    def start(self) -> None:
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self.unix is not None:
            Path(self.unix).unlink(missing_ok=True)


# -- html ---------------------------------------------------------------------------------

_LOCKED = (
    "<p>This tab isn't signed in to the opentrader UI, or its key was changed.</p>"
    "<p>To get the link, run <code>opentrader ui</code> in a terminal on this machine. It "
    "prints the link (and opens it in your browser); if the UI is already running, the link "
    "is in that terminal. The link stays the same when the UI restarts, so open tabs keep "
    "working, until a new key is made with <code>opentrader ui --new-key</code>.</p>"
)

# The dark colours, used when the OS asks for dark (unless the theme cookie says light) and
# when the cookie says dark. The server writes the cookie's choice into <html data-theme>,
# so the page is drawn in the right colours from the first paint.
_DARK = """--bg: #1b1b1a; --fg: #ecebe6; --muted: #a3a29b; --faint: #93928b; --line: #32322f;
    --card: #222220; --side: #161615; --hover: #2c2c29; --accent: #8aa8f5;
    --accent-soft: #24304d; --good: #6fcf97; --good-soft: #1d3326; --bad: #f2877c;
    --bad-soft: #3d2220; --warn: #e0a54a; --warn-soft: #3a2e1a; --focus: #8aa8f5;
    --shadow: none; color-scheme: dark;"""

_CSS = (
    """
/* --faint is for small print: at least 4.5:1 on the cards, the page and the sidebar */
:root { --bg: #fbfbf9; --fg: #1c1c1a; --muted: #6e6d68; --faint: #6c6b66; --line: #e6e5df;
  --card: #ffffff; --side: #f4f3ef; --hover: #ebeae4; --accent: #2f5bd3; --accent-soft: #e8eefc;
  --good: #1e7b45; --good-soft: #e6f4ea; --bad: #b42318; --bad-soft: #fdecea;
  --warn: #9a5b00; --warn-soft: #fdf3e1; --focus: #2f5bd3;
  --shadow: 0 1px 2px rgba(20, 20, 18, .05), 0 1px 1px rgba(20, 20, 18, .03);
  color-scheme: light; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { """
    + _DARK
    + """ } }
:root[data-theme="dark"] { """
    + _DARK
    + """ }
* { box-sizing: border-box; }
html, body { height: 100%; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 14.5px/1.55 ui-sans-serif, system-ui, -apple-system, "Segoe UI", Inter, sans-serif;
  -webkit-font-smoothing: antialiased; }
.app { display: grid; grid-template-columns: 236px minmax(0, 1fr) 420px; height: 100vh; }
.app.solo { grid-template-columns: minmax(0, 1fr); }
/* left: navigation and conversations */
.side { background: var(--side); border-right: 1px solid var(--line); padding: 14px 10px;
  display: flex; flex-direction: column; gap: 14px; overflow-y: auto; min-height: 0; }
.brand { display: flex; align-items: baseline; justify-content: space-between; padding: 2px 8px; }
.brand strong { font-size: 16px; letter-spacing: -.01em; }
.pill { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: .04em;
  color: var(--good); background: var(--good-soft); border-radius: 999px; padding: 1px 8px; }
.pill.live { color: var(--bad); background: var(--bad-soft); }
.pill.none { color: var(--muted); background: var(--hover); }
.side nav { display: flex; flex-direction: column; gap: 1px; }
.side nav a, .chats button { display: flex; justify-content: space-between; align-items: center;
  width: 100%; padding: 6px 10px; border-radius: 8px; color: var(--fg); text-decoration: none;
  border: 0; background: none; font: inherit; text-align: left; cursor: pointer; }
.side nav a:hover, .chats button:hover { background: var(--hover); }
.side nav a.here, .chats .here button { background: var(--hover); font-weight: 600; }
.badge { background: var(--accent); color: var(--card); border-radius: 10px; padding: 0 7px;
  font-size: 11.5px; font-weight: 600; line-height: 18px; }
.search { display: flex; gap: 6px; padding: 0 2px; }
.search input { flex: 1; min-width: 0; text-transform: uppercase; }
.search.wide { max-width: 360px; }
.section { font-size: 11.5px; font-weight: 600; color: var(--faint); text-transform: uppercase;
  letter-spacing: .05em; padding: 0 10px; display: flex; justify-content: space-between;
  align-items: center; }
.chats { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 1px; }
.chats form { margin: 0; }
.chats button span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chats .none { padding: 0 10px; }
.status { margin-top: auto; padding: 8px 10px 0; font-size: 12.5px; color: var(--muted);
  border-top: 1px solid var(--line); line-height: 1.8; }
.status .loop { color: var(--muted); text-decoration: none; }
.status .loop:hover { color: var(--fg); }
form.theme { display: flex; align-items: center; gap: 4px; margin-top: 6px; }
form.theme span { margin-right: 4px; }
form.theme button { padding: 1px 8px; font-size: 12px; border-radius: 999px; }
form.theme button.on { background: var(--accent-soft); border-color: var(--accent);
  color: var(--fg); font-weight: 600; }
.card form.theme { margin-top: 8px; font-size: 12.5px; color: var(--muted); }
.status .loop .why { color: var(--warn); }
.console { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 12px 14px; font: 12px/1.5 ui-monospace, Menlo, Consolas, monospace;
  white-space: pre-wrap; overflow-wrap: anywhere; max-height: 70vh; overflow-y: auto; }
/* center: the open page */
.center { overflow-y: auto; padding: 26px 32px 56px; min-width: 0; }
.center .inner { max-width: 1040px; margin: 0 auto; }
h1 { font-size: 24px; letter-spacing: -.015em; margin: 0 0 14px; }
h2 { font-size: 15px; margin: 28px 0 10px; }
a { color: var(--accent); text-decoration-thickness: 1px; text-underline-offset: 2px; }
.bar { display: flex; flex-wrap: wrap; gap: 10px 18px; align-items: center;
  justify-content: space-between; margin-bottom: 16px; color: var(--muted); }
.switch { display: flex; gap: 10px; align-items: center; margin: 0; }
.dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 8px;
  background: currentColor; vertical-align: 1px; }
.lead { margin: 0 0 12px; }
.nowrap { white-space: nowrap; }
.facts { color: var(--muted); font-size: 13px; margin: 12px 0; padding-left: 18px; }
.help { color: var(--muted); font-size: 13px; margin: 12px 0; }
.help li { margin: 4px 0; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 12px; }
.tile { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 14px 16px 12px; box-shadow: var(--shadow); min-width: 0; }
.tile .label { color: var(--muted); font-size: 12.5px; overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; }
.tile .value { font-size: 22px; font-weight: 600; letter-spacing: -.01em;
  font-variant-numeric: tabular-nums; margin: 2px 0; }
.tile .sub { color: var(--muted); font-size: 12.5px; min-height: 18px; }
.spark { display: block; margin-top: 4px; }
.spark.good, .chart.good { color: var(--good); } .spark.bad, .chart.bad { color: var(--bad); }
.chart { display: block; }
.chart.narrow { display: none; }
.chart .line { fill: none; stroke: currentColor; stroke-width: 2; stroke-linejoin: round; }
.chart .area { fill: currentColor; opacity: .08; }
.chart .grid { stroke: var(--line); stroke-width: 1; }
.chart .axis { fill: var(--muted); font-size: 11px; }
.chart .level { stroke: var(--muted); stroke-width: 1; stroke-dasharray: 4 4; }
.chart .level-label { fill: var(--muted); font-size: 11px; paint-order: stroke;
  stroke: var(--card); stroke-width: 4px; stroke-linejoin: round; }
.chart .dot { fill: currentColor; }
.chartbox { padding: 10px 12px 4px; }
.charts { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; margin: 12px 0; }
.charts .chartbox, .cals .card { margin: 0; min-width: 0; }
.charthead { display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  font-weight: 600; font-size: 13.5px; }
.charthead .muted { font-weight: 400; font-size: 12px; }
.cals { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 12px; }
.cals .card { padding: 10px; }
table.cal { table-layout: fixed; }
table.cal caption { text-align: left; font-weight: 600; font-size: 13.5px; padding: 0 2px 6px; }
table.cal caption span { font-weight: 500; margin-left: 6px; }
table.cal th { text-align: center; padding: 2px; font-size: 11px; }
table.cal td { padding: 3px; height: 42px; vertical-align: top; border: 1px solid var(--line);
  font-size: 11px; }
table.cal td.pad { border: none; }
table.cal td .n { display: block; color: var(--muted); }
table.cal td .pnl { display: block; font-weight: 600; font-size: 10.5px; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; }
table.cal td.good { background: var(--good-soft); color: var(--good); }
table.cal td.bad { background: var(--bad-soft); color: var(--bad); }
table.cal td.today .n { color: var(--accent); font-weight: 700; }
.quote { display: flex; align-items: baseline; gap: 12px; margin: -6px 0 12px; }
.quote .stamp { font-size: 12px; }
.ranges { margin: 0 0 8px; font-size: 13.5px; }
.chart .cross { stroke: var(--muted); stroke-width: 1; stroke-dasharray: 3 3; }
.chart .spot { fill: currentColor; stroke: var(--card); stroke-width: 2; }
.chart .tip { fill: var(--fg); font-size: 12px; font-weight: 600; paint-order: stroke;
  stroke: var(--card); stroke-width: 4px; stroke-linejoin: round; }
.quote .big { font-size: 30px; font-weight: 600; letter-spacing: -.02em;
  font-variant-numeric: tabular-nums; }
.askform { margin: 12px 0 0; }
.table { overflow-x: auto; background: var(--card); border: 1px solid var(--line);
  border-radius: 12px; box-shadow: var(--shadow); }
table { width: 100%; border-collapse: collapse; }
tr:last-child td { border-bottom: none; }
th, td { text-align: left; padding: 9px 12px; border-bottom: 1px solid var(--line);
  font-variant-numeric: tabular-nums; vertical-align: middle; }
th { white-space: nowrap; color: var(--muted); font-weight: 500; font-size: 12.5px; }
th.num, td.num { text-align: right; white-space: nowrap; }
td.act { text-align: right; white-space: nowrap; width: 1%; }
td.act a { display: inline-block; font-size: 12.5px; padding: 2px 10px; border-radius: 8px;
  border: 1px solid var(--line); color: var(--fg); text-decoration: none; background: var(--card); }
td.act a:hover { border-color: var(--bad); color: var(--bad); }
td a { white-space: nowrap; }
.tk .sym, .what .sym { text-decoration: none; }
.confirm form { margin-right: 10px; }
td .sym { font-weight: 600; text-decoration: none; color: var(--fg); }
td .sym:hover { color: var(--accent); }
.empty { color: var(--muted); background: var(--card); border: 1px dashed var(--line);
  border-radius: 12px; padding: 18px; text-align: center; }
.hint p:first-child { margin-top: 0; }
.hint pre { font: 12px/1.5 ui-monospace, Menlo, Consolas, monospace; background: var(--hover);
  border-radius: 8px; padding: 8px 10px; overflow-x: auto; }
.tabs { font-size: 13.5px; }
.mcphead { display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: baseline; }
.mcphead code { overflow-wrap: anywhere; }
.mcpacts { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0; }
.card.mcp .table { margin-top: 8px; box-shadow: none; }
.notifydest ul { margin: 8px 0 10px; padding-left: 18px; font-size: 13.5px; }
.notifydest li { margin: 2px 0; overflow-wrap: anywhere; }
form.tierform { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
form.tierform label.check { font-size: 12px; }
.filters { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; margin: 0 0 10px; }
.filters label { display: flex; flex-direction: column; gap: 3px; font-size: 12.5px;
  color: var(--muted); }
.filters label.check { flex-direction: row; padding-bottom: 6px; }
.filters input[type=date], .filters select { width: 11em; max-width: 100%; }
.filters input[name=symbol] { width: 7em; }
.pager { display: flex; gap: 16px; align-items: center; margin: 10px 0; font-size: 13.5px; }
label.check { flex-direction: row; align-items: center; gap: 8px; font-size: 13.5px;
  color: var(--fg); }
label.check.live { color: var(--bad); font-weight: 600; margin: 10px 0; }
label.code { display: flex; flex-direction: column; gap: 3px; margin: 8px 0; font-size: 12.5px;
  color: var(--fg); font-weight: 600; }
label.code input { width: 8em; font-size: 17px; letter-spacing: .15em; font-weight: 400; }
.signin { max-width: 24em; }
.signin label { display: flex; flex-direction: column; gap: 3px; margin: 0 0 12px;
  font-size: 13px; }
.signin input { width: 100%; box-sizing: border-box; }
.riskform .grid { align-items: start; }
.riskform label .muted { font-size: 11.5px; }
.doctor { list-style: none; padding: 12px 16px; font-size: 13.5px; }
.doctor li { margin: 3px 0; overflow-wrap: anywhere; }
.doctor .note-line { color: var(--muted); margin-top: 8px; }
.doctor .tag { display: inline-block; min-width: 42px; font-weight: 600; font-size: 12px; }
form.inline.rename { display: flex; gap: 6px; align-items: center; }
form.rename input { min-width: 0; width: 14em; padding: 2px 8px; }
td button.link { text-align: left; }
.chats .more a { display: block; padding: 4px 10px; font-size: 12.5px; color: var(--muted); }
.windows .chosen { color: var(--fg); border-bottom: 2px solid var(--accent); }
.dot.warn { color: var(--warn); }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 14px 16px; margin: 10px 0; box-shadow: var(--shadow); }
.card .order { font-weight: 600; } .muted { color: var(--muted); font-size: 13px; }
.confirm { border-color: var(--bad); }
a.btn { display: inline-block; font-size: 12.5px; padding: 1px 9px; border-radius: 8px;
  border: 1px solid var(--line); color: var(--fg); text-decoration: none; background: var(--card);
  white-space: nowrap; }
a.btn:hover { border-color: var(--accent); color: var(--accent); }
.review { border-color: var(--accent); max-width: 680px; }
.review.confirm { border-color: var(--bad); }
.review .tk { margin: 10px 0; }
.review .acts, .review .acts form { display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
  margin: 10px 0 0; }
.review .acts form { margin: 0; }
.checks summary { cursor: pointer; color: var(--muted); font-size: 13px; }
.checks ul { list-style: none; padding-left: 4px; margin: 6px 0; font-size: 13px; }
.replace ul { margin: 4px 0 6px; padding-left: 20px; }
.tradeform .wide { grid-column: 1 / -1; }
.tradeform .muted, .exitform .muted, .optform .muted { margin: 10px 0; }
.exitform p, .optform p { margin: 0 0 10px; }
.exits { margin: 8px 0; display: flex; gap: 8px; }
.chain h3 { font-size: 13.5px; margin: 16px 0 6px; }
.flash { background: var(--accent-soft); border-radius: 10px; padding: 9px 14px; margin: 0 0 16px; }
.halted { background: var(--bad-soft); color: var(--bad); border: 1px solid var(--bad);
  border-radius: 10px; padding: 9px 14px; margin: 0 0 16px; }
.halted a { color: inherit; font-weight: 600; }
.good { color: var(--good); } .bad { color: var(--bad); } .warn { color: var(--warn); }
.started { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; }
.started form { margin: 0 0 0 auto; }
ol.steps { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; }
.step p { margin: 0 0 6px; } .step.done { opacity: .75; }

.pack h2 { margin-top: 0; } .sha { overflow-wrap: anywhere; }

.meter { height: 8px; border-radius: 4px; background: var(--line); overflow: hidden;
  margin: 8px 0; }
.meter span { display: block; height: 100%; background: var(--accent); }
.meter span.good { background: var(--good); } .meter span.bad { background: var(--bad); }
.challenge h2 { margin-top: 0; }
button { font: inherit; font-size: 13.5px; padding: 6px 14px; border-radius: 8px;
  border: 1px solid var(--line); background: var(--card); color: var(--fg); cursor: pointer; }
button:hover { border-color: var(--faint); }
button:disabled { opacity: .5; cursor: default; }
button.primary { background: var(--accent); border-color: var(--accent); color: var(--card);
  font-weight: 500; }
button.danger { color: var(--bad); border-color: var(--bad); background: var(--card); }
button.small { padding: 2px 10px; font-size: 12.5px; }
button.link { border: 0; background: none; padding: 0; color: var(--accent); }
form.inline { display: inline; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px;
  align-items: end; }
label { display: flex; flex-direction: column; font-size: 12.5px; color: var(--muted); gap: 3px; }
input, select, textarea { font: inherit; padding: 6px 10px; border-radius: 8px;
  border: 1px solid var(--line); background: var(--card); color: var(--fg); }
input:focus, select:focus, textarea:focus { outline: 2px solid var(--focus);
  outline-offset: 1px; border-color: var(--accent); }
a:focus-visible, button:focus-visible, summary:focus-visible {
  outline: 2px solid var(--focus); outline-offset: 2px; border-radius: 4px; }
code { font: 12.5px ui-monospace, Menlo, Consolas, monospace; background: var(--hover);
  border-radius: 4px; padding: 1px 4px; }
/* right: the chat */
.chat { background: var(--card); border-left: 1px solid var(--line); display: flex;
  flex-direction: column; min-height: 0; min-width: 0; }
.chat-head { display: flex; align-items: center; gap: 10px; padding: 12px 16px;
  border-bottom: 1px solid var(--line); }
.chat-head strong { white-space: nowrap; }
.settings { flex: 1; min-width: 0; position: relative; }
.settings summary { list-style: none; cursor: pointer; color: var(--muted); font-size: 13px;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.settings summary::-webkit-details-marker { display: none; }
.settings summary::after { content: " ▾"; }
.settings .menu { position: absolute; z-index: 5; left: 0; right: -60px; top: 26px;
  background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 12px;
  display: flex; flex-direction: column; gap: 12px; box-shadow: 0 8px 24px rgba(0, 0, 0, .12); }
.settings form { display: flex; flex-direction: column; gap: 10px; margin: 0; }
.settings .rename-open { border-top: 1px solid var(--line); padding-top: 12px; }
.settings .rename-open a { font-size: 12.5px; }
.log { flex: 1; overflow-y: auto; padding: 18px 16px; display: flex; flex-direction: column;
  gap: 12px; }
.hello { color: var(--muted); margin: auto 0; text-align: center; padding: 0 12px; }
.hello strong { display: block; color: var(--fg); font-size: 16px; margin-bottom: 4px; }
.msg { overflow-wrap: anywhere; }
.msg.you { align-self: flex-end; background: var(--hover); padding: 8px 13px;
  border-radius: 16px 16px 4px 16px; max-width: 88%; white-space: pre-wrap; }
.msg.agent p { margin: 0 0 8px; } .msg.agent p:last-child { margin-bottom: 0; }
.msg.agent ul, .msg.agent ol { margin: 4px 0 8px; padding-left: 20px; }
.msg.agent h3, .msg.agent h4, .msg.agent h5, .msg.agent h6 { font-size: 14.5px;
  margin: 10px 0 4px; }
.msg.agent pre { background: var(--hover); border-radius: 8px; padding: 8px 10px;
  overflow-x: auto; font-size: 12.5px; }
.msg.agent pre code { background: none; padding: 0; }
.msg.agent .table { box-shadow: none; margin: 6px 0; }
.msg.agent th, .msg.agent td { padding: 5px 8px; font-size: 13px; }
.msg.agent hr { border: 0; border-top: 1px solid var(--line); }
.tools { color: var(--muted); font-size: 12.5px; }
.tools summary { cursor: pointer; width: fit-content; }
.tools div { font: 11.5px/1.45 ui-monospace, Menlo, Consolas, monospace; margin: 4px 0 0 14px;
  overflow-wrap: anywhere; }
.consult[open] { background: var(--bg); border: 1px solid var(--line); border-radius: 10px;
  padding: 6px 10px; }
.consult p { margin: 6px 0 0; overflow-wrap: anywhere; }
.consult .answer { font: inherit; color: var(--fg); margin: 6px 0 0; font-size: 13px; }
.consult .answer p { margin: 0 0 6px; }
.consult .facts { font-size: 11.5px; }
.desk-name { color: var(--muted); font-weight: 400; }
.note { color: var(--muted); font-size: 12.5px; white-space: pre-wrap; overflow-wrap: anywhere; }
.note.bad { color: var(--bad); }
.typing { display: flex; gap: 4px; padding: 4px 2px; }
.typing span { width: 6px; height: 6px; border-radius: 50%; background: var(--faint);
  animation: blink 1.2s infinite ease-in-out; }
.typing span:nth-child(2) { animation-delay: .15s; }
.typing span:nth-child(3) { animation-delay: .3s; }
@keyframes blink { 0%, 80%, 100% { opacity: .25; } 40% { opacity: 1; } }
.live { color: var(--bad); font-weight: 600; font-size: 13px; margin: 4px 0; display: block; }
label.live input { margin-right: 6px; }
.tk { background: var(--bg); border: 1px solid var(--line); border-radius: 12px;
  padding: 12px 14px; }
.tk .head { display: flex; justify-content: space-between; gap: 8px; color: var(--muted);
  font-size: 12px; }
.tk .what { font-size: 17px; font-weight: 600; margin: 4px 0 8px; }
.side-buy { color: var(--good); } .side-sell { color: var(--bad); }
.tk dl { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px 10px;
  margin: 0 0 8px; }
.tk dt { color: var(--muted); font-size: 11.5px; }
.tk dd { margin: 0; font-weight: 600; font-variant-numeric: tabular-nums; }
.tk .why { font-size: 13px; margin: 0 0 10px; }
.tk .reviewer { font-size: 13px; margin: 0 0 10px; padding: 6px 8px; border-radius: 8px; }
.tk .reviewer.good { background: var(--good-soft); }
.tk .reviewer.warn { background: var(--warn-soft); }
.tk .reviewer.bad { background: var(--bad-soft); }
.tk .done { font-weight: 600; font-size: 13px; }
.tk form { display: flex; gap: 8px; margin: 0; }
.tk pre { white-space: pre-wrap; overflow-wrap: anywhere; margin: 0 0 10px;
  font: 12.5px/1.45 ui-monospace, Menlo, Consolas, monospace; }
.tk.inboxcard, .card.notify { background: var(--card); box-shadow: var(--shadow); margin: 10px 0;
  padding: 14px 16px; max-width: 620px; }
.tk .from { margin: 0 0 10px; }
.tk .acts { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.tk .acts form.inline { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.nokey { color: var(--warn); }
.nokey-note { color: var(--warn); font-size: 12.5px; margin: 0; }
.side nav a.chat-tab, .chat-close, .sheet-list { display: none; }
.compose { padding: 10px 12px 12px; }
.compose .box { display: flex; gap: 8px; align-items: flex-end; border: 1px solid var(--line);
  border-radius: 14px; padding: 6px 6px 6px 12px; background: var(--bg); }
.compose .box:focus-within { border-color: var(--focus); box-shadow: 0 0 0 1px var(--focus); }
.compose textarea { flex: 1; resize: none; min-height: 40px; max-height: 200px; border: 0;
  background: none; padding: 6px 0; outline: none; }
.compose .hint { color: var(--faint); font-size: 11.5px; margin: 5px 4px 0; }
.compose .said { color: var(--bad); font-size: 12.5px; margin: 0 4px 6px; }
@media (max-width: 1250px) { .app { grid-template-columns: 200px minmax(0, 1fr) 360px; } }
/* a narrow screen: the sidebar becomes a bar on top, and the chat a full-screen sheet that
   the Chat tab opens (#chat) and Close shuts, with the saved chats in a list at its top */
@media (max-width: 900px) {
  .app { display: block; height: auto; }
  .side { flex-direction: row; flex-wrap: wrap; align-items: center; gap: 8px;
    border-right: none; border-bottom: 1px solid var(--line); padding: 10px 8px; }
  .side nav { flex-direction: row; flex-wrap: wrap; }
  .side nav a { width: auto; gap: 6px; }
  .section, .side .chats, .status { display: none; }
  .center { overflow: visible; padding: 18px 16px; }
  .side nav a.chat-tab { display: flex; background: var(--accent); color: var(--card);
    font-weight: 600; }
  .chat { display: none; position: fixed; inset: 0; z-index: 30; border-left: none;
    height: 100%; height: 100dvh; }
  .chat:target { display: flex; }
  .chat-close { display: inline-block; margin-left: auto; font-size: 13px; }
  .sheet-list { display: block; border-bottom: 1px solid var(--line); padding: 6px 12px; }
  .sheet-list summary { cursor: pointer; color: var(--muted); font-size: 13px; }
  .sheet-list .chats { max-height: 40vh; overflow-y: auto; padding: 6px 0; }
  .sheet-list .chats button { display: flex; width: 100%; padding: 8px 10px; border: 0;
    border-radius: 8px; background: none; color: var(--fg); text-align: left; }
  .sheet-list .chats .here button { background: var(--hover); font-weight: 600; }
  .chat-head .settings .menu { right: 0; } }
/* a phone: each table row becomes a card, every column on its own line beside its name, so
   nothing (Close, Cancel, P&L) sits off-screen to the right */
@media (max-width: 640px) {
  .table.stack { overflow: visible; background: none; border: 0; box-shadow: none; }
  .table.stack table, .table.stack tbody, .table.stack tr { display: block; width: 100%; }
  .table.stack thead { display: none; }
  .table.stack tr { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
    box-shadow: var(--shadow); margin: 0 0 10px; padding: 6px 0; }
  .table.stack td, .table.stack td.num, .table.stack td.act { display: flex; width: auto;
    justify-content: space-between; align-items: baseline; gap: 14px; text-align: right;
    border: 0; padding: 4px 14px; white-space: normal; overflow-wrap: anywhere; }
  .table.stack td::before { content: attr(data-label); flex: none; color: var(--muted);
    font-size: 12.5px; text-align: left; }
  .table.stack td[data-label=""] { justify-content: flex-end; }
  .table.stack td[data-label=""]::before { content: none; }
  .table.stack td:empty { display: none; }
  .chart.wide { display: none; } .chart.narrow { display: block; }
  .tk dl { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
"""
)

_NAV = [
    ("/", "Desk"),
    ("/inbox", "Inbox"),
    ("/signals", "Signals"),
    ("/activity", "Activity"),
    ("/journal", "Journal"),
    ("/report", "Results"),
    ("/backtest", "Backtest"),
    ("/settings", "Settings"),
]
_SETTINGS = [
    ("/settings/doctor", "Doctor"),
    ("/settings/rules", "Standing rules"),
    ("/settings/automation", "Signal sources and jobs"),
    ("/settings/notify", "Notifications"),
    ("/settings/risk", "Risk limits"),
    ("/settings/usage", "Model usage"),
    ("/settings/mcp", "MCP servers"),
    ("/settings/library", "Playbooks, skills and packs"),
    ("/settings/connectors", "Connectors"),
]

# Our one script: send chat messages and answers in the background, poll the chat while the
# agent works, and refresh the open page now and then. Every page works without it. A
# message the UI refuses (the chat is busy, or used its budget) goes back in the box, with
# the reason under it. The chat poll also carries the kill switch, so a halt set from the
# CLI or Telegram shows on any open page. A note after an action (?msg=) is dropped from the
# address, so a reload or a refresh doesn't show it again; buttons that post a form are
# disabled after the first click; and nothing polls while the tab is hidden. Every page also
# asks the inbox for its count, for the tab's title ("(2) Desk") and the sidebar's badge;
# with notifications turned on (a button on the Inbox and Settings pages) each new ticket
# shows one browser notification, once: the ids already seen are kept in localStorage, and
# the inbox is still asked, slower, while the tab is hidden. A symbol's page asks for its
# price every 15 seconds while it shows, charts that carry their points show the value under
# the pointer, and a 401 from any poll (the key was changed) says how to get the new link.
_SCRIPT = r"""(() => {
  const log = document.getElementById("log");
  const form = document.getElementById("compose");
  const center = document.querySelector(".center");
  const headers = {"X-Opentrader": "fetch"};
  // on your own server, every post carries the session's CSRF token
  const csrfTag = document.querySelector('meta[name="csrf"]');
  const csrf = csrfTag ? csrfTag.content : "";
  let version = log ? log.dataset.v : null;
  let busy = log ? log.dataset.busy === "1" : false;
  let timer = null;
  let refreshed = Date.now();
  const open = new Set();

  // the note is on the page now; keep it out of the address, history and later refreshes
  const url = new URL(location.href);
  if (url.searchParams.has("msg")) {
    url.searchParams.delete("msg");
    url.searchParams.delete("placed");
    history.replaceState(null, "", url.pathname + url.search + url.hash);
  }

  const said = document.getElementById("said");
  const say = (text) => { if (said) { said.textContent = text || ""; said.hidden = !text; } };
  const nearBottom = () => log.scrollHeight - log.scrollTop - log.clientHeight < 120;
  const toBottom = () => { log.scrollTop = log.scrollHeight; };

  function buttons(stopping) {
    if (!form) return;
    form.querySelector(".send").hidden = busy;
    const stop = form.querySelector(".stop");
    stop.hidden = !busy;
    stop.disabled = !!stopping;
    stop.textContent = stopping ? "Stopping" : "Stop";
  }

  // a form on the page the user changed and hasn't sent (a ticked Real money box, a typed
  // price): a refresh would put it back as it was
  function edited(root) {
    for (const el of root.querySelectorAll("input, textarea, select")) {
      if (el.type === "checkbox" || el.type === "radio") {
        if (el.checked !== el.defaultChecked) return true;
      } else if (el.tagName === "SELECT") {
        // with no option marked selected, the first one shows
        const opts = [...el.options], marked = opts.some((o) => o.defaultSelected);
        if (opts.some((o, i) => o.selected !== (marked ? o.defaultSelected : i === 0))) {
          return true;
        }
      } else if (el.type !== "hidden" && el.value !== el.defaultValue) return true;
    }
    return false;
  }

  async function refreshCenter() {
    refreshed = Date.now();
    if (!center || center.contains(document.activeElement) || edited(center)) return;
    try {
      const r = await fetch(location.pathname + location.search, {headers});
      if (!r.ok) return;
      const doc = new DOMParser().parseFromString(await r.text(), "text/html");
      const fresh = doc.querySelector(".center");
      if (fresh) {
        const note = fresh.querySelector(".flash");
        if (note) note.remove();
        center.innerHTML = fresh.innerHTML;
      }
      for (const part of [".side nav", ".side .chats", ".sheet-chats", ".side .status", ".brand"]) {
        const fresh = doc.querySelector(part), here = document.querySelector(part);
        if (fresh && here) here.innerHTML = fresh.innerHTML;
      }
      notifyButtons();
    } catch (e) {}
  }

  function halted(on) {
    const inner = center && center.querySelector(".inner");
    const banner = inner && inner.querySelector(".halted");
    if (on && inner && !banner) {
      const div = document.createElement("div");
      div.className = "halted";
      div.setAttribute("role", "alert");
      div.innerHTML = '<strong>Trading is halted.</strong> Every new order is blocked until ' +
        'you resume trading on the <a href="/">Desk</a>.';
      const title = inner.querySelector("h1");
      inner.insertBefore(div, title ? title.nextSibling : inner.firstChild);
    } else if (!on && banner) banner.remove();
  }

  // the UI answered 401: the key changed (opentrader ui --new-key), or on a server the
  // session ended. Say how to get back in.
  let isLocked = false;
  function locked() {
    isLocked = true;
    const inner = center && center.querySelector(".inner");
    if (!inner || inner.querySelector(".locked")) return;
    const div = document.createElement("div");
    div.className = "halted locked";
    div.setAttribute("role", "alert");
    div.innerHTML = csrf
      ? '<strong>You were signed out.</strong> <a href="/login">Sign in again</a>.'
      : "<strong>This tab is locked.</strong> The UI's key changed. Run " +
        "<code>opentrader ui</code> in a terminal on this machine to get the new link.";
    inner.insertBefore(div, inner.firstChild);
  }

  function model(name, nokey) {
    const label = document.querySelector(".settings summary .model");
    if (name && label) label.textContent = name;
    const flag = document.querySelector(".settings summary .nokey");
    if (flag) flag.hidden = !nokey;
  }

  async function poll() {
    clearTimeout(timer);
    timer = null;
    if (document.hidden) return;  // picked up again when the tab shows
    try {
      const r = await fetch("/chat/log", {headers});
      if (r.status === 401) { locked(); return; }
      if (r.ok) {
        const s = await r.json();
        halted(!!s.halted);
        if (String(s.v) !== version) {
          log.querySelectorAll("details[data-k]").forEach((d) => {
            if (d.open) open.add(d.dataset.k); else open.delete(d.dataset.k);
          });
          const follow = nearBottom();
          log.innerHTML = s.html;
          log.querySelectorAll("details[data-k]").forEach((d) => {
            if (open.has(d.dataset.k)) d.open = true;
          });
          version = String(s.v);
          if (follow) toBottom();
          model(s.model, s.nokey);
        }
        const settled = busy && !s.busy;
        busy = s.busy;
        buttons(s.stopping);
        if (settled) setTimeout(refreshCenter, 300);  // after the chat is saved
      }
    } catch (e) {}
    clearTimeout(timer);
    if (!document.hidden) timer = setTimeout(poll, busy ? 800 : 5000);
  }

  // Resolves to what the UI said back: "" when it took the message, else why not.
  async function post(action, data) {
    let msg = "";
    try {
      const body = new URLSearchParams(data);
      if (csrf) body.set("_csrf", csrf);
      const r = await fetch(action, {method: "POST", headers, body});
      const json = (r.headers.get("Content-Type") || "").startsWith("application/json");
      if (json) msg = (await r.json()).msg || "";
      else if (!r.ok) msg = `The UI refused that (${r.status}). Reload the page.`;
    } catch (e) {
      msg = "Couldn't reach the UI. Is opentrader ui still running?";
    }
    if (log) poll();
    return msg;
  }

  function refused(text, msg) {
    if (!box.value) { box.value = text; grow(); }  // unless they already typed again
    say(msg);
  }

  const box = form ? form.querySelector("textarea") : null;
  const grow = () => { box.style.height = "auto"; box.style.height = box.scrollHeight + "px"; };

  if (log && form) {
    toBottom();
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const text = box.value.trim();
      if (!text || busy) return;
      box.value = "";
      grow();
      say("");
      busy = true;
      buttons(false);
      post("/chat/send", {text}).then((msg) => {
        if (msg) refused(text, msg);
        toBottom();
      });
    });
    form.querySelector(".stop").addEventListener("click", (e) => {
      e.preventDefault();
      buttons(true);
      post("/chat/stop", {});
    });
    box.addEventListener("input", grow);
    box.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        form.requestSubmit();
      }
    });
    log.addEventListener("submit", (e) => {
      const f = e.target;
      if (!f.matches("form.answer")) return;
      e.preventDefault();
      const data = new FormData(f);
      if (e.submitter && e.submitter.name) data.set(e.submitter.name, e.submitter.value);
      f.querySelectorAll("button").forEach((b) => { b.disabled = true; });
      post("/chat/answer", data).then((msg) => {
        if (msg && msg !== "Approved." && msg !== "Declined.") {
          say(msg);  // such as: tick Real money first
          f.querySelectorAll("button").forEach((b) => { b.disabled = false; });
        } else say("");
        refreshCenter();
      });
    });
    document.addEventListener("submit", (e) => {
      const f = e.target;
      if (!f.matches("form.askform")) return;
      e.preventDefault();
      if (busy) return;
      busy = true;
      buttons(false);
      post("/chat/send", new FormData(f)).then((msg) => {
        say(msg);
        toBottom();
      });
    });
    buttons(log.dataset.stopping === "1");
    poll();
  }

  // Every other form that posts loads a new page: one click is enough. Its buttons are
  // disabled once the browser has read the form (so the clicked button's value still goes),
  // and a second submit before the page changes is dropped.
  document.addEventListener("submit", (e) => {
    const f = e.target;
    if (e.defaultPrevented || (f.method || "").toLowerCase() !== "post") return;
    if (f.dataset.sent) { e.preventDefault(); return; }
    f.dataset.sent = "1";
    setTimeout(() => f.querySelectorAll("button").forEach((b) => { b.disabled = true; }), 0);
  });
  // a page shown again from the back/forward cache gets its buttons back
  window.addEventListener("pageshow", (e) => {
    if (!e.persisted) return;
    document.querySelectorAll("form[data-sent]").forEach((f) => {
      delete f.dataset.sent;
      f.querySelectorAll("button").forEach((b) => { b.disabled = false; });
    });
  });

  // -- the inbox: a count in the title, and notifications for new tickets --------------
  const ON = "opentrader.notify", SEEN = "opentrader.notified";
  const saved = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} },
  };
  const supported = "Notification" in window;
  const notifying = () =>
    supported && Notification.permission === "granted" && saved.get(ON) === "1";
  const title = document.title.replace(/^\(\d+\) /, "");
  let inboxTimer = null;
  let quiet = false;  // just turned on: what's waiting now was seen already

  function count(n) {
    document.title = (n ? `(${n}) ` : "") + title;
    const link = document.querySelector('.side nav a[href="/inbox"]');
    if (!link) return;
    let badge = link.querySelector(".badge");
    if (!n) { if (badge) badge.remove(); return; }
    if (!badge) {
      badge = document.createElement("span");
      badge.className = "badge";
      link.appendChild(badge);
    }
    const label = `${n} ticket${n === 1 ? "" : "s"} waiting`;
    badge.textContent = String(n);
    badge.setAttribute("aria-label", label);
    badge.title = label;
  }

  function seen() {
    try { return JSON.parse(saved.get(SEEN) || "[]"); } catch (e) { return []; }
  }

  function arrived(tickets) {
    const before = new Set(seen());
    const fresh = tickets.filter((t) => !before.has(t.id));
    if (!fresh.length) return;
    saved.set(SEEN, JSON.stringify([...before, ...fresh.map((t) => t.id)].slice(-300)));
    if (quiet || !notifying()) return;
    for (const t of fresh.slice(0, 3)) {
      try {
        const n = new Notification("New ticket in the opentrader inbox", {body: t.what, tag: t.id});
        n.onclick = () => { window.focus(); location.href = "/inbox"; n.close(); };
      } catch (e) {}
    }
  }

  async function inboxPoll() {
    clearTimeout(inboxTimer);
    inboxTimer = null;
    if (document.hidden && !notifying()) return;  // picked up again when the tab shows
    try {
      const r = await fetch("/inbox/poll", {headers});
      if (r.status === 401) { locked(); return; }
      if (r.ok) {
        const s = await r.json();
        count(s.n);
        arrived(s.tickets || []);
        quiet = false;
      }
    } catch (e) {}
    clearTimeout(inboxTimer);
    inboxTimer = setTimeout(inboxPoll, document.hidden ? 60000 : 15000);
  }

  function notifyButtons() {
    document.querySelectorAll("[data-notify-off]").forEach((s) => { s.hidden = supported; });
    document.querySelectorAll("[data-notify]").forEach((b) => {
      b.hidden = !supported;
      if (!supported) return;
      const blocked = Notification.permission === "denied";
      b.disabled = blocked;
      b.textContent = notifying() ? "Turn ticket notifications off"
        : blocked ? "Notifications are blocked for this site in the browser's settings"
        : "Notify me of new tickets";
    });
  }

  document.addEventListener("click", async (e) => {
    const b = e.target.closest ? e.target.closest("[data-notify]") : null;
    if (!b || !supported) return;
    if (notifying()) {
      saved.set(ON, "0");
    } else {
      let answer = Notification.permission;
      if (answer === "default") {
        try { answer = await Notification.requestPermission(); } catch (err) {}
      }
      if (answer === "granted") {
        saved.set(ON, "1");
        quiet = true;
        inboxPoll();
      }
    }
    notifyButtons();
  });

  if (document.querySelector(".side")) {
    notifyButtons();
    inboxPoll();
  }

  // -- a symbol's price, polled while the tab shows -------------------------------------
  let quoteTimer = null;
  async function quotePoll() {
    clearTimeout(quoteTimer);
    quoteTimer = null;
    const box = document.querySelector(".quote[data-quote]");
    if (!box || document.hidden || isLocked) return;  // picked up again when the tab shows
    try {
      const r = await fetch("/symbol/poll?s=" + encodeURIComponent(box.dataset.quote), {headers});
      if (r.status === 401) { locked(); return; }
      if (r.ok) {
        const s = await r.json();
        if (s.html) box.innerHTML = s.html;
      }
    } catch (e) {}
    clearTimeout(quoteTimer);
    if (!document.hidden) quoteTimer = setTimeout(quotePoll, 15000);
  }
  if (document.querySelector(".quote[data-quote]")) quoteTimer = setTimeout(quotePoll, 15000);

  // -- hover values on charts that carry their points (data-points) ---------------------
  const pointsOf = new WeakMap();
  let hovered = null;
  function unhover() {
    if (!hovered) return;
    const g = hovered.querySelector(".hover");
    if (g) g.setAttribute("visibility", "hidden");
    hovered = null;
  }
  document.addEventListener("pointermove", (e) => {
    const svg = e.target.closest ? e.target.closest("svg.chart[data-points]") : null;
    if (svg !== hovered) unhover();
    if (!svg) return;
    let pts = pointsOf.get(svg);
    if (!pts) {
      try { pts = JSON.parse(svg.dataset.points); } catch (err) { return; }
      pointsOf.set(svg, pts);
    }
    const g = svg.querySelector(".hover");
    const box = svg.getBoundingClientRect();
    const vb = svg.viewBox.baseVal;
    if (!g || !pts.length || !box.width) return;
    const x = vb.x + (e.clientX - box.left) * vb.width / box.width;
    let best = pts[0];
    for (const p of pts) if (Math.abs(p[0] - x) < Math.abs(best[0] - x)) best = p;
    const [px, py, label, value] = best;
    const line = g.querySelector(".cross"), spot = g.querySelector(".spot");
    const tip = g.querySelector(".tip");
    line.setAttribute("x1", px); line.setAttribute("x2", px);
    spot.setAttribute("cx", px); spot.setAttribute("cy", py);
    tip.textContent = `${label}  ${value}`;
    const right = px > vb.width / 2;
    tip.setAttribute("x", right ? px - 8 : px + 8);
    tip.setAttribute("text-anchor", right ? "end" : "start");
    g.setAttribute("visibility", "visible");
    hovered = svg;
  });
  document.addEventListener("pointerleave", unhover);

  // a page still waiting on something (an MCP server connecting) looks again soon
  function soon() {
    if (center && center.querySelector("[data-soon]")) {
      setTimeout(() => { if (!document.hidden) refreshCenter().then(soon); }, 3000);
    }
  }
  soon();

  const live = center && center.dataset.live === "1";
  if (live) setInterval(() => { if (!document.hidden) refreshCenter(); }, 30000);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden || isLocked) return;
    if (log && !timer) poll();
    if (!inboxTimer && document.querySelector(".side")) inboxPoll();
    if (live && Date.now() - refreshed > 30000) refreshCenter();
    if (!quoteTimer) quotePoll();
  });
})();
"""


def _page(
    title: str,
    body: str,
    *,
    side: str = "",
    chat: str = "",
    live: bool = False,
    waiting: int = 0,
) -> str:
    """A whole page. `waiting` tickets in the inbox show in the tab's title, "(2) Desk ·
    opentrader", which the script keeps current."""
    solo = "" if side else " solo"
    script = '<script src="/app.js"></script>' if chat or side else ""
    badge = f"({waiting}) " if waiting else ""
    return (
        _HTML_OPEN + '<head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{badge}{escape(title)} · opentrader</title><style>{_CSS}</style></head>"
        f'<body><div class="app{solo}">{side}'
        f'<main class="center" data-live="{int(live)}"><div class="inner">'
        f"<h1>{escape(title)}</h1>{body}</div></main>{chat}</div>{script}</body></html>"
    )


_HTML_OPEN = '<!doctype html><html lang="en">'
_NO_SIGNALS = (
    '<div class="empty">No signals yet. Signals are trade calls from your sources (set up on '
    '<a href="/activity">Activity</a>) or from the form above. Orders from a symbol\'s order '
    'ticket aren\'t signals: they wait in the <a href="/inbox">Inbox</a>, then show in the '
    '<a href="/journal">Journal</a>.</div>'
)
_ORDERS_ELSEWHERE = (
    "Orders from a symbol's order ticket don't go through the loop: find them in the "
    '<a href="/inbox">Inbox</a> and the <a href="/journal">Journal</a>.'
)
_NO_CHATS = '<li class="muted none">None yet</li>'
_SHEET = "#chat"  # on a phone, a chat form's redirect comes back to the open chat sheet
_HALTED = (
    '<div class="halted" role="alert"><strong>Trading is halted.</strong> Every new order is '
    'blocked until you resume trading on the <a href="/">Desk</a>.</div>'
)


def _side(
    here: str,
    waiting: int,
    halted: bool,
    chats: Sequence[ChatSummary] = (),
    chat: WebChat | None = None,
    back: str = "/",
    loop: RunnerState | None = None,
    mode: str | None = None,
    older: int = 0,
    theme: str = "",
) -> str:
    links = []
    settings = here == "/risk" or here.startswith("/settings")
    for href, name in _NAV:
        badge = ""
        if href == "/inbox" and waiting:
            label = f"{_count(waiting, 'ticket')} waiting"
            badge = f'<span class="badge" aria-label="{label}" title="{label}">{waiting}</span>'
        chosen = (
            href == here
            or (href == "/settings" and settings)
            or (href == "/report" and here.startswith("/report/"))
        )
        cls = ' class="here" aria-current="page"' if chosen else ""
        links.append(f'<a href="{href}"{cls}><span>{name}</span>{badge}</a>')
    if chat is not None:  # on a phone the chat is a sheet over the page; this opens it
        links.append('<a href="#chat" class="chat-tab"><span>Chat</span></a>')
    status = (
        '<span class="bad">● Trading halted</span>'
        if halted
        else '<span class="good">●</span> Trading allowed'
    )
    if loop is not None:
        status += "<br>" + _loop_status(loop)
    search = (
        '<form method="get" action="/symbol" class="search" role="search"><input name="s" '
        'placeholder="Symbol" maxlength="10" aria-label="Symbol to open" '
        'autocomplete="off"><button class="small" aria-label="Open symbol">Go</button></form>'
    )
    convo = ""
    if chat is not None:
        convo = (
            '<div class="section"><span>Chats</span><form method="post" action="/chat/new">'
            f'{_back_field(back)}<button class="small">New</button></form></div>'
            f'<ul class="chats">{_chat_items(chats, chat, back)}'
            f"{_more_chats(older, len(chats))}</ul>"
        )
    pill = (
        f'<span class="pill {"live" if mode == "live" else ""}">{escape(mode)}</span>'
        if mode
        else '<span class="pill none" title="The broker could not be opened">no broker</span>'
    )
    return (
        f'<aside class="side"><div class="brand"><strong>opentrader</strong>{pill}</div>'
        f'{search}<nav>{"".join(links)}</nav>{convo}<div class="status">{status}'
        f"{_theme_switch(theme, back)}</div></aside>"
    )


def _theme_switch(theme: str, back: str) -> str:
    """Auto (follow the OS), Light and Dark: a form, so it works without the script."""
    chosen = theme if theme in THEMES else "auto"
    buttons = "".join(
        f'<button name="theme" value="{t}" aria-pressed="{str(t == chosen).lower()}"'
        f"{' class=on' if t == chosen else ''}>{t.capitalize()}</button>"
        for t in THEMES
    )
    return (
        f'<form method="post" action="/theme" class="theme" aria-label="Colour theme">'
        f"{_back_field(back)}<span>Theme</span>{buttons}</form>"
    )


def _loop_status(loop: RunnerState) -> str:
    """The signal loop in the sidebar: running (and whether its last pass worked), off or
    stopped."""
    summary = loop.summary
    if summary == "running":
        failed = loop.last_failure
        if failed:
            return (
                f'<a href="/activity" class="loop" title="{escape(shorten(failed, 300))}">'
                '<span class="warn">●</span> Signal loop running, last pass failed: '
                f'<span class="why">{escape(shorten(failed, 60))}</span></a>'
            )
        return (
            '<a href="/activity" class="loop" title="running">'
            '<span class="good">●</span> Signal loop running</a>'
        )
    word = "off" if summary == "off" else "stopped"
    return (
        f'<a href="/activity" class="loop" title="{escape(summary)}">'
        f'<span class="bad">●</span> Signal loop {word}</a>'
    )


def _back_field(back: str) -> str:
    return f'<input type="hidden" name="back" value="{escape(back)}">'


def _more_chats(older: int, shown: int = 1) -> str:
    """The link under the chat list: to the older chats when there are more than fit, else
    to the page where chats are renamed and deleted (none while there are no chats)."""
    if not shown:
        return ""
    if older:
        return f'<li class="more"><a href="/chats#older">Older chats ({older})</a></li>'
    return '<li class="more"><a href="/chats">Rename or delete chats</a></li>'


def _chat_items(chats: Sequence[ChatSummary], chat: WebChat, back: str, sheet: bool = False) -> str:
    """The saved chats, each a button that opens it. In the phone's chat sheet (`sheet`)
    the forms come back to the sheet: a redirect keeps the action's #chat."""
    current = chat.state().chat_id
    to = _SHEET if sheet else ""
    items = "".join(
        f"<li{' class=here' if c.chat_id == current else ''}>"
        f'<form method="post" action="/chat/open{to}">{_back_field(back)}'
        f'<input type="hidden" name="id" value="{escape(c.chat_id)}">'
        f'<button title="{escape(c.title)}"><span>{escape(c.title)}</span></button></form></li>'
        for c in chats
    )
    return items or _NO_CHATS


def _chat_pane(
    state: ChatState,
    back: str,
    models: Sequence[str] = (),
    playbooks: Sequence[str] = (),
    chats: str = "",
    desks: Sequence[str] = (),
) -> str:
    """The chat. `chats` is the list of saved chats (HTML), shown in the pane on a phone,
    where the sidebar's list doesn't fit. `desks` fills the desk picker."""
    uses = state.uses or state.model
    nokey = missing_key(uses)
    model = escape(uses) if uses else "Default model"
    flag = (
        f' <span class="nokey" title="{escape(nokey)} is not set">· no key</span>' if nokey else ""
    )
    back_field = _back_field(back)

    def option(m: str) -> str:
        key = missing_key(m)
        label = f' label="{escape(m)} (no {escape(key)} set)"' if key else ""
        return f'<option value="{escape(m)}"{label}>'

    options = "".join(option(m) for m in models)
    books = '<option value="">No playbook</option>' + "".join(
        f"<option{' selected' if p == state.playbook else ''}>{escape(p)}</option>"
        for p in playbooks
    )
    teams = '<option value="">No desk</option>' + "".join(
        f"<option{' selected' if d == state.desk else ''}>{escape(d)}</option>" for d in desks
    )
    desk_picker = (
        f'<label>Desk <select name="desk">{teams}</select></label>'
        '<span class="muted">A desk\'s lead can ask its specialists (a researcher, a risk '
        "manager) before it proposes; you approve every order as before. With no playbook "
        "picked, the desk's own applies.</span>"
        if desks or state.desk
        else ""
    )
    on_desk = (
        f' <span class="desk-name" title="The agent leads this desk">· {escape(state.desk)}</span>'
        if state.desk
        else ""
    )
    warn = (
        f'<p class="nokey-note">{escape(uses or "")} needs {escape(nokey)}, which isn\'t '
        "set: replies will fail. Set it before starting <code>opentrader ui</code>, or pick "
        "another model.</p>"
        if nokey
        else ""
    )
    settings = f"""<details class="settings"><summary title="The model the next reply uses">\
<span class="model">{model}</span>{on_desk}{flag}</summary><div class="menu">
    <form method="post" action="/chat/settings{_SHEET}">{back_field}
      <label>Model <input name="model" list="models" value="{escape(state.model or "")}"
        placeholder="{escape(uses or "provider:model")}" maxlength="100"
        autocomplete="off"></label>
      <datalist id="models">{options}</datalist>
      {warn}
      <label>Playbook <select name="playbook">{books}</select></label>
      {desk_picker}
      <button class="primary">Use for this chat</button>
      <span class="muted">The chat keeps its history when you switch. New chat starts on the
        default again.</span>
    </form>
    <form method="post" action="/chat/rename{_SHEET}" class="rename-open">{back_field}
      <input type="hidden" name="id" value="{escape(state.chat_id)}">
      <label>Name <input name="title" value="{escape(state.title)}" maxlength="80" required
        placeholder="Name this chat" autocomplete="off"></label>
      <button class="small">Rename</button>
      <a href="/chats">All chats: rename or delete</a>
    </form></div></details>"""
    sheet_chats = (
        f'<details class="sheet-list"><summary>Chats</summary><ul class="chats sheet-chats">'
        f"{chats}</ul></details>"
        if chats
        else ""
    )
    return f"""
<section class="chat" id="chat" aria-label="Chat with the agent">
  <div class="chat-head"><strong>Agent</strong>{settings}
    <form method="post" action="/chat/new{_SHEET}">{
        back_field
    }<button class="small">New chat</button>
    </form><a href="#" class="chat-close" aria-label="Close the chat">Close</a></div>
  {sheet_chats}
  <div class="log" id="log" aria-live="polite" data-v="{state.version}"
    data-busy="{int(state.busy)}" data-stopping="{int(state.stopping)}">{_chat_log(state)}</div>
  <form method="post" action="/chat/send{_SHEET}" class="compose" id="compose">{back_field}
    <div class="said" id="said" role="status" hidden></div>
    <div class="box"><textarea name="text" rows="1" maxlength="4000" required
      aria-label="Message to the agent" placeholder="Ask about a stock or a trade"></textarea>
    <button class="primary send"{" hidden" if state.busy else ""}>Send</button>
    <button class="stop" formaction="/chat/stop{_SHEET}" formnovalidate{
        "" if state.busy else " hidden"
    }>Stop</button></div>
    <div class="hint">Enter to send, Shift+Enter for a new line. Orders wait for your Approve.</div>
  </form>
</section>"""


def _chat_log(state: ChatState) -> str:
    if not state.entries:
        return (
            '<div class="hello"><strong>What are we trading today?</strong>Ask about a stock, '
            "your positions or a trade idea. Every order the agent proposes shows up here as a "
            "ticket and waits for your Approve.</div>"
        )
    parts: list[str] = []
    tools: list[str] = []

    def fold() -> None:
        if tools:
            n = len(tools)
            parts.append(
                f'<details class="tools" data-k="t{len(parts)}"><summary>Used {n} '
                f"tool{'s' * (n != 1)}</summary>"
                + "".join(f"<div>{escape(t)}</div>" for t in tools)
                + "</details>"
            )
            tools.clear()

    for e in state.entries:
        if e.role == "tool":
            tools.append(e.text)
            continue
        fold()
        if e.role == "consult":
            parts.append(_consult_card(e, f"c{len(parts)}"))
            continue
        parts.append(_chat_entry(e))
    fold()
    if state.busy:
        label = "Stopping" if state.stopping else "Working"
        parts.append(
            f'<div class="typing" role="status" aria-label="{label}">'
            "<span></span><span></span><span></span></div>"
        )
    return "".join(parts)


def _consult_card(e: Entry, key: str) -> str:
    """The lead asking one of its desk's specialists, folded like tool calls: who, what,
    the answer, and the tools it used."""
    c = e.card or {}
    if not c:
        return f'<div class="note">{escape(e.text)}</div>'
    role = escape(c.get("role", "specialist"))
    used = [t for t in c.get("tools", "").split(", ") if t]
    n = len(used)
    how = f"{n} tool{'s' * (n != 1)} · " if n else ""
    if c.get("error"):
        head = f'Asked the {role} · <span class="bad">no answer</span>'
        body = f'<p class="bad">{escape(c["error"])}</p>'
    else:
        head = f"Asked the {role} · {how}{escape(c.get('seconds', '?'))}s"
        body = f'<div class="answer">{markdown(c.get("answer", ""))}</div>'
    facts = f"{escape(c.get('model', ''))} · {escape(c.get('tokens', '0'))} tokens"
    if used:
        facts = f"Tools: {escape(', '.join(used))} · " + facts
    return (
        f'<details class="tools consult" data-k="{key}"><summary>{head}</summary>'
        f'<p class="q"><strong>Question</strong> {escape(c.get("question", ""))}</p>'
        f'{body}<p class="muted facts">{facts}</p></details>'
    )


def _chat_entry(e: Entry) -> str:
    text = escape(e.text)
    if e.role == "you":
        return f'<div class="msg you">{text}</div>'
    if e.role == "agent":
        return f'<div class="msg agent">{markdown(e.text)}</div>'
    if e.role == "error":
        return f'<div class="note bad">{text}</div>'
    if e.role == "ask":
        if e.answer is not None:
            cls = "good" if e.answer == "Approved" else "muted"
            action = f'<div class="done {cls}">{escape(e.answer)}</div>'
        else:
            ask = escape(e.ask_id or "")
            live = _REAL_MONEY if (e.card or {}).get("live") else ""
            if not e.card:
                live = _TOOL_ASK  # a tool call: a code in remote mode, as for real money
            action = (
                f'<form method="post" action="/chat/answer{_SHEET}" class="answer">'
                f'<input type="hidden" name="ask" value="{ask}">{live}'
                '<button class="primary" name="yes" value="1">Approve</button>'
                '<button name="yes" value="0">Decline</button></form>'
            )
        return f'<div class="tk">{_ticket_body(e)}{action}</div>'
    return f'<div class="note">{text}</div>'


_REAL_MONEY = (
    '<label class="live"><input type="checkbox" name="real_money" value="1"> '
    "Real money: this is a live order</label>"
)
# the other boxes that, in remote mode, get a code box beside them (see `_remote_html`)
_LOOSEN_BOX = (
    '<label class="check live"><input type="checkbox" name="confirm" value="1" required> '
    "Yes, loosen these limits</label>"
)
_TRUST_BOX = (
    '<label class="check"><input type="checkbox" name="confirm" value="1"> '
    "Let it run without asking</label>"
)
_TOOL_ASK = '<input type="hidden" name="tool" value="1">'
_RESUME_ASK = '<input type="hidden" name="resume" value="1">'
_LIVE_CANCEL = '<input type="hidden" name="live" value="1">'
_CODE_BOX = (
    '<label class="code">Code from your authenticator app <input name="code" '
    'inputmode="numeric" autocomplete="one-time-code" maxlength="6" size="7" '
    'placeholder="123456"></label>'
)
_LOOSENING = ("/settings/risk/confirm", "/settings/mcp/tier")  # a ticked confirm loosens
_POST_FORM = re.compile(r'(<form method="post"[^>]*>)')


def _remote_html(html: str, csrf: str) -> str:
    """A page or the chat log as remote mode serves it: the CSRF token in every form that
    posts and in a meta tag (for the script's own posts), and a code box after each Real
    money box, tool approval, loosening confirm, Resume trading and a live order's Cancel."""
    token = escape(csrf)
    html = html.replace("<head>", f'<head><meta name="csrf" content="{token}">', 1)
    html = _POST_FORM.sub(rf'\1<input type="hidden" name="_csrf" value="{token}">', html)
    for box in (_REAL_MONEY, _LOOSEN_BOX, _TRUST_BOX, _TOOL_ASK, _RESUME_ASK, _LIVE_CANCEL):
        html = html.replace(box, box + _CODE_BOX)
    return html


def sign_in_page(message: str = "", username: str = "", footer: str = "") -> str:
    """The sign-in page on its own, for the hosted gateway: `footer` replaces the line
    under the form."""
    return _page("Sign in", _sign_in_form(True, message, username, footer))


def plain_page(title: str, body: str) -> str:
    """A page with no sidebar or chat (the hosted gateway's setup and notices)."""
    return _page(title, body)


_SIGN_IN_FOOTER = (
    "This is your own opentrader server. Five wrong tries lock this address out for 15 minutes."
)


def _sign_in_form(ready: bool, message: str = "", username: str = "", footer: str = "") -> str:
    if not ready:
        return (
            '<p class="bad">No login is set up for this UI.</p><p>On the server, run '
            "<code>opentrader ui login setup</code>, then reload this page.</p>"
        )
    note = f'<p class="bad" role="alert">{escape(message)}</p>' if message else ""
    return (
        f'{note}<form method="post" action="/login" class="card signin">'
        '<label>Username <input name="username" autocomplete="username" required '
        f'autocapitalize="none" spellcheck="false" value="{escape(username)}"></label>'
        '<label>Password <input name="password" type="password" '
        'autocomplete="current-password" required></label>'
        '<label>Code from your authenticator app <input name="code" inputmode="numeric" '
        'autocomplete="one-time-code" maxlength="6" required placeholder="123456"></label>'
        '<button class="primary">Sign in</button></form>'
        f'<p class="muted">{escape(footer or _SIGN_IN_FOOTER)}</p>'
    )


_SIGNED_OUT = (
    "<p>You are signed out, or your session ended (after 12 hours unused, or 7 days).</p>"
    '<p><a href="/login">Sign in again</a>.</p>'
)
_STALE_FORM = (
    "<p>That form is from a session that ended, or from another site. Nothing was done.</p>"
    '<p><a href="/">Reload the desk</a> and try again.</p>'
)


def _ticket_body(e: Entry) -> str:
    return _card_body(e.card) if e.card else f"<pre>{escape(e.text)}</pre>"


def _card_body(c: dict[str, str]) -> str:
    """A ticket card's head, order, figures and checks (see `chat.order_card`)."""
    side = c["side"]
    facts = [
        ("Price", c.get("price")),
        ("Cost", c.get("est")),
        ("Net", c.get("net")),
        ("Max loss", c.get("max_loss")),
        ("Max gain", c.get("max_gain")),
        ("Stop", c.get("stop")),
        ("Target", c.get("target")),
        ("At risk", c.get("risk")),
        ("Reward", c.get("reward")),
    ]
    dl = "".join(f"<div><dt>{k}</dt><dd>{escape(v)}</dd></div>" for k, v in facts if v)
    pct = f" · {escape(c['risk_pct'])}" if c.get("risk_pct") else ""
    book = f" · {escape(c['playbook'])} playbook" if c.get("playbook") else ""
    why = f'<p class="why">{escape(c["why"])}</p>' if c.get("why") else ""
    symbol = escape(c["symbol"])
    link = escape(quote(c["link"])) if c.get("link") else symbol  # a spread: its stock
    legs = f'<p class="legs muted">Legs: {escape(c["legs"])}</p>' if c.get("legs") else ""
    return (
        f'<div class="head"><span>Order ticket · {escape(c["account"])}{book}</span>'
        f"<span>{escape(c['ticket'])}</span></div>"
        f'<div class="what"><span class="side-{side.lower()}">{escape(side)}</span> '
        f'{escape(c["qty"])} <a class="sym" href="/symbol?s={link}">{symbol}</a> '
        f'<span class="muted">{escape(c["how"])}</span></div>'
        f"{legs}<dl>{dl}</dl>{why}"
        f'<div class="muted" style="margin:0 0 10px">{escape(c["checks"])}{pct}</div>'
        f"{_review_line(c)}"
    )


_REVIEW_TONE = {"ok": "good", "concern": "warn", "reject": "bad", "unavailable": "bad"}


def _review_line(c: dict[str, str]) -> str:
    """The reviewer's verdict on a ticket card, colored by how worrying it is."""
    if not c.get("review"):
        return ""
    tone = _REVIEW_TONE.get(c["review"], "muted")
    return (
        f'<p class="reviewer {tone}" role="note"><strong>{escape(c["review"]).upper()}</strong> '
        f"{escape(c.get('review_text', ''))}</p>"
    )


# -- the user's own orders: forms in, intents out ---------------------------------------------
def _shares(text: str | None, what: str = "Shares") -> Decimal | None:
    text = (text or "").strip()
    if not text:
        return None
    if not re.fullmatch(r"\d{1,7}", text) or not 0 < int(text) <= MAX_SHARES:
        raise ValueError(f"{what} is a whole number, such as 10, not {text!r}.")
    return Decimal(int(text))


def _coins(text: str | None) -> Decimal | None:
    """A crypto quantity: a fraction such as 0.015, to QUANTITY_STEP."""
    text = (text or "").strip()
    if not text:
        return None
    if not re.fullmatch(r"\d{1,9}(\.\d{1,12})?|\.\d{1,12}", text):
        raise ValueError(f"Coins is a number, such as 0.015, not {text!r}.")
    value = Decimal(text)
    if value <= 0 or value != floor_quantity(value):
        raise ValueError(f"Coins is more than 0, to {QUANTITY_STEP} at most, not {text}.")
    return value


def _order_form(symbol: str, account: str, form: dict[str, str]) -> tuple[OrderIntent, Any]:
    """The order ticket's fields as the intent `propose_order` would build, and the $ at
    risk to size it by (None: sized in shares or coins)."""
    asset = resolve_instrument(symbol).asset_class
    if asset not in _EXITS_ON:
        raise ValueError("The order ticket is for stocks and crypto pairs.")
    crypto = asset is AssetClass.CRYPTO
    side = form.get("side", "")
    if side not in ("buy", "sell"):
        raise ValueError("Pick buy or sell.")
    quantity = _coins(form.get("quantity")) if crypto else _shares(form.get("quantity"))
    risk = _price(form.get("risk"))
    if (quantity is None) == (risk is None):
        units = "coins" if crypto else "shares"
        raise ValueError(f"Give the number of {units} or the $ to risk at the stop, not both.")
    kind = form.get("order_type", "market")
    if kind not in ("market", "limit"):
        raise ValueError("The order type is market or limit.")
    limit = _price(form.get("limit_price"))
    if kind == "limit" and limit is None:
        raise ValueError("A limit order needs its limit price.")
    if kind == "market" and limit is not None:
        raise ValueError("A market order takes no limit price; pick Limit to use one.")
    stop, target = _price(form.get("stop_loss")), _price(form.get("take_profit"))
    if crypto and target:
        raise ValueError(
            "Crypto takes no target: there are no one-cancels-other orders for crypto, so a "
            "target and the stop would each hold the same coins. Sell at your target later "
            "with a limit order."
        )
    if side == "sell" and (stop or target):
        raise ValueError(
            "A stop-loss and target go with a buy. To protect shares you hold, use Add stop "
            "under Position."
        )
    if risk is not None and stop is None:
        raise ValueError("Sizing by $ at risk needs a stop-loss: the risk is down to the stop.")
    wrong = _wrong_side(Side(side), limit, stop, (target,) if target else ())
    if wrong:
        raise ValueError(wrong)
    tif = {"day": TimeInForce.DAY, "gtc": TimeInForce.GTC}.get(form.get("tif", "day"))
    if tif is None:
        raise ValueError("Time in force is day or good until cancelled.")
    note = " ".join(form.get("note", "").split())[:300]
    intent = stock_intent(
        account,
        symbol,
        side,
        quantity or Decimal(1),  # sized by the $ at risk in the preview
        kind,
        limit_price=limit,
        stop_loss=stop,
        take_profit=target,
        time_in_force=tif,
        rationale=f"Entered on the order ticket: {note}"
        if note
        else "Entered on the order ticket.",
        source="user",
    )
    return intent, risk


# a stop as the broker holds it: a crypto stop is a stop-limit sell
_STOPS = (OrderType.STOP, OrderType.STOP_LIMIT)
# positions the web UI adds and changes stops and targets for
_EXITS_ON = (AssetClass.EQUITY, AssetClass.CRYPTO)


def _exit_orders(snap: Snapshot, symbol: str) -> list[Order]:
    """Open orders that sell shares or coins of a long `symbol` position: its stops (a
    crypto stop is a stop-limit) and targets."""
    return [
        o
        for o in snap.open_orders
        if o.intent.instrument.symbol == symbol
        and o.intent.side is Side.SELL
        and o.intent.order_type in (*_STOPS, OrderType.LIMIT)
    ]


def _exit_quantity(position: Position) -> Decimal:
    """What a new stop or target sells: the whole position, coins cut to QUANTITY_STEP."""
    if position.instrument.asset_class is AssetClass.CRYPTO:
        return floor_quantity(position.quantity)
    return position.quantity


def _remaining(o: Order) -> Decimal:
    return o.intent.quantity - o.filled_quantity


def _exit_form(
    symbol: str, account: str, form: dict[str, str], snap: Snapshot
) -> tuple[str, OrderIntent, tuple[Order, ...], str]:
    """A new stop or target for a long position, as the protective sell `propose_order`
    places (a GTC sell stop, or a GTC sell limit), and the exit orders it replaces.

    A broker holds each share for one open sell, except a bracket's two legs, which count
    once. So a new stop cancels the order it replaces, and also the position's other exit
    orders when they hold the shares it needs (such as its bracket's target)."""
    position = next(
        (p for p in snap.positions if p.instrument.symbol == symbol and p.quantity), None
    )
    if position is None:
        raise ValueError(f"You hold no {symbol} to protect.")
    if position.quantity < 0 or position.instrument.asset_class not in _EXITS_ON:
        raise ValueError(
            "Stops and targets here are for shares or coins you hold, not shorts or options."
        )
    what = form.get("what", "")
    if what not in ("stop", "target"):
        raise ValueError("Pick a stop or a target.")
    exits = _exit_orders(snap, symbol)
    old = None
    order_id = form.get("order", "")[:100]
    if order_id:
        old = next((o for o in exits if o.order_id == order_id), None)
        if old is None:
            raise ValueError("That exit order isn't open any more.")
    price = _price(form.get("price"))
    if price is None:
        raise ValueError(f"Give the new {what} price.")
    last = _last(position, snap.quotes.get(symbol))
    if what == "target" and last is not None and price <= last:
        raise ValueError(
            f"A target sells above the price ({last:,.2f}); at {price} it would sell at once."
        )
    quantity = _remaining(old) if old is not None else _exit_quantity(position)
    cancels = [old] if old is not None else []
    others = [o for o in exits if o is not old]
    held: dict[str, Decimal] = {}
    for o in others:  # a bracket's legs hold their shares once
        group = o.parent_id or o.order_id
        held[group] = max(held.get(group, Decimal(0)), _remaining(o))
    replaced = ""
    if others and quantity > position.quantity - sum(held.values(), Decimal(0)):
        if what == "target" and any(o.intent.order_type in _STOPS for o in others):
            # a target never takes the place of a stop: the downside stays covered
            raise ValueError(
                "The position's stop holds these shares, and a broker keeps each share for "
                "one exit order (a bracket's pair can't take a new member), so a new target "
                "would cancel the stop. The stop stays; change the stop instead, or close the "
                "position at your price with the order ticket."
            )
        cancels += others
        replaced = (
            "The broker holds each share for one exit order (a bracket's stop and target "
            "count once, but a new order can't join them), so the position's other exit "
            "orders go too."
        )
    note = " ".join(form.get("note", "").split())[:300]
    kind = "Changed" if old is not None else "Added"
    intent = stock_intent(
        account,
        symbol,
        "sell",
        quantity,
        "stop" if what == "stop" else "limit",
        stop_price=price if what == "stop" else None,
        limit_price=price if what == "target" else None,
        rationale=f"{kind} the {what} on the web UI" + (f": {note}" if note else "."),
        source="user",
    )
    title = f"{'Change the' if old is not None else 'Add a'} {what} · {symbol}"
    return title, intent, tuple(cancels), replaced


def _option_form(symbol: str, account: str, form: dict[str, str]) -> OrderIntent:
    """An option contract at a limit price, as `propose_option_order` builds it."""
    contract = form.get("contract", "").strip().upper()
    if not is_option_symbol(contract):
        raise ValueError("That isn't an option contract.")
    inst = resolve_instrument(contract)
    if underlying_of(inst) != symbol:
        raise ValueError(f"That contract isn't on {symbol}.")
    side = form.get("side", "")
    if side not in ("buy", "sell"):
        raise ValueError("Pick buy or sell.")
    contracts = _shares(form.get("contracts"), "Contracts")
    if contracts is None:
        raise ValueError("Give the number of contracts.")
    limit = _price(form.get("limit_price"))
    if limit is None:
        raise ValueError("An option order needs a limit price, near the middle of bid and ask.")
    note = " ".join(form.get("note", "").split())[:300]
    return option_intent(
        account,
        contract,
        side,
        contracts,
        limit,
        rationale=f"Entered on the option ticket: {note}"
        if note
        else "Entered on the option ticket.",
        source="user",
    )


# -- the user's own orders: what the symbol page shows ----------------------------------------
def _order_brief(o: Order) -> str:
    """An open order in a few words: "sell 4 ABC stop 9"."""
    i = o.intent
    how = (
        f"stop {i.stop_price} limit {i.limit_price}"
        if i.stop_price is not None and i.limit_price is not None
        else f"stop {i.stop_price}"
        if i.stop_price is not None
        else limit_words(i)
        if i.limit_price is not None
        else "market"
    )
    return f"{i.side.value} {_remaining(o).normalize():f} {describe_intent(i)} {how}"


def _review_card(token: str, d: Draft, back: str, now: datetime | None = None) -> str:
    """The confirm step: the full ticket (price, cost, $ at risk, % of equity, R:R), every
    risk check, what it cancels first, and Approve (with the Real money box for a live
    account) or, when the checks block it, only Discard. `back`: the page it shows on, where
    Approve and Discard return; on the inbox it also says when it expires (from `now`) and
    links to the symbol's page."""
    p = d.preview
    inbox = back == "/inbox"
    keep = f'<input type="hidden" name="review" value="{escape(token)}">{_back_field(back)}'
    discard = (
        f'<form method="post" action="/trade/discard" class="inline">{keep}'
        "<button>Discard</button></form>"
    )
    if p.ticket is None:
        return (
            '<div class="card review confirm" id="review" role="alert"><p><strong>'
            f"{escape(d.title)}: not ready.</strong> {escape(p.error or '')}</p>"
            '<p class="muted">Nothing was sent. Change it below and review it again.</p>'
            f'<div class="acts">{discard}</div></div>'
        )
    t = p.ticket
    i = t.intent
    live = t.mode != "paper" or is_live_ref(i.account_ref)
    card = order_card(
        i,
        "not sent yet",
        "live" if live else t.mode,
        est_price=t.est_price,
        est_notional=t.est_notional,
        checks=len(t.report.checks),
        equity=p.equity,
        review=t.review,
    )
    if i.order_type in _STOPS and i.stop_price is not None and t.ref_price is not None:
        # a protective stop: what the shares lose from here if it fills (a stop-limit at
        # worst at its limit)
        worst = i.limit_price if i.order_type is OrderType.STOP_LIMIT else i.stop_price
        assert worst is not None
        loss = max(t.ref_price - worst, Decimal(0)) * i.quantity
        card["risk"] = _money(loss)
        if p.equity:
            card["risk_pct"] = f"{loss / p.equity:.2%} of equity"
    elif t.stop_exit is not None and t.est_price is not None and t.stop_exit != i.stop_loss:
        # a crypto buy's stop-loss is a stop-limit: measured to its limit, as the checks do
        loss = max(t.est_price - t.stop_exit, Decimal(0)) * i.quantity
        card["risk"] = _money(loss)
        if p.equity:
            card["risk_pct"] = f"{loss / p.equity:.2%} of equity"
    failures = t.report.failures
    if failures:
        card["checks"] = f"Blocked: {len(failures)} of {len(t.report.checks)} risk checks failed"
    rows = "".join(
        f'<li class="{"good" if c.passed else "bad"}">{"✓" if c.passed else "✗"} '
        f"{escape(c.name.replace('_', ' '))}{': ' + escape(c.detail) if c.detail else ''}</li>"
        for c in t.report.checks
    )
    checks = (
        f'<details class="checks"{" open" if failures else ""}><summary>Risk checks '
        f"({len(t.report.checks)})</summary><ul>{rows}</ul></details>"
    )
    cancels = ""
    if d.cancels:
        items = "".join(
            f"<li>{escape(_order_brief(o))} ({escape(o.order_id)})</li>" for o in d.cancels
        )
        cancels = (
            '<div class="replace"><p><strong>Approving cancels first:</strong></p>'
            f'<ul>{items}</ul><p class="muted">{escape(d.replaced)} The old order is '
            "cancelled only after the new one passes every check again, right before it is "
            "sent. If the broker then refuses the new one, you'll be told the position is "
            "unprotected.</p></div>"
        )
    note = f'<p class="muted">{escape(p.note)}</p>' if p.note else ""
    crypto_stop = i.order_type is OrderType.STOP_LIMIT and i.limit_price is not None
    if i.instrument.asset_class is AssetClass.CRYPTO and (crypto_stop or t.stop_exit):
        stop, limit = (i.stop_price, i.limit_price) if crypto_stop else (i.stop_loss, t.stop_exit)
        when = "" if crypto_stop else " It is placed once the buy fills, with no second approval."
        note += (
            f'<p class="warn">The stop is a stop-limit sell (crypto takes no plain stops): '
            f"when the price falls to {stop}, a sell limit at {limit} is placed. In a fast drop "
            f"past {limit} it may not fill, and the coins stay unsold.{when}</p>"
        )
    banner = f'<div class="live">LIVE: real money in {escape(i.account_ref)}</div>' if live else ""
    if failures:
        change = "on its page" if inbox else "below"
        lead = f"The risk checks block this order, so it can't be placed. Change it {change}."
        approve = ""
    elif t.review is not None and t.review.blocks:
        change = "on its page" if inbox else "below"
        lead = (
            "The reviewer rejects this order and the reviewer is in block mode, so it can't "
            f"be placed. Change it {change}."
        )
        approve = ""
    else:
        lead = (
            "Nothing is sent until you approve. Approving runs every check again on fresh "
            "prices, and refuses if the price moved more than 2%."
        )
        approve = (
            f'<form method="post" action="/trade/confirm" class="inline">{keep}'
            f"{_REAL_MONEY if live else ''}"
            f'<button class="primary">{"Approve: real money" if live else "Approve"}</button>'
            "</form>"
        )
    blocked = bool(failures) or (t.review is not None and t.review.blocks)
    cls = "card review confirm" if live or blocked else "card review"
    where = ' id="review"'
    if inbox:
        where = ""
        left = REVIEW_FOR - ((now or datetime.now(UTC)) - d.created)
        minutes = max(int(-(-left.total_seconds() // 60)), 1)
        page = f"/symbol?s={quote(d.symbol)}&review={quote(token)}#review"
        note += (
            f'<p class="muted from">From the order ticket · expires in {minutes} min · '
            f'<a href="{escape(page)}">Open it on the {escape(d.symbol)} page</a></p>'
        )
    return (
        f'<div class="{cls}"{where} role="region" aria-label="Review the order">'
        f"<p><strong>{escape(d.title)}.</strong> {lead}</p>{banner}"
        f'<div class="tk">{_card_body(card)}</div>{note}{checks}{cancels}'
        f'<div class="acts">{approve}{discard}</div></div>'
    )


def _chosen(typed: dict[str, str], name: str, value: str, default: str) -> str:
    return " selected" if typed.get(name, default) == value else ""


def _trade_form(symbol: str, typed: dict[str, str], crypto_pct: Decimal | None = None) -> str:
    """The order ticket: buy or sell, shares or $ at risk, market or limit, a stop-loss and
    a target for a buy, time in force. It goes to a review, never straight to the broker.
    With `crypto_pct` it is a crypto pair's: coins in fractions, a stop-loss placed as a
    stop-limit that far below it, no target, always good until cancelled."""

    def v(name: str) -> str:
        return escape(typed.get(name, ""))

    def opt(name: str, value: str, label: str, default: str) -> str:
        return f'<option value="{value}"{_chosen(typed, name, value, default)}>{label}</option>'

    def field(label: str, name: str, mode: str, hint: str = "") -> str:
        placeholder = f' placeholder="{hint}"' if hint else ""
        return (
            f'<label>{label} <input name="{name}" inputmode="{mode}"{placeholder} '
            f'value="{v(name)}"></label>'
        )

    side = opt("side", "buy", "Buy", "buy") + opt("side", "sell", "Sell", "buy")
    kind = opt("order_type", "market", "Market", "market") + opt(
        "order_type", "limit", "Limit", "market"
    )
    tif = opt("tif", "day", "Day", "day") + opt("tif", "gtc", "Good until cancelled", "day")
    note = (
        '<label class="wide">Note <input name="note" maxlength="300" '
        f'placeholder="Why, for the journal" value="{v("note")}"></label>'
    )
    if crypto_pct is not None:
        fields = "".join(
            [
                f'<label>Side <select name="side">{side}</select></label>',
                field("Coins", "quantity", "decimal", "0.01"),
                field("Or $ at risk", "risk", "decimal", "200"),
                f'<label>Order type <select name="order_type">{kind}</select></label>',
                field("Limit price", "limit_price", "decimal"),
                field("Stop-loss", "stop_loss", "decimal"),
                note,
            ]
        )
        return f"""
<h2 id="trade">Trade {symbol}</h2>
<form method="post" action="/trade/preview" class="card tradeform">
  <input type="hidden" name="kind" value="order">
  <input type="hidden" name="page" value="{symbol}">
  <div class="grid">{fields}</div>
  <p class="muted">Give coins (fractions such as 0.015), or the dollars you'd lose at the
  stop-loss and the ticket sizes the buy, never past your risk limits. Crypto orders are good
  until cancelled. A buy's stop-loss is placed once it fills, as a stop-limit sell with its
  limit {crypto_pct}% below the stop: in a fast drop past that limit it may not fill, and the
  coins stay unsold. Crypto takes no target here; sell at your target later with a limit order.
  Review shows the ticket and every risk check; nothing is sent until you approve it.</p>
  <button class="primary">Review order</button>
</form>"""
    fields = "".join(
        [
            f'<label>Side <select name="side">{side}</select></label>',
            field("Shares", "quantity", "numeric", "10"),
            field("Or $ at risk", "risk", "decimal", "200"),
            f'<label>Order type <select name="order_type">{kind}</select></label>',
            field("Limit price", "limit_price", "decimal"),
            field("Stop-loss", "stop_loss", "decimal"),
            field("Target", "take_profit", "decimal"),
            f'<label>Time in force <select name="tif">{tif}</select></label>',
            note,
        ]
    )
    return f"""
<h2 id="trade">Trade {symbol}</h2>
<form method="post" action="/trade/preview" class="card tradeform">
  <input type="hidden" name="kind" value="order">
  <input type="hidden" name="page" value="{symbol}">
  <div class="grid">{fields}</div>
  <p class="muted">Give shares, or the dollars you'd lose at the stop-loss and the ticket sizes
  the buy, never past your risk limits. A buy's stop-loss and target are placed once it fills
  and are good until cancelled. Review shows the ticket and every risk check; nothing is sent
  until you approve it.</p>
  <button class="primary">Review order</button>
</form>"""


def _exit_card(
    symbol: str,
    what: str,
    old: Order | None,
    quantity: Decimal,
    typed: dict[str, str],
    crypto_pct: Decimal | None = None,
) -> str:
    """Add or change a long position's stop or target: one price, then a review. With
    `crypto_pct`, for coins: a stop is a stop-limit sell with its limit that far below."""
    now = ""
    if old is not None:
        at = old.intent.stop_price if what == "stop" else old.intent.limit_price
        now = f" It replaces the {what} at {at} ({escape(old.order_id)})."
    units = "coins" if crypto_pct is not None else "shares"
    if what == "stop" and crypto_pct is not None:
        how = (
            f"A stop-limit sell for {quantity.normalize():f} coins (crypto takes no plain "
            f"stops): once the price falls to the stop, a sell limit {crypto_pct}% below it is "
            "placed. In a fast drop past that limit it may not fill, and the coins stay "
            "unsold. Good until cancelled."
        )
    elif what == "stop":
        how = (
            f"A sell stop for {quantity.normalize():f} shares: once the price falls to it, they "
            "sell at market. Good until cancelled."
        )
    else:
        how = (
            f"A sell limit for {quantity.normalize():f} {units} at this price or better. Good "
            "until cancelled. A limit far from the price can be blocked by the price check "
            "(price_band_pct in risk limits)."
        )
    order = escape(old.order_id) if old is not None else ""
    title = f"{'Change the' if old is not None else 'Add a'} {what}"
    price, note = escape(typed.get("price", "")), escape(typed.get("note", ""))
    return f"""
<div class="card exitform" id="exit"><p><strong>{title}</strong>. {how}{now}</p>
<form method="post" action="/trade/preview" class="grid">
  <input type="hidden" name="kind" value="exit">
  <input type="hidden" name="page" value="{symbol}">
  <input type="hidden" name="what" value="{what}">
  <input type="hidden" name="order" value="{order}">
  <label>New {what} price <input name="price" inputmode="decimal" required value="{price}"></label>
  <label>Note <input name="note" maxlength="300" value="{note}"></label>
  <button class="primary">Review</button>
</form>
<p class="muted"><a href="/symbol?s={symbol}">Leave it as it is</a></p></div>"""


def _changeable(snap: Snapshot) -> dict[str, str]:
    """Exit orders of long stock and crypto positions, by order id: "stop" or "target"."""
    longs = {
        p.instrument.symbol
        for p in snap.positions
        if p.quantity > 0 and p.instrument.asset_class in _EXITS_ON
    }
    out = {}
    for o in snap.open_orders:
        if o.intent.instrument.symbol in longs and o.intent.side is Side.SELL:
            if o.intent.order_type in _STOPS:
                out[o.order_id] = "stop"
            elif o.intent.order_type is OrderType.LIMIT:
                out[o.order_id] = "target"
    return out


def _cents(value: Decimal | None) -> str:
    return "-" if value is None else f"{value:,.2f}"


def _mid(q: Quote | OptionQuote | None) -> Decimal | None:
    if q is None:
        return None
    if q.bid and q.ask and q.ask >= q.bid:
        return ((q.bid + q.ask) / 2).quantize(Decimal("0.01"))
    return q.last


def _option_ticket(symbol: str, typed: dict[str, str], roll: bool) -> str:
    contract = typed.get("contract", "")
    side = typed.get("side", "buy")
    name = escape(describe_contract(resolve_instrument(contract)))
    word = {"buy": "Buy", "sell": "Sell"}.get(side, "Buy")
    roll_note = (
        "<p><strong>A roll is two tickets here.</strong> This one closes the contract you "
        "hold; once it fills, open the new one from the chain below with its own ticket. "
        "Each is checked and approved on its own, so if only the first fills you hold "
        "neither.</p>"
        if roll
        else ""
    )

    def v(name: str) -> str:
        return escape(typed.get(name, ""))

    return f"""
<div class="card optform" id="optticket">{roll_note}<p><strong>{word} {name}</strong>: a day limit
order. Prices are per share; a contract is 100 shares. Options always wait for your approval,
and writing one needs the shares (a covered call) or the cash (a cash-secured put).</p>
<form method="post" action="/trade/preview" class="grid">
  <input type="hidden" name="kind" value="option">
  <input type="hidden" name="page" value="{symbol}">
  <input type="hidden" name="contract" value="{escape(contract)}">
  <input type="hidden" name="side" value="{escape(side)}">
  <input type="hidden" name="roll" value="{"1" if roll else ""}">
  <label>Contracts <input name="contracts" inputmode="numeric" required
    value="{v("contracts")}"></label>
  <label>Limit price <input name="limit_price" inputmode="decimal" required
    value="{v("limit_price")}"></label>
  <label>Note <input name="note" maxlength="300" value="{v("note")}"></label>
  <button class="primary">Review</button>
</form>
<p class="muted"><a href="/symbol?s={symbol}#options">Never mind</a></p></div>"""


def _held_options(symbol: str, held: Sequence[Position], quotes: dict[str, Quote]) -> str:
    rows = []
    for p in held:
        occ = p.instrument.symbol
        q = quotes.get(occ)
        mid = _mid(q)
        pnl = ""
        if mid is not None:
            gain = (mid - p.avg_price) * p.quantity * multiplier(p.instrument)
            pnl = _signed(gain, colored=True)
        link = f"/symbol?s={quote(symbol)}&amp;opt={quote(occ)}"
        rows.append(
            [
                escape(describe_contract(p.instrument)),
                f"{p.quantity.normalize():f}",
                f"{p.avg_price:,.2f}",
                _cents(q.bid if q else None),
                _cents(q.ask if q else None),
                _cents(mid),
                pnl,
                f'<a class="btn" href="{link}&amp;act=close#optticket">Close</a> '
                f'<a class="btn" href="{link}&amp;act=roll#optticket">Roll</a>',
            ]
        )
    head = ["Contract", "Contracts", "Average", "Bid", "Ask", "Mid", "P&L", ""]
    return _table(head, rows, num=(1, 2, 3, 4, 5, 6))


def _chain(symbol: str, view: OptionsView) -> str:
    parts = []
    spot = f" The stock is at {view.spot:,.2f}." if view.spot is not None else ""
    parts.append(
        f'<p class="muted">The nearest expiries, strikes around the price. Prices per share.'
        f"{spot}</p>"
    )

    def cells(q: OptionQuote | None) -> list[str]:
        if q is None:
            return ["", "", "", ""]
        link = f"/symbol?s={quote(symbol)}&amp;opt={quote(q.instrument.symbol)}"
        acts = (
            f'<a class="btn" href="{link}&amp;act=buy#optticket">Buy</a> '
            f'<a class="btn" href="{link}&amp;act=sell#optticket">Sell</a>'
        )
        return [_cents(q.bid), _cents(q.ask), _cents(_mid(q)), acts]

    for expiry, rows in view.expiries:
        table = _table(
            [
                "Call bid",
                "Call ask",
                "Call mid",
                "Calls",
                "Strike",
                "Put bid",
                "Put ask",
                "Put mid",
                "Puts",
            ],
            [
                [*cells(r.call), f"<strong>{r.strike.normalize():f}</strong>", *cells(r.put)]
                for r in rows
            ],
            num=(0, 1, 2, 4, 5, 6, 7),
        )
        parts.append(f"<h3>Expires {expiry:%b %d, %Y}</h3>{table}")
    return '<div class="chain">' + "".join(parts) + "</div>"


def _table(head: list[str], rows: list[list[str]], num: Sequence[int] = ()) -> str:
    """`rows` hold HTML: callers escape what came from outside. Columns in `num` hold
    numbers and line up on the right."""

    def cls(i: int) -> str:
        return ' class="num"' if i in num else ""

    th = "".join(f"<th{cls(i)}>{escape(h)}</th>" for i, h in enumerate(head))
    # each cell carries its column's name: on a phone the rows stack, label beside value
    labels = [f' data-label="{escape(h)}"' for h in head]
    trs = "".join(
        "<tr>"
        + "".join(
            f"<td{cls(i)}{labels[i] if i < len(labels) else ''}>{c}</td>" for i, c in enumerate(row)
        )
        + "</tr>"
        for row in rows
    )
    return (
        f'<div class="table stack"><table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody>'
        "</table></div>"
    )


def _backtest_trade(t: dict[str, Any]) -> list[str]:
    return [
        f'<span class="nowrap">{escape(t["opened"])}</span>',
        f'<span class="nowrap">{escape(t["closed"])}</span>',
        _symbol_link(t["symbol"]) if SYMBOL.match(t["symbol"]) else "",
        escape(t["quantity"]),
        escape(t["entry"]),
        escape(t["exit"]),
        _signed(Decimal(str(t["pnl"])), colored=True),
        f"{t['r']:+.2f}" if t.get("r") is not None else "",
        escape(t["exit_by"]),
    ]


def _form_day(text: str | None, default: date) -> date:
    text = (text or "").strip()
    if not text:
        return default
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise BacktestError(f"{text!r} is not a date like 2024-01-31") from None


def _pct_cell(value: Any, colored: bool = True) -> str:
    if value is None:
        return "-"
    text = f"{value:+.2f}%"
    return f'<span class="{"good" if value >= 0 else "bad"}">{text}</span>' if colored else text


def _short_list(items: Sequence[str], keep: int = 4) -> str:
    more = len(items) - keep
    return ", ".join(items[:keep]) + (f" +{more}" if more > 0 else "")


def _backtest_result(d: dict[str, Any]) -> str:
    """One saved backtest: headline tiles, the equity curve, why entries were sized or
    skipped, and the trades."""
    s = d.get("summary") or {}
    symbols = d.get("symbols") or []
    links = ", ".join(_symbol_link(x) for x in symbols[:12] if SYMBOL.match(x))
    head = (
        f'<p class="lead"><strong>{escape(d.get("strategy", ""))}</strong> on {links}, '
        f"{escape(str(d.get('start')))} to {escape(str(d.get('end')))} "
        f'<span class="muted">({escape(d.get("settings", ""))})</span></p>'
    )
    bh = d.get("buy_and_hold_pct")
    rate = s.get("win_rate_pct")
    pf, avg_r = s.get("profit_factor"), s.get("average_r")
    tiles = [
        _tile(
            "Return",
            _pct_cell(d.get("return_pct")),
            f"buy and hold {_pct_cell(bh, colored=False)}" if bh is not None else "",
        ),
        _tile(
            "A year",
            _pct_cell(d.get("cagr_pct")),
            f"Sharpe {d['sharpe']:.2f}" if d.get("sharpe") is not None else "",
        ),
        _tile(
            "Max drawdown",
            _pct_cell(d.get("max_drawdown_pct")),
            f"in the market {d.get('exposure_pct') or 0:.0f}% of days",
        ),
        _tile(
            "Trades",
            str(s.get("trades", 0)),
            f"{rate:.0f}% won" if rate is not None else "",
        ),
        _tile(
            "Profit factor",
            f"{pf:.2f}" if pf is not None else "-",
            f"average {avg_r:+.2f}R" if avg_r is not None else "",
        ),
        _tile(
            "Final equity",
            f"${d.get('final_equity') or 0:,.2f}",
            f"from ${d.get('starting_equity') or 0:,.0f}",
        ),
    ]
    parts = [head, f'<div class="tiles">{"".join(tiles)}</div>']
    curve = d.get("equity_curve") or []
    if len(curve) >= 2:
        dates = [datetime.fromisoformat(day) for day, _ in curve]
        values = [Decimal(str(v)) for _, v in curve]
        start_eq = Decimal(str(d.get("starting_equity") or values[0]))
        chart = responsive_chart(dates, values, [("start", start_eq)])
        parts.append(f'<div class="card chartbox">{chart}</div>')
    facts = []
    if d.get("sized_by"):
        facts.append(
            "Sizes set by "
            + ", ".join(f"{escape(k)} ({n})" for k, n in sorted(d["sized_by"].items()))
        )
    if d.get("skipped_entries"):
        facts.append(
            "Entries skipped: "
            + ", ".join(f"{escape(k)} ({n})" for k, n in sorted(d["skipped_entries"].items()))
        )
    if d.get("exits"):
        facts.append(
            "Exits: " + ", ".join(f"{escape(k)} ({n})" for k, n in sorted(d["exits"].items()))
        )
    facts.extend(escape(n) for n in (d.get("notes") or [])[:8])
    if facts:
        parts.append('<ul class="facts">' + "".join(f"<li>{f}</li>" for f in facts) + "</ul>")
    trades = d.get("trades") or []
    if trades:
        columns = ["Opened", "Closed", "Symbol", "Shares", "Entry", "Exit", "P&L", "R", "Exit by"]
        rows = [_backtest_trade(t) for t in reversed(trades[-200:])]
        parts.append("<h2>Latest trades</h2>")
        parts.append(_table(columns, rows[:15], num=(3, 4, 5, 6, 7)))
        if len(rows) > 15:
            parts.append(
                f'<details class="help"><summary>All {len(rows)} trades</summary>'
                f"{_table(columns, rows, num=(3, 4, 5, 6, 7))}</details>"
            )
    else:
        parts.append(_empty("No trades: the strategy never bought in this period."))
    return "\n".join(parts)


def _quote_price(q: Quote | None) -> Decimal | None:
    return (q.last or q.bid or q.ask) if q is not None else None


def _change(last: Decimal, prev: Decimal | None) -> tuple[str, str]:
    """The move from the previous close in words, and its tone (good, bad or "")."""
    if not prev:
        return "", ""
    move = last - prev
    return (
        f"{'+' if move >= 0 else '-'}{abs(move):,.2f} ({move / prev:+.2%})",
        "good" if move >= 0 else "bad",
    )


def _quote_inner(last: Decimal, prev: Decimal | None, quote: Quote | None) -> str:
    change, tone = _change(last, prev)
    stamp = (
        f"as of {quote.ts.astimezone(MARKET_TZ):%b %d %H:%M} New York"
        if quote is not None
        else "last close"
    )
    return (
        f'<span class="big">{last:,.2f}</span> <span class="chg {tone}">{change}</span> '
        f'<span class="muted stamp">{stamp}</span>'
    )


def _span_picker(symbol: str, span: str) -> str:
    links = " · ".join(
        f'<strong class="chosen" aria-current="true">{name}</strong>'
        if name == span
        else f'<a href="/symbol?s={quote(symbol)}&amp;range={name}">{name}</a>'
        for name in SPANS
    )
    return f'<p class="windows ranges" aria-label="Chart range">{links}</p>'


def _day_label(ts: datetime) -> str:
    return ts.astimezone(MARKET_TZ).strftime("%b %d, %Y")


def _calendars(results: Results, since: datetime | None, most: int = 6) -> str:
    """A month grid of realized P&L for each month of the window (newest first), or for
    all time the newest months with a trade closed, and this month."""
    daily = results.by_day(MARKET_TZ)
    today = datetime.now(MARKET_TZ).date()
    if since is not None:
        first = since.astimezone(MARKET_TZ).date()
        months: list[tuple[int, int]] = []
        y, m = today.year, today.month
        while (y, m) >= (first.year, first.month) and len(months) < most:
            months.append((y, m))
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    else:
        months = sorted({(d.year, d.month) for d in daily} | {(today.year, today.month)})
        months = months[::-1][:most]
    return (
        '<div class="cals">'
        + "".join(f'<div class="card">{pnl_calendar(y, m, daily, today)}</div>' for y, m in months)
        + "</div>"
    )


def _today_tile(a: Account, snaps: Sequence[JournalEvent], now: datetime) -> str:
    """Today's change, measured from the last close when the broker says what the account was
    worth then. Otherwise from the first equity on record today (the risk gate records one
    at the day's first order), and the tile says when that was: it isn't the open."""
    if a.last_close_equity:
        base, since = a.last_close_equity, "since the last close"
    else:
        today = now.astimezone(MARKET_TZ).date()
        first = None
        for e in snaps:  # newest first: the last one of today is the day's first
            if e.ts.astimezone(MARKET_TZ).date() != today:
                break
            first = e
        if first is None or not Decimal(str(first.payload["equity"])):
            return _tile("Today", "-", "no equity recorded yet today")
        base = Decimal(str(first.payload["equity"]))
        since = f"since {first.ts.astimezone(MARKET_TZ):%H:%M} New York time"
    move = a.equity - base
    return _tile("Today", _signed(move, colored=True), f"{move / base:+.2%} {since}")


_MCP_STATUS = {
    "up": ("good", "up"),
    "down": ("bad", "down"),
    "connecting": ("warn", "connecting"),
    "idle": ("muted", "not connected yet"),
    "new": ("muted", "not connected: added since the UI started"),
}


def _mcp_login_note(login: Any) -> str:
    server = escape(login.server)
    if not login.done:
        link = (
            f' If no browser window opened, <a href="{escape(login.url)}" target="_blank" '
            'rel="noopener noreferrer">open the sign-in page</a>.'
            if login.url
            else ""
        )
        return (
            f'<p class="flash">Signing in to {server}: finish in the browser on this machine. '
            f"It comes back to 127.0.0.1 when you're done.{link}</p>"
        )
    if login.error:
        return f'<p class="flash bad">Sign-in to {server} failed: {escape(_mask(login.error))}</p>'
    return f'<p class="flash">Signed in to {server}. The tokens are in the OS keychain.</p>'


_NOTIFY_APPS = {"telegram": "Telegram", "discord": "Discord", "slack": "Slack", "email": "Email"}


def _notify_card(n: Notify, can_test: bool) -> str:
    """One [[notify]] destination: where it sends, what it gets, its brief, and Send test."""
    app = _NOTIFY_APPS.get(n.connector, n.connector)
    head = (
        f'<div class="mcphead"><strong>{escape(_mask(n.ref))}</strong> '
        f'<span class="pill none">{escape(app)}</span> '
        f'<span class="muted">to {escape(_mask(n.where()))}</span></div>'
    )
    gets = [ALERT_KINDS[k] for k in ALERT_KINDS if k in n.alerts]
    lines = [head, "<ul>"]
    said = f"Gets: {'; '.join(gets)}" if gets else "Gets no alerts"
    lines.append(f"<li>{escape(said)}</li>")
    if n.takes_taps:
        how = "with Approve and Decline buttons" if n.approvals else "to read, without buttons"
        lines.append(f"<li>Tickets {how}</li>")
    elif "tickets" in n.alerts:
        lines.append("<li>Tickets to read, with where to approve them (no buttons)</li>")
    brief = f"{n.brief.at:%H:%M} New York time, {n.brief.days} days" if n.brief else "not sent here"
    lines.append(f"<li>Morning brief: {escape(brief)}</li></ul>")
    if can_test:
        lines.append(
            '<form method="post" action="/settings/notify/test" class="inline">'
            f'<input type="hidden" name="ref" value="{escape(n.ref)}">'
            '<button class="small">Send test</button></form>'
        )
    return f'<div class="card notifydest">{"".join(lines)}</div>'


def _mcp_server(v: ServerView, seen: str) -> str:
    tone, word = _MCP_STATUS.get(v.status, ("muted", v.status))
    name = escape(v.name)
    head = (
        f'<div class="mcphead"><strong>{name}</strong> <span class="{tone}">● {word}</span>'
        f' <span class="muted">{escape(v.transport)}: <code>{escape(_mask(v.where))}</code>'
        "</span></div>"
    )
    actions = []
    hidden = f'<input type="hidden" name="server" value="{name}">'
    if v.status in ("up", "down", "new", "idle"):
        label = "Reconnect" if v.status in ("up", "down") else "Connect"
        actions.append(
            f'<form method="post" action="/settings/mcp/reconnect" class="inline">{hidden}'
            f'<button class="small">{label}</button></form>'
        )
    if v.oauth:
        again = v.signed_in.startswith("signed in")
        actions.append(
            f'<span class="muted">{escape(v.signed_in)}</span>'
            f'<form method="post" action="/settings/mcp/login" class="inline">{hidden}'
            f'<button class="small">{"Sign in again" if again else "Sign in"}</button></form>'
        )
    lines = [head]
    if actions:
        lines.append(f'<div class="mcpacts">{" ".join(actions)}</div>')
    if v.error:
        lines.append(f'<p class="bad">{escape(_mask(v.error))}</p>')
    if v.secrets:
        found = ", ".join(
            f"<code>{escape(n)}</code> "
            + (
                f'<span class="bad">missing: run <code>opentrader mcp secret {name} '
                f"{escape(n)}</code></span>"
                if where == "missing"
                else f'<span class="muted">from {escape(where)}</span>'
            )
            for n, where in v.secrets
        )
        lines.append(f"<p>Secrets: {found}</p>")
    if v.read_only:
        lines.append(
            '<p class="muted">read_only is on: the agent gets only the tools the server marks '
            "read-only. It can't be turned off here."
            + (
                " Robinhood's order tools stay hidden: they would trade real money without "
                "opentrader's risk checks or journal."
                if v.robinhood
                else ""
            )
            + "</p>"
        )
    if v.wildcard is not None:
        lines.append(
            f'<p class="muted">tiers = {{ "*" = "{v.wildcard.value}" }}: every tool without '
            "its own tier runs at that tier.</p>"
        )
    if v.tools:
        rows = [_mcp_tool_row(v, t, seen) for t in v.tools]
        lines.append(_table(["Tool", "Tier", "Change"], rows))
    elif v.status == "up":
        lines.append('<p class="muted">The server lists no tools.</p>')
    return f'<div class="card mcp">{"".join(lines)}</div>'


def _mcp_tool_row(v: ServerView, t: Any, seen: str) -> list[str]:
    name = escape(t.name)
    if t.tier is None:
        return [f"<code>{name}</code>", f'<span class="muted">{escape(t.hidden)}</span>', ""]
    tone = "warn" if t.tier is Tier.TRADE else "good"
    hint = " · the server says it only reads" if t.read_only_hint else ""
    running = (
        f'<br><span class="warn">running as {t.running.value} until reconnected</span>'
        if t.running is not None
        else ""
    )
    tier = (
        f'<strong class="{tone}">{t.tier.value}</strong> '
        f'<span class="muted">{escape(t.source)}{hint}</span>{running}'
    )
    options = "".join(
        f'<option value="{x.value}"{" selected" * (x is t.tier)}>{x.value}</option>'
        for x in (Tier.TRADE, Tier.NOTIFY, Tier.ANALYZE, Tier.READ)
    )
    confirm = (
        _TRUST_BOX if t.can_loosen else '<span class="muted">can only be made stricter here</span>'
    )
    form = (
        '<form method="post" action="/settings/mcp/tier" class="inline tierform">'
        f'<input type="hidden" name="server" value="{escape(v.name)}">'
        f'<input type="hidden" name="tool" value="{name}">'
        f'<input type="hidden" name="seen" value="{escape(seen)}">'
        f'<select name="tier" aria-label="Tier for {name}">{options}</select>'
        f'{confirm}<button class="small">Save</button></form>'
    )
    return [f"<code>{name}</code>", tier, form]


def _settings_tabs(here: str) -> str:
    links = " · ".join(
        f'<strong class="chosen" aria-current="page">{name}</strong>'
        if href == here
        else f'<a href="{href}">{name}</a>'
        for href, name in _SETTINGS
    )
    return f'<p class="windows tabs"><a href="/settings">Settings</a>: {links}</p>'


# the opt-in for browser notifications: the script shows the button where it can work
_NOTIFY_CARD = (
    '<div class="card notify"><strong>Ticket notifications</strong><div class="muted">The tab\'s '
    "title counts the tickets waiting, as (2) Desk. A browser notification for each new ticket "
    "too, while a page of this UI is open (a ticket expires if nobody approves it):</div>"
    '<p><button type="button" class="small" data-notify hidden>Notify me of new tickets'
    '</button><span class="muted" data-notify-off> Needs JavaScript and a browser that '
    "shows notifications.</span></p></div>"
)

# a short word on what each risk limit does, for the form
_RISK_HELP = {
    "kill_switch": "true blocks every new order",
    "allow_live": "false turns live trading off for every account",
    "asset_classes": "equity, option, crypto",
    "symbols": "allow list; empty allows any symbol",
    "blocked_symbols": "never trade these",
    "market_hours_only": "NYSE regular session only",
    "market_closed_dates": "one-off closures, such as 2027-01-09",
    "max_order_notional": "dollars per order",
    "max_position_pct": "of equity, after the order",
    "max_daily_loss_pct": "of start-of-day equity; blocks new buys",
    "price_band_pct": "limit price from the latest quote",
    "check_quote_age": "refuse old quotes while the market is open",
    "max_spread_pct": "refuse market orders into a wider bid/ask spread",
    "market_gap_pct": "while closed, check market buys this far above the quote",
    "max_risk_per_trade_pct": "of equity, lost if the stop is hit",
    "require_stop_loss": "refuse buys without a stop-loss",
    "max_options_pct": "long option premium, of equity",
    "option_price_band_pct": "limit price from the midpoint",
    "max_crypto_pct": "crypto held and open buys, of equity",
    "crypto_stop_limit_pct": "a crypto stop-limit's limit, below its stop; more than 0, at most "
    f"{MAX_CRYPTO_STOP_LIMIT_PCT}",
    "reviewer_model": "provider:model; empty turns the reviewer off",
    "reviewer_mode": "advise shows its verdict; block also stops a reject",
    "reviewer_timeout_seconds": "0 waits 60s, or 180s for an Ollama model",
}


def _risk_form(current: RiskLimits, typed: dict[str, str]) -> str:
    numbers: list[str] = []
    switches: list[str] = []
    lists: list[str] = []
    reviewer: list[str] = []
    for name in riskfile.editable():
        value = typed.get(name, riskfile.form_value(current, name))
        words = escape(name.replace("_", " "))
        help_text = _RISK_HELP.get(name, "")
        default = getattr(current, name)
        if name == "reviewer_mode":
            options = "".join(
                f"<option{' selected' if value == v else ''}>{v}</option>"
                for v in ("advise", "block")
            )
            reviewer.append(
                f'<label>mode <select name="{name}">{options}</select>'
                f'<span class="muted">{escape(help_text)}</span></label>'
            )
        elif name == "reviewer_model":
            reviewer.append(
                f'<label>model <input name="{name}" value="{escape(value)}" maxlength="120" '
                'placeholder="off, or such as anthropic:claude-haiku-4-5">'
                f'<span class="muted">{escape(help_text)}</span></label>'
            )
        elif isinstance(default, bool):
            if name == "allow_live" and not current.allow_live:
                switches.append(
                    f'<label>{words} <span class="nowrap"><strong>false</strong></span>'
                    '<span class="muted">turned back on only in risk.toml</span></label>'
                )
                continue
            options = "".join(
                f"<option{' selected' if value == v else ''}>{v}</option>"
                for v in ("true", "false")
            )
            switches.append(
                f'<label>{words} <select name="{name}">{options}</select>'
                f'<span class="muted">{escape(help_text)}</span></label>'
            )
        elif isinstance(default, frozenset):
            lists.append(
                f'<label>{words} <input name="{name}" value="{escape(value)}" maxlength="500">'
                f'<span class="muted">{escape(help_text)}</span></label>'
            )
        else:
            cap = HARD_LIMITS.get(name)
            limit = f"at most {cap:,}" if cap is not None else ""
            sub = "; ".join(t for t in (help_text, limit) if t)
            field = (
                f'<label>{words} <input name="{name}" value="{escape(value)}" '
                f'inputmode="decimal" maxlength="20"><span class="muted">{escape(sub)}</span>'
                "</label>"
            )
            (reviewer if name in REVIEWER_KEYS else numbers).append(field)
    return (
        '<form method="post" action="/settings/risk/save" class="riskform">'
        f'<h2>Limits</h2><div class="grid">{"".join(numbers)}</div>'
        f'<h2>Switches</h2><div class="grid">{"".join(switches)}</div>'
        f'<h2>Lists</h2><div class="grid">{"".join(lists)}</div>'
        '<h2>Reviewer</h2><p class="muted">A second model reads each order ticket once the '
        "checks pass, before you approve it. Its reject or silence stops a standing rule "
        "from approving; in block mode its reject also blocks the order. Turning it off, or "
        "from block to advise, asks you to confirm.</p>"
        f'<div class="grid">{"".join(reviewer)}</div>'
        '<p><button class="primary">Save limits</button> '
        '<a href="/settings/risk">Undo my changes</a></p></form>'
    )


def _risk_review(token: str, plan: riskfile.RiskPlan) -> str:
    """The confirm step for a change that loosens a limit: what changes, and a box to tick."""
    rows = [
        [
            escape(c.name.replace("_", " ")),
            escape(c.old or "none"),
            escape(c.new or "none"),
            '<span class="bad">looser</span>' if c.looser else '<span class="good">tighter</span>',
        ]
        for c in plan.changes
    ]
    n = len(plan.loosens)
    return (
        '<div class="card confirm" role="alert"><p><strong>'
        f"This loosens {_count(n, 'limit')}.</strong> Orders the checks block today could go "
        "through. Nothing is saved until you confirm.</p>"
        f"{_table(['Limit', 'Now', 'New', ''], rows)}"
        '<form method="post" action="/settings/risk/confirm">'
        f'<input type="hidden" name="review" value="{escape(token)}">'
        f"{_LOOSEN_BOX}"
        '<button class="danger">Save the looser limits</button> '
        '<a href="/settings/risk">Cancel</a></form></div>'
    )


def _doctor_lines(lines: Sequence[tuple[str, str]]) -> str:
    tags = {"ok": ("good", "ok"), "warn": ("warn", "warn"), "fail": ("bad", "FAIL")}
    out = []
    for level, text in lines:
        if level == "note":
            out.append(f'<li class="note-line">{escape(text.strip())}</li>')
        else:
            tone, word = tags.get(level, ("muted", level))
            out.append(f'<li><span class="tag {tone}">{word}</span> {escape(text.strip())}</li>')
    return f'<ul class="doctor card">{"".join(out)}</ul>'


def _key_tone(where: str) -> str:
    if where.startswith("not set (optional)") or where == "needs no keys":
        return "muted"
    return "bad" if where.startswith(("not set", "not installed")) else "good"


def _event_id(text: str) -> str:
    """A journal id from the address, or "": ASCII digits, few enough for SQLite (isdigit()
    also takes "²", and int() then fails or overflows the query)."""
    return text if re.fullmatch(r"[0-9]{1,18}", text) else ""


def _remember(store: dict[str, Any], value: Any, keep: int = 20) -> str:
    """Keep `value` under a new token, and only the newest `keep` of them."""
    token = secrets.token_urlsafe(9)
    store[token] = value
    for old in list(store)[:-keep]:
        del store[old]
    return token


def _mask(text: str) -> str:
    """`text` with anything that looks like a key or token blanked out."""
    return _SECRET.sub("••••••", str(text))


def installed_packs_safe(where: Path) -> dict[str, dict[str, Any]]:
    try:
        return installed_packs(where)
    except PackError:
        return {}


_CHALLENGE_WORDS = {
    "running": "Running",
    "passed": "Passed",
    "failed": "Failed",
    "missed": "Missed the goal",
    "stopped": "Stopped early",
}


def _short_day(ts: datetime) -> str:
    """Oct 22: the market's day."""
    day = ts.astimezone(MARKET_TZ)
    return f"{day:%b} {day.day}"


def _challenge_card(s: ChallengeScore) -> str:
    c = s.challenge
    left = max((c.end - datetime.now(UTC)).days, 0)
    state = "Failed" if s.state == "failed" else f"{left} day{'s' * (left != 1)} left"
    tone = "bad" if s.state == "failed" else ("good" if s.goal_reached else "")
    note = ""
    if s.why:
        note = f'<p class="bad">Failed: {escape(s.why)}.</p>'
    elif s.goal_reached:
        note = '<p class="good">Goal reached. Keep to the rules until it ends to pass.</p>'
    more = "".join(f"<li>{escape(b)}</li>" for b in s.breaks[1:])
    trades = (
        f"{s.trades.trades} closed trade{'s' * (s.trades.trades != 1)}, "
        f"{s.trades.wins} won, P&amp;L {_signed(s.trades.pnl)}"
        if s.trades.trades
        else "No closed trades yet"
    )
    rules = "".join(f"<li>{escape(r)}</li>" for r in c.rules(MARKET_TZ))
    return f"""<section class="card challenge">
<h2>{escape(c.name)} <span class="muted">on {escape(c.account_ref)} · {state}</span></h2>
<div class="meter" role="progressbar" aria-label="progress to the goal"
  aria-valuemin="0" aria-valuemax="100" aria-valuenow="{s.progress:.0f}"><span
  class="{tone}" style="width: {s.progress:.0f}%"></span></div>
<p><strong class="{tone}">{s.return_pct:+.2f}%</strong> of +{c.goal_pct.normalize():f}% ·
equity ${s.equity:,.2f} · max drawdown {s.max_drawdown_pct:.2f}% · {trades}</p>
{note}{f'<ul class="bad">{more}</ul>' if more else ""}
<details><summary>Rules</summary><ul>{rules}</ul></details>
<form method="post" action="/challenges/stop"><input type="hidden" name="name"
  value="{escape(c.name)}"><button>Stop challenge</button></form>
</section>"""


def _empty(text: str) -> str:
    return f'<div class="empty">{escape(text)}</div>'


def _tile(label: str, value: str, sub: str = "") -> str:
    """`label` and `sub` hold HTML: callers escape what came from outside."""
    return (
        f'<div class="tile"><div class="label">{label}</div><div class="value">{value}</div>'
        f'<div class="sub">{sub}</div></div>'
    )


def _last(p: Position, quote: Quote | None) -> Decimal | None:
    """What closing would get: the last trade, else the bid for a long, the ask for a short."""
    last = None
    if quote is not None:
        last = quote.last or (quote.bid if p.quantity > 0 else quote.ask)
    if last is None and p.market_value is not None and p.quantity:
        last = p.market_value / p.quantity / multiplier(p.instrument)
    return last


def _stops(snap: Snapshot, symbol: str, long: bool) -> list[Order]:
    exit_side = Side.SELL if long else Side.BUY
    return [
        o
        for o in snap.open_orders
        if o.intent.instrument.symbol == symbol
        and o.intent.side == exit_side
        and o.intent.stop_price is not None
    ]


def _open_risk(snap: Snapshot) -> tuple[Decimal, int]:
    """Dollars lost if every protective stop filled at its price, and how many positions
    have no stop at all."""
    risk, bare = Decimal(0), 0
    for p in snap.positions:
        stops = _stops(snap, p.instrument.symbol, p.quantity > 0)
        if not stops:
            bare += 1
            continue
        last = _last(p, snap.quotes.get(p.instrument.symbol)) or p.avg_price
        stop = stops[0].intent.stop_price
        assert stop is not None
        risk += max((last - stop) * p.quantity, Decimal(0))
    return risk, bare


def _symbol_link(symbol: str) -> str:
    """A link to the symbol's page; an option contract links to its stock's page."""
    inst = resolve_instrument(symbol)
    s = escape(describe_contract(inst))
    return f'<a class="sym" href="/symbol?s={quote(underlying_of(inst))}">{s}</a>'


def _positions(snap: Snapshot, trade: bool = False) -> str:
    """The positions table. With `trade`, a long without a stop gets Add stop, and an option
    contract a Close (its stock's page has the option ticket)."""
    rows = []
    for p in snap.positions:
        symbol = p.instrument.symbol
        last = _last(p, snap.quotes.get(symbol))
        value = pnl = pct = ""
        if last is not None:
            mult = multiplier(p.instrument)
            gain = (last - p.avg_price) * p.quantity * mult
            cost = abs(p.quantity) * p.avg_price * mult
            tone = "good" if gain >= 0 else "bad"
            value = _money(abs(last * p.quantity * mult))
            pnl = f'<span class="{tone}">{_signed(gain)}</span>'
            pct = f'<span class="{tone}">{gain / cost:+.2%}</span>' if cost else ""
        stops = _stops(snap, symbol, p.quantity > 0)
        stop = f"{stops[0].intent.stop_price}" if stops else '<span class="bad">none</span>'
        option = p.instrument.option
        page = f"/symbol?s={quote(underlying_of(p.instrument))}"
        if not stops and trade and p.quantity > 0 and p.instrument.asset_class in _EXITS_ON:
            stop += f' <a class="btn" href="{page}&amp;exit=stop#exit">Add stop</a>'
        if option is not None:  # an option closes at a limit, on its stock's page
            close = (
                f'<a href="{page}&amp;opt={quote(symbol)}&amp;act=close#optticket">Close</a>'
                if trade
                else ""
            )
        else:
            close = f'<a href="/symbol?s={quote(symbol)}&amp;confirm=close">Close</a>'
        rows.append(
            [
                _symbol_link(symbol),
                f"{p.quantity.normalize():f}",
                f"{p.avg_price:,.2f}",
                f"{last:,.2f}" if last is not None else "",
                value,
                pnl,
                pct,
                stop,
                close,
            ]
        )
    head = ["Symbol", "Shares", "Average", "Last", "Value", "P&L", "P&L %", "Stop", ""]
    return _table(head, rows, num=(1, 2, 3, 4, 5, 6, 7)).replace(
        '<td data-label=""><a href="/symbol?s=', '<td class="act" data-label=""><a href="/symbol?s='
    )


def _orders(orders: Sequence[Order], back: str, changes: dict[str, str] | None = None) -> str:
    """Open orders with Cancel, and Change stop or Change target on the exit orders in
    `changes` (order id: "stop" or "target")."""
    rows = []
    for o in orders:
        row = _order_row(o)
        what = (changes or {}).get(o.order_id)
        change = ""
        if what:
            page = quote(o.intent.instrument.symbol)
            href = f"/symbol?s={page}&amp;exit={what}&amp;order={quote(o.order_id)}#exit"
            change = f'<a class="btn" href="{href}">Change {what}</a> '
        row.append(
            f'{change}<form method="post" action="/orders/cancel" class="inline">'
            f'<input type="hidden" name="order" value="{escape(o.order_id)}">'
            f'<input type="hidden" name="back" value="{escape(back)}">'
            f"{_LIVE_CANCEL if is_live_ref(o.intent.account_ref) else ''}"
            '<button class="small">Cancel</button></form>'
        )
        rows.append(row)
    head = ["Order", "Side", "Shares", "Symbol", "Type", "Status", ""]
    return _table(head, rows, num=(2,))


def _order_text(item: InboxItem) -> str:
    i = item.intent
    how = limit_words(i) if i.limit_price is not None else i.order_type.value
    return f"{i.side.value.upper()} {i.quantity.normalize():f} {describe_intent(i)} {how}"


def _order_row(o: Order) -> list[str]:
    i = o.intent
    kind = {
        OrderType.MARKET: "market",
        OrderType.LIMIT: limit_words(i),
        OrderType.STOP: f"stop {i.stop_price}",
        OrderType.STOP_LIMIT: f"stop {i.stop_price} limit {i.limit_price}",
    }.get(i.order_type, i.order_type.value)
    return [
        f'<span class="muted">{escape(o.order_id)}</span>',
        escape(i.side.value),
        f"{(i.quantity - o.filled_quantity).normalize():f}",
        _spread_link(i) if i.legs else _symbol_link(i.instrument.symbol),
        escape(kind),
        escape(o.status.value),
    ]


def _spread_link(i: OrderIntent) -> str:
    """A spread as a link to its stock's page, its legs in the hover text."""
    page = quote(underlying_of(i.instrument))
    return (
        f'<a class="sym" href="/symbol?s={page}" title="{escape(describe_legs(i))}">'
        f"{escape(describe_intent(i))}</a>"
    )


def _link_ticket(ticket_id: str | None) -> str:
    t = escape(ticket_id or "")
    return f'<a href="/journal?ticket={quote(ticket_id or "")}">{t}</a>'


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
