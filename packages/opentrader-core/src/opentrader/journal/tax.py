"""A tax worksheet from the journal: each sale in a year, laid out like Form 8949.

Built on `trade_results`, so lots close first in, first out per account and symbol, as most
brokers default to. Each closed trade is one row: what was sold, when it was bought and sold
(the market's days), proceeds, cost basis, and the gain or loss. A position held more than a
year is long term.

Wash sales: a loss on shares sold within 30 days before or after buying the same symbol again
(in any account the journal covers) is disallowed. The disallowed loss shows as a "W"
adjustment on that row and is added to the cost basis of the shares bought back, whose
holding period also takes over the days the sold shares were held. A replacement lot takes
on no more shares than it holds, and its added basis is spread evenly over its shares. Only
sales of long positions are checked; an option contract is its own symbol, not
"substantially identical" to its stock.

This is a worksheet to check against the broker's Form 1099-B, not a filing: the journal holds
no commissions or fees, corporate actions or shares bought outside opentrader, and the broker's
figures are the ones reported to the IRS. Paper accounts are left out unless asked for.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from decimal import Decimal

from .results import ZERO, Results, Trade

WASH_DAYS = 30
NOTE = (
    "A worksheet to check against your broker's Form 1099-B, not tax advice: the journal has "
    "no fees, corporate actions or trades made outside opentrader."
)
CENT = Decimal("0.01")


@dataclass(frozen=True)
class Sale:
    """One Form 8949 row."""

    account_ref: str
    symbol: str
    quantity: Decimal
    acquired: date
    sold: date
    proceeds: Decimal
    cost: Decimal  # with any wash-sale loss carried in from an earlier sale
    wash: Decimal = ZERO  # loss disallowed on this sale (a positive amount)
    long_term: bool = False
    short: bool = False  # a written option bought back: "acquired" is when it was sold

    @property
    def gain(self) -> Decimal:
        """Gain or loss as reported: proceeds less cost, plus any disallowed loss."""
        return self.proceeds - self.cost + self.wash

    @property
    def description(self) -> str:
        qty = f"{self.quantity.normalize():f}"
        return f"{qty} {self.symbol}" + (" (short)" if self.short else "")


@dataclass(frozen=True)
class TaxTotals:
    sales: int
    proceeds: Decimal
    cost: Decimal
    wash: Decimal
    gain: Decimal


@dataclass(frozen=True)
class TaxYear:
    year: int
    sales: tuple[Sale, ...]
    carried: Decimal = ZERO  # disallowed losses now in the basis of shares still held
    accounts: tuple[str, ...] = ()

    def totals(self, long_term: bool | None = None) -> TaxTotals:
        rows = [s for s in self.sales if long_term is None or s.long_term == long_term]
        return TaxTotals(
            sales=len(rows),
            proceeds=sum((s.proceeds for s in rows), ZERO),
            cost=sum((s.cost for s in rows), ZERO),
            wash=sum((s.wash for s in rows), ZERO),
            gain=sum((s.gain for s in rows), ZERO),
        )

    def to_csv(self) -> str:
        """Form 8949's columns (a) to (h), plus the term and account."""
        out = io.StringIO()
        w = csv.writer(out, lineterminator="\n")
        w.writerow(
            [
                "Description",
                "Date acquired",
                "Date sold",
                "Proceeds",
                "Cost basis",
                "Code",
                "Adjustment",
                "Gain or loss",
                "Term",
                "Account",
            ]
        )
        for s in self.sales:
            w.writerow(
                [
                    _csv_text(s.description),
                    s.acquired.isoformat(),
                    s.sold.isoformat(),
                    _money(s.proceeds),
                    _money(s.cost),
                    "W" if s.wash else "",
                    _money(s.wash) if s.wash else "",
                    _money(s.gain),
                    "long" if s.long_term else "short",
                    _csv_text(s.account_ref),
                ]
            )
        return out.getvalue()


@dataclass
class _Buy:
    account_ref: str
    symbol: str
    opened_at: datetime
    quantity: Decimal
    sold: Decimal = ZERO  # shares of it sold so far
    replaced: Decimal = ZERO  # shares already standing in for a wash-sale loss
    added: Decimal = ZERO  # disallowed losses added to its basis
    tacked: timedelta = field(default_factory=timedelta)  # holding period taken over


