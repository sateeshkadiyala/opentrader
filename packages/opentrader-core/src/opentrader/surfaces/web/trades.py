"""The Trades tab: what this strategy holds and whether it is protected, the orders still
working, the trades it closed, and each trade's story from signal to exit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import escape
from urllib.parse import quote

from ...core.models import OrderType, Position, Side
from ...core.options import multiplier, underlying_of
from ...journal import JournalEvent, OpenLot, Trade, scoped, trade_results
from .base import AppBase
from .common import QUIET_KINDS, Snapshot, _event_name, _signed, _when
from .forms import _changeable
from .parts import _EXITS_ON, _empty, _last, _orders, _stops, _symbol_link, _table

CLOSED_ROWS = 30  # closed trades the tab lists, newest first
STORY_EVENTS = 200  # the most events a story reads about its symbol

# A story's steps, by journal event kind, in the trader's words.
STEPS = {
    "signal": "Signal",
    "signal_handled": "Agent",
    "proposal": "Plan",
    "ticket_reviewed": "Reviewer",
    "risk_check": "Checks",
    "inbox_added": "Waiting for you",
    "inbox_resolved": "Your answer",
    "approval": "Approved",
    "decline": "Declined",
    "order": "Order",
    "order_error": "Order failed",
    "fill": "Fill",
    "protective_stop": "Stop",
}


def _r(value: Decimal | None) -> str:
    return f"{value:+.2f}R" if value is not None else ""


def _held(opened: datetime, until: datetime) -> str:
    days = (until - opened).days
    return "today" if days < 1 else f"{days} day{'s' * (days != 1)}"


class TradePages(AppBase):
    """The Trades tab and a trade's story."""

    def _trades(self, query: dict[str, str]) -> tuple[str, str]:
        if query.get("ticket"):  # the old journal link to one ticket
            return self._story(query)
        now = datetime.now(UTC)
        journal = scoped(self.journal)
        results = trade_results(journal)
        snap = self.snapshot()
        parts = []
        if snap.account is None:
            parts.append(f'<p class="bad">No account: {escape(snap.error or "no broker")}</p>')
        else:
            parts.append("<h2>Open</h2>")
            parts.append(
                self._open_trades(snap, results.open_lots, now)
                if snap.positions
                else _empty("Nothing open. Approve a signal and its trade shows here.")
            )
            if snap.open_orders:
                parts.append("<h2>Working orders</h2>")
                trade = self.trading is not None
                parts.append(
                    _orders(snap.open_orders, "/trades", _changeable(snap) if trade else {})
                )
        parts.append("<h2>Closed</h2>")
        closed = list(reversed(results.trades[-CLOSED_ROWS:]))
        if not closed:
            parts.append(_empty("No closed trades yet. A trade shows here once it is sold."))
        else:
            parts.append(_closed_table(closed))
            parts.append('<p class="muted">Open a trade\'s date to read its story.</p>')
            if len(results.trades) > CLOSED_ROWS:
                parts.append(
                    f'<p class="muted">The newest {CLOSED_ROWS}. Every trade counts in '
                    '<a href="/results?days=0">Results</a>.</p>'
                )
        return "Trades", "\n".join(parts)

    def _open_trades(self, snap: Snapshot, lots: tuple[OpenLot, ...], now: datetime) -> str:
        """Each position with its entry, stop, target, P&L in $ and R and days held. The
        oldest lot the journal has for it gives when it opened, its first stop (what R is
        measured against) and its story."""
        first: dict[tuple[str, str], OpenLot] = {}
        for held in lots:
            first.setdefault((held.account_ref, held.symbol), held)
        trade = self.trading is not None
        rows = []
        for p in snap.positions:
            symbol = p.instrument.symbol
            lot = first.get((p.account_ref, symbol))
            last = _last(p, snap.quotes.get(symbol))
            gain = None
            if last is not None:
                gain = (last - p.avg_price) * p.quantity * multiplier(p.instrument)
            stops = _stops(snap, symbol, p.quantity > 0)
            stop = f"{stops[0].intent.stop_price}" if stops else '<span class="bad">none</span>'
            targets = [
                o
                for o in snap.open_orders
                if o.intent.instrument.symbol == symbol
                and o.intent.side is (Side.SELL if p.quantity > 0 else Side.BUY)
                and o.intent.order_type is OrderType.LIMIT
            ]
            target = f"{targets[0].intent.limit_price}" if targets else ""
            risk = None
            if lot is not None and lot.stop is not None and lot.stop < p.avg_price:
                risk = (p.avg_price - lot.stop) * abs(p.quantity)
            r = gain / risk if gain is not None and risk else None
            pnl = ""
            if gain is not None:
                tone = "good" if gain >= 0 else "bad"
                pnl = f'<span class="{tone}">{_signed(gain)}</span>'
            rows.append(
                [
                    _symbol_link(symbol),
                    f"{p.quantity.normalize():f}",
                    f"{p.avg_price:,.2f}",
                    stop,
                    target,
                    pnl,
                    _r(r),
                    f'<span class="nowrap">{_held(lot.opened_at, now)}</span>' if lot else "",
                    self._open_actions(p, lot, bool(stops), trade),
                ]
            )
        head = ["Symbol", "Shares", "Entry", "Stop", "Target", "P&L", "R", "Held", ""]
        return _table(head, rows, num=(1, 2, 3, 4, 5, 6))

    def _open_actions(self, p: Position, lot: OpenLot | None, stopped: bool, trade: bool) -> str:
        page = f"/symbol?s={quote(underlying_of(p.instrument))}"
        out = []
        if lot is not None and lot.ticket_id:
            out.append(f'<a href="/trades/story?ticket={quote(lot.ticket_id)}">Story</a>')
        if trade and p.quantity > 0 and p.instrument.asset_class in _EXITS_ON:
            word = "Move stop" if stopped else "Add stop"
            cls = "" if stopped else ' class="btn"'
            out.append(f'<a{cls} href="{page}&amp;exit=stop#exit">{word}</a>')
        if p.instrument.option is not None:
            if trade:
                sym = quote(p.instrument.symbol)
                out.append(f'<a href="{page}&amp;opt={sym}&amp;act=close#optticket">Close</a>')
        else:
            sym = quote(p.instrument.symbol)
            out.append(f'<a href="/symbol?s={sym}&amp;confirm=close">Close</a>')
        return f'<span class="acts">{" ".join(out)}</span>'

    def _story(self, query: dict[str, str]) -> tuple[str, str]:
        """One trade, from the idea to the exit: the signal it came from, the agent's plan,
        the checks, your answer, the orders and fills, stop moves and the exit."""
        ticket = query.get("ticket", "")[:40]
        journal = scoped(self.journal)
        back = '<p><a href="/trades">&larr; Trades</a></p>'
        own = journal.events(ticket_id=ticket) if ticket else []
        if not own:
            return "Trade", back + _empty(f"Nothing recorded for ticket {ticket or '(none)'}.")
        results = trade_results(journal)
        closed = [t for t in results.trades if t.ticket_id == ticket]
        lots = [lot for lot in results.open_lots if lot.ticket_id == ticket]
        now = datetime.now(UTC)
        proposal = next((e for e in own if e.kind == "proposal"), own[0])
        intent = proposal.payload.get("intent") or {}
        symbol = str((intent.get("instrument") or {}).get("symbol") or "")
        end = max((t.closed_at for t in closed), default=None) if closed and not lots else None
        events = {e.id: e for e in own}
        for t in closed:
            if t.close_ticket_id:
                events.update((e.id, e) for e in journal.events(ticket_id=t.close_ticket_id))
        if symbol and (closed or lots):
            # what else happened to the symbol while the trade was open: stop moves, exits
            for e in journal.events(
                symbol=symbol,
                after=proposal.id,
                exclude_kinds=sorted(QUIET_KINDS),
                limit=STORY_EVENTS,
            ):
                if end is None or e.ts <= end + timedelta(minutes=1):
                    events[e.id] = e
        source = str(intent.get("source") or "")
        if source.startswith("signal:"):
            sid = source.partition(":")[2]
            for e in journal.events(kind="signal", before=proposal.id, newest_first=True):
                if str(e.payload["signal"].get("signal_id")) == sid:
                    events[e.id] = e
                    break
            for e in journal.events(kind="signal_handled", after=proposal.id, limit=50):
                if str(e.payload.get("signal_id")) == sid:
                    events[e.id] = e
                    break
        parts = [back, f"<p>{escape(_headline(closed, lots, symbol, now))}</p>"]
        steps = sorted(events.values(), key=lambda e: e.id)
        parts.append('<ol class="story">' + "".join(self._step(e) for e in steps) + "</ol>")
        parts.append(
            f'<p class="muted">Every event for this ticket is in the '
            f'<a href="/results/log?symbol={quote(symbol)}">Log</a>.</p>'
            if symbol
            else ""
        )
        title = f"{symbol} trade" if symbol else "Trade"
        return title, "\n".join(p for p in parts if p)

    def _step(self, e: JournalEvent) -> str:
        name = STEPS.get(e.kind) or _event_name(e.kind).capitalize()
        return (
            f'<li><span class="when nowrap">{_when(e.ts)}</span>'
            f"<strong>{escape(name)}</strong>"
            f'<span class="what">{escape(self.describe(e))}</span></li>'
        )


