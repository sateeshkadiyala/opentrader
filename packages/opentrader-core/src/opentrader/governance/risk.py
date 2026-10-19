"""The risk engine: plain code that every proposed order must pass before anyone is asked.

Limits come from a TOML file the user edits; the model has no tool to change them. Every
check runs on every proposal and the full report goes to the journal and back to the agent,
so it can adjust (smaller size, a limit price) instead of guessing. Plugins can add rules
through `extra_rules`; the built-in checks always run and cannot be removed.

`HARD_LIMITS` caps how far risk.toml can loosen each limit. Standing approval rules (see
`standing.py`) only decide who approves an order that already passed every check here, so no
rule can loosen a limit either.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..core.models import (
    Account,
    AssetClass,
    Order,
    OrderIntent,
    OrderType,
    Position,
    Quote,
    Side,
)
from .calendar import MarketCalendar

# The loosest each limit may be set, whatever risk.toml says.
HARD_LIMITS: dict[str, Decimal] = {
    "max_order_notional": Decimal("1000000"),
    "max_position_pct": Decimal("100"),
    "max_open_positions": Decimal("100"),
    "max_orders_per_day": Decimal("500"),
    "max_daily_loss_pct": Decimal("50"),
    "price_band_pct": Decimal("20"),
    "max_quote_age_minutes": Decimal("240"),
    "max_risk_per_trade_pct": Decimal("25"),
}


@dataclass(frozen=True)
class RiskLimits:
    kill_switch: bool = False
    allow_live: bool = False
    asset_classes: frozenset[AssetClass] = frozenset({AssetClass.EQUITY})
    symbols: frozenset[str] = frozenset()  # allowlist; empty allows any symbol
    blocked_symbols: frozenset[str] = frozenset()
    market_hours_only: bool = False  # the regular session, with NYSE holidays and early closes
    market_closed_dates: frozenset[date] = frozenset()  # one-off closures the calendar can't know
    max_order_notional: Decimal = Decimal("10000")
    max_position_pct: Decimal = Decimal("25")  # of equity, after the order
    max_open_positions: int = 10
    max_orders_per_day: int = 20
    max_daily_loss_pct: Decimal = Decimal("3")  # of start-of-day equity; blocks new buys
    price_band_pct: Decimal = Decimal("5")  # limit price distance from the latest quote
    check_quote_age: bool = True  # while the market is open, refuse to price off an old quote
    max_quote_age_minutes: int = 15
    max_risk_per_trade_pct: Decimal = Decimal("2")  # of equity, lost if the stop-loss is hit
    require_stop_loss: bool = False  # refuse buys that come without a stop-loss

    def __post_init__(self) -> None:
        for name, cap in HARD_LIMITS.items():
            if getattr(self, name) > cap:
                raise ValueError(f"{name} can be at most {cap} (a hard limit)")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RiskLimits:
        known = {f.name: f for f in fields(cls)}
        unknown = set(data) - set(known)
        if unknown:
            raise ValueError(f"unknown risk settings: {', '.join(sorted(unknown))}")
        values: dict[str, Any] = {}
        for name, value in data.items():
            default = getattr(cls, name)
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} must be true or false")
                values[name] = value
            elif isinstance(default, Decimal | int):
                if isinstance(value, bool) or not isinstance(value, int | float | str):
                    raise ValueError(f"{name} must be a number")
                try:
                    number = Decimal(str(value))
                except ArithmeticError:
                    raise ValueError(f"{name} must be a number") from None
                if not number.is_finite() or number < 0:
                    raise ValueError(f"{name} must be zero or more")
                if isinstance(default, int):
                    if number != number.to_integral_value():
                        raise ValueError(f"{name} must be a whole number")
                    values[name] = int(number)
                else:
                    values[name] = number
            elif isinstance(value, str) or not isinstance(value, list | tuple):
                # A bare "TSLA" would otherwise become the letters T, S, L and A.
                raise ValueError(f"{name} must be a list, such as [{value!r}]")
            elif name == "asset_classes":
                values[name] = frozenset(AssetClass(v) for v in value)
            elif name == "market_closed_dates":
                values[name] = frozenset(_date(v) for v in value)
            else:
                values[name] = frozenset(str(v).upper() for v in value)
        return cls(**values)

    @classmethod
    def load(cls, path: Path | None) -> RiskLimits:
        """Read limits from a TOML file; a missing file means the defaults."""
        if path is None or not path.exists():
            return cls()
        with path.open("rb") as fh:
            return cls.from_mapping(tomllib.load(fh))

    def tightened(self, data: Mapping[str, Any]) -> RiskLimits:
        """These limits with `data` applied only where it is stricter, as a playbook's are.

        Numbers take the lower value, switches can only turn on (kill switch, market hours) or
        off (live trading), allow lists narrow and block lists grow.
        """
        other = RiskLimits.from_mapping(data)
        values: dict[str, Any] = {}
        for f in fields(self):
            if f.name not in data:
                continue
            mine, theirs = getattr(self, f.name), getattr(other, f.name)
            if f.name == "allow_live":
                values[f.name] = mine and theirs
            elif isinstance(mine, bool):
                values[f.name] = mine or theirs
            elif isinstance(mine, Decimal | int):
                values[f.name] = min(mine, theirs)
            elif f.name == "asset_classes":
                if not mine & theirs:
                    raise ValueError(
                        "asset_classes in the playbook and in risk.toml do not overlap"
                    )
                values[f.name] = mine & theirs
            elif f.name == "symbols":  # empty allows any symbol
                if not mine or not theirs:
                    values[f.name] = mine or theirs
                elif mine & theirs:
                    values[f.name] = mine & theirs
                else:
                    raise ValueError(f"{f.name} in the playbook and in risk.toml do not overlap")
            else:
                values[f.name] = mine | theirs
        return replace(self, **values)

    def describe(self) -> dict[str, str]:
        out = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, frozenset):
                empty = "any" if f.name == "symbols" else "none"
                value = ", ".join(sorted(str(v) for v in value)) or empty
            elif isinstance(value, bool):
                value = "true" if value else "false"
            out[f.name] = str(value)
        return out


def _date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ValueError(f"market_closed_dates: {value!r} is not a YYYY-MM-DD date") from None


@dataclass(frozen=True)
class RiskContext:
    """Everything the checks look at, gathered once per proposal."""

    intent: OrderIntent
    mode: str
    account: Account
    positions: Sequence[Position]
    open_orders: Sequence[Order]
    quote: Quote | None
    orders_today: int
    start_of_day_equity: Decimal | None
    now: datetime
    halted: bool = False  # the kill switch file is present

    @property
    def reference_price(self) -> Decimal | None:
        q = self.quote
        if q is None:
            return None
        order = (q.ask, q.last, q.bid) if self.intent.side is Side.BUY else (q.bid, q.last, q.ask)
        return next((p for p in order if p is not None and p.is_finite() and p > 0), None)

    @property
    def order_price(self) -> Decimal | None:
        if self.intent.limit_price is not None:
            return self.intent.limit_price
        return self.reference_price

    @property
    def notional(self) -> Decimal | None:
        price = self.order_price
        return None if price is None else price * self.intent.quantity

    def held(self, symbol: str) -> Position | None:
        return next((p for p in self.positions if p.instrument.symbol == symbol), None)

    def open_buys(self, symbol: str | None = None) -> list[Order]:
        """Open buy orders, which will add to positions if they fill."""
        return [
            o
            for o in self.open_orders
            if o.intent.side is Side.BUY
            and (symbol is None or o.intent.instrument.symbol == symbol)
        ]


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class RiskReport:
    checks: tuple[CheckResult, ...] = field(default_factory=tuple)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def failures(self) -> tuple[CheckResult, ...]:
        return tuple(c for c in self.checks if not c.passed)

    @property
    def passed_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.passed)


RiskRule = Callable[[RiskContext, RiskLimits], CheckResult]


def _money(value: Decimal) -> str:
    return f"${value:,.2f}"


def check_kill_switch(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    if limits.kill_switch or ctx.halted:
        return CheckResult("kill_switch", False, "trading is halted; run `opentrader resume`")
    return CheckResult("kill_switch", True)


def check_account_mode(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    if ctx.mode == "paper" or limits.allow_live:
        return CheckResult("account_mode", True, ctx.mode)
    return CheckResult("account_mode", False, "live trading is not enabled for this account")


def check_instrument(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    inst = ctx.intent.instrument
    if inst.asset_class not in limits.asset_classes:
        return CheckResult("instrument", False, f"{inst.asset_class.value} is not allowed")
    if inst.symbol in limits.blocked_symbols:
        return CheckResult("instrument", False, f"{inst.symbol} is on the block list")
    if limits.symbols and inst.symbol not in limits.symbols:
        return CheckResult("instrument", False, f"{inst.symbol} is not on the allow list")
    return CheckResult("instrument", True)


def check_market_hours(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    if not limits.market_hours_only:
        return CheckResult("market_hours", True, "not enforced")
    session = MarketCalendar(limits.market_closed_dates).session(ctx.now)
    return CheckResult("market_hours", session.open, session.reason)


def check_price(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    ref = ctx.reference_price
    if ref is None:
        return CheckResult("price", False, f"no quote for {ctx.intent.instrument.symbol}")
    limit = ctx.intent.limit_price
    i = ctx.intent
    if i.order_type is OrderType.STOP and i.stop_price is not None:
        wrong_side = i.stop_price >= ref if i.side is Side.SELL else i.stop_price <= ref
        if wrong_side:
            where = "at or above" if i.side is Side.SELL else "at or below"
            return CheckResult(
                "price",
                False,
                f"a {i.side.value} stop at {i.stop_price} is {where} the quote {ref} and would "
                "trigger at once",
            )
        return CheckResult("price", True, f"stop {i.stop_price}, quote {ref}")
    if limit is None or ctx.intent.order_type is not OrderType.LIMIT:
        return CheckResult("price", True, f"quote {ref}")
    off = abs(limit - ref) / ref * 100
    if off > limits.price_band_pct:
        return CheckResult(
            "price",
            False,
            f"limit {limit} is {off:.1f}% from the quote {ref} (band {limits.price_band_pct}%)",
        )
    return CheckResult("price", True, f"limit {limit} within {off:.1f}% of {ref}")


def check_quote_age(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """An old quote makes every price-based check wrong (a gap since then, a halt), and
    delayed feeds are common. Outside the regular session quotes are old by nature, so the
    check only applies while the market is open."""
    if not limits.check_quote_age:
        return CheckResult("quote_age", True, "not enforced")
    if ctx.quote is None:
        return CheckResult("quote_age", False, f"no quote for {ctx.intent.instrument.symbol}")
    session = MarketCalendar(limits.market_closed_dates).session(ctx.now)
    if not session.open:
        return CheckResult("quote_age", True, "market closed; not checked")
    ts = ctx.quote.ts if ctx.quote.ts.tzinfo else ctx.quote.ts.replace(tzinfo=UTC)
    minutes = (ctx.now - ts).total_seconds() / 60
    if minutes > limits.max_quote_age_minutes:
        return CheckResult(
            "quote_age",
            False,
            f"the quote is {minutes:.0f} minutes old; the limit is "
            f"{limits.max_quote_age_minutes} while the market is open",
        )
    return CheckResult("quote_age", True, f"{max(minutes, 0):.0f} minutes old")


def check_risk_at_stop(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """What the trade loses if the stop-loss is hit, as a share of equity. This is how
    traders size positions, and it only exists once a buy carries a stop-loss."""
    i = ctx.intent
    if i.side is not Side.BUY:
        return CheckResult("risk_at_stop", True, "not a buy")
    entry = ctx.order_price
    if entry is None:
        return CheckResult("risk_at_stop", False, "cannot value the order without a price")
    if i.take_profit is not None and i.take_profit <= entry:
        return CheckResult(
            "risk_at_stop", False, f"take-profit {i.take_profit} is not above the entry {entry}"
        )
    if i.stop_loss is None:
        if limits.require_stop_loss:
            return CheckResult("risk_at_stop", False, "buys need a stop-loss on this account")
        return CheckResult("risk_at_stop", True, "no stop-loss; not measured")
    if i.stop_loss >= entry:
        return CheckResult(
            "risk_at_stop", False, f"stop-loss {i.stop_loss} is not below the entry {entry}"
        )
    equity = ctx.account.equity
    if equity <= 0:
        return CheckResult("risk_at_stop", False, "cannot size against zero equity")
    risk = (entry - i.stop_loss) * i.quantity
    pct = risk / equity * 100
    if pct > limits.max_risk_per_trade_pct:
        return CheckResult(
            "risk_at_stop",
            False,
            f"risks {_money(risk)} ({pct:.2f}% of equity) if the stop is hit; the limit is "
            f"{limits.max_risk_per_trade_pct}%",
        )
    return CheckResult("risk_at_stop", True, f"risks {_money(risk)} ({pct:.2f}% of equity)")


def check_order_notional(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    notional = ctx.notional
    if notional is None:
        return CheckResult("order_notional", False, "cannot value the order without a price")
    if notional > limits.max_order_notional:
        return CheckResult(
            "order_notional",
            False,
            f"{_money(notional)} is over the {_money(limits.max_order_notional)} per-order limit",
        )
    return CheckResult("order_notional", True, _money(notional))


def max_buy_shares(ctx: RiskContext, limits: RiskLimits) -> dict[str, Any]:
    """The most whole shares a buy can be and still pass the sizing checks, priced exactly as
    the checks will price it. `ctx.intent` supplies the symbol, the limit price and the
    stop-loss; its quantity is ignored."""
    price = ctx.order_price
    if price is None or price <= 0:
        return {"error": "no price for this symbol, so a buy can't be sized"}
    equity = ctx.account.equity
    symbol = ctx.intent.instrument.symbol
    held = ctx.held(symbol)
    current = (held.market_value or held.avg_price * held.quantity) if held else Decimal(0)
    pending = sum(
        # valued as check_position_size values them: an open market buy at the live price
        (o.intent.limit_price or ctx.reference_price or price)
        * (o.intent.quantity - o.filled_quantity)
        for o in ctx.open_buys(symbol)
    )
    caps = {
        "max_order_value": limits.max_order_notional / price,
        "max_position_value": (equity * limits.max_position_pct / 100 - current - pending) / price,
        "buying_power": ctx.account.buying_power / price,
    }
    stop = ctx.intent.stop_loss
    if stop is not None:
        if stop >= price:
            return {"error": f"stop-loss {stop} is not below the price {price}"}
        caps["max_loss_at_stop"] = equity * limits.max_risk_per_trade_pct / 100 / (price - stop)
    shares = {name: max(int(cap), 0) for name, cap in caps.items()}
    binding = min(shares, key=lambda name: shares[name])
    return {
        "max_shares": shares[binding],
        "limited_by": binding,
        "priced_at": price,
        "priced_from": "your limit price" if ctx.intent.limit_price else "the live quote",
    }


def check_buying_power(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    notional = ctx.notional
    if ctx.intent.side is Side.SELL:
        return CheckResult("buying_power", True, "sells free cash")
    if notional is None or notional > ctx.account.buying_power:
        return CheckResult(
            "buying_power", False, f"buying power is {_money(ctx.account.buying_power)}"
        )
    return CheckResult("buying_power", True)


def check_position_size(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    if ctx.intent.side is Side.SELL:
        return CheckResult("position_size", True, "reduces the position")
    notional, equity = ctx.notional, ctx.account.equity
    if notional is None:
        return CheckResult("position_size", False, "cannot value the order without a price")
    if equity <= 0:
        return CheckResult("position_size", False, "cannot size against zero equity")
    symbol = ctx.intent.instrument.symbol
    held = ctx.held(symbol)
    current = (held.market_value or held.avg_price * held.quantity) if held else Decimal(0)
    # Resting buys in the same symbol count too; otherwise several small limit orders could
    # add up to a position far over the limit once they fill.
    pending = Decimal(0)
    for order in ctx.open_buys(symbol):
        price = order.intent.limit_price or ctx.reference_price
        if price is None:
            return CheckResult("position_size", False, "cannot value open orders without a price")
        pending += price * (order.intent.quantity - order.filled_quantity)
    pct = (current + pending + notional) / equity * 100
    if pct > limits.max_position_pct:
        return CheckResult(
            "position_size",
            False,
            f"would be {pct:.1f}% of equity; the limit is {limits.max_position_pct}%",
        )
    return CheckResult("position_size", True, f"{pct:.1f}% of equity")


def check_open_positions(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    symbol = ctx.intent.instrument.symbol
    # Symbols with resting buys count as positions: they become one if the order fills.
    symbols = {p.instrument.symbol for p in ctx.positions if p.quantity}
    symbols |= {o.intent.instrument.symbol for o in ctx.open_buys()}
    if ctx.intent.side is Side.BUY and symbol not in symbols:
        if len(symbols) >= limits.max_open_positions:
            return CheckResult(
                "open_positions",
                False,
                f"already {len(symbols)} positions, counting open buy orders",
            )
    return CheckResult("open_positions", True)


def check_orders_per_day(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    if ctx.orders_today >= limits.max_orders_per_day:
        return CheckResult(
            "orders_per_day",
            False,
            f"{ctx.orders_today} orders today; the limit is {limits.max_orders_per_day}",
        )
    return CheckResult("orders_per_day", True, f"{ctx.orders_today} so far today")


def check_daily_loss(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    start = ctx.start_of_day_equity
    if ctx.intent.side is Side.SELL or not start:
        return CheckResult("daily_loss", True)
    loss_pct = (start - ctx.account.equity) / start * 100
    if loss_pct >= limits.max_daily_loss_pct:
        return CheckResult(
            "daily_loss",
            False,
            f"down {loss_pct:.1f}% today; new buys stop at {limits.max_daily_loss_pct}%",
        )
    return CheckResult("daily_loss", True)


def check_duplicate(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    i = ctx.intent
    for order in ctx.open_orders:
        o = order.intent
        same = (o.instrument, o.side, o.quantity, o.order_type, o.limit_price, o.stop_price) == (
            i.instrument,
            i.side,
            i.quantity,
            i.order_type,
            i.limit_price,
            i.stop_price,
        )
        if same:
            return CheckResult("duplicate", False, f"same as open order {order.order_id}")
    return CheckResult("duplicate", True)


BUILTIN_RULES: tuple[RiskRule, ...] = (
    check_kill_switch,
    check_account_mode,
    check_instrument,
    check_market_hours,
    check_price,
    check_quote_age,
    check_risk_at_stop,
    check_order_notional,
    check_buying_power,
    check_position_size,
    check_open_positions,
    check_orders_per_day,
    check_daily_loss,
    check_duplicate,
)


class RiskEngine:
    def __init__(self, limits: RiskLimits, extra_rules: Sequence[RiskRule] = ()) -> None:
        self.limits = limits
        self.rules = (*BUILTIN_RULES, *extra_rules)

    def check(self, ctx: RiskContext) -> RiskReport:
        results = []
        for rule in self.rules:
            try:
                results.append(rule(ctx, self.limits))
            except Exception as exc:  # a broken rule blocks, it never waves an order through
                name = getattr(rule, "__name__", "rule")
                results.append(CheckResult(name, False, f"{type(exc).__name__}: {exc}"))
        return RiskReport(tuple(results))