def tax_year(
    results: Results,
    year: int,
    tz: tzinfo,
    keep: Callable[[str], bool] = lambda account_ref: True,
) -> TaxYear:
    """The year's sales in the accounts `keep` picks. `results` should hold every closed
    trade, not just the year's: a wash sale needs the trades either side of it."""
    trades = sorted((t for t in results.trades if keep(t.account_ref)), key=lambda t: t.closed_at)
    open_lots = [
        (lot.account_ref, lot.symbol, lot.opened_at, lot.quantity * lot.multiplier)
        for lot in results.open_lots
        if keep(lot.account_ref)
    ]
    buys: dict[tuple[str, str, datetime], _Buy] = {}
    for t in trades:
        if not t.short:
            key = (t.account_ref, t.symbol, t.opened_at)
            buy = buys.setdefault(key, _Buy(t.account_ref, t.symbol, t.opened_at, ZERO))
            buy.quantity += t.quantity * t.multiplier
    for account, symbol, opened_at, shares in open_lots:
        if shares > 0:
            key = (account, symbol, opened_at)
            buy = buys.setdefault(key, _Buy(account, symbol, opened_at, ZERO))
            buy.quantity += shares
    by_symbol: dict[str, list[_Buy]] = {}
    for buy in sorted(buys.values(), key=lambda b: b.opened_at):
        by_symbol.setdefault(buy.symbol, []).append(buy)

    sales: list[Sale] = []
    for t in trades:
        units = t.quantity * t.multiplier
        if t.short:
            proceeds, cost = t.entry_price * units, t.exit_price * units
            acquired, held = t.opened_at, t.closed_at - t.opened_at
            wash = ZERO
        else:
            own = buys[(t.account_ref, t.symbol, t.opened_at)]
            share = units / own.quantity
            proceeds = t.exit_price * units
            cost = t.entry_price * units + own.added * share
            held = t.closed_at - t.opened_at + own.tacked
            acquired = t.opened_at - own.tacked
            own.sold += units
            wash = _wash(t, units, proceeds - cost, held, by_symbol[t.symbol])
        sales.append(
            Sale(
                account_ref=t.account_ref,
                symbol=t.symbol,
                quantity=t.quantity,
                acquired=acquired.astimezone(tz).date(),
                sold=t.closed_at.astimezone(tz).date(),
                proceeds=proceeds.quantize(CENT),
                cost=cost.quantize(CENT),
                wash=wash.quantize(CENT),
                long_term=_long_term(
                    acquired.astimezone(tz).date(), t.closed_at.astimezone(tz).date()
                ),
                short=t.short,
            )
        )
    carried = sum(
        (b.added * (b.quantity - b.sold) / b.quantity for b in buys.values() if b.quantity),
        ZERO,
    )
    in_year = tuple(s for s in sales if s.sold.year == year)
    return TaxYear(
        year=year,
        sales=in_year,
        carried=carried.quantize(CENT),
        accounts=tuple(sorted({s.account_ref for s in in_year})),
    )


def _wash(t: Trade, units: Decimal, gain: Decimal, held: timedelta, buys: list[_Buy]) -> Decimal:
    """The loss on `t` that buying the symbol again within 30 days disallows, carried into
    the basis of those shares."""
    if gain >= 0:
        return ZERO
    left, disallowed = units, ZERO
    window = timedelta(days=WASH_DAYS)
    for buy in buys:
        if left <= 0:
            break
        if buy.opened_at == t.opened_at and buy.account_ref == t.account_ref:
            continue  # the shares being sold
        if abs(buy.opened_at - t.closed_at) > window:
            continue
        free = min(buy.quantity - buy.replaced, buy.quantity - buy.sold)
        if free <= 0:
            continue
        used = min(left, free)
        part = -gain * used / units
        buy.replaced += used
        buy.added += part
        buy.tacked = max(buy.tacked, held)
        disallowed += part
        left -= used
    return disallowed


def _long_term(acquired: date, sold: date) -> bool:
    """Held more than one year: sold after the anniversary of the day after it was bought."""
    try:
        anniversary = acquired.replace(year=acquired.year + 1)
    except ValueError:  # bought on 29 February
        anniversary = date(acquired.year + 1, 3, 1)
    return sold > anniversary


def _money(value: Decimal) -> str:
    return f"{value.quantize(CENT):f}"


def _csv_text(text: str) -> str:
    """No cell a spreadsheet would run as a formula."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text
