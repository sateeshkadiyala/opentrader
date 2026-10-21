"""The local web UI: `opentrader ui` serves the desk to a browser on this machine.

Three panes, like a chat app: pages on the left, the open page in the middle, and a chat with
the agent on the right. The pages cover the account and positions, the inbox (approve or
decline tickets), signals, the journal, results and risk limits. Nothing here can do more
than the CLI can: approving a ticket goes through the same claim, re-check and price-drift
guard as a Telegram tap, new signals wait for `opentrader run` like ones from `opentrader
signal`, and the chat is `opentrader chat`, with its order prompts as buttons.

It listens on 127.0.0.1 only, and every request needs the session key from the link that
`opentrader ui` prints, kept in a strict same-site cookie. Requests whose Host header isn't
this machine are refused, so a web page can't reach the UI by rebinding a domain name to
127.0.0.1. The pages are plain HTML from the standard library, and work without scripts; one
small script of our own (no others may load) keeps the chat live.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from ..backtest import STRATEGIES, BacktestError, BacktestStore, journal_signals, symbols_from
from ..core.models import (
    Account,
    Bar,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    Signal,
)
from ..core.options import describe_contract, multiplier, resolve_instrument, underlying_of
from ..core.serialize import order_from_json
from ..governance.calendar import MARKET_TZ, MarketCalendar
from ..governance.live import is_live_ref
from ..journal import Journal, JournalEvent, trade_results
from ..triggers.inbox import Inbox, InboxItem
from ..triggers.notify import PlaceTicket
from ..triggers.signals import SignalQueue, manual_signal
from .charts import responsive_chart, sparkline
from .chat import ChatState, ChatSummary, Entry, WebChat, missing_key, order_card, shorten
from .markdown import render as markdown
from .runner import RunnerState, SignalRunner

COOKIE = "opentrader_ui"
MAX_FORM = 8 * 1024
# a ticker (BRK.B, or BRK-B as Yahoo writes it), or a crypto pair such as BTC/USD
SYMBOL = re.compile(r"^(?:[A-Z][A-Z0-9.-]{0,9}|[A-Z0-9]{2,10}/USD)$")
REPORT_DAYS = {"7": 7, "30": 30, "0": 0, "all": 0}
QUIET_KINDS = {"model_turn", "tool_run", "session_start", "equity_snapshot"}
# what the broker hooks say about an order, to put in words from the journal's record of it
_ORDER_IS = re.compile(r"(?:Placed: |Closing \S+: )?[Oo]rder (\S+) is ([a-z_]+)\.")
_ORDER_DONE = re.compile(r"^(?:Bought|Sold|Order to|Cancelled the order|The broker rejected)")


@dataclass(frozen=True)
class Snapshot:
    """What the broker says right now. `error` explains a missing account."""

    account: Account | None = None
    positions: Sequence[Position] = ()
    quotes: dict[str, Quote] = field(default_factory=dict)
    open_orders: Sequence[Order] = ()
    error: str | None = None


@dataclass(frozen=True)
class SymbolData:
    """A quote and daily bars for one symbol's page. `error` explains what's missing."""

    quote: Quote | None = None
    bars: Sequence[Bar] = ()
    error: str | None = None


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
        symbol_data: Callable[[str], SymbolData] | None = None,
        cancel: Callable[[str], str] | None = None,
        close: Callable[..., str] | None = None,  # close(symbol, live_ok=False)
        models: Sequence[str] = (),
        playbooks: Sequence[str] = (),
        runner: SignalRunner | None = None,
        backtest: Callable[[BacktestRequest], str] | None = None,
        backtests: BacktestStore | None = None,
        broker_mode: Callable[[], str | None] | None = None,
        automation_path: str | None = None,
        key: str | None = None,
        port: int = 0,
    ) -> None:
        self.journal = journal
        self.chat = chat
        self.symbol_data = symbol_data
        self.cancel = cancel
        self.close = close
        self.models = models
        self.playbooks = playbooks
        self.runner = runner
        self.backtest = backtest
        self.backtests = backtests
        self.broker_mode = broker_mode
        self.automation_path = automation_path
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
        self, method: str, target: str, headers: dict[str, str], body: bytes = b""
    ) -> Response:
        url = urlsplit(target)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        if not self._local_host(headers.get("host", "")):
            return Response(403, "this UI only answers to 127.0.0.1 or localhost")
        if url.path == "/login":
            if hmac.compare_digest(query.get("key", ""), self.key):
                cookie = f"{COOKIE}={self.key}; HttpOnly; SameSite=Strict; Path=/"
                return Response(303, "", (("Location", "/"), ("Set-Cookie", cookie)))
            return Response(401, _page("Locked", _LOCKED))
        if not hmac.compare_digest(_cookie(headers.get("cookie", "")), self.key):
            return Response(401, _page("Locked", _LOCKED))
        if method == "GET":
            return self._get(url.path, query)
        if method != "POST":
            return Response(405, "method not allowed")
        origin = headers.get("origin")
        if origin and not self._local_host(urlsplit(origin).netloc):
            return Response(403, "cross-site form refused")
        if len(body) > MAX_FORM:
            return Response(413, "form too large")
        form = {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        if url.path == "/backtest/run":
            return self._run_backtest(form)
        resp = self._post(url.path, form)
        if headers.get("x-opentrader") == "fetch" and resp.status == 303:
            # the chat script posts in the background: no page to load, just the note
            location = dict(resp.headers).get("Location", "")
            note = parse_qs(urlsplit(location).query).get("msg", [""])[-1]
            return Response(200, json.dumps({"msg": note}), (), "application/json")
        return resp

    def _local_host(self, host: str) -> bool:
        name, _, port = host.rpartition(":") if ":" in host else (host, "", "")
        if name not in ("127.0.0.1", "localhost"):
            return False
        return not self.port or port == str(self.port)

    def _pages(self) -> dict[str, Callable[[dict[str, str]], tuple[str, str]]]:
        return {
            "/": self._dashboard,
            "/inbox": self._inbox,
            "/signals": self._signals,
            "/journal": self._journal,
            "/report": self._report,
            "/risk": self._risk,
            "/symbol": self._symbol,
            "/activity": self._activity,
            "/backtest": self._backtest,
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
        page = self._pages().get(path)
        if page is None:
            return Response(404, _page("Not found", "<p>No such page.</p>"))
        title, html = page(query)
        flash = query.get("msg")
        if flash:
            html = f'<p class="flash">{escape(flash)}</p>' + html
        halted = self.halt_path.exists()
        if halted:
            html = _HALTED + html
        here = self._safe_back(f"{path}?s={query.get('s', '')}") if path == "/symbol" else path
        waiting = len(self.inbox.pending(datetime.now(UTC)))
        chats: list[ChatSummary] = []
        chat = ""
        if self.chat is not None:
            state = self.chat.state()
            chats = self.chat.chats()
            chat = _chat_pane(
                state,
                here,
                self.models,
                self.playbooks,
                _chat_items(chats, self.chat, here, sheet=True),
            )
        live = path in ("/", "/inbox", "/activity")
        loop = self.runner.state() if self.runner is not None else None
        mode = self.broker_mode() if self.broker_mode is not None else None
        side = _side(path, waiting, halted, chats, self.chat, here, loop, mode)
        return Response(200, _page(title, html, side=side, chat=chat, live=live))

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
            text = self._order_words(self.place(item, "web:local", **extra))
            return _back("/inbox", text if _ORDER_DONE.match(text) else f"{what}: {text}")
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
        if path == "/signals/new":
            return self._new_signal(form)
        back = self._safe_back(form.get("back", "/"))
        if path in ("/signals/start", "/signals/stop") and self.runner is not None:
            done = self.runner.start() if path == "/signals/start" else self.runner.stop()
            return _back("/activity", done)
        if path == "/orders/cancel" and self.cancel is not None:
            return _back(back, self._order_words(self.cancel(form.get("order", "")[:100])))
        if path == "/positions/close" and self.close is not None:
            symbol = form.get("symbol", "").strip().upper()
            if not SYMBOL.match(symbol):
                return _back(back, "That isn't a symbol.")
            extra = {"live_ok": True} if form.get("real_money") == "1" else {}
            return _back(f"/symbol?s={symbol}", self._order_words(self.close(symbol, **extra)))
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
            if path == "/chat/settings":
                playbook = form.get("playbook") or None
                if playbook is not None and playbook not in self.playbooks:
                    return _back(back, "That playbook isn't installed.")
                return _back(back, chat.configure(form.get("model"), playbook))
        return Response(404, _page("Not found", "<p>No such action.</p>"))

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
        symbol = form.get("symbol", "").strip().upper()
        if not SYMBOL.match(symbol):
            return _back(
                "/signals", "A symbol is letters, digits, dots and dashes, such as AAPL or BRK-B."
            )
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
        return _back(
            "/signals", f"Queued {side.value} {symbol}. The signal loop hands it to the agent."
        )

    # -- pages ---------------------------------------------------------------------------
    def _dashboard(self, query: dict[str, str]) -> tuple[str, str]:
        now = datetime.now(UTC)
        session = self.calendar.session(now)
        market = "open" if session.open else "closed"
        why = f" ({escape(session.reason)})" if session.reason else ""
        halted = self.halt_path.exists()
        switch = (
            '<form method="post" action="/resume" class="switch"><span class="bad">Kill switch '
            "on: no new orders.</span> <button>Resume trading</button></form>"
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
        if snap.account is None:
            parts.append(f'<p class="bad">No account: {escape(snap.error or "no broker")}</p>')
        else:
            parts.append(self._tiles(snap, now))
            parts.append("<h2>Positions</h2>")
            parts.append(_positions(snap) if snap.positions else _empty("No open positions."))
            if snap.open_orders:
                parts.append("<h2>Open orders</h2>")
                parts.append(_orders(snap.open_orders, "/"))
        waiting = self.inbox.pending(now)
        if waiting:
            parts.append(
                f'<p class="flash"><a href="/inbox">{len(waiting)} ticket'
                f"{'s' * (len(waiting) != 1)} waiting for you</a></p>"
            )
        month = trade_results(self.journal, since=now - timedelta(days=30)).summary
        rate = f", {month.win_rate:.0f}% won" if month.win_rate is not None else ""
        parts.append(
            f'<p class="muted">Last 30 days: {_count(month.trades, "closed trade")}{rate}, P&amp;L '
            f'{_signed(month.pnl)}. <a href="/report">Results</a></p>'
        )
        return "Desk", "\n".join(parts)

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
        data = self.symbol_data(symbol) if self.symbol_data else SymbolData(error="no data")
        snap = self.snapshot()
        position = next((p for p in snap.positions if p.instrument.symbol == symbol), None)
        orders = [o for o in snap.open_orders if o.intent.instrument.symbol == symbol]
        parts = []
        bars = list(data.bars)
        last = None
        if data.quote is not None:
            last = data.quote.last or data.quote.bid or data.quote.ask
        if last is None and bars:
            last = bars[-1].close
        if last is not None:
            change = ""
            if len(bars) >= 2:
                prev = bars[-2].close if bars[-1].close == last else bars[-1].close
                if prev:
                    move = last - prev
                    cls = "good" if move >= 0 else "bad"
                    change = (
                        f'<span class="{cls}">{"+" if move >= 0 else "-"}{abs(move):,.2f} '
                        f"({move / prev:+.2%})</span>"
                    )
            parts.append(f'<div class="quote"><span class="big">{last:,.2f}</span> {change}</div>')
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
        if bars:
            recent = bars[-130:]
            chart = responsive_chart([b.ts for b in recent], [b.close for b in recent], levels[:5])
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
        parts.append("<h2>Position</h2>")
        if position is None:
            parts.append(_empty(f"You don't hold {symbol}."))
        else:
            parts.append(_positions(Snapshot(snap.account, [position], snap.quotes, orders)))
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
        if orders:
            parts.append("<h2>Open orders</h2>")
            parts.append(_orders(orders, f"/symbol?s={symbol}"))
        mentions = []
        needle = f'"{symbol}"'
        for e in self.journal.events(newest_first=True, limit=600):
            if e.kind in QUIET_KINDS:
                continue
            if needle in json.dumps(e.payload, default=str):
                mentions.append(e)
            if len(mentions) >= 15:
                break
        parts.append("<h2>History</h2>")
        parts.append(
            _table(
                ["When", "What", "Ticket", "Detail"],
                [
                    [
                        _when(e.ts),
                        escape(e.kind),
                        _link_ticket(e.ticket_id) if e.ticket_id else "",
                        escape(self.describe(e)),
                    ]
                    for e in mentions
                ],
            )
            if mentions
            else _empty(f"Nothing in the journal about {symbol} yet.")
        )
        return symbol, "\n".join(parts)

    def _activity(self, query: dict[str, str]) -> tuple[str, str]:
        if self.runner is None:
            return "Activity", _empty(
                "The signal loop is off in this UI (--no-signals). Run `opentrader run` in a "
                "terminal to turn signals into inbox tickets."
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
            where = escape(self.automation_path or "~/.opentrader/automation.toml")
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
        lines = "\n".join(state.lines[-200:]) or "Nothing yet."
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
        if not pending:
            parts.append(_empty("Nothing waiting. Tickets from signals and jobs show up here."))
        for item in pending:
            parts.append(self._ticket_card(item, now))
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
        handled = {
            e.payload["signal_id"]: e.payload for e in self.journal.events(kind="signal_handled")
        }
        rows = []
        for e in self.journal.events(kind="signal", newest_first=True, limit=50):
            s = e.payload["signal"]
            done = handled.get(s["signal_id"])
            plan = " ".join(f"{k} {s[k]}" for k in ("entry", "stop") if s.get(k) is not None) + (
                f" targets {', '.join(map(str, s['targets']))}" if s.get("targets") else ""
            )
            outcome = "waiting for the signal loop"
            if done:
                tickets = ", ".join(done.get("tickets") or [])
                outcome = f"tickets {tickets}" if tickets else str(done.get("outcome", ""))
            rows.append(
                [
                    _when(e.ts),
                    escape(s.get("source", "")),
                    escape(f"{s.get('side') or 'idea'} {s['instrument']['symbol']}"),
                    escape(plan),
                    escape(s.get("author") or ""),
                    _clipped(outcome, 120),
                ]
            )
        form = """
