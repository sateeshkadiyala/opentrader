"""Trading results from the journal: closed trades, win rate and P&L, by playbook.

Every fill the order gate saw is in the journal with its order, so results need no broker
call. Buys open lots and sells close them first in, first out, per account and symbol. A sell
with no lot to close (shares bought before opentrader, say) is counted but not scored. A
trade belongs to the playbook of the ticket that bought it, and when that buy carried a
stop-loss its result is also given in R: the P&L divided by what the stop put at risk.

Options count per contract (100 shares). A bought option is risked in full, so its R is the
P&L over the premium paid. An option sold with no long to close (a covered call, a
cash-secured put) opens a short lot, which a later buy or the contract's expiry closes.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from decimal import Decimal
from typing import Any

from .sqlite import Journal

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
    exit: str  # stop, target, sell, expiry (or buy, closing a short)
    risk: Decimal | None = None  # dollars between the entry and the stop-loss, if one was set
    multiplier: int = 1  # shares per unit: 100 for an option contract
    short: bool = False  # sold first (a written option), bought back later
    fees: Decimal = ZERO  # commissions paid on both fills (backtests; the journal has none)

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


def trade_results(
    journal: Journal,
    *,
    since: datetime | None = None,
    account_ref: str | None = None,
    playbook: str | None = None,
) -> Results:
    """Closed trades (those closed at or after `since`) and the lots still open."""
    orders: dict[str, dict[str, Any]] = {}
    for event in journal.events(kind="order", account_ref=account_ref):
        orders[event.order_id or ""] = event.payload["order"]
    playbooks = {
        e.ticket_id: e.payload.get("playbook")
        for e in journal.events(kind="proposal", account_ref=account_ref)
    }

    lots: dict[tuple[str, str], deque[_Lot]] = defaultdict(deque)
    trades: list[Trade] = []
    unmatched = 0
    for fill in journal.events(kind="fill", account_ref=account_ref):
        order = orders.get(fill.order_id or "")
        if order is None or fill.payload.get("price") is None:
            continue
        intent = order["intent"]
        qty, price = Decimal(fill.payload["quantity"]), Decimal(fill.payload["price"])
        if qty <= 0:
            continue
        key = (fill.account_ref or intent["account_ref"], intent["instrument"]["symbol"])
        option = intent["instrument"].get("option")
        mult = int(option.get("multiplier", 100)) if option else 1
        buying = intent["side"] == "buy"
        book = lots[key]
        exit_kind = _exit_kind(order) if not buying else "buy"
        # A buy first closes short lots, a sell long ones; what is left opens a lot.
        while qty > 0 and book and book[0].short == buying:
            lot = book[0]
            used = min(qty, lot.quantity)
            if lot.short:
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
                    closed_at=fill.ts,
                    playbook=lot.playbook,
                    exit="expiry" if order["intent"].get("source") == "expiry" else exit_kind,
                    risk=risk,
                    multiplier=mult,
                    short=lot.short,
                )
            )
            lot.quantity -= used
            qty -= used
            if not lot.quantity:
                book.popleft()
        if qty <= 0:
            continue
        if buying or option:
            stop = intent.get("stop_loss") if buying else None
            book.append(
                _Lot(
                    qty,
                    price,
                    fill.ts,
                    playbooks.get(fill.ticket_id),
                    _dec(stop),
                    mult,
                    short=not buying,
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
        )
        for (acct, sym), book in lots.items()
        for lot in book
        if wanted(lot.playbook)
    )
    return Results(closed, still_open, unmatched)


def _exit_kind(order: dict[str, Any]) -> str:
    kind = order["intent"].get("order_type")
    if kind == "stop":
        return "stop"
    if kind == "limit" and order.get("parent_id"):  # a bracket's take-profit leg
        return "target"
    return "sell"


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))