def _headline(closed: list[Trade], lots: list[OpenLot], symbol: str, now: datetime) -> str:
    """The trade in one sentence: what was bought, how it ended (or stands) and where the
    idea came from."""
    if closed:
        t = closed[0]
        qty = sum((c.quantity for c in closed), Decimal(0))
        pnl = sum((c.pnl for c in closed), Decimal(0))
        risk = sum((c.risk for c in closed if c.risk), Decimal(0))
        r = f" ({pnl / risk:+.2f}R)" if risk and all(c.risk for c in closed) else ""
        side = "Sold short" if t.short else "Bought"
        left = " Part of it is still open." if lots else ""
        return (
            f"{side} {qty.normalize():f} {symbol} at {t.entry_price}, closed at "
            f"{closed[-1].exit_price} by {closed[-1].exit}: {_signed(pnl)}{r}, held "
            f"{_held(t.opened_at, closed[-1].closed_at)}. From {t.source or 'unknown'}, "
            f"strategy {t.strategy}.{left}"
        )
    if lots:
        lot = lots[0]
        qty = sum((x.quantity for x in lots), Decimal(0))
        stop = f", stop {lot.stop}" if lot.stop is not None else ", no stop"
        return (
            f"Holding {qty.normalize():f} {symbol} bought at {lot.price}{stop}, open "
            f"{_held(lot.opened_at, now)}. From {lot.source or 'unknown'}, strategy "
            f"{lot.strategy}."
        )
    return f"This ticket didn't open a trade{f' in {symbol}' if symbol else ''}."


def _closed_table(trades: list[Trade]) -> str:
    """Closed trades, newest first; the date opens the trade's story."""
    rows = []
    for t in trades:
        when = _when(t.closed_at)
        if t.ticket_id:
            href = f"/trades/story?ticket={quote(t.ticket_id)}"
            when = f'<a href="{href}" title="The trade\'s story">{when}</a>'
        tone = "good" if t.pnl >= 0 else "bad"
        rows.append(
            [
                f'<span class="nowrap">{when}</span>',
                _symbol_link(t.symbol),
                f"{t.quantity.normalize():f}",
                str(t.entry_price),
                str(t.exit_price),
                f'<span class="{tone}">{_signed(t.pnl)}</span>',
                _r(t.r_multiple),
                escape(t.exit),
                escape(t.source or ""),
            ]
        )
    head = ["Closed", "Symbol", "Shares", "Entry", "Exit", "P&L", "R", "Exit by", "Source"]
    return _table(head, rows, num=(2, 3, 4, 5, 6))
