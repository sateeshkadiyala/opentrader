"""The state every page of the web app shares."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable, Sequence
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ...backtest import BacktestStore
from ...core.serialize import order_from_json
from ...governance import riskfile
from ...governance.calendar import MarketCalendar
from ...governance.risk import RiskLimits
from ...governance.standing import StandingRules
from ...governance.usage import (
    UsageMeter,
)
from ...journal import Journal, JournalEvent
from ...triggers.inbox import Inbox
from ...triggers.notify import ChangeTicket, PlaceTicket
from ...triggers.signals import SignalQueue
from ..chat import (
    WebChat,
)
from ..connectors_ui import ConnectorsPanel
from ..kits_ui import KitPanel
from ..market_ui import MarketPanel
from ..mcp_ui import McpPanel
from ..remote import RemoteAuth
from ..runner import SignalRunner
from ..strategy_ui import StrategyPanel
from ..trading import UiTrader
from .common import (
    _ORDER_IS,
    REVIEW_FOR,
    SYMBOL,
    BacktestRequest,
    Draft,
    Snapshot,
    SymbolData,
    _event_name,
    _link_ticket,
    _order_sentence,
    _when,
)
from .frame import MOVED, Strategies, StrategyCard
from .parts import _table


class AppBase:
    """What every page shares: the app's state, and helpers more than one group of pages
    uses."""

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
        teams: Sequence[str] = (),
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
        market: MarketPanel | None = None,
        kits: KitPanel | None = None,
        strategies: Strategies | None = None,
        strategy_pages: StrategyPanel | None = None,
        change: ChangeTicket | None = None,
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
        self.teams = teams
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
        self.market = market  # the Marketplace; None: off here
        self.kits = kits  # starter kits on Get started; None: off here
        self.strategies = strategies  # the switcher's strategies; None: no switcher
        self.strategy_pages = strategy_pages  # the strategy page, New strategy; None: off
        self.change = change  # Change on a waiting ticket; None: only approve or reject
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

    def _pages(self) -> dict[str, Callable[[dict[str, str]], tuple[str, str]]]:
        """Every page by its path: `WebApp` has them all."""
        raise NotImplementedError

    def _safe_back(self, back: str) -> str:
        """Where a form returns to: one of our pages, never another site."""
        url = urlsplit(back or "/")
        if url.path in MOVED and not (url.scheme or url.netloc):
            url = url._replace(path=MOVED[url.path])
        if url.scheme or url.netloc or url.path not in self._pages():
            return "/"
        symbol = parse_qs(url.query).get("s", [""])[-1]
        return f"/symbol?s={symbol}" if url.path == "/symbol" and SYMBOL.match(symbol) else url.path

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

    def _strategy_title(self) -> str:
        if self.strategies is None:
            return ""
        return StrategyCard(self.strategies.current(), "").title

    def _event_table(self, events: Sequence[JournalEvent]) -> str:
        return _table(
            ["When", "What", "Ticket", "Detail"],
            [
                [
                    f'<span class="nowrap">{_when(e.ts)}</span>',
                    escape(_event_name(e.kind)),
                    _link_ticket(e.ticket_id) if e.ticket_id else "",
                    escape(self.describe(e)),
                ]
                for e in events
            ],
        )
