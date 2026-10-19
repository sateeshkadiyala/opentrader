"""Strategies a backtest can run: rules that read one symbol's daily bars and say where to buy
and where to get out.

A strategy looks only at bars up to the close it acts on; the engine fills at the next open.
Every strategy is long only, like the rest of opentrader, and sets its stop from the average
true range so the risk limits can size it the same way they size a live trade.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

from ..core.models import Bar, Side, Signal
from .indicators import atr, highest, lowest, rsi, sma

NEW_YORK = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)


@dataclass(frozen=True)
class Setup:
    """A buy decided at one bar's close. With no `limit` it fills at the next open; with one,
    it fills on the first of the next `valid` bars that trades down to the limit."""

    stop: Decimal | None
    target: Decimal | None
    reason: str
    limit: Decimal | None = None
    valid: int = 1
    max_hold: int | None = None  # bars after the fill before selling at the close


@dataclass
class Plan:
    """What a strategy wants on one symbol: buys keyed by bar index, and the bars whose close
    says to sell what is held (filled at the next open)."""

    entries: dict[int, Setup] = field(default_factory=dict)
    exits: set[int] = field(default_factory=set)


class StrategyError(ValueError):
    pass


class Strategy:
    name: ClassVar[str]
    summary: ClassVar[str]
    # name: (default, what it does)
    params: ClassVar[dict[str, tuple[float, str]]]

    def __init__(self, **values: Any) -> None:
        unknown = set(values) - set(self.params)
        if unknown:
            raise StrategyError(
                f"{self.name} has no setting {', '.join(sorted(unknown))}; "
                f"it takes {', '.join(self.params)}"
            )
        self.values: dict[str, float] = {}
        for key, (default, _) in self.params.items():
            raw = values.get(key, default)
            try:
                number = float(raw)
            except (TypeError, ValueError):
                raise StrategyError(f"{key} must be a number, not {raw!r}") from None
            if number < 0 or number != number or number in (float("inf"), float("-inf")):
                raise StrategyError(f"{key} must be zero or more")
            self.values[key] = number
        self.check()

    def check(self) -> None:
        """Raise StrategyError when settings don't make sense together."""

    def period(self, key: str) -> int:
        value = self.values[key]
        if value < 1 or value != int(value):
            raise StrategyError(f"{key} must be a whole number of bars, 1 or more")
        return int(value)

    @property
    def warmup(self) -> int:
        """Bars of history the strategy needs before its first decision."""
        return 0

    def plan(self, bars: Sequence[Bar]) -> Plan:
        raise NotImplementedError

    # Shared: a stop some ATRs under the close and a target some multiples of that risk above.
    def _setup(self, close: float, atr_now: float | None, reason: str) -> Setup | None:
        stop_atr, target_r = self.values.get("stop_atr", 0), self.values.get("target_r", 0)
        stop = target = None
        if stop_atr:
            if not atr_now:
                return None
            risk = stop_atr * atr_now
            if risk >= close:
                return None
            stop = close - risk
            if target_r:
                target = close + target_r * risk
        hold = int(self.values.get("max_days", 0)) or None
        return Setup(_price(stop), _price(target), reason, max_hold=hold)

    def describe(self) -> str:
        return ", ".join(f"{k}={_num(v)}" for k, v in self.values.items())