<h2>Hand the agent a trade idea</h2>
<form method="post" action="/signals/new" class="grid">
  <label>Symbol <input name="symbol" required maxlength="10" placeholder="AAPL"></label>
  <label>Side <select name="side"><option>buy</option><option>sell</option></select></label>
  <label>Entry <input name="entry" inputmode="decimal"></label>
  <label>Stop <input name="stop" inputmode="decimal"></label>
  <label>Targets <input name="targets" placeholder="230 240"></label>
  <label>Note <input name="note" maxlength="500"></label>
  <button>Queue signal</button>
</form>"""
        table = (
            _table(["When", "Source", "Call", "Plan", "Author", "Outcome"], rows)
            if rows
            else _empty("No signals yet. Queue an idea above, or connect a source on Activity.")
        )
        return "Signals", form + "<h2>Recent signals</h2>" + table

    def _journal(self, query: dict[str, str]) -> tuple[str, str]:
        ticket = query.get("ticket") or None
        everything = query.get("all") == "1"
        events = self.journal.events(
            ticket_id=ticket, newest_first=True, limit=None if ticket else 400
        )
        if not everything:
            events = [e for e in events if e.kind not in QUIET_KINDS]
        rows = [
            [
                _when(e.ts),
                escape(e.kind),
                _link_ticket(e.ticket_id) if e.ticket_id else "",
                escape(self.describe(e)),
            ]
            for e in events[:150]
        ]
        switch = (
            '<a href="/journal">Hide model turns</a>'
            if everything
            else '<a href="/journal?all=1">Show model turns and tool runs</a>'
        )
        head = f"<p>Everything for ticket {escape(ticket)}.</p>" if ticket else f"<p>{switch}</p>"
        if not rows:
            return "Journal", head + _empty(
                f"Nothing recorded for ticket {ticket}."
                if ticket
                else "Nothing in the journal yet. Orders, signals, approvals and halts show up "
                "here as they happen."
            )
        return "Journal", head + _table(["When", "What", "Ticket", "Detail"], rows)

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
        parts = [f'<p class="windows">Results for {window}. {choices}</p>']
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

    def _risk(self, query: dict[str, str]) -> tuple[str, str]:
        try:
            limits = self.limits()
        except Exception as exc:
            return "Risk", f'<p class="bad">Can\'t read the risk settings: {escape(str(exc))}</p>'
        rows = [[escape(k.replace("_", " ")), escape(v)] for k, v in limits.items()]
        note = "<p>Change these in risk.toml; the hard caps in `opentrader risk` still apply.</p>"
        return "Risk limits", note + _table(["Limit", "Value"], rows)


# -- the server ---------------------------------------------------------------------------


class WebServer:
    def __init__(self, app: WebApp, port: int = 8700) -> None:
        self.app = app

        class Handler(BaseHTTPRequestHandler):
            timeout = 30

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
                try:
                    resp = app.handle(method, self.path, headers, body)
                except Exception as exc:  # show it, don't drop the connection
                    resp = Response(
                        500,
                        _page("Error", f"<p>{escape(type(exc).__name__)}: {escape(str(exc))}</p>"),
                    )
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

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.httpd.daemon_threads = True
        app.port = self.port

    @property
    def port(self) -> int:
        return int(self.httpd.server_address[1])

    @property
    def login_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/login?key={quote(self.app.key)}"

    def start(self) -> None:
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


# -- html ---------------------------------------------------------------------------------

_LOCKED = (
    "<p>Open the link that <code>opentrader ui</code> printed in your terminal. "
    "It carries this session's key.</p>"
)

_CSS = """
/* --faint is for small print: at least 4.5:1 on the cards, the page and the sidebar */
:root { --bg: #fbfbf9; --fg: #1c1c1a; --muted: #6e6d68; --faint: #6c6b66; --line: #e6e5df;
  --card: #ffffff; --side: #f4f3ef; --hover: #ebeae4; --accent: #2f5bd3; --accent-soft: #e8eefc;
  --good: #1e7b45; --good-soft: #e6f4ea; --bad: #b42318; --bad-soft: #fdecea;
  --warn: #9a5b00; --warn-soft: #fdf3e1; --focus: #2f5bd3;
  --shadow: 0 1px 2px rgba(20, 20, 18, .05), 0 1px 1px rgba(20, 20, 18, .03); }
