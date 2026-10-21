"""The backtest engine: a long-only daily-bar simulation sized by the user's own risk limits.

Day by day, across every symbol at once:

- A buy decided at yesterday's close fills at today's open (plus slippage), or for a limit
  entry on the first day the low reaches the limit. It is sized like a live ticket: the most
  shares that stay inside `max_risk_per_trade_pct` (measured at the stop), `max_position_pct`,
  `max_order_notional`, `max_open_positions` and the cash on hand.
- A held position sells at its stop or target when the day's range reaches it, at the open
  when the price gaps through, and at the stop when one day touches both (the cautious
  reading, since daily bars don't say which came first). On the day a limit entry fills below
  the open, the target counts only if the close reached it, since the high may have come first.
- Each trade's P&L is net of the fee paid on its buy and its sell.
- A strategy's sell signal fills at the next open; open positions are sold at the last close.

What it can't know from daily bars: intraday order, partial fills, the daily loss and order
count limits, and whether the price ever traded at the limit for the size wanted.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal

from ..core.models import Bar
from ..governance.risk import RiskLimits
from ..journal.results import Summary, Trade, summarize
from .strategies import Plan, Setup

ZERO = Decimal(0)
CENT = Decimal("0.01")


@dataclass(frozen=True)
class Costs:
    slippage_bps: Decimal = Decimal(5)  # paid on every fill, against you
    fee: Decimal = ZERO  # per order

    def buy(self, price: Decimal) -> Decimal:
        return (price * (1 + self.slippage_bps / 10000)).quantize(CENT)

    def sell(self, price: Decimal) -> Decimal:
        return (price * (1 - self.slippage_bps / 10000)).quantize(CENT)


DEFAULT_COSTS = Costs()


@dataclass
class _Position:
    symbol: str
    quantity: Decimal
    entry: Decimal
    opened: datetime
    stop: Decimal | None
    target: Decimal | None
    reason: str
    bars_held: int = 0
    max_hold: int | None = None
    last: Decimal = ZERO


@dataclass
class _Pending:
    setup: Setup
    left: int  # bars the entry may still fill on


@dataclass(frozen=True)
class Skip:
    when: date
    symbol: str
    reason: str


@dataclass(frozen=True)
class BacktestResult:
    strategy: str
    settings: str
    symbols: tuple[str, ...]
    start: date
    end: date
    starting_equity: Decimal
    trades: tuple[Trade, ...]
    equity: tuple[tuple[date, Decimal], ...]
    skipped: tuple[Skip, ...]
    exposure_days: int
    benchmark_pct: Decimal | None  # equal-weight buy and hold of the same symbols
    fees: Decimal
    notes: tuple[str, ...] = ()
    reasons: Mapping[tuple[str, datetime], str] = field(default_factory=dict)
    sized_by: Mapping[str, int] = field(default_factory=dict)  # which limit set each size

    @property
    def summary(self) -> Summary:
        return summarize(self.trades)

    @property
    def final_equity(self) -> Decimal:
        return self.equity[-1][1] if self.equity else self.starting_equity

    @property
    def return_pct(self) -> Decimal:
        return (self.final_equity / self.starting_equity - 1) * 100

    @property
    def cagr_pct(self) -> Decimal | None:
        days = (self.end - self.start).days
        if days < 30 or self.final_equity <= 0:
            return None
        growth = float(self.final_equity / self.starting_equity)
        return Decimal(str(round((growth ** (365.25 / days) - 1) * 100, 4)))

    @property
    def max_drawdown_pct(self) -> Decimal:
        peak, worst = ZERO, ZERO
        for _, value in self.equity:
            peak = max(peak, value)
            if peak > 0:
                worst = min(worst, (value / peak - 1) * 100)
        return worst

    @property
    def exposure_pct(self) -> Decimal:
        return Decimal(self.exposure_days) / len(self.equity) * 100 if self.equity else ZERO

    @property
    def sharpe(self) -> Decimal | None:
        """Annualized, from daily equity changes, with no risk-free rate."""
        values = [float(v) for _, v in self.equity]
        changes = [b / a - 1 for a, b in zip(values, values[1:], strict=False) if a > 0]
        if len(changes) < 20:
            return None
        mean = sum(changes) / len(changes)
        var = sum((c - mean) ** 2 for c in changes) / (len(changes) - 1)
        if var <= 0:
            return None
        return Decimal(str(round(mean / math.sqrt(var) * math.sqrt(252), 2)))

    @property
    def average_days_held(self) -> Decimal | None:
        if not self.trades:
            return None
        total = sum((t.closed_at - t.opened_at).days for t in self.trades)
        return Decimal(total) / len(self.trades)


def simulate(
    bars: Mapping[str, Sequence[Bar]],
    plans: Mapping[str, Plan],
    *,
    start: date,
    end: date,
    limits: RiskLimits,
    equity: Decimal,
    costs: Costs = DEFAULT_COSTS,
    strategy: str = "",
    settings: str = "",
    playbook: str | None = None,
    notes: Sequence[str] = (),
) -> BacktestResult:
    """Run `plans` over `bars` (each symbol's bars oldest first; history before `start` only
    feeds the strategy's indicators)."""
    symbols = sorted(bars)
    index: dict[str, dict[date, int]] = {
        s: {b.ts.date(): i for i, b in enumerate(bars[s])} for s in symbols
    }
    days = sorted({d for s in symbols for d in index[s] if start <= d <= end})
    cash = equity
    positions: dict[str, _Position] = {}
    pending: dict[str, _Pending] = {}
    trades: list[Trade] = []
    reasons: dict[tuple[str, datetime], str] = {}
    skipped: list[Skip] = []
    curve: list[tuple[date, Decimal]] = []
    fees = ZERO
    sized_by: dict[str, int] = {}
    exposure = 0
    mark = equity

    def allowed(symbol: str) -> str | None:
        if limits.symbols and symbol not in limits.symbols:
            return "not on the symbol allowlist"
        if symbol in limits.blocked_symbols:
            return "a blocked symbol"
        return None

    def close(pos: _Position, price: Decimal, when: datetime, how: str) -> None:
        nonlocal cash, fees
        fill = costs.sell(price)
        cash += fill * pos.quantity - costs.fee
        fees += costs.fee
        risk = (pos.entry - pos.stop) * pos.quantity if pos.stop and pos.stop < pos.entry else None
        trade = Trade(
            account_ref="backtest",
            symbol=pos.symbol,
            quantity=pos.quantity,
            entry_price=pos.entry,
            exit_price=fill,
            opened_at=pos.opened,
            closed_at=when,
            playbook=playbook,
            exit=how,
            risk=risk,
            fees=costs.fee * 2,  # the buy's and this sell's
        )
        trades.append(trade)
        reasons[(pos.symbol, pos.opened)] = pos.reason
        del positions[pos.symbol]

    def size(price: Decimal, stop: Decimal | None) -> tuple[Decimal, str]:
        caps: list[tuple[Decimal, str]] = [
            (mark * limits.max_position_pct / 100 / price, "max_position_pct"),
            (limits.max_order_notional / price, "max_order_notional"),
            ((cash - costs.fee) / price, "cash"),
        ]
        if stop is not None:
            caps.append(
                (
                    mark * limits.max_risk_per_trade_pct / 100 / (price - stop),
                    "max_risk_per_trade_pct",
                )
            )
        shares, by = min(caps, key=lambda c: c[0])
        return shares.to_integral_value(ROUND_DOWN), by

    def enter(symbol: str, setup: Setup, price: Decimal, bar: Bar) -> bool:
        """Buy at `price` if the limits allow; False when the entry is dropped."""
        nonlocal cash, fees
        if setup.stop is not None and setup.stop >= price:
            skipped.append(Skip(bar.ts.date(), symbol, "opened under its stop"))
            return False
        if len(positions) >= limits.max_open_positions:
            skipped.append(Skip(bar.ts.date(), symbol, "max_open_positions reached"))
            return False
        shares, by = size(price, setup.stop)
        if shares < 1:
            skipped.append(Skip(bar.ts.date(), symbol, f"no shares fit ({by})"))
            return False
        sized_by[by] = sized_by.get(by, 0) + 1
        cash -= price * shares + costs.fee
        fees += costs.fee
        positions[symbol] = _Position(
            symbol,
            shares,
            price,
            bar.ts,
            setup.stop,
            setup.target,
            setup.reason,
            max_hold=setup.max_hold,
            last=bar.close,
        )
        return True

    def manage(pos: _Position, bar: Bar, entry_bar: bool, fell_to: bool = False) -> None:
        """Stop, target and time exits for one bar; on the entry bar only after the fill.
        `fell_to` is a limit entry filled below the open: the day's high may have come before
        the fill, so the target counts only if the close reached it too."""
        stop, target = pos.stop, pos.target
        if fell_to and target is not None and bar.close < target:
            target = None
        if not entry_bar and stop is not None and bar.open <= stop:
            close(pos, bar.open, bar.ts, "stop")
        elif not entry_bar and target is not None and bar.open >= target:
            close(pos, bar.open, bar.ts, "target")
        elif stop is not None and bar.low <= stop:
            close(pos, stop, bar.ts, "stop")
        elif target is not None and bar.high >= target:
            close(pos, target, bar.ts, "target")
        elif pos.max_hold is not None and pos.bars_held >= pos.max_hold:
            close(pos, bar.close, bar.ts, "time")

    for day in days:
        for symbol in symbols:
            i = index[symbol].get(day)
            if i is None:
                continue
            bar = bars[symbol][i]
            plan = plans.get(symbol) or Plan()
            pos = positions.get(symbol)
            if pos is not None:
                pos.bars_held += 1
                if (i - 1) in plan.exits:
                    close(pos, bar.open, bar.ts, "sell")
                else:
                    manage(pos, bar, entry_bar=False)
                if symbol in positions:
                    positions[symbol].last = bar.close
                continue
            setup = plan.entries.get(i - 1)
            if setup is not None and symbol not in pending:
                why = allowed(symbol)
                if why:
                    skipped.append(Skip(day, symbol, why))
                elif limits.require_stop_loss and setup.stop is None:
                    skipped.append(Skip(day, symbol, "no stop-loss and the playbook needs one"))
                else:
                    pending[symbol] = _Pending(setup, setup.valid)
            wait = pending.get(symbol)
            if wait is None:
                continue
            limit = wait.setup.limit
            if limit is None:
                fill: Decimal | None = costs.buy(bar.open)
            elif bar.low <= limit:
                fill = costs.buy(min(bar.open, limit))
            else:
                fill = None
            wait.left -= 1
            if fill is not None:
                del pending[symbol]
                if enter(symbol, wait.setup, fill, bar):
                    fell_to = limit is not None and limit < bar.open
                    manage(positions[symbol], bar, entry_bar=True, fell_to=fell_to)
            elif wait.left <= 0:
                del pending[symbol]
                skipped.append(Skip(day, symbol, "entry price never reached"))
        held = sum((p.last * p.quantity for p in positions.values()), ZERO)
        mark = cash + held
        exposure += 1 if positions else 0
        curve.append((day, mark.quantize(CENT)))

    for pos in list(positions.values()):
        last_day = max(d for d in index[pos.symbol] if d <= end)
        last_bar = bars[pos.symbol][index[pos.symbol][last_day]]
        close(pos, last_bar.close, last_bar.ts, "end")
    if curve:
        curve[-1] = (curve[-1][0], cash.quantize(CENT))

    return BacktestResult(
        strategy=strategy,
        settings=settings,
        symbols=tuple(symbols),
        start=days[0] if days else start,
        end=days[-1] if days else end,
        starting_equity=equity,
        trades=tuple(trades),
        equity=tuple(curve),
        skipped=tuple(skipped),
        exposure_days=exposure,
        benchmark_pct=_benchmark(bars, start, end),
        fees=fees,
        notes=tuple(notes),
        reasons=reasons,
        sized_by=sized_by,
    )


def _benchmark(bars: Mapping[str, Sequence[Bar]], start: date, end: date) -> Decimal | None:
    moves = []
    for series in bars.values():
        inside = [b for b in series if start <= b.ts.date() <= end]
        if len(inside) >= 2 and inside[0].open > 0:
            moves.append(inside[-1].close / inside[0].open - 1)
    return sum(moves, ZERO) / len(moves) * 100 if moves else None