class SmaCross(Strategy):
    name = "sma-cross"
    summary = "Buy when the fast moving average crosses above the slow one; sell on the cross back."
    params = {
        "fast": (20, "fast simple moving average, in days"),
        "slow": (50, "slow simple moving average, in days"),
        "stop_atr": (2, "stop this many ATRs under the entry (0: no stop)"),
        "target_r": (0, "take profit at this multiple of the risk (0: no target)"),
        "max_days": (0, "sell after this many days (0: no limit)"),
    }

    def check(self) -> None:
        if self.period("fast") >= self.period("slow"):
            raise StrategyError("fast must be shorter than slow")

    @property
    def warmup(self) -> int:
        return self.period("slow") + 1

    def plan(self, bars: Sequence[Bar]) -> Plan:
        closes = [float(b.close) for b in bars]
        fast, slow = sma(closes, self.period("fast")), sma(closes, self.period("slow"))
        ranges = atr(*_hlc(bars))
        plan = Plan()
        for i in range(1, len(bars)):
            f0, s0, f1, s1 = fast[i - 1], slow[i - 1], fast[i], slow[i]
            if None in (f0, s0, f1, s1):
                continue
            assert f0 is not None and s0 is not None and f1 is not None and s1 is not None
            if f0 <= s0 and f1 > s1:
                setup = self._setup(closes[i], ranges[i], "fast average crossed above slow")
                if setup:
                    plan.entries[i] = setup
            elif f0 >= s0 and f1 < s1:
                plan.exits.add(i)
        return plan


class Breakout(Strategy):
    name = "breakout"
    summary = "Buy a close above the highest high of recent days; sell a close below a shorter low."
    params = {
        "lookback": (20, "breakout above this many days' highest high"),
        "exit_lookback": (10, "sell on a close under this many days' lowest low"),
        "stop_atr": (2, "stop this many ATRs under the entry (0: no stop)"),
        "target_r": (3, "take profit at this multiple of the risk (0: no target)"),
        "max_days": (0, "sell after this many days (0: no limit)"),
    }

    def check(self) -> None:
        self.period("lookback")
        self.period("exit_lookback")

    @property
    def warmup(self) -> int:
        return max(self.period("lookback"), self.period("exit_lookback"), 15)

    def plan(self, bars: Sequence[Bar]) -> Plan:
        highs, lows, closes = _hlc(bars)
        top = highest(highs, self.period("lookback"))
        bottom = lowest(lows, self.period("exit_lookback"))
        ranges = atr(highs, lows, closes)
        plan = Plan()
        for i, close in enumerate(closes):
            if top[i] is not None and close > top[i]:  # type: ignore[operator]
                why = f"closed above the {_num(self.values['lookback'])}-day high"
                setup = self._setup(close, ranges[i], why)
                if setup:
                    plan.entries[i] = setup
            if bottom[i] is not None and close < bottom[i]:  # type: ignore[operator]
                plan.exits.add(i)
        return plan


class RsiDip(Strategy):
    name = "rsi-dip"
    summary = "Buy an oversold dip (low RSI) while above the long-term average; sell the bounce."
    params = {
        "period": (14, "RSI period, in days"),
        "buy_below": (30, "buy when RSI closes under this"),
        "sell_above": (55, "sell when RSI closes over this"),
        "trend": (200, "only buy above this many days' moving average (0: always)"),
        "stop_atr": (2.5, "stop this many ATRs under the entry (0: no stop)"),
        "target_r": (0, "take profit at this multiple of the risk (0: no target)"),
        "max_days": (0, "sell after this many days (0: no limit)"),
    }

    def check(self) -> None:
        self.period("period")
        if self.values["trend"]:
            self.period("trend")
        if not self.values["buy_below"] < self.values["sell_above"] <= 100:
            raise StrategyError("buy_below must be under sell_above, and both 100 or less")

    @property
    def warmup(self) -> int:
        return max(self.period("period") + 1, int(self.values["trend"]), 15)

    def plan(self, bars: Sequence[Bar]) -> Plan:
        highs, lows, closes = _hlc(bars)
        strength = rsi(closes, self.period("period"))
        trend_days = int(self.values["trend"])
        trend = sma(closes, trend_days) if trend_days else [0.0] * len(closes)
        ranges = atr(highs, lows, closes)
        plan = Plan()
        for i, close in enumerate(closes):
            r, t = strength[i], trend[i]
            if r is None or t is None:
                continue
            if r < self.values["buy_below"] and close > t:
                setup = self._setup(close, ranges[i], f"RSI {r:.0f} above the trend line")
                if setup:
                    plan.entries[i] = setup
            elif r > self.values["sell_above"]:
                plan.exits.add(i)
        return plan