@media (prefers-color-scheme: dark) {
  :root { --bg: #1b1b1a; --fg: #ecebe6; --muted: #a3a29b; --faint: #93928b; --line: #32322f;
    --card: #222220; --side: #161615; --hover: #2c2c29; --accent: #8aa8f5;
    --accent-soft: #24304d; --good: #6fcf97; --good-soft: #1d3326; --bad: #f2877c;
    --bad-soft: #3d2220; --warn: #e0a54a; --warn-soft: #3a2e1a; --focus: #8aa8f5;
    --shadow: none; } }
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
.quote { display: flex; align-items: baseline; gap: 12px; margin: -6px 0 12px; }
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
.windows .chosen { color: var(--fg); border-bottom: 2px solid var(--accent); }
.dot.warn { color: var(--warn); }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 14px 16px; margin: 10px 0; box-shadow: var(--shadow); }
.card .order { font-weight: 600; } .muted { color: var(--muted); font-size: 13px; }
.confirm { border-color: var(--bad); }
.flash { background: var(--accent-soft); border-radius: 10px; padding: 9px 14px; margin: 0 0 16px; }
.halted { background: var(--bad-soft); color: var(--bad); border: 1px solid var(--bad);
  border-radius: 10px; padding: 9px 14px; margin: 0 0 16px; }
