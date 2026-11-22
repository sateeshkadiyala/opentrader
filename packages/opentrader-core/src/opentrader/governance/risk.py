"""The risk engine: plain code that every proposed order must pass before anyone is asked.

Limits come from a TOML file the user edits; the model has no tool to change them. Every
check runs on every proposal and the full report goes to the journal and back to the agent,
so it can adjust (smaller size, a limit price) instead of guessing. Plugins can add rules
through `extra_rules`; the built-in checks always run and cannot be removed.

`HARD_LIMITS` caps how far risk.toml can loosen each limit. Standing approval rules (see
`standing.py`) only decide who approves an order that already passed every check here, so no
rule can loosen a limit either.

risk.toml's `[reviewer]` table (`model`, `mode`) turns on a second model that reads each
ticket once these checks pass (see `reviewer.py`). It is kept here as `reviewer_model` and
`reviewer_mode`, so it is tightened and loosened by the same rules as every other limit.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..core.crypto import floor_quantity, stop_limit_price
from ..core.models import (
    Account,
    AssetClass,
    Instrument,
    OptionRight,
    Order,
    OrderIntent,
    OrderType,
    Position,
    Quote,
    Side,
)
from ..core.options import expiry_date, multiplier, resolve_instrument, underlying_of
from ..core.spreads import SpreadShape, analyze, net_mid, net_natural, pair_shorts
from .calendar import MARKET_TZ, MarketCalendar

# The loosest each limit may be set, whatever risk.toml says.
HARD_LIMITS: dict[str, Decimal] = {
    "max_order_notional": Decimal("1000000"),
    "reviewer_timeout_seconds": Decimal("600"),
    "max_position_pct": Decimal("100"),
    "max_open_positions": Decimal("100"),
    "max_orders_per_day": Decimal("500"),
    "max_daily_loss_pct": Decimal("50"),
    "price_band_pct": Decimal("20"),
    "max_quote_age_minutes": Decimal("240"),
    "max_risk_per_trade_pct": Decimal("25"),
    "max_options_pct": Decimal("100"),
    "option_price_band_pct": Decimal("50"),
    "max_crypto_pct": Decimal("100"),
    "max_spread_pct": Decimal("50"),
}
# Limits where a higher value is the stricter one, so tightening keeps the higher.
HIGHER_IS_STRICTER = frozenset({"market_gap_pct", "crypto_stop_limit_pct"})
MAX_MARKET_GAP_PCT = Decimal("100")
# A crypto stop-limit's limit this far below its stop is as good as a market sell.
MAX_CRYPTO_STOP_LIMIT_PCT = Decimal("25")


@dataclass(frozen=True)
class RiskLimits:
    kill_switch: bool = False
    allow_live: bool = True  # live orders still need `opentrader live enable` per account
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
    # Market orders: refused when the bid/ask spread is wider than this (% of the midpoint),
    # and, placed while the regular session is closed, checked as if the price had moved
    # market_gap_pct against you by the open, where they fill.
    max_spread_pct: Decimal = Decimal("2")
    market_gap_pct: Decimal = Decimal("5")
    max_risk_per_trade_pct: Decimal = Decimal("2")  # of equity, lost if the stop-loss is hit
    require_stop_loss: bool = False  # refuse buys that come without a stop-loss
    # Options, once "option" is in asset_classes:
    max_options_pct: Decimal = Decimal("10")  # long option premium held, as % of equity
    option_price_band_pct: Decimal = Decimal("20")  # limit distance from the bid/ask midpoint
    allow_covered_options: bool = True  # write covered calls and cash-secured puts
    allow_same_day_expiry: bool = False  # open positions in contracts expiring today
    # Crypto, once "crypto" is in asset_classes:
    max_crypto_pct: Decimal = Decimal("10")  # crypto held plus open buys, as % of equity
    # A crypto stop goes to the broker as a stop-limit sell (crypto takes no plain stops),
    # with its limit this far below the stop. A fast drop past the limit leaves it unfilled.
    crypto_stop_limit_pct: Decimal = Decimal("2")
    # The reviewer, from risk.toml's [reviewer] table: "" is off; "block" lets a reject stop
    # the order, "advise" only shows the verdict
    reviewer_model: str = ""
    reviewer_mode: str = "advise"
    reviewer_timeout_seconds: int = 0  # 0: 60s, or 180s for a local Ollama model

    def __post_init__(self) -> None:
        for name, cap in HARD_LIMITS.items():
            if getattr(self, name) > cap:
                raise ValueError(f"{name} can be at most {cap} (a hard limit)")
        pct = self.crypto_stop_limit_pct
        if not 0 < pct <= MAX_CRYPTO_STOP_LIMIT_PCT:
            raise ValueError(
                f"crypto_stop_limit_pct must be more than 0 and at most "
                f"{MAX_CRYPTO_STOP_LIMIT_PCT} (a limit at the stop rarely fills in a drop)"
            )
        if self.market_gap_pct > MAX_MARKET_GAP_PCT:
            raise ValueError(f"market_gap_pct can be at most {MAX_MARKET_GAP_PCT}")
        if self.reviewer_mode not in REVIEWER_MODES:
            raise ValueError("reviewer mode must be advise or block")
        if self.reviewer_model and not REVIEWER_MODEL.match(self.reviewer_model):
            raise ValueError(
                "reviewer model must be provider:model, such as anthropic:claude-haiku-4-5 "
                "or ollama:qwen3.5"
            )

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RiskLimits:
        data = _flatten_reviewer(data)
        known = {f.name: f for f in fields(cls)}
        unknown = set(data) - set(known)
        if unknown:
            raise ValueError(f"unknown risk settings: {', '.join(sorted(unknown))}")
        values: dict[str, Any] = {}
        for name, value in data.items():
            default = getattr(cls, name)
            if isinstance(default, str):
                if not isinstance(value, str):
                    raise ValueError(f"[reviewer] {REVIEWER_KEYS[name]} must be text in quotes")
                values[name] = value.strip().lower() if name == "reviewer_mode" else value.strip()
            elif isinstance(default, bool):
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
                cap = HARD_LIMITS.get(name)
                if cap is not None and number > cap:  # before int(): 1E10000000 takes minutes
                    raise ValueError(f"{name} can be at most {cap} (a hard limit)")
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

        Numbers take the lower value (the higher for HIGHER_IS_STRICTER), switches can only
        turn on (kill switch, market hours) or off (live trading), allow lists narrow and block
        lists grow. The reviewer can only be turned on (risk.toml's model stays when it has
        one) or from advise to block.
        """
        other = RiskLimits.from_mapping(data)
        given = _flatten_reviewer(data)
        values: dict[str, Any] = {}
        for f in fields(self):
            if f.name not in given:
                continue
            mine, theirs = getattr(self, f.name), getattr(other, f.name)
            if f.name == "reviewer_model":
                values[f.name] = mine or theirs
            elif f.name == "reviewer_mode":
                values[f.name] = "block" if "block" in (mine, theirs) else mine
            elif f.name == "reviewer_timeout_seconds":  # 0 is automatic: compare the waits
                from .reviewer import Reviewer  # imported late: reviewer.py imports this module

                model = values.get("reviewer_model", self.reviewer_model)
                wait = Reviewer().timeout_for
                shorter = theirs and wait(model, theirs) < wait(model, mine)
                values[f.name] = theirs if shorter else mine
            elif f.name.startswith("allow_"):  # permissions: a playbook can only take away
                values[f.name] = mine and theirs
            elif isinstance(mine, bool):
                values[f.name] = mine or theirs
            elif f.name in HIGHER_IS_STRICTER:
                values[f.name] = max(mine, theirs)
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

    def looser_than(self, before: RiskLimits) -> list[tuple[str, str, str]]:
        """Where these limits let through something `before` stopped, by the same rules as
        `tightened`: (setting, before, now) in words, in field order. Empty when nothing is
        looser, however much else changed."""
        out = []
        was, now = before.describe(), self.describe()
        for f in fields(self):
            old, new = getattr(before, f.name), getattr(self, f.name)
            if _looser(f.name, old, new):
                out.append((f.name, was[f.name], now[f.name]))
        return out

    def describe(self) -> dict[str, str]:
        out = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, frozenset):
                empty = "any" if f.name == "symbols" else "none"
                value = ", ".join(sorted(str(v) for v in value)) or empty
            elif isinstance(value, bool):
                value = "true" if value else "false"
            elif f.name == "reviewer_model" and not value:
                value = "off"
            elif f.name == "reviewer_timeout_seconds" and not value:
                value = "auto"
            out[f.name] = str(value)
        return out


