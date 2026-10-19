"""The local web UI: `opentrader ui` serves the desk to a browser on this machine.

Pages for the account and positions, the inbox (approve or decline tickets), signals, the
journal, results and risk limits. Nothing here can do more than the CLI can: approving a
ticket goes through the same claim, re-check and price-drift guard as a Telegram tap, and
new signals wait for `opentrader run` like ones from `opentrader signal`.

It listens on 127.0.0.1 only, and every request needs the session key from the link that
`opentrader ui` prints, kept in a strict same-site cookie. Requests whose Host header isn't
this machine are refused, so a web page can't reach the UI by rebinding a domain name to
127.0.0.1. The pages are plain HTML from the standard library: no new dependencies.
"""

from __future__ import annotations

import hmac
import re
import secrets
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from ..core.models import Account, Order, OrderType, Position, Quote, Side
from ..governance.calendar import MARKET_TZ, MarketCalendar
from ..journal import Journal, JournalEvent, trade_results
from ..triggers.inbox import Inbox, InboxItem
from ..triggers.notify import PlaceTicket
from ..triggers.signals import SignalQueue, manual_signal

COOKIE = "opentrader_ui"
MAX_FORM = 8 * 1024
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
QUIET_KINDS = {"model_turn", "tool_run", "session_start", "equity_snapshot"}


@dataclass(frozen=True)
class Snapshot:
    """What the broker says right now. `error` explains a missing account."""

    account: Account | None = None
    positions: Sequence[Position] = ()
    quotes: dict[str, Quote] = field(default_factory=dict)
    open_orders: Sequence[Order] = ()
    error: str | None = None


@dataclass(frozen=True)
class Response:
    status: int
    body: str
    headers: tuple[tuple[str, str], ...] = ()