.halted a { color: inherit; font-weight: 600; }
.good { color: var(--good); } .bad { color: var(--bad); } .warn { color: var(--warn); }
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
.settings form { position: absolute; z-index: 5; left: 0; right: -60px; top: 26px;
  background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 12px;
  display: flex; flex-direction: column; gap: 10px; box-shadow: 0 8px 24px rgba(0, 0, 0, .12); }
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
.tk .done { font-weight: 600; font-size: 13px; }
.tk form { display: flex; gap: 8px; margin: 0; }
.tk pre { white-space: pre-wrap; overflow-wrap: anywhere; margin: 0 0 10px;
  font: 12.5px/1.45 ui-monospace, Menlo, Consolas, monospace; }
.tk.inboxcard { background: var(--card); box-shadow: var(--shadow); margin: 10px 0;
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
  .chat-head .settings form { right: 0; } }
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

_NAV = [
    ("/", "Desk"),
    ("/inbox", "Inbox"),
    ("/signals", "Signals"),
    ("/activity", "Activity"),
    ("/journal", "Journal"),
    ("/report", "Results"),
    ("/backtest", "Backtest"),
    ("/risk", "Risk"),
]

# Our one script: send chat messages and answers in the background, poll the chat while the
# agent works, and refresh the open page now and then. Every page works without it. A
# message the UI refuses (the chat is busy, or used its budget) goes back in the box, with
# the reason under it. The chat poll also carries the kill switch, so a halt set from the
# CLI or Telegram shows on any open page. A note after an action (?msg=) is dropped from the
# address, so a reload or a refresh doesn't show it again; buttons that post a form are
# disabled after the first click; and nothing polls while the tab is hidden.
_SCRIPT = r"""(() => {
  const log = document.getElementById("log");
  const form = document.getElementById("compose");
  const center = document.querySelector(".center");
  const headers = {"X-Opentrader": "fetch"};
  let version = log ? log.dataset.v : null;
  let busy = log ? log.dataset.busy === "1" : false;
  let timer = null;
  let refreshed = Date.now();
  const open = new Set();

  // the note is on the page now; keep it out of the address, history and later refreshes
  const url = new URL(location.href);
  if (url.searchParams.has("msg")) {
    url.searchParams.delete("msg");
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

  async function refreshCenter() {
    refreshed = Date.now();
    if (!center || center.contains(document.activeElement)) return;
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
      const r = await fetch(action, {method: "POST", headers, body: new URLSearchParams(data)});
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

  const live = center && center.dataset.live === "1";
  if (live) setInterval(() => { if (!document.hidden) refreshCenter(); }, 30000);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    if (log && !timer) poll();
    if (live && Date.now() - refreshed > 30000) refreshCenter();
  });
})();
"""


