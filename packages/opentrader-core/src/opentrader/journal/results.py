"""Trading results from the journal: closed trades, win rate and P&L, by playbook and team,
by strategy, by source and by month.

Every fill the order gate saw is in the journal with its order, so results need no broker
call. Buys open lots and sells close them first in, first out, per account and symbol. A sell
with no lot to close (shares bought before opentrader, say) is counted but not scored. A
trade belongs to the playbook (and team) of the ticket that bought it, and when that buy carried a
stop-loss its result is also given in R: the P&L divided by what the stop put at risk.
A trade's strategy is the one its opening ticket ran in, and its source where that ticket's
idea came from: the signal's source ("telegram:main"), a job, a playbook, the chat or you.
`review_summary` says what the reviewer flagged and how the flagged trades went.

Options count per contract (100 shares). A bought option is risked in full, so its R is the
P&L over the premium paid. An option sold with no long to close (a covered call, a
cash-secured put) opens a short lot, which a later buy or the contract's expiry closes.
At expiry a contract closes as `expiry` (worthless, or settled in cash), `exercise` or
`assignment`. An exercise or assignment is booked at its value then: the contract at its
intrinsic value and the shares at the stock's price (the strike plus or minus that), the
fill's `book_price`, though the shares changed hands at the strike. The two come to the same
cash, so the contract's trade scores what it made at expiry (its premium included) and the
shares' trade what they made after, with no paper loss on the day it was exercised.
A spread's fill is booked leg by leg, each at its own price, so its legs open and close lots
like any other contract and their P&L add up to the spread's; a leg alone has no R.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal
from typing import Any

from ..core.options import SETTLEMENT_SOURCES
from ..core.paths import MAIN
from .sqlite import Journal, JournalEvent

ZERO = Decimal(0)


@dataclass(frozen=True)
class Trade:
    """A closed round trip: shares bought, then sold."""

    account_ref: str
    symbol: str
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    opened_at: datetime
    closed_at: datetime
    playbook: str | None
    exit: str  # stop, target, sell, expiry, exercise, assignment (or buy, closing a short)
    risk: Decimal | None = None  # dollars between the entry and the stop-loss, if one was set
    multiplier: int = 1  # shares per unit: 100 for an option contract
    short: bool = False  # sold first (a written option), bought back later
    fees: Decimal = ZERO  # commissions paid on both fills (backtests; the journal has none)
    ticket_id: str | None = None  # the ticket that opened it
    team: str | None = None  # the team whose lead proposed the opening ticket
    strategy: str = MAIN  # the strategy the opening ticket ran in
    source: str = ""  # where the opening ticket's idea came from, in words (see source_words)
    stop: Decimal | None = None  # the opening order's stop-loss
    close_ticket_id: str | None = None  # the ticket whose fill closed it

    @property
    def pnl(self) -> Decimal:
        move = (
            self.entry_price - self.exit_price if self.short else self.exit_price - self.entry_price
        )
        return move * self.quantity * self.multiplier - self.fees

    @property
    def r_multiple(self) -> Decimal | None:
        return self.pnl / self.risk if self.risk else None


@dataclass(frozen=True)
class OpenLot:
    account_ref: str
    symbol: str
    quantity: Decimal
    price: Decimal
    opened_at: datetime
    playbook: str | None
    team: str | None = None
    ticket_id: str | None = None
    stop: Decimal | None = None  # the opening order's stop-loss
    strategy: str = MAIN
    source: str = ""

    @property
    def risk(self) -> Decimal | None:
        """Dollars between the entry and the stop-loss, as a closed trade's `risk`."""
        if self.stop is None or self.quantity <= 0 or self.stop >= self.price:
            return None
        return (self.price - self.stop) * self.quantity


@dataclass(frozen=True)
class Summary:
    trades: int
    wins: int
    losses: int
    pnl: Decimal
    gross_win: Decimal
    gross_loss: Decimal  # zero or negative
    average_r: Decimal | None
    with_stop: int

    @property
    def win_rate(self) -> Decimal | None:
        return Decimal(self.wins) / self.trades * 100 if self.trades else None

    @property
    def average_win(self) -> Decimal | None:
        return self.gross_win / self.wins if self.wins else None

    @property
    def average_loss(self) -> Decimal | None:
        return self.gross_loss / self.losses if self.losses else None

    @property
    def profit_factor(self) -> Decimal | None:
        return self.gross_win / -self.gross_loss if self.gross_loss else None