class WebApp:
    """The pages and actions, as a plain function from request to response, so tests need
    no sockets. `snapshot` and `place` reach the broker; the CLI supplies both."""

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
        key: str | None = None,
        port: int = 0,
    ) -> None:
        self.journal = journal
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
        self._lock = threading.Lock()  # one request at a time: one journal connection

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
        with self._lock:
            if method == "GET":
                return self._get(url.path, query)
            if method == "POST":
                origin = headers.get("origin")
                if origin and not self._local_host(urlsplit(origin).netloc):
                    return Response(403, "cross-site form refused")
                if len(body) > MAX_FORM:
                    return Response(413, "form too large")
                form = {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
                return self._post(url.path, form)
        return Response(405, "method not allowed")

    def _local_host(self, host: str) -> bool:
        name, _, port = host.rpartition(":") if ":" in host else (host, "", "")
        if name not in ("127.0.0.1", "localhost"):
            return False
        return not self.port or port == str(self.port)

    def _get(self, path: str, query: dict[str, str]) -> Response:
        pages: dict[str, Callable[[dict[str, str]], tuple[str, str]]] = {
            "/": self._dashboard,
            "/inbox": self._inbox,
            "/signals": self._signals,
            "/journal": self._journal,
            "/report": self._report,
            "/risk": self._risk,
        }
        page = pages.get(path)
        if page is None:
            return Response(404, _page("Not found", "<p>No such page.</p>"))
        title, html = page(query)
        flash = query.get("msg")
        if flash:
            html = f'<p class="flash">{escape(flash)}</p>' + html
        refresh = path in ("/", "/inbox")
        return Response(200, _page(title, html, path, refresh))

    def _post(self, path: str, form: dict[str, str]) -> Response:
        if path in ("/inbox/approve", "/inbox/decline"):
            ticket = form.get("ticket", "")
            item = self.inbox.get(ticket, self.journal.clock())
            if item is None:
                return _back("/inbox", "That ticket isn't in the inbox.")
            if item.status != "pending":
                return _back("/inbox", f"Nothing done: {ticket} is {item.status}.")
            if path == "/inbox/decline":
                done = self.inbox.decline(ticket, "web:local")
                text = "Declined." if done else "Nothing done: it is being placed elsewhere."
            else:
                text = self.place(item, "web:local")
            return _back("/inbox", f"{ticket}: {text}")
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
        return Response(404, _page("Not found", "<p>No such action.</p>"))

    def _new_signal(self, form: dict[str, str]) -> Response:
        symbol = form.get("symbol", "").strip().upper()
        if not SYMBOL.match(symbol):
            return _back("/signals", "A symbol is letters, digits and dots, such as AAPL.")
        try:
            side = Side(form.get("side", "buy"))
            entry, stop = (_price(form.get(k)) for k in ("entry", "stop"))
            targets = tuple(
                p for t in form.get("targets", "").replace(",", " ").split() if (p := _price(t))
            )
        except ValueError as exc:
            return _back("/signals", str(exc))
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
            "/signals", f"Queued {side.value} {symbol}. `opentrader run` hands it to the agent."
        )

    # -- pages ---------------------------------------------------------------------------
    def _dashboard(self, query: dict[str, str]) -> tuple[str, str]:
        now = datetime.now(UTC)
        session = self.calendar.session(now)
        market = "open" if session.open else "closed"
        why = f" ({escape(session.reason)})" if session.reason else ""
        halted = self.halt_path.exists()
        switch = (
            '<form method="post" action="/resume"><span class="bad">Kill switch on: no new '
            "orders.</span> <button>Resume trading</button></form>"
            if halted
            else '<form method="post" action="/halt"><span>Trading allowed.</span> '
            '<button class="danger">Halt all trading</button></form>'
        )
        parts = [f"<p>The market is {market}{why}.</p>", switch]
        snap = self.snapshot()
        if snap.account is None:
            parts.append(f'<p class="bad">No account: {escape(snap.error or "no broker")}</p>')
        else:
            a = snap.account
            parts.append(
                f"<h2>{escape(a.account_ref)}</h2>"
                + _table(
                    ["Equity", "Cash", "Buying power"],
                    [[_money(a.equity), _money(a.cash), _money(a.buying_power)]],
                )
            )
            rows = [_position_row(p, snap.quotes.get(p.instrument.symbol)) for p in snap.positions]
            parts.append("<h2>Positions</h2>")
            parts.append(
                _table(["Symbol", "Shares", "Average", "Now", "P&L"], rows)
                if rows
                else "<p>No open positions.</p>"
            )
            if snap.open_orders:
                parts.append("<h2>Open orders</h2>")
                parts.append(
                    _table(
                        ["Order", "Side", "Shares", "Symbol", "Type", "Status"],
                        [_order_row(o) for o in snap.open_orders],
                    )
                )
        waiting = self.inbox.pending(now)
        parts.append(
            f'<p><a href="/inbox">{len(waiting)} ticket{"s" * (len(waiting) != 1)} waiting '
            "for you</a></p>"
        )
        month = trade_results(self.journal, since=now - timedelta(days=30)).summary
        rate = f", {month.win_rate:.0f}% won" if month.win_rate is not None else ""
        parts.append(
            f"<p>Last 30 days: {month.trades} closed trades{rate}, P&amp;L "
            f'{_signed(month.pnl)}. <a href="/report">Results</a></p>'
        )
        return "Desk", "\n".join(parts)

    def _inbox(self, query: dict[str, str]) -> tuple[str, str]:
        now = datetime.now(UTC)
        items = self.inbox.items(now)
        pending = [i for i in items if i.status == "pending"]
        parts = [
            "<p>Approving checks every risk limit again on fresh prices, and refuses when the "
            "price moved more than 2% since the ticket.</p>"
        ]
        if not pending:
            parts.append("<p>Nothing waiting.</p>")
        for item in pending:
            parts.append(_ticket_card(item, now))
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
            outcome = "waiting for `opentrader run`"
            if done:
                tickets = ", ".join(done.get("tickets") or [])
                outcome = f"tickets {tickets}" if tickets else str(done.get("outcome", ""))[:120]
            rows.append(
                [
                    _when(e.ts),
                    escape(s.get("source", "")),
                    escape(f"{s.get('side') or 'idea'} {s['instrument']['symbol']}"),
                    escape(plan),
                    escape(s.get("author") or ""),
                    escape(outcome),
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
            else "<p>No signals yet.</p>"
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
        return "Journal", head + _table(["When", "What", "Ticket", "Detail"], rows)

    def _report(self, query: dict[str, str]) -> tuple[str, str]:
        try:
            days = float(query.get("days", "30"))
        except ValueError:
            days = 30.0
        since = datetime.now(UTC) - timedelta(days=days) if days > 0 else None
        results = trade_results(self.journal, since=since)
        s = results.summary
        rate = f"{s.win_rate:.0f}%" if s.win_rate is not None else "-"
        pf = f"{s.profit_factor:.2f}" if s.profit_factor is not None else "-"
        avg_r = f"{s.average_r:+.2f}R" if s.average_r is not None else "-"
        window = f"the last {days:g} days" if since else "all time"
        parts = [
            f'<p>Results for {window}. <a href="/report?days=7">7 days</a> · '
            '<a href="/report?days=30">30 days</a> · <a href="/report?days=0">all time</a></p>',
            _table(
                ["Trades", "Won", "Win rate", "P&L", "Profit factor", "Average R"],
                [[str(s.trades), str(s.wins), rate, _signed(s.pnl), pf, avg_r]],
            ),
        ]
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
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(min(length, MAX_FORM + 1)) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                try:
                    resp = app.handle(method, self.path, headers, body)
                except Exception as exc:  # show it, don't drop the connection
                    resp = Response(
                        500,
                        _page("Error", f"<p>{escape(type(exc).__name__)}: {escape(str(exc))}</p>"),
                    )
                data = resp.body.encode()
                self.send_response(resp.status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                # same-origin, not no-referrer: with no-referrer the browser sends "Origin: null"
                self.send_header("Referrer-Policy", "same-origin")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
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
:root { --bg: #fbfbfa; --fg: #1d1d1b; --muted: #6b6b66; --line: #e2e1dc; --card: #ffffff;
  --accent: #2459c7; --good: #1f7a3d; --bad: #b3261e; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #161615; --fg: #ecebe6; --muted: #a09f99; --line: #34332f; --card: #1f1f1d;
    --accent: #7ea2f0; --good: #6cc28b; --bad: #f08a80; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
header { display: flex; gap: 18px; align-items: baseline; flex-wrap: wrap;
  padding: 14px 20px; border-bottom: 1px solid var(--line); }
header strong { font-size: 16px; }
nav a { margin-right: 14px; color: var(--muted); text-decoration: none; }
nav a.here { color: var(--fg); font-weight: 600; }
main { max-width: 1040px; margin: 0 auto; padding: 16px 20px 48px; }
h1 { font-size: 22px; margin: 8px 0 12px; } h2 { font-size: 16px; margin: 24px 0 8px; }
a { color: var(--accent); }
.table { overflow-x: auto; background: var(--card); border: 1px solid var(--line);
  border-radius: 8px; }
table { width: 100%; border-collapse: collapse; }
tr:last-child td { border-bottom: none; }
th, td { text-align: left; padding: 7px 10px; border-bottom: 1px solid var(--line);
  font-variant-numeric: tabular-nums; vertical-align: top; }
th { white-space: nowrap; }
th { color: var(--muted); font-weight: 500; font-size: 13px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 8px;
  padding: 12px 14px; margin: 10px 0; }
.card .order { font-weight: 600; } .muted { color: var(--muted); font-size: 13px; }
.flash { background: var(--card); border-left: 3px solid var(--accent); padding: 8px 12px; }
.good { color: var(--good); } .bad { color: var(--bad); }
button { font: inherit; padding: 5px 14px; border-radius: 6px; border: 1px solid var(--line);
  background: var(--card); color: var(--fg); cursor: pointer; }
button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
button.danger { color: var(--bad); border-color: var(--bad); }
form.inline { display: inline; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px;
  align-items: end; }
label { display: flex; flex-direction: column; font-size: 13px; color: var(--muted); gap: 3px; }
input, select { font: inherit; padding: 5px 8px; border-radius: 6px;
  border: 1px solid var(--line); background: var(--bg); color: var(--fg); }
code { font-size: 13px; }
"""

_NAV = [
    ("/", "Desk"),
    ("/inbox", "Inbox"),
    ("/signals", "Signals"),
    ("/journal", "Journal"),
    ("/report", "Results"),
    ("/risk", "Risk"),
]


def _page(title: str, body: str, here: str = "", refresh: bool = False) -> str:
    nav = "".join(
        f'<a href="{href}"{" class=here" if href == here else ""}>{name}</a>' for href, name in _NAV
    )
    meta = '<meta http-equiv="refresh" content="30">' if refresh else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"{meta}<title>{escape(title)} · opentrader</title><style>{_CSS}</style></head>"
        f"<body><header><strong>opentrader</strong><nav>{nav}</nav>"
        '<span class="muted">paper trading</span></header>'
        f"<main><h1>{escape(title)}</h1>{body}</main></body></html>"
    )


def _table(head: list[str], rows: list[list[str]]) -> str:
    """`rows` hold HTML: callers escape what came from outside."""
    th = "".join(f"<th>{escape(h)}</th>" for h in head)
    trs = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return (
        f'<div class="table"><table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table></div>'
    )


def _ticket_card(item: InboxItem, now: datetime) -> str:
    i = item.intent
    left = int((item.expires_at - now).total_seconds() // 60)
    expires = f"{left // 60}h {left % 60:02d}m" if left >= 60 else f"{left}m"
    stops = ", ".join(
        f"{name} {value}"
        for name, value in (("stop-loss", i.stop_loss), ("take-profit", i.take_profit))
        if value is not None
    )
    est = f", about {_money(item.est_notional)}" if item.est_notional is not None else ""
    why = f"<p>Why: {escape(i.rationale)}</p>" if i.rationale else ""
    ticket = escape(item.ticket_id)
    return f"""
<div class="card">
  <div class="order">{escape(_order_text(item))}{est}</div>
  <div class="muted">{escape(stops)}{" · " if stops else ""}from {escape(item.origin)}
    {f" · {escape(item.playbook)} playbook" if item.playbook else ""} · {ticket}
    · expires in {expires}</div>
  {why}
  <form method="post" action="/inbox/approve" class="inline">
    <input type="hidden" name="ticket" value="{ticket}"><button class="primary">Approve</button>
  </form>
  <form method="post" action="/inbox/decline" class="inline">
    <input type="hidden" name="ticket" value="{ticket}"><button>Decline</button>
  </form>
</div>"""


def _order_text(item: InboxItem) -> str:
    i = item.intent
    how = f"limit {i.limit_price}" if i.limit_price is not None else i.order_type.value
    return f"{i.side.value.upper()} {i.quantity.normalize():f} {i.instrument.symbol} {how}"


def _position_row(p: Position, quote: Quote | None) -> list[str]:
    last = None
    if quote is not None:
        last = quote.last or (quote.bid if p.quantity > 0 else quote.ask)
    if last is None and p.market_value is not None and p.quantity:
        last = p.market_value / p.quantity
    pnl = ""
    if last is not None:
        value = (last - p.avg_price) * p.quantity
        cls = "good" if value >= 0 else "bad"
        pnl = f'<span class="{cls}">{_signed(value)}</span>'
    return [
        escape(p.instrument.symbol),
        f"{p.quantity.normalize():f}",
        str(p.avg_price),
        f"{last:.2f}" if last is not None else "",
        pnl,
    ]


def _order_row(o: Order) -> list[str]:
    i = o.intent
    kind = {
        OrderType.MARKET: "market",
        OrderType.LIMIT: f"limit {i.limit_price}",
        OrderType.STOP: f"stop {i.stop_price}",
        OrderType.STOP_LIMIT: f"stop {i.stop_price} limit {i.limit_price}",
    }.get(i.order_type, i.order_type.value)
    return [
        escape(o.order_id),
        escape(i.side.value),
        f"{(i.quantity - o.filled_quantity).normalize():f}",
        escape(i.instrument.symbol),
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


def _signed(value: Decimal) -> str:
    return f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"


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
    return Response(303, "", (("Location", f"{path}?msg={quote(message)}"),))