def _page(title: str, body: str, *, side: str = "", chat: str = "", live: bool = False) -> str:
    solo = "" if side else " solo"
    script = '<script src="/app.js"></script>' if chat or side else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)} · opentrader</title><style>{_CSS}</style></head>"
        f'<body><div class="app{solo}">{side}'
        f'<main class="center" data-live="{int(live)}"><div class="inner">'
        f"<h1>{escape(title)}</h1>{body}</div></main>{chat}</div>{script}</body></html>"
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
) -> str:
    links = []
    for href, name in _NAV:
        badge = ""
        if href == "/inbox" and waiting:
            label = f"{_count(waiting, 'ticket')} waiting"
            badge = f'<span class="badge" aria-label="{label}" title="{label}">{waiting}</span>'
        cls = ' class="here" aria-current="page"' if href == here else ""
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
            f'<ul class="chats">{_chat_items(chats, chat, back)}</ul>'
        )
    pill = (
        f'<span class="pill {"live" if mode == "live" else ""}">{escape(mode)}</span>'
        if mode
        else '<span class="pill none" title="The broker could not be opened">no broker</span>'
    )
    return (
        f'<aside class="side"><div class="brand"><strong>opentrader</strong>{pill}</div>'
        f'{search}<nav>{"".join(links)}</nav>{convo}<div class="status">{status}</div></aside>'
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
) -> str:
    """The chat. `chats` is the list of saved chats (HTML), shown in the pane on a phone,
    where the sidebar's list doesn't fit."""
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
    warn = (
        f'<p class="nokey-note">{escape(uses or "")} needs {escape(nokey)}, which isn\'t '
        "set: replies will fail. Set it before starting <code>opentrader ui</code>, or pick "
        "another model.</p>"
        if nokey
        else ""
    )
    settings = f"""<details class="settings"><summary title="The model the next reply uses">\
<span class="model">{model}</span>{flag}</summary>
    <form method="post" action="/chat/settings{_SHEET}">{back_field}
      <label>Model <input name="model" list="models" value="{escape(state.model or "")}"
        placeholder="{escape(uses or "provider:model")}" maxlength="100"
        autocomplete="off"></label>
      <datalist id="models">{options}</datalist>
      {warn}
      <label>Playbook <select name="playbook">{books}</select></label>
      <button class="primary">Use for this chat</button>
      <span class="muted">The chat keeps its history when you switch. New chat starts on the
        default again.</span>
    </form></details>"""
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
        parts.append(_chat_entry(e))
    fold()
    if state.busy:
        label = "Stopping" if state.stopping else "Working"
        parts.append(
            f'<div class="typing" role="status" aria-label="{label}">'
            "<span></span><span></span><span></span></div>"
        )
    return "".join(parts)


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