def _looser(name: str, old: Any, new: Any) -> bool:
    if name == "reviewer_model":
        return bool(old) and not new
    if name == "reviewer_mode":
        return old == "block" and new != "block"
    if name == "reviewer_timeout_seconds":
        return False  # how long a review waits doesn't let an order through
    if name.startswith("allow_"):
        return not old and new
    if isinstance(old, bool):
        return old and not new
    if name in HIGHER_IS_STRICTER:
        return new < old
    if isinstance(old, Decimal | int):
        return new > old
    if name == "asset_classes":
        return bool(new - old)
    if name == "symbols":  # empty allows any symbol
        return bool(old) and (not new or bool(new - old))
    return bool(old - new)  # a block list that shrank


REVIEWER_MODES = ("advise", "block")
REVIEWER_MODEL = re.compile(r"^[\w.-]+:[\w.:/@-]{1,100}$")
# risk.toml's [reviewer] keys, as the fields they fill
REVIEWER_KEYS = {
    "reviewer_model": "model",
    "reviewer_mode": "mode",
    "reviewer_timeout_seconds": "timeout_seconds",
}


def _flatten_reviewer(data: Mapping[str, Any]) -> dict[str, Any]:
    """`data` with its [reviewer] table as the reviewer_* fields. Those are spelled only as
    the table in the file, so a bare reviewer_model key is refused as unknown."""
    out = dict(data)
    flat = sorted(k for k in out if k in REVIEWER_KEYS)
    if flat:
        raise ValueError(f"unknown risk settings: {', '.join(flat)} (use a [reviewer] table)")
    table = out.pop("reviewer", None)
    if table is None:
        return out
    if not isinstance(table, Mapping):
        raise ValueError('reviewer must be a table: [reviewer] with model = "provider:model"')
    keys = {v: k for k, v in REVIEWER_KEYS.items()}
    unknown = set(table) - set(keys)
    if unknown:
        raise ValueError(f"unknown [reviewer] settings: {', '.join(sorted(unknown))}")
    out.update({keys[k]: v for k, v in table.items()})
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
    live: Any = None  # the account's LiveAccount when live trading is on for it
    leg_quotes: Sequence[Quote | None] = ()  # a spread: each leg's quote, as its legs
    broker_takes_spreads: bool = False  # the broker's `supports_spreads`
    gap_pct: Decimal = Decimal(0)  # a market order's cushion while the session is closed

    @property
    def is_spread(self) -> bool:
        return self.intent.is_spread

    @property
    def spread(self) -> SpreadShape | None:
        """A spread's shape and max loss and gain; None when it isn't a spread one can
        trade (check_option says why)."""
        if not self.intent.legs:
            return None
        try:
            return analyze(self.intent)
        except ValueError:
            return None

    @property
    def max_loss(self) -> Decimal | None:
        """What a spread can lose at expiry, in dollars for the whole order."""
        shape = self.spread
        return None if shape is None else shape.max_loss

    @property
    def reference_price(self) -> Decimal | None:
        if self.is_spread:  # the net price trading every leg at its touch would get
            return net_natural(self.intent, self.leg_quotes)
        q = self.quote
        if q is None:
            return None
        order = (q.ask, q.last, q.bid) if self.intent.side is Side.BUY else (q.bid, q.last, q.ask)
        return next((p for p in order if p is not None and p.is_finite() and p > 0), None)

    @property
    def order_price(self) -> Decimal | None:
        """The price the checks size the order at: its limit, else the quote it would trade
        at, a market buy's moved up by `gap_pct` when it waits for the open."""
        if self.intent.limit_price is not None:
            return self.intent.limit_price
        ref = self.reference_price
        if ref is None or not self.gap_pct or self.intent.side is not Side.BUY:
            return ref
        return ref * (1 + self.gap_pct / 100)

    @property
    def price_now(self) -> Decimal | None:
        """`order_price` without the market-order cushion: what the order would trade at now."""
        limit = self.intent.limit_price
        return limit if limit is not None else self.reference_price

    def market_order(self) -> bool:
        i = self.intent
        return i.order_type is OrderType.MARKET and i.limit_price is None

    @property
    def multiplier(self) -> int:
        return multiplier(self.intent.instrument)

    @property
    def notional(self) -> Decimal | None:
        price = self.order_price
        return None if price is None else price * self.intent.quantity * self.multiplier

    @property
    def is_option(self) -> bool:
        return self.intent.instrument.option is not None

    @property
    def is_crypto(self) -> bool:
        return self.intent.instrument.asset_class is AssetClass.CRYPTO

    def held_quantity(self, symbol: str) -> Decimal:
        held = self.held(symbol)
        return held.quantity if held is not None else Decimal(0)

    def leg_opens(self, symbol: str, side: Side) -> bool:
        held = self.held_quantity(symbol)
        return held == 0 or (held > 0) == (side is Side.BUY)

    def opens(self) -> bool:
        """Whether the order opens or adds to a position, rather than closing one. A spread
        opens unless every one of its legs closes."""
        return any(self.leg_opens(inst.symbol, side) for inst, side, _ in self.intent.leg_orders())

    def reduces(self) -> bool:
        """Whether the order only shrinks a position: against what is held, and for no more
        than is held less what open orders on the same side already take off it. Such an order
        can't open or grow anything, whatever it is worth. A spread, only if each leg does."""
        if self.opens():
            return False
        return all(
            qty <= abs(self.held_quantity(inst.symbol)) - self.pending(inst.symbol, side)
            for inst, side, qty in self.intent.leg_orders()
        )

    def pending(self, symbol: str, side: Side) -> Decimal:
        """What open orders on this side of `symbol` would still fill, the legs of open
        spreads included. A bracket's stop and target legs count once: when one fills, the
        other is cancelled."""
        legs: dict[str, Decimal] = {}
        for o in self.open_orders:
            group = o.parent_id or o.order_id
            left = o.intent.quantity - o.filled_quantity  # spreads, for a spread
            for inst, leg_side, qty in o.intent.leg_orders():
                if inst.symbol == symbol and leg_side is side:
                    each = qty / o.intent.quantity  # a leg's ratio; 1 for a one-leg order
                    legs[group] = max(legs.get(group, Decimal(0)), left * each)
        return sum(legs.values(), Decimal(0))

    def held(self, symbol: str) -> Position | None:
        return next((p for p in self.positions if p.instrument.symbol == symbol), None)

    def open_buys(self, symbol: str | None = None) -> list[Order]:
        """Open one-leg buy orders, which will add to positions if they fill. (Open spreads
        are counted on their own: see `open_spreads`.)"""
        return [
            o
            for o in self.open_orders
            if o.intent.side is Side.BUY
            and not o.intent.legs
            and (symbol is None or o.intent.instrument.symbol == symbol)
        ]

    def open_spreads(self) -> list[Order]:
        return [o for o in self.open_orders if o.intent.legs]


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
    from .live import paper_only  # live.py imports this module

    if ctx.mode == "paper":
        return CheckResult("account_mode", True, ctx.mode)
    ref = ctx.intent.account_ref
    if paper_only():
        return CheckResult("account_mode", False, "this opentrader is paper-only (hosted)")
    if not limits.allow_live:
        return CheckResult("account_mode", False, "live trading is off (allow_live = false)")
    live = ctx.live
    if live is None:
        from ..core.paths import MAIN
        from ..core.paths import strategy as current_strategy

        name = current_strategy()
        flag = "" if name == MAIN else f" --strategy {name}"
        return CheckResult(
            "account_mode",
            False,
            f"real money is not on for the {name} strategy on {ref}; turn it on from its "
            f"Strategy page or run `opentrader live enable {ref}{flag}`",
        )
    number = ctx.account.account_number
    if live.account_number and number != live.account_number:
        return CheckResult(
            "account_mode",
            False,
            f"live trading was turned on for account {live.account_number}, but {ref} is "
            f"signed in to {number or 'an account with no number'}",
        )
    return CheckResult("account_mode", True, f"live, {live.describe()}")