def summarize(trades: Iterable[Trade]) -> Summary:
    trades = list(trades)
    pnls = [t.pnl for t in trades]
    rs = [r for r in (t.r_multiple for t in trades) if r is not None]
    return Summary(
        trades=len(trades),
        wins=sum(1 for p in pnls if p > 0),
        losses=sum(1 for p in pnls if p < 0),
        pnl=sum(pnls, ZERO),
        gross_win=sum((p for p in pnls if p > 0), ZERO),
        gross_loss=sum((p for p in pnls if p < 0), ZERO),
        average_r=sum(rs, ZERO) / len(rs) if rs else None,
        with_stop=len(rs),
    )


@dataclass(frozen=True)
class Results:
    trades: tuple[Trade, ...]
    open_lots: tuple[OpenLot, ...]
    unmatched_sells: int = 0

    @property
    def summary(self) -> Summary:
        return summarize(self.trades)

    def by_playbook(self) -> dict[str | None, Summary]:
        groups: dict[str | None, list[Trade]] = defaultdict(list)
        for t in self.trades:
            groups[t.playbook].append(t)
        return {name: summarize(ts) for name, ts in groups.items()}

    def by_team(self) -> dict[str | None, Summary]:
        """Per team, as `by_playbook` is per playbook; None: trades opened without a team."""
        groups: dict[str | None, list[Trade]] = defaultdict(list)
        for t in self.trades:
            groups[t.team].append(t)
        return {name: summarize(ts) for name, ts in groups.items()}

    def by_strategy(self) -> dict[str, Summary]:
        """Per strategy, as `by_playbook` is per playbook."""
        return self._by(lambda t: t.strategy)

    def by_source(self) -> dict[str, Summary]:
        """Per source ("telegram:main", "job friday-review", "chat", "you")."""
        return self._by(lambda t: t.source or "unknown")

    def by_month(self, tz: tzinfo) -> dict[str, Summary]:
        """Per month the trades closed in, in `tz`, as "2026-11"."""
        return self._by(lambda t: t.closed_at.astimezone(tz).strftime("%Y-%m"))

    def _by(self, key: Any) -> dict[Any, Summary]:
        groups: dict[Any, list[Trade]] = defaultdict(list)
        for t in self.trades:
            groups[key(t)].append(t)
        return {name: summarize(ts) for name, ts in groups.items()}

    def by_symbol(self) -> dict[str, Summary]:
        """Per symbol (an option contract is its own), as `by_playbook` is per playbook."""
        groups: dict[str, list[Trade]] = defaultdict(list)
        for t in self.trades:
            groups[t.symbol].append(t)
        return {name: summarize(ts) for name, ts in groups.items()}

    def by_day(self, tz: tzinfo) -> dict[date, Decimal]:
        """Realized P&L per day the trades closed on, in `tz` (the market's days)."""
        days: dict[date, Decimal] = defaultdict(Decimal)
        for t in self.trades:
            days[t.closed_at.astimezone(tz).date()] += t.pnl
        return dict(days)


@dataclass
class _Lot:
    quantity: Decimal
    price: Decimal
    opened_at: datetime
    playbook: str | None
    stop: Decimal | None
    multiplier: int = 1
    short: bool = False
    ticket_id: str | None = None
    team: str | None = None
    spread: bool = False  # opened as a leg of a spread
    strategy: str = MAIN
    source: str = ""


def fill_time(fill: JournalEvent) -> datetime:
    """When a fill happened: the broker's time where it gave one (`Order.filled_at`), else
    when a sync journaled it, which can be hours later."""
    when = fill.payload.get("filled_at")
    try:
        parsed = datetime.fromisoformat(when) if when else fill.ts
    except (TypeError, ValueError):
        return fill.ts
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)  # a broker's bare time


def _leg_fills(
    journal: Journal, orders: dict[str, dict[str, Any]], account_ref: str | None
) -> Iterator[tuple[Any, dict[str, Any], dict[str, Any], bool, Decimal, Decimal, Decimal | None]]:
    """Each fill as (event, order, instrument, buying, quantity, price, stop-loss), in order.
    A spread's fill is one per leg, each its own contract at its own price, so the legs
    open and close lots like any other contract. In the order they happened, by the broker's
    time where it gave one: one sync can journal a sell before the buy it closes."""
    fills = journal.events(kind="fill", account_ref=account_ref)
    for fill in sorted(fills, key=fill_time):  # stable: the journal's order on a tie
        order = orders.get(fill.order_id or "")
        if order is None or fill.payload.get("price") is None:
            continue
        intent = order["intent"]
        legs = intent.get("legs") or []
        if legs:
            for leg, filled in zip(legs, fill.payload.get("legs") or [], strict=False):
                if filled.get("price") is None:
                    continue  # the broker gave no price for this leg: nothing to book
                qty = Decimal(str(filled["quantity"]))
                if qty > 0:
                    buying = filled["side"] == "buy"
                    price = Decimal(str(filled["price"]))
                    yield fill, order, leg["instrument"], buying, qty, price, None
            continue
        qty = Decimal(fill.payload["quantity"])
        # an exercise or assignment is booked at its value then (see the module docstring)
        price = Decimal(str(fill.payload.get("book_price") or fill.payload["price"]))
        if qty > 0:
            buying = intent["side"] == "buy"
            yield (
                fill,
                order,
                intent["instrument"],
                buying,
                qty,
                price,
                _dec(intent.get("stop_loss")),
            )