def _ticket_body(e: Entry) -> str:
    return _card_body(e.card) if e.card else f"<pre>{escape(e.text)}</pre>"


def _card_body(c: dict[str, str]) -> str:
    """A ticket card's head, order, figures and checks (see `chat.order_card`)."""
    side = c["side"]
    facts = [
        ("Price", c.get("price")),
        ("Cost", c.get("est")),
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
    return (
        f'<div class="head"><span>Order ticket · {escape(c["account"])}{book}</span>'
        f"<span>{escape(c['ticket'])}</span></div>"
        f'<div class="what"><span class="side-{side.lower()}">{escape(side)}</span> '
        f'{escape(c["qty"])} <a class="sym" href="/symbol?s={symbol}">{symbol}</a> '
        f'<span class="muted">{escape(c["how"])}</span></div>'
        f"<dl>{dl}</dl>{why}"
        f'<div class="muted" style="margin:0 0 10px">{escape(c["checks"])}{pct}</div>'
    )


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
        head = ["Opened", "Closed", "Symbol", "Shares", "Entry", "Exit", "P&L", "R", "Exit by"]
        rows = [_backtest_trade(t) for t in reversed(trades[-200:])]
        parts.append("<h2>Latest trades</h2>")
        parts.append(_table(head, rows[:15], num=(3, 4, 5, 6, 7)))
        if len(rows) > 15:
            parts.append(
                f'<details class="help"><summary>All {len(rows)} trades</summary>'
                f"{_table(head, rows, num=(3, 4, 5, 6, 7))}</details>"
            )
    else:
        parts.append(_empty("No trades: the strategy never bought in this period."))
    return "\n".join(parts)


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


def _positions(snap: Snapshot) -> str:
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
                f'<a href="/symbol?s={quote(symbol)}&amp;confirm=close">Close</a>',
            ]
        )
    head = ["Symbol", "Shares", "Average", "Last", "Value", "P&L", "P&L %", "Stop", ""]
    return _table(head, rows, num=(1, 2, 3, 4, 5, 6, 7)).replace(
        '<td data-label=""><a href="/symbol?s=', '<td class="act" data-label=""><a href="/symbol?s='
    )