def check_instrument(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    inst = ctx.intent.instrument
    if inst.asset_class not in limits.asset_classes:
        hint = ""
        if inst.asset_class in (AssetClass.OPTION, AssetClass.CRYPTO):
            hint = f' (add "{inst.asset_class.value}" to asset_classes in risk.toml)'
        return CheckResult("instrument", False, f"{inst.asset_class.value} is not allowed{hint}")
    symbol = underlying_of(inst)  # an option is allowed or blocked with its stock
    if symbol in limits.blocked_symbols:
        return CheckResult("instrument", False, f"{symbol} is on the block list")
    if limits.symbols and symbol not in limits.symbols:
        return CheckResult("instrument", False, f"{symbol} is not on the allow list")
    return CheckResult("instrument", True)


def check_market_hours(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    if not limits.market_hours_only:
        return CheckResult("market_hours", True, "not enforced")
    if ctx.is_crypto:
        return CheckResult("market_hours", True, "crypto trades around the clock")
    session = MarketCalendar(limits.market_closed_dates).session(ctx.now)
    return CheckResult("market_hours", session.open, session.reason)


def check_price(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    if ctx.is_spread:  # priced off every leg's quote
        return _check_spread_price(ctx, limits)
    ref = ctx.reference_price
    if ref is None:
        return CheckResult("price", False, f"no quote for {ctx.intent.instrument.symbol}")
    limit = ctx.intent.limit_price
    i = ctx.intent
    if i.order_type in (OrderType.STOP, OrderType.STOP_LIMIT) and i.stop_price is not None:
        wrong_side = i.stop_price >= ref if i.side is Side.SELL else i.stop_price <= ref
        if wrong_side:
            where = "at or above" if i.side is Side.SELL else "at or below"
            return CheckResult(
                "price",
                False,
                f"a {i.side.value} stop at {i.stop_price} is {where} the quote {ref} and would "
                "trigger at once",
            )
        if i.order_type is OrderType.STOP_LIMIT and limit is not None:
            if (limit > i.stop_price) if i.side is Side.SELL else (limit < i.stop_price):
                where = "above" if i.side is Side.SELL else "below"
                return CheckResult(
                    "price", False, f"the limit {limit} is {where} the stop {i.stop_price}"
                )
            return CheckResult(
                "price",
                True,
                f"stop {i.stop_price}, limit {limit}, quote {ref}; it may not fill if the "
                "price falls past the limit",
            )
        return CheckResult("price", True, f"stop {i.stop_price}, quote {ref}")
    if ctx.is_option and (limit is None or i.order_type is not OrderType.LIMIT):
        return CheckResult("price", False, "options need a limit price; their spreads are wide")
    if ctx.market_order():
        return _market_price(ctx, limits, ref)
    if limit is None or ctx.intent.order_type is not OrderType.LIMIT:
        return CheckResult("price", True, f"quote {ref}")
    band = limits.price_band_pct
    q = ctx.quote
    if ctx.is_option and q is not None:
        # An option's fair price is near the middle of a wide spread, not at the ask.
        band = limits.option_price_band_pct
        if q.bid and q.ask and q.ask >= q.bid:
            ref = (q.bid + q.ask) / 2
    if (limit < ref) if i.side is Side.BUY else (limit > ref):
        # a resting limit (a target, a buy below the market) fills only at its price or better,
        # so the band, which catches a typo that would trade at once, doesn't apply
        return CheckResult("price", True, f"limit {limit} rests away from the quote {ref}")
    off = abs(limit - ref) / ref * 100
    if off > band:
        return CheckResult(
            "price", False, f"limit {limit} is {off:.1f}% from the quote {ref} (band {band}%)"
        )
    return CheckResult("price", True, f"limit {limit} within {off:.1f}% of {ref}")


def _check_spread_price(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """A spread's net limit against the net of its legs' midpoints, with the option band."""
    i = ctx.intent
    limit = i.limit_price
    assert limit is not None  # a spread intent always has one
    quotes = list(ctx.leg_quotes)
    if len(quotes) != len(i.legs):
        return CheckResult("price", False, "no quotes for the spread's legs")
    missing = [
        leg.instrument.symbol
        for leg, q in zip(i.legs, quotes, strict=True)
        if q is None or not q.bid or not q.ask
    ]
    if missing:
        return CheckResult("price", False, f"no bid and ask for {', '.join(missing)}")
    mid = net_mid(i, ctx.leg_quotes)
    what = "debit" if i.side is Side.BUY else "credit"
    if mid is None or mid <= 0:
        return CheckResult(
            "price", False, f"the legs' quotes give no net {what} to price the spread against"
        )
    mid = mid.quantize(Decimal("0.0001"))
    band = limits.option_price_band_pct
    if (limit < mid) if i.side is Side.BUY else (limit > mid):
        return CheckResult("price", True, f"net {what} {limit} rests away from the mid {mid}")
    off = abs(limit - mid) / mid * 100
    if off > band:
        return CheckResult(
            "price",
            False,
            f"net {what} {limit} is {off:.1f}% from the legs' mid {mid} (band {band}%)",
        )
    return CheckResult("price", True, f"net {what} {limit} within {off:.1f}% of the mid {mid}")


def _market_price(ctx: RiskContext, limits: RiskLimits, ref: Decimal) -> CheckResult:
    """A market order trades at whatever the other side shows: refuse one into a wide spread,
    and say what the checks priced it at."""
    wide = _wide_spread(ctx, limits)
    if wide:
        return CheckResult("price", False, wide)
    q = ctx.quote
    buy = ctx.intent.side is Side.BUY
    side = "ask" if buy else "bid"
    there = q is not None and (q.ask if buy else q.bid)
    detail = f"quote {ref}" if there else f"no {side}; priced on the last trade {ref}"
    if ctx.gap_pct and buy:
        detail += (
            f"; the market is closed, so it fills at the open: checked at {ctx.order_price:.2f}, "
            f"{ctx.gap_pct}% above"
        )
    return CheckResult("price", True, detail)


def _wide_spread(ctx: RiskContext, limits: RiskLimits) -> str:
    """Why a market order is refused for its spread, or "" when the spread is fine."""
    q = ctx.quote
    if not ctx.market_order() or q is None or not (q.bid and q.ask) or q.bid <= 0:
        return ""
    if q.ask < q.bid:
        return ""
    mid = (q.bid + q.ask) / 2
    spread = (q.ask - q.bid) / mid * 100
    if spread <= limits.max_spread_pct:
        return ""
    return (
        f"the spread is {spread:.1f}% (bid {q.bid}, ask {q.ask}; the limit is "
        f"{limits.max_spread_pct}%): a market order would pay it, so use a limit order"
    )


def market_gap(ctx: RiskContext, limits: RiskLimits) -> Decimal:
    """`limits.market_gap_pct` for a stock market order placed while the regular session is
    closed (it waits for the open, after a night's or a weekend's news), else 0. Crypto never
    closes; options take limit orders only."""
    if not ctx.market_order() or ctx.is_crypto or ctx.is_option:
        return Decimal(0)
    if MarketCalendar(limits.market_closed_dates).session(ctx.now).open:
        return Decimal(0)
    return limits.market_gap_pct


def _open_buy_price(ctx: RiskContext, limits: RiskLimits, order: Order) -> Decimal | None:
    """An open buy in the order's symbol, per share: its limit, else the live price, a stock
    market buy's cushioned while it waits for the open, as a new one is."""
    if order.intent.limit_price is not None:
        return order.intent.limit_price
    ref = ctx.reference_price
    gap = market_gap(replace(ctx, intent=order.intent), limits)
    return ref if ref is None or not gap else ref * (1 + gap / 100)


def check_quote_age(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """An old quote makes every price-based check wrong (a gap since then, a halt), and
    delayed feeds are common. Outside the regular session quotes are old by nature, so the
    check only applies while the market is open."""
    if not limits.check_quote_age:
        return CheckResult("quote_age", True, "not enforced")
    quotes: Sequence[Quote | None] = [ctx.quote]
    if ctx.is_spread:  # every leg's quote, judged by the oldest
        quotes = list(ctx.leg_quotes)
        if len(quotes) != len(ctx.intent.legs):
            return CheckResult("quote_age", False, "no quotes for the spread's legs")
    for (inst, _, _), q in zip(ctx.intent.leg_orders(), quotes, strict=True):
        if q is None:
            return CheckResult("quote_age", False, f"no quote for {inst.symbol}")
    session = MarketCalendar(limits.market_closed_dates).session(ctx.now)
    if not session.open and not ctx.is_crypto:  # crypto never closes, so its quotes stay fresh
        return CheckResult("quote_age", True, "market closed; not checked")
    oldest = min((q for q in quotes if q is not None), key=lambda q: _aware(q.ts))
    ts = _aware(oldest.ts)
    minutes = (ctx.now - ts).total_seconds() / 60
    if minutes >= limits.max_quote_age_minutes:  # a 15-minute delayed feed is too old
        return CheckResult(
            "quote_age",
            False,
            f"the quote is {minutes:.0f} minutes old; the limit is "
            f"{limits.max_quote_age_minutes}"
            + ("" if ctx.is_crypto else " while the market is open"),
        )
    return CheckResult("quote_age", True, f"{max(minutes, 0):.0f} minutes old")


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def check_risk_at_stop(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """What the trade loses if the stop-loss is hit, as a share of equity. This is how
    traders size positions, and it only exists once a buy carries a stop-loss. A spread's
    is its max loss: the debit, or the width less the credit."""
    i = ctx.intent
    if ctx.is_spread:
        if ctx.reduces():
            return CheckResult("risk_at_stop", True, "closes a spread")
        risk = ctx.max_loss
        equity = ctx.account.equity
        if risk is None:
            return CheckResult("risk_at_stop", False, "cannot measure the spread's max loss")
        if equity <= 0:
            return CheckResult("risk_at_stop", False, "cannot size against zero equity")
        pct = risk / equity * 100
        if pct > limits.max_risk_per_trade_pct:
            return CheckResult(
                "risk_at_stop",
                False,
                f"the spread can lose {_money(risk)} ({pct:.2f}% of equity); the limit is "
                f"{limits.max_risk_per_trade_pct}%",
            )
        return CheckResult("risk_at_stop", True, f"max loss {_money(risk)} ({pct:.2f}%)")
    if i.side is not Side.BUY:
        return CheckResult("risk_at_stop", True, "not a buy")
    entry = ctx.order_price
    if entry is None:
        return CheckResult("risk_at_stop", False, "cannot value the order without a price")
    if ctx.is_option:
        if not ctx.opens():
            return CheckResult("risk_at_stop", True, "closes a short option")
        # A bought option can expire worthless: the whole premium is the risk.
        risk = ctx.notional or Decimal(0)
        equity = ctx.account.equity
        if equity <= 0:
            return CheckResult("risk_at_stop", False, "cannot size against zero equity")
        pct = risk / equity * 100
        if pct > limits.max_risk_per_trade_pct:
            return CheckResult(
                "risk_at_stop",
                False,
                f"the premium {_money(risk)} ({pct:.2f}% of equity) can all be lost; the limit "
                f"is {limits.max_risk_per_trade_pct}%",
            )
        return CheckResult("risk_at_stop", True, f"premium at risk {_money(risk)} ({pct:.2f}%)")
    # The target and the stop must sit either side of the price now; the risk is measured
    # from the entry, a market buy's cushioned one while it waits for the open.
    now = ctx.price_now or entry
    if i.take_profit is not None and i.take_profit <= now:
        return CheckResult(
            "risk_at_stop", False, f"take-profit {i.take_profit} is not above the entry {now}"
        )
    if i.stop_loss is None:
        if limits.require_stop_loss:
            return CheckResult("risk_at_stop", False, "buys need a stop-loss on this account")
        return CheckResult("risk_at_stop", True, "no stop-loss; not measured")
    if i.stop_loss >= now:
        return CheckResult(
            "risk_at_stop", False, f"stop-loss {i.stop_loss} is not below the entry {now}"
        )
    equity = ctx.account.equity
    if equity <= 0:
        return CheckResult("risk_at_stop", False, "cannot size against zero equity")
    exit_at = protective_exit(ctx, limits)
    how = f", its stop-limit filling at its limit {exit_at}" if exit_at != i.stop_loss else ""
    risk = (entry - exit_at) * i.quantity
    pct = risk / equity * 100
    if pct > limits.max_risk_per_trade_pct:
        return CheckResult(
            "risk_at_stop",
            False,
            f"risks {_money(risk)} ({pct:.2f}% of equity) if the stop is hit{how}; the limit "
            f"is {limits.max_risk_per_trade_pct}%",
        )
    return CheckResult("risk_at_stop", True, f"risks {_money(risk)} ({pct:.2f}% of equity){how}")


def protective_exit(ctx: RiskContext, limits: RiskLimits) -> Decimal:
    """The worst price a buy's stop-loss sells at, as the checks measure it: the stop for
    shares, and for crypto the limit of the stop-limit sell it goes as (it fills there at
    worst, or not at all)."""
    stop = ctx.intent.stop_loss
    assert stop is not None
    if ctx.is_crypto:
        return stop_limit_price(stop, limits.crypto_stop_limit_pct)
    return stop


def check_order_notional(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """A spread opening is valued at its max loss, what it puts at stake."""
    notional = ctx.notional
    if ctx.is_spread and notional is not None and not ctx.reduces():
        notional = ctx.max_loss
    if notional is None:
        return CheckResult("order_notional", False, "cannot value the order without a price")
    if ctx.reduces():
        # closing a position worth more than the cap (or protecting it with a stop) must work
        return CheckResult("order_notional", True, f"{_money(notional)}; only reduces a position")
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
    wide = _wide_spread(ctx, limits)
    if wide:
        return {"error": wide}
    ctx = replace(ctx, gap_pct=market_gap(ctx, limits))
    unit = ctx.order_price
    if unit is None or unit <= 0:
        return {"error": "no price for this symbol, so a buy can't be sized"}
    mult = ctx.multiplier
    price = unit * mult  # what one share, or one contract, costs
    equity = ctx.account.equity
    symbol = ctx.intent.instrument.symbol
    held = ctx.held(symbol)
    current = _value(held) if held else Decimal(0)
    pending = sum(
        # valued as check_position_size values them
        (_open_buy_price(ctx, limits, o) or unit) * (o.intent.quantity - o.filled_quantity) * mult
        for o in ctx.open_buys(symbol)
    )
    caps = {
        "max_order_value": limits.max_order_notional / price,
        "max_position_value": (equity * limits.max_position_pct / 100 - current - pending) / price,
        "buying_power": _spendable(ctx) / price,
    }
    stop = ctx.intent.stop_loss
    if ctx.is_option:
        caps["max_premium_at_risk"] = equity * limits.max_risk_per_trade_pct / 100 / price
        caps["max_options_exposure"] = (
            equity * limits.max_options_pct / 100 - _long_premium(ctx)
        ) / price
    else:
        if ctx.is_crypto:
            caps["max_crypto_exposure"] = (
                equity * limits.max_crypto_pct / 100 - _crypto_exposure(ctx)
            ) / price
        if stop is not None:
            now = ctx.price_now or unit
            if stop >= now:
                return {"error": f"stop-loss {stop} is not below the price {now}"}
            per_unit = unit - protective_exit(ctx, limits)
            caps["max_loss_at_stop"] = equity * limits.max_risk_per_trade_pct / 100 / per_unit
    if ctx.is_crypto:  # coins trade in fractions
        shares = {name: floor_quantity(cap) for name, cap in caps.items()}
    else:
        shares = {name: Decimal(max(int(cap), 0)) for name, cap in caps.items()}
    binding = min(shares, key=lambda name: shares[name])
    key = "max_contracts" if ctx.is_option else "max_quantity" if ctx.is_crypto else "max_shares"
    out: dict[str, Any] = {
        key: shares[binding] if ctx.is_crypto else int(shares[binding]),
        "limited_by": binding,
        "priced_at": unit,
        "priced_from": "your limit price"
        if ctx.intent.limit_price
        else f"the live quote plus {ctx.gap_pct}%, since the market is closed and it fills at "
        "the open"
        if ctx.gap_pct and ctx.intent.side is Side.BUY
        else "the live quote",
    }
    if ctx.is_option:
        out["contract_multiplier"] = mult
    return out


def _value(p: Position) -> Decimal:
    """What a position is worth: the broker's market value, else its cost."""
    if p.market_value is not None:
        return p.market_value
    return p.avg_price * p.quantity * multiplier(p.instrument)


def _long_premium(ctx: RiskContext) -> Decimal:
    """Long options held plus open option buys, at market value or limit price, plus what
    spreads can lose: the collateral of covered shorts held, and open spreads' max loss."""
    held = sum(
        (_value(p) for p in ctx.positions if p.instrument.option is not None and p.quantity > 0),
        Decimal(0),
    )
    pending = Decimal(0)
    for o in ctx.open_buys():
        if o.intent.instrument.option is None:
            continue
        held_now = ctx.held_quantity(o.intent.instrument.symbol)
        if held_now < 0:
            continue  # buying back a short
        price = o.intent.limit_price or Decimal(0)
        pending += price * (o.intent.quantity - o.filled_quantity) * multiplier(o.intent.instrument)
    for o in ctx.open_spreads():
        if all(not ctx.leg_opens(inst.symbol, side) for inst, side, _ in o.intent.leg_orders()):
            continue  # closing a spread
        try:
            shape = analyze(o.intent)
        except ValueError:
            continue
        pending += shape.max_loss * (o.intent.quantity - o.filled_quantity) / o.intent.quantity
    return held + pending + _pair_collateral(ctx)


def _spendable(ctx: RiskContext) -> Decimal:
    """Buying power, except that crypto can't be bought on margin: there it is cash."""
    if ctx.is_crypto:
        return min(ctx.account.buying_power, ctx.account.cash)
    return ctx.account.buying_power


def _crypto_exposure(ctx: RiskContext) -> Decimal:
    """Crypto held plus open crypto buys, at market value or limit price."""
    held = sum(
        (
            _value(p)
            for p in ctx.positions
            if p.instrument.asset_class is AssetClass.CRYPTO and p.quantity > 0
        ),
        Decimal(0),
    )
    pending = Decimal(0)
    for o in ctx.open_buys():
        if o.intent.instrument.asset_class is not AssetClass.CRYPTO:
            continue
        same = o.intent.instrument.symbol == ctx.intent.instrument.symbol
        price = o.intent.limit_price or (ctx.reference_price if same else None) or Decimal(0)
        pending += price * (o.intent.quantity - o.filled_quantity)
    return held + pending


def check_buying_power(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """A spread opening needs its max loss: the debit, or a credit spread's collateral."""
    notional = ctx.notional
    if ctx.is_spread and not ctx.reduces():
        notional = ctx.max_loss
    elif ctx.intent.side is Side.SELL:
        return CheckResult("buying_power", True, "sells free cash")
    spendable = _spendable(ctx)
    if notional is None or notional > spendable:
        what = "cash (crypto can't be bought on margin)" if ctx.is_crypto else "buying power"
        return CheckResult("buying_power", False, f"{what} is {_money(spendable)}")
    return CheckResult("buying_power", True)


def check_position_size(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    if ctx.is_spread:
        return _spread_position_size(ctx, limits)
    if ctx.intent.side is Side.SELL:
        return CheckResult("position_size", True, "reduces the position")
    notional, equity = ctx.notional, ctx.account.equity
    if notional is None:
        return CheckResult("position_size", False, "cannot value the order without a price")
    if equity <= 0:
        return CheckResult("position_size", False, "cannot size against zero equity")
    symbol = ctx.intent.instrument.symbol
    held = ctx.held(symbol)
    if held is not None and held.quantity < 0:
        return CheckResult("position_size", True, "buys back a short")
    current = _value(held) if held else Decimal(0)
    # Resting buys in the same symbol count too; otherwise several small limit orders could
    # add up to a position far over the limit once they fill.
    pending = Decimal(0)
    for order in ctx.open_buys(symbol):
        price = _open_buy_price(ctx, limits, order)
        if price is None:
            return CheckResult("position_size", False, "cannot value open orders without a price")
        pending += price * (order.intent.quantity - order.filled_quantity) * ctx.multiplier
    pct = (current + pending + notional) / equity * 100
    if pct > limits.max_position_pct:
        return CheckResult(
            "position_size",
            False,
            f"would be {pct:.1f}% of equity; the limit is {limits.max_position_pct}%",
        )
    return CheckResult("position_size", True, f"{pct:.1f}% of equity")


def _spread_position_size(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """A spread's max loss, as a share of equity, with what is already at stake in its
    contracts: long legs held at their value, what the shorts held can still lose, and open
    spreads on them at their max loss. Otherwise the same spread placed again and again
    could add up to a position far over the limit."""
    if ctx.reduces():
        return CheckResult("position_size", True, "closes a spread")
    risk, equity = ctx.max_loss, ctx.account.equity
    if risk is None:
        return CheckResult("position_size", False, "cannot value the spread")
    if equity <= 0:
        return CheckResult("position_size", False, "cannot size against zero equity")
    legs = {inst.symbol for inst, _, _ in ctx.intent.leg_orders()}
    current = sum(
        (_value(p) for p in ctx.positions if p.instrument.symbol in legs and p.quantity > 0),
        Decimal(0),
    )
    pairs, _ = pair_shorts(_holdings(ctx))
    current += sum((p.collateral for p in pairs if p.short.symbol in legs), Decimal(0))
    for o in ctx.open_spreads():
        theirs = o.intent.leg_orders()
        if not legs & {inst.symbol for inst, _, _ in theirs}:
            continue
        if all(not ctx.leg_opens(inst.symbol, side) for inst, side, _ in theirs):
            continue  # closing a spread
        try:
            shape = analyze(o.intent)
        except ValueError:
            continue
        current += shape.max_loss * (o.intent.quantity - o.filled_quantity) / o.intent.quantity
    pct = (current + risk) / equity * 100
    also = f", with {_money(current)} already at stake in its contracts" if current else ""
    if pct > limits.max_position_pct:
        return CheckResult(
            "position_size",
            False,
            f"its max loss would be {pct:.1f}% of equity{also}; the limit is "
            f"{limits.max_position_pct}%",
        )
    return CheckResult("position_size", True, f"max loss {pct:.1f}% of equity{also}")


def check_open_positions(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    symbol = ctx.intent.instrument.symbol
    # Symbols with resting buys count as positions: they become one if the order fills.
    symbols = {p.instrument.symbol for p in ctx.positions if p.quantity}
    symbols |= {o.intent.instrument.symbol for o in ctx.open_buys()}
    for o in ctx.open_spreads():  # each leg of a resting spread is a position once it fills
        symbols |= {inst.symbol for inst, _, _ in o.intent.leg_orders()}
    if ctx.is_spread:
        new = {inst.symbol for inst, _, _ in ctx.intent.leg_orders()} - symbols
        if ctx.opens() and new and len(symbols) + len(new) > limits.max_open_positions:
            return CheckResult(
                "open_positions",
                False,
                f"already {len(symbols)} positions, counting open orders; the spread's legs "
                f"would add {len(new)}",
            )
        return CheckResult("open_positions", True)
    if ctx.intent.side is Side.BUY and symbol not in symbols:
        if len(symbols) >= limits.max_open_positions:
            return CheckResult(
                "open_positions",
                False,
                f"already {len(symbols)} positions, counting open buy orders",
            )
    return CheckResult("open_positions", True)


def check_option(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """Options: no expired contracts, no new positions on expiry day unless allowed, no
    flipping a position through zero, and writing only covered calls and cash-secured puts.
    Shares: no sale of the shares that cover written calls."""
    option = ctx.intent.instrument.option
    i = ctx.intent
    if option is None:
        if i.side is Side.SELL and i.instrument.asset_class is AssetClass.EQUITY:
            return _keeps_calls_covered(ctx)
        return CheckResult("option", True, "not an option")
    if ctx.is_spread:
        return _check_spread(ctx, limits)
    today = ctx.now.astimezone(MARKET_TZ).date()
    expiry = expiry_date(option)
    if expiry < today:
        return CheckResult("option", False, f"the contract expired on {expiry}")
    held = ctx.held_quantity(i.instrument.symbol)
    if not ctx.opens():
        if not ctx.reduces():
            pending = ctx.pending(i.instrument.symbol, i.side)
            most = (
                f"{max(abs(held) - pending, 0):f}, as {pending:f} are on open orders to close"
                if pending
                else "that many"
            )
            return CheckResult(
                "option",
                False,
                f"holding {abs(held):f} contracts; {i.side.value} at most {most} to close (an "
                "order can't close and open at once)",
            )
        if i.side is Side.SELL:  # a long sold may be what covers a short contract
            uncovered = _uncovers(ctx)
            if uncovered is not None:
                return uncovered
        return CheckResult("option", True, f"closes {i.quantity:f} of {abs(held):f} contracts")
    if expiry == today and not limits.allow_same_day_expiry:
        return CheckResult(
            "option",
            False,
            "it expires today; set allow_same_day_expiry in risk.toml to open such positions",
        )
    if i.side is Side.BUY:
        return CheckResult("option", True, f"buys to open, expires {expiry}")
    # Selling to open: writing a contract.
    if not limits.allow_covered_options:
        return CheckResult("option", False, "writing options is turned off (allow_covered_options)")
    mult = ctx.multiplier
    written = _written(ctx, option.underlying, option.right)
    if option.right is OptionRight.CALL:
        # shares an open sell (a stop, a target) would take can't cover a call as well
        shares = ctx.held_quantity(option.underlying)
        shares -= ctx.pending(option.underlying, Side.SELL)
        covering = sum((n * multiplier(inst) for inst, n in written), Decimal(0))
        free = shares - covering
        need = i.quantity * mult
        if need > free:
            return CheckResult(
                "option",
                False,
                f"a covered call needs {need:f} shares of {option.underlying}; {max(free, 0):f} "
                "are free (naked calls are never allowed)",
            )
        return CheckResult("option", True, f"covered by {need:f} shares of {option.underlying}")
    need = option.strike * mult * i.quantity
    # Cash, not margin buying power, and less what puts already written hold back. (A broker
    # whose buying power already sets that cash aside, as paper does, is the lower figure.)
    held_back = sum(
        (inst.option.strike * multiplier(inst) * n for inst, n in written if inst.option),
        Decimal(0),
    )
    held_back += _pair_collateral(ctx)  # what spreads held can still lose
    free = min(ctx.account.buying_power, ctx.account.cash - held_back)
    if need > free:
        also = f" after {_money(held_back)} for puts already written" if held_back else ""
        return CheckResult(
            "option",
            False,
            f"a cash-secured put needs {_money(need)} set aside; "
            f"{_money(max(free, Decimal(0)))} of cash is free{also} (naked puts are never allowed)",
        )
    return CheckResult("option", True, f"secured by {_money(need)} of cash")


def _check_spread(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """A spread: a vertical or an iron condor (see `core.spreads`), every short leg covered
    by a long leg of the same order. It opens every leg or closes every leg; a close may not
    leave a short contract held uncovered."""
    i = ctx.intent
    if not ctx.broker_takes_spreads:
        return CheckResult(
            "option",
            False,
            "this broker connector doesn't take spreads as one order (Alpaca and paper do)",
        )
    try:
        shape = analyze(i)
    except ValueError as exc:
        return CheckResult("option", False, str(exc))
    today = ctx.now.astimezone(MARKET_TZ).date()
    if shape.expiry < today:
        return CheckResult("option", False, f"the contracts expired on {shape.expiry}")
    legs = i.leg_orders()
    opening = [inst.symbol for inst, side, _ in legs if ctx.leg_opens(inst.symbol, side)]
    if opening and len(opening) < len(legs):
        return CheckResult(
            "option",
            False,
            f"it would close some legs and open {', '.join(opening)}; a spread opens every leg "
            "or closes every leg (close the legs held on their own first)",
        )
    if not opening:
        for inst, side, qty in legs:
            held = abs(ctx.held_quantity(inst.symbol))
            free = held - ctx.pending(inst.symbol, side)
            if qty > free:
                return CheckResult(
                    "option",
                    False,
                    f"holding {held:f} of {inst.symbol}, {max(free, Decimal(0)):f} not on open "
                    f"orders; the spread would {side.value} {qty:f} (an order can't close and "
                    "open at once)",
                )
        uncovered = _uncovers(ctx)
        if uncovered is not None:
            return uncovered
        return CheckResult("option", True, f"closes a {shape.kind}")
    if shape.expiry == today and not limits.allow_same_day_expiry:
        return CheckResult(
            "option",
            False,
            "it expires today; set allow_same_day_expiry in risk.toml to open such positions",
        )
    return CheckResult(
        "option",
        True,
        f"{shape.kind}, expires {shape.expiry}; each short leg covered by a long one, max loss "
        f"{_money(shape.max_loss)}",
    )


def _holdings(ctx: RiskContext, *, selling: bool = False) -> dict[str, Decimal]:
    """Positions held, signed. With `selling`, each long contract less what open one-leg
    sells of it would take: a long on its way out can't be counted on to cover a short."""
    held = {p.instrument.symbol: p.quantity for p in ctx.positions if p.quantity}
    if selling:
        for o in ctx.open_orders:
            i = o.intent
            symbol = i.instrument.symbol
            if not i.legs and i.side is Side.SELL and i.instrument.option is not None:
                if held.get(symbol, Decimal(0)) > 0:
                    left = i.quantity - o.filled_quantity
                    held[symbol] = max(held[symbol] - left, Decimal(0))
    return held


def _needs(holdings: dict[str, Decimal]) -> tuple[dict[str, Decimal], Decimal]:
    """What short options held need behind them: shares per underlying for calls no long
    call covers, and cash for such puts plus what covered spreads can still lose."""
    pairs, unpaired = pair_shorts(holdings)
    shares: dict[str, Decimal] = {}
    cash = sum((p.collateral for p in pairs), Decimal(0))
    for symbol, n in unpaired.items():
        inst = resolve_instrument(symbol)
        o = inst.option
        if o is None:
            continue
        if o.right is OptionRight.CALL:
            shares[o.underlying] = shares.get(o.underlying, Decimal(0)) + n * multiplier(inst)
        else:
            cash += o.strike * multiplier(inst) * n
    return shares, cash


def _uncovers(ctx: RiskContext) -> CheckResult | None:
    """A failed check when selling a long contract (alone or as a spread's leg) would leave
    a short contract held with nothing behind it: no long one, and too few shares (a call)
    or too little cash (a put). None when it leaves nothing worse covered than before.
    Longs already on open sells count as gone."""
    before = _holdings(ctx, selling=True)
    after = dict(before)
    for inst, side, qty in ctx.intent.leg_orders():
        after[inst.symbol] = after.get(inst.symbol, Decimal(0)) + (
            qty if side is Side.BUY else -qty
        )
    shares_before, cash_before = _needs(before)
    shares_after, cash_after = _needs(after)
    for underlying, need in shares_after.items():
        if need <= shares_before.get(underlying, Decimal(0)):
            continue
        free = ctx.held_quantity(underlying) - ctx.pending(underlying, Side.SELL)
        if need > free:
            return CheckResult(
                "option",
                False,
                f"it would leave short {underlying} calls needing {need:f} shares with "
                f"{max(free, Decimal(0)):f} free (naked calls are never allowed); close the "
                "spread as a whole, or buy the short calls back first",
            )
    if cash_after > cash_before and cash_after > ctx.account.cash:
        return CheckResult(
            "option",
            False,
            f"short puts left without their long put would need {_money(cash_after)} of cash; "
            f"{_money(ctx.account.cash)} is held (naked puts are never allowed); close the "
            "spread as a whole, or buy the short puts back first",
        )
    return None


def _pair_collateral(ctx: RiskContext) -> Decimal:
    """What spreads held can still lose: covered short contracts whose long leg is further
    out of the money."""
    pairs, _ = pair_shorts(_holdings(ctx))
    return sum((p.collateral for p in pairs), Decimal(0))


def _written(
    ctx: RiskContext, underlying: str, right: OptionRight
) -> list[tuple[Instrument, Decimal]]:
    """The calls or puts on `underlying` written: short contracts held that no long
    contract held covers, and open one-leg sells of contracts not held (sells to open), with
    how many of each. A spread's short legs are covered by its long legs, unless an open
    sell would take the long away."""
    out: list[tuple[Instrument, Decimal]] = []
    _, unpaired = pair_shorts(_holdings(ctx, selling=True))
    for symbol, n in unpaired.items():
        inst = resolve_instrument(symbol)
        o = inst.option
        if o is not None and o.underlying == underlying and o.right is right:
            out.append((inst, n))
    for order in ctx.open_orders:
        i = order.intent
        o = i.instrument.option
        if (
            not i.legs
            and i.side is Side.SELL
            and o is not None
            and o.underlying == underlying
            and o.right is right
            and ctx.held_quantity(i.instrument.symbol) <= 0
        ):
            out.append((i.instrument, i.quantity - order.filled_quantity))
    return out


def _keeps_calls_covered(ctx: RiskContext) -> CheckResult:
    """A sale of shares that cover written calls would leave those calls naked."""
    i = ctx.intent
    symbol = i.instrument.symbol
    calls = sum(
        (n * multiplier(inst) for inst, n in _written(ctx, symbol, OptionRight.CALL)), Decimal(0)
    )
    if not calls:
        return CheckResult("option", True, "not an option")
    left = ctx.held_quantity(symbol) - ctx.pending(symbol, Side.SELL) - i.quantity
    if left < calls:
        return CheckResult(
            "option",
            False,
            f"{calls:f} shares of {symbol} cover written calls; this sale would leave "
            f"{max(left, Decimal(0)):f} after open sells (buy the calls back first; naked calls "
            "are never allowed)",
        )
    return CheckResult("option", True, f"leaves {left:f} shares for {calls:f} of written calls")


def check_options_exposure(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """Long premium held and on open buys, plus what spreads held or open can lose."""
    spread = ctx.is_spread and ctx.opens()
    if not spread and (not ctx.is_option or ctx.intent.side is not Side.BUY or not ctx.opens()):
        return CheckResult("options_exposure", True, "not an option buy")
    notional, equity = ctx.max_loss if spread else ctx.notional, ctx.account.equity
    if notional is None or equity <= 0:
        return CheckResult("options_exposure", False, "cannot value the order")
    pct = (_long_premium(ctx) + notional) / equity * 100
    if pct > limits.max_options_pct:
        return CheckResult(
            "options_exposure",
            False,
            f"long options would be {pct:.1f}% of equity; the limit is {limits.max_options_pct}%",
        )
    return CheckResult("options_exposure", True, f"long options {pct:.1f}% of equity")


def check_crypto(ctx: RiskContext, limits: RiskLimits) -> CheckResult:
    """Crypto only: no short selling, no take-profit, and all crypto together capped at
    max_crypto_pct."""
    if not ctx.is_crypto:
        return CheckResult("crypto", True, "not crypto")
    i = ctx.intent
    if i.take_profit is not None:
        return CheckResult(
            "crypto",
            False,
            "crypto takes no take-profit: there are no one-cancels-other orders for crypto, so "
            "a target and a stop would each hold the same coins",
        )
    held = ctx.held_quantity(i.instrument.symbol)
    if i.side is Side.SELL:
        if i.quantity > held:
            return CheckResult(
                "crypto", False, f"holding {held.normalize():f}; crypto can't be sold short"
            )
        return CheckResult("crypto", True, f"sells {i.quantity.normalize():f} of {held:f}")
    notional, equity = ctx.notional, ctx.account.equity
    if notional is None or equity <= 0:
        return CheckResult("crypto", False, "cannot value the order")
    pct = (_crypto_exposure(ctx) + notional) / equity * 100
    if pct > limits.max_crypto_pct:
        return CheckResult(
            "crypto",
            False,
            f"crypto would be {pct:.1f}% of equity; the limit is {limits.max_crypto_pct}%",
        )
    return CheckResult("crypto", True, f"crypto {pct:.1f}% of equity")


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
    if not start or (ctx.intent.side is Side.SELL and not ctx.is_spread):
        return CheckResult("daily_loss", True)
    if ctx.reduces():
        return CheckResult("daily_loss", True, "buys back a short")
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
        same = (
            o.instrument,
            o.side,
            o.quantity,
            o.order_type,
            o.limit_price,
            o.stop_price,
            o.legs,
        ) == (i.instrument, i.side, i.quantity, i.order_type, i.limit_price, i.stop_price, i.legs)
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
    check_option,
    check_options_exposure,
    check_crypto,
    check_open_positions,
    check_orders_per_day,
    check_daily_loss,
    check_duplicate,
)


class RiskEngine:
    def __init__(self, limits: RiskLimits, extra_rules: Sequence[RiskRule] = ()) -> None:
        self.limits = limits
        self.rules = (*BUILTIN_RULES, *extra_rules)

    def priced(self, ctx: RiskContext) -> RiskContext:
        """`ctx` with the market-order cushion these limits call for, so the checks and the
        ticket size the order alike."""
        return replace(ctx, gap_pct=market_gap(ctx, self.limits))

    def check(self, ctx: RiskContext) -> RiskReport:
        ctx = self.priced(ctx)
        results = []
        for rule in self.rules:
            try:
                results.append(rule(ctx, self.limits))
            except Exception as exc:  # a broken rule blocks, it never waves an order through
                name = getattr(rule, "__name__", "rule")
                results.append(CheckResult(name, False, f"{type(exc).__name__}: {exc}"))
        return RiskReport(tuple(results))