STRATEGIES: dict[str, type[Strategy]] = {cls.name: cls for cls in (SmaCross, Breakout, RsiDip)}


def make_strategy(name: str, values: Mapping[str, Any] | None = None) -> Strategy:
    cls = STRATEGIES.get(name)
    if cls is None:
        raise StrategyError(
            f"no strategy {name!r}; choose one of {', '.join(STRATEGIES)} or signals"
        )
    return cls(**dict(values or {}))


def parse_params(pairs: Sequence[str]) -> dict[str, str]:
    """`key=value` strings, as typed on the command line or in the UI, to a dict."""
    out: dict[str, str] = {}
    for pair in pairs:
        for item in pair.replace(",", " ").split():
            key, sep, value = item.partition("=")
            if not sep or not key.strip() or not value.strip():
                raise StrategyError(f"settings look like fast=20, not {item!r}")
            out[key.strip().replace("-", "_")] = value.strip()
    return out


class SignalReplay:
    """Past buy calls replayed on daily bars: each buy is tried from the trading day after it
    arrived (the same day when it came before the open), at its entry price as a limit for
    `entry_days` days, or at the open when it named no entry. Its stop and first target ride
    along; a sell call for the symbol sells at the next open."""

    name = "signals"

    def __init__(self, signals: Sequence[Signal], entry_days: int = 3, max_days: int = 0):
        if entry_days < 1:
            raise StrategyError("entry_days must be 1 or more")
        self.signals = sorted(signals, key=lambda s: s.ts)
        self.entry_days = entry_days
        self.max_days = max_days or None
        self.unusable: list[tuple[Signal, str]] = []

    @property
    def warmup(self) -> int:
        return 0

    @property
    def symbols(self) -> list[str]:
        return sorted({s.instrument.symbol.upper() for s in self.signals})

    def describe(self) -> str:
        return f"{len(self.signals)} signals, entry_days={self.entry_days}" + (
            f", max_days={self.max_days}" if self.max_days else ""
        )

    def plan_for(self, symbol: str, bars: Sequence[Bar]) -> Plan:
        plan = Plan()
        days = [b.ts.date() for b in bars]  # a daily bar's date, as the feed stamps it
        for signal in self.signals:
            if signal.instrument.symbol.upper() != symbol:
                continue
            first = _first_trading_index(days, signal.ts)
            if first is None:
                self.unusable.append((signal, "no price data after it arrived"))
                continue
            if signal.side is Side.SELL:
                plan.exits.add(first - 1)
                continue
            if signal.side is not Side.BUY:
                self.unusable.append((signal, "no side"))
                continue
            target = min(signal.targets) if signal.targets else None
            if signal.stop is not None and signal.entry is not None and signal.stop >= signal.entry:
                self.unusable.append((signal, "stop is not under the entry"))
                continue
            setup = Setup(
                stop=signal.stop,
                target=target,
                reason=f"{signal.source} call" + (f" by {signal.author}" if signal.author else ""),
                limit=signal.entry,
                valid=self.entry_days if signal.entry is not None else 1,
                max_hold=self.max_days,
            )
            # The engine acts on a setup the bar after the one it is keyed to.
            key = first - 1
            if key in plan.entries:
                self.unusable.append((signal, "another call for the same day came first"))
                continue
            plan.entries[key] = setup
        return plan


def _first_trading_index(days: Sequence[date], ts: datetime) -> int | None:
    local = ts.astimezone(NEW_YORK)
    start = local.date() if local.time() < MARKET_OPEN else local.date() + timedelta(days=1)
    for i, day in enumerate(days):
        if day >= start:
            return i
    return None


def _hlc(bars: Sequence[Bar]) -> tuple[list[float], list[float], list[float]]:
    return (
        [float(b.high) for b in bars],
        [float(b.low) for b in bars],
        [float(b.close) for b in bars],
    )


def _price(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(round(value, 2)))


def _num(value: float) -> str:
    return str(int(value)) if value == int(value) else f"{value:g}"