def _orders(orders: Sequence[Order], back: str) -> str:
    rows = []
    for o in orders:
        row = _order_row(o)
        row.append(
            '<form method="post" action="/orders/cancel" class="inline">'
            f'<input type="hidden" name="order" value="{escape(o.order_id)}">'
            f'<input type="hidden" name="back" value="{escape(back)}">'
            '<button class="small">Cancel</button></form>'
        )
        rows.append(row)
    head = ["Order", "Side", "Shares", "Symbol", "Type", "Status", ""]
    return _table(head, rows, num=(2,))


def _order_text(item: InboxItem) -> str:
    i = item.intent
    how = f"limit {i.limit_price}" if i.limit_price is not None else i.order_type.value
    return (
        f"{i.side.value.upper()} {i.quantity.normalize():f} {describe_contract(i.instrument)} {how}"
    )


def _order_row(o: Order) -> list[str]:
    i = o.intent
    kind = {
        OrderType.MARKET: "market",
        OrderType.LIMIT: f"limit {i.limit_price}",
        OrderType.STOP: f"stop {i.stop_price}",
        OrderType.STOP_LIMIT: f"stop {i.stop_price} limit {i.limit_price}",
    }.get(i.order_type, i.order_type.value)
    return [
        f'<span class="muted">{escape(o.order_id)}</span>',
        escape(i.side.value),
        f"{(i.quantity - o.filled_quantity).normalize():f}",
        _symbol_link(i.instrument.symbol),
        escape(kind),
        escape(o.status.value),
    ]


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


def _cookie(header: str) -> str:
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return value
    return ""


def _back(path: str, message: str) -> Response:
    joiner = "&" if "?" in path else "?"
    location = f"{path}{joiner}msg={quote(message)}" if message else path
    return Response(303, "", (("Location", location),))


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
    what = f"{qty} {describe_contract(i.instrument)}"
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
        OrderType.LIMIT: f" (limit {i.limit_price})",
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