def trade_results(
    journal: Journal,
    *,
    since: datetime | None = None,
    account_ref: str | None = None,
    playbook: str | None = None,
    book_since: datetime | None = None,
) -> Results:
    """Closed trades (those closed at or after `since`) and the lots still open.

    `book_since`: only fills from then on open lots, as for a challenge. A later fill closes
    those lots first, then what was held before (unscored), so older positions don't take
    the window's trades."""
    orders: dict[str, dict[str, Any]] = {}
    for event in journal.events(kind="order", account_ref=account_ref):
        orders[event.order_id or ""] = event.payload["order"]
    proposals = journal.events(kind="proposal", account_ref=account_ref)
    playbooks = {e.ticket_id: e.payload.get("playbook") for e in proposals}
    # "desk" is what journals written before teams were renamed call it
    teams = {e.ticket_id: e.payload.get("team") or e.payload.get("desk") for e in proposals}
    strategies = {e.ticket_id: e.strategy for e in proposals}
    signal_sources = {
        str(e.payload["signal"].get("signal_id")): str(e.payload["signal"].get("source") or "")
        for e in journal.events(kind="signal")
    }
    sources = {
        e.ticket_id: source_words(e.payload.get("intent", {}).get("source"), signal_sources)
        for e in proposals
    }

    lots: dict[tuple[str, str], deque[_Lot]] = defaultdict(deque)
    held: dict[tuple[str, str], Decimal] = defaultdict(Decimal)  # before book_since, signed
    trades: list[Trade] = []
    unmatched = 0
    for fill, order, instrument, buying, qty, price, stop in _leg_fills(
        journal, orders, account_ref
    ):
        intent = order["intent"]
        spread = bool(intent.get("legs"))
        key = (fill.account_ref or intent["account_ref"], instrument["symbol"])
        option = instrument.get("option")
        mult = int(option.get("multiplier", 100)) if option else 1
        if book_since is not None and fill_time(fill) < book_since:
            held[key] += qty if buying else -qty
            continue
        book = lots[key]
        exit_kind = _exit_kind(order) if not buying else "buy"
        source = intent.get("source")
        # A buy first closes short lots, a sell long ones; what is left opens a lot.
        while qty > 0 and book and book[0].short == buying:
            lot = book[0]
            used = min(qty, lot.quantity)
            if lot.short or lot.spread:  # a spread's leg risks what the spread does, not alone
                risk = None
            elif option:
                risk = lot.price * used * mult  # the premium paid can all be lost
            else:
                risk = (lot.price - lot.stop) * used if lot.stop and lot.stop < lot.price else None
            trades.append(
                Trade(
                    account_ref=key[0],
                    symbol=key[1],
                    quantity=used,
                    entry_price=lot.price,
                    exit_price=price,
                    opened_at=lot.opened_at,
                    closed_at=fill_time(fill),
                    playbook=lot.playbook,
                    exit=source if source in SETTLEMENT_SOURCES else exit_kind,
                    risk=risk,
                    multiplier=mult,
                    short=lot.short,
                    ticket_id=lot.ticket_id,
                    team=lot.team,
                    strategy=lot.strategy,
                    source=lot.source,
                    stop=lot.stop,
                    close_ticket_id=fill.ticket_id,
                )
            )
            lot.quantity -= used
            qty -= used
            if not lot.quantity:
                book.popleft()
        if qty > 0 and held[key] and (held[key] < 0) == buying:
            used = min(qty, abs(held[key]))
            held[key] += used if buying else -used
            qty -= used
        if qty <= 0:
            continue
        if buying or option:
            book.append(
                _Lot(
                    qty,
                    price,
                    fill_time(fill),
                    playbooks.get(fill.ticket_id),
                    stop if buying else None,
                    mult,
                    short=not buying,
                    ticket_id=fill.ticket_id,
                    team=teams.get(fill.ticket_id),
                    spread=spread,
                    strategy=strategies.get(fill.ticket_id, fill.strategy),
                    source=sources.get(fill.ticket_id, ""),
                )
            )
        else:
            unmatched += 1

    def wanted(name: str | None) -> bool:
        return playbook is None or name == playbook

    closed = tuple(
        t for t in trades if (since is None or t.closed_at >= since) and wanted(t.playbook)
    )
    still_open = tuple(
        OpenLot(
            acct,
            sym,
            -lot.quantity if lot.short else lot.quantity,
            lot.price,
            lot.opened_at,
            lot.playbook,
            lot.team,
            lot.ticket_id,
            None if lot.short or lot.spread else lot.stop,
            lot.strategy,
            lot.source,
        )
        for (acct, sym), book in lots.items()
        for lot in book
        if wanted(lot.playbook)
    )
    return Results(closed, still_open, unmatched)


def source_words(source: Any, signals: dict[str, str] | None = None) -> str:
    """Where an order's idea came from, as the user reads it, from its intent's `source`:
    a signal's source ("telegram:main"), "job NAME", "playbook NAME", "chat" or "you"."""
    text = str(source or "")
    kind, _, name = text.partition(":")
    if kind == "signal":
        return (signals or {}).get(name) or "a signal"
    if kind in ("job", "playbook") and name:
        return f"{kind} {name}"
    return {"agent": "chat", "user": "you", "": "unknown"}.get(text, text)


def _exit_kind(order: dict[str, Any]) -> str:
    kind = order["intent"].get("order_type")
    if kind in ("stop", "stop_limit"):
        return "stop"
    if kind == "limit" and order.get("parent_id"):  # a bracket's take-profit leg
        return "target"
    return "sell"


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


@dataclass(frozen=True)
class ReviewSummary:
    """What the reviewer did: tickets it read, those it flagged (a concern or a reject),
    those it couldn't check, and how the flagged ones that were placed anyway went."""

    reviewed: int
    flagged: int
    rejected: int
    unavailable: int
    placed: int  # flagged tickets that were approved and sent anyway
    trades: Summary  # closed trades those placed tickets opened

    def describe(self) -> str:
        """In a sentence, for `opentrader report` and the Results page; "" when the
        reviewer read no tickets."""
        if not self.reviewed:
            return ""
        noun = "ticket" if self.reviewed == 1 else "tickets"
        text = f"reviewer read {self.reviewed} {noun}, flagged {self.flagged}"
        if self.rejected:
            text += f" ({self.rejected} rejected)"
        if self.unavailable:
            text += f", couldn't check {self.unavailable}"
        if self.flagged:
            text += f"; {self.placed} flagged placed anyway"
            t = self.trades
            if t.trades:
                won = f", {t.wins} won" if t.trades > 1 else (" won" if t.wins else " lost")
                pnl = f"{'+' if t.pnl >= 0 else '-'}${abs(t.pnl):,.2f}"
                closed = f"{t.trades} closed trade{'s' * (t.trades != 1)}"
                text += f", {closed}{won}, P&L {pnl}"
        return text


def review_summary(
    journal: Journal,
    results: Results,
    *,
    since: datetime | None = None,
    account_ref: str | None = None,
) -> ReviewSummary:
    """The reviewer's record since `since`, against `results` for how flagged trades went.
    A verdict used again (an inbox ticket placed later) counts once."""
    verdicts: dict[str, str] = {}  # by ticket
    asked: dict[tuple[str, str], str] = {}  # by the review itself: each time it was asked
    for e in journal.events(kind="ticket_reviewed", account_ref=account_ref, since=since):
        verdict = str(e.payload.get("verdict"))
        verdicts[e.ticket_id or ""] = verdict
        asked[(str(e.payload.get("order")), str(e.payload.get("at")))] = verdict
    flagged = {t for t, v in verdicts.items() if v in ("concern", "reject")}
    approved = {
        e.ticket_id for e in journal.events(kind="approval", account_ref=account_ref, since=since)
    }
    return ReviewSummary(
        reviewed=len(asked),
        flagged=sum(1 for v in asked.values() if v in ("concern", "reject")),
        rejected=sum(1 for v in asked.values() if v == "reject"),
        unavailable=sum(1 for v in asked.values() if v == "unavailable"),
        placed=len(flagged & approved),
        trades=summarize(t for t in results.trades if t.ticket_id in flagged),
    )
