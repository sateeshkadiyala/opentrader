"""Scans: the backtest's rules run on your symbols once a day, so a rule firing becomes an idea.

A scan is in a strategy's automation.toml:

```toml
[[scans]]
name = "breakouts"
rule = "breakout"              # sma-cross, breakout or rsi-dip: the rules a backtest runs
watchlist = "techs"            # its symbols; or symbols = ["AAPL", "MSFT"], or both
at = "16:15"                   # New York time (the default: just after the close)
days = "market"                # market, weekdays, daily, or a weekday such as fridays
settings = { lookback = 20 }   # the rule's settings, as in a backtest (optional)
```

At its time the scan reads each symbol's daily bars and asks the rule what it says about the
last finished day. A buy the rule would make becomes a signal from `scan:NAME`, with the close
as its entry and the rule's stop and target; a sell the rule would make becomes one only for a
symbol this strategy holds. The signal then goes where every idea goes: your filter, then the
agent, then the inbox. A scan never places, approves or sizes an order.

Before the close, today's bar is still moving, so a scan during market hours reads the day
before. Each day's buy or sell for a symbol is one signal, however often the scan runs.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from ..core.models import Bar, Instrument, Side, Signal, Timeframe
from ..core.ports import MarketDataPort
from ..governance.calendar import MARKET_TZ

SOURCE = "scan"  # a scan's signals come from scan:NAME
SCAN_KEYS = frozenset({"name", "rule", "symbols", "watchlist", "at", "days", "settings"})
DEFAULT_AT = time(16, 15)
MAX_SYMBOLS = 50  # a scan reads one history per symbol, every day it runs
STALE = timedelta(days=5)  # a last bar older than this means the feed has nothing recent
CLOSE = time(16, 0)
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


@dataclass(frozen=True)
class Scan:
    name: str
    rule: str
    symbols: tuple[str, ...] = ()
    watchlist: str | None = None  # its symbols are added when the scan runs
    at: time = DEFAULT_AT
    days: str = "market"
    settings: tuple[tuple[str, float], ...] = ()

    @property
    def source(self) -> str:
        return f"{SOURCE}:{self.name}"

    def rules(self) -> Any:
        """The backtest strategy this scan runs, with its settings."""
        from ..backtest.strategies import make_strategy

        return make_strategy(self.rule, dict(self.settings))

    def job(self) -> Any:
        """A job with this scan's time and days, for when it is due."""
        from .config import Job

        return Job(f"scan {self.name}", self.at, "-", self.days)

    def describe(self) -> str:
        """The scan in words: "breakout on techs, AAPL at 16:15 New York, market days"."""
        from .config import days_words

        what = [f"the {self.watchlist} watchlist"] if self.watchlist else []
        what += list(self.symbols[:5])
        if len(self.symbols) > 5:
            what.append(f"{len(self.symbols) - 5} more")
        on = ", ".join(what) or "no symbols"
        tuned = (
            f" ({', '.join(f'{k}={_num(v)}' for k, v in self.settings)})" if self.settings else ""
        )
        return f"{self.rule}{tuned} on {on}, {self.at:%H:%M} New York, {days_words(self.days)}"

    def to_toml(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "rule": self.rule}
        if self.watchlist:
            out["watchlist"] = self.watchlist
        if self.symbols:
            out["symbols"] = list(self.symbols)
        out["at"] = f"{self.at:%H:%M}"
        out["days"] = self.days
        if self.settings:
            out["settings"] = {k: _plain(v) for k, v in self.settings}
        return out


def parse_scan(raw: Any) -> Scan:
    """One `[[scans]]` entry. Raises ValueError saying what's wrong, in your terms."""
    from ..backtest.strategies import STRATEGIES, StrategyError, make_strategy
    from .config import DAYS

    if not isinstance(raw, Mapping):
        raise ValueError("each [[scans]] entry must be a table")
    unknown = set(raw) - SCAN_KEYS
    if unknown:
        raise ValueError(f"unknown scan settings: {', '.join(sorted(unknown))}")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME.match(name.strip()):
        raise ValueError("every scan needs a name: lowercase letters, digits and dashes")
    name = name.strip()
    rule = raw.get("rule")
    if not isinstance(rule, str) or rule not in STRATEGIES:
        raise ValueError(f"scan {name}: rule must be one of {', '.join(STRATEGIES)}")
    symbols = raw.get("symbols", [])
    if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
        raise ValueError(f'scan {name}: symbols must be a list such as ["AAPL", "MSFT"]')
    tickers = tuple(dict.fromkeys(_ticker(s, name) for s in symbols if s.strip()))
    if len(tickers) > MAX_SYMBOLS:
        raise ValueError(f"scan {name}: at most {MAX_SYMBOLS} symbols")
    watchlist = raw.get("watchlist")
    if watchlist is not None and (not isinstance(watchlist, str) or not watchlist.strip()):
        raise ValueError(f"scan {name}: watchlist must be a watchlist's name")
    if not tickers and not watchlist:
        raise ValueError(f"scan {name} needs symbols or a watchlist to scan")
    try:
        at = time.fromisoformat(str(raw.get("at", f"{DEFAULT_AT:%H:%M}")))
    except ValueError:
        raise ValueError(f"scan {name}: at must be HH:MM, New York time") from None
    days = raw.get("days", "market")
    if days not in DAYS:
        raise ValueError(
            f"scan {name}: days must be market, weekdays, daily, or a weekday such as fridays"
        )
    settings = raw.get("settings", {})
    if not isinstance(settings, Mapping):
        raise ValueError(f"scan {name}: settings must be a table, such as {{ lookback = 20 }}")
    try:
        rules = make_strategy(rule, settings)
    except StrategyError as exc:
        raise ValueError(f"scan {name}: {exc}") from None
    given = tuple((k, rules.values[k]) for k in rules.params if k in settings)
    return Scan(name, rule, tickers, (watchlist or "").strip() or None, at, days, given)


def scan_from_form(form: Mapping[str, str]) -> Scan:
    """A scan from the strategy page's form: symbols with commas, settings as `lookback=20`."""
    from ..backtest.strategies import StrategyError, parse_params

    raw: dict[str, Any] = {
        "name": form.get("name", "").strip().lower(),
        "rule": form.get("rule", "").strip(),
        "symbols": [w for w in re.split(r"[,\s]+", form.get("symbols", "")) if w],
    }
    if form.get("watchlist", "").strip():
        raw["watchlist"] = form["watchlist"].strip()
    if form.get("at", "").strip():
        raw["at"] = form["at"].strip()
    if form.get("days", "").strip():
        raw["days"] = form["days"].strip()
    try:
        if form.get("settings", "").strip():
            raw["settings"] = parse_params([form["settings"]])
    except StrategyError as exc:
        raise ValueError(str(exc)) from None
    return parse_scan(raw)


@dataclass(frozen=True)
class ScanResult:
    signals: tuple[Signal, ...]
    looked: int  # symbols with recent bars
    problems: tuple[str, ...] = ()  # per symbol: "MSFT: no recent bars"


def run_scan(
    scan: Scan,
    data: MarketDataPort,
    now: datetime,
    held: Collection[str] = (),
) -> ScanResult:
    """What `scan`'s rule says about each symbol's last finished day. `held` are the symbols
    the strategy holds: only those get a sell."""
    from ..backtest import _split_adjusted

    rules = scan.rules()
    data = _split_adjusted(data)
    local = now.astimezone(MARKET_TZ)
    today = local.date()
    # enough calendar days for the rule's warmup, plus room for weekends and holidays
    start = datetime.combine(today - timedelta(days=int(rules.warmup * 1.5) + 15), time(), UTC)
    end = datetime.combine(today + timedelta(days=1), time(), UTC)
    signals: list[Signal] = []
    problems: list[str] = []
    looked = 0
    for symbol in scan.symbols:
        try:
            bars = data.bars(Instrument(symbol), Timeframe.D1, start, end)
        except Exception as exc:  # one symbol's feed failing mustn't sink the rest
            problems.append(f"{symbol}: no price history ({type(exc).__name__}: {exc})")
            continue
        bars = _finished(bars, local)
        if not bars or now - _aware(bars[-1].ts) > STALE:
            problems.append(f"{symbol}: no recent daily bars")
            continue
        if len(bars) <= rules.warmup:
            problems.append(f"{symbol}: {len(bars)} days of history, the rule needs {rules.warmup}")
            continue
        looked += 1
        plan = rules.plan(bars)
        last = len(bars) - 1
        setup = plan.entries.get(last)
        if setup is not None:
            signals.append(_signal(scan, symbol, Side.BUY, bars[last], now, setup))
        elif last in plan.exits and symbol in held:
            signals.append(_signal(scan, symbol, Side.SELL, bars[last], now, None))
    return ScanResult(tuple(signals), looked, tuple(problems))


def _finished(bars: list[Bar], local: datetime) -> list[Bar]:
    """The days that have closed: before the close, today's bar is still moving."""
    out = sorted(bars, key=lambda b: b.ts)
    if out and _day(out[-1]) >= local.date() and local.time() < CLOSE:
        out = [b for b in out if _day(b) < local.date()]
    return out


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _day(bar: Bar) -> date:
    """The trading day a daily bar is for. Feeds stamp it at midnight UTC or New York, or at
    the open; New York's date covers all three."""
    ts = _aware(bar.ts)
    if ts.astimezone(UTC).time() == time():
        return ts.astimezone(UTC).date()
    return ts.astimezone(MARKET_TZ).date()


def _signal(scan: Scan, symbol: str, side: Side, bar: Bar, now: datetime, setup: Any) -> Signal:
    day = _day(bar)
    close = bar.close
    if side is Side.BUY:
        what = f"{setup.reason} on {day:%b} {day.day}"
        stop, targets = setup.stop, (setup.target,) if setup.target else ()
    else:
        what = f"its {scan.rule} rule says sell, as of the {day:%b} {day.day} close"
        stop, targets = None, ()
    levels = f"Close ${close:,}"
    if stop is not None:
        levels += f", stop ${stop:,}"
    if targets:
        levels += f", target ${targets[0]:,}"
    text = f"Scan {scan.name}: {side.value.upper()} {symbol}, {what}. {levels}."
    return Signal(
        f"scan-{scan.name}-{symbol}-{day.isoformat()}-{side.value}",
        scan.source,
        Instrument(symbol),
        side,
        now,
        entry=close if side is Side.BUY else None,
        stop=stop,
        targets=targets,
        raw_text=text,
    )


def with_watchlists(
    scans: tuple[Scan, ...], lists: Callable[[str], tuple[str, ...] | None]
) -> tuple[list[Scan], list[str]]:
    """Each scan with its watchlist's symbols added; `lists(name)` gives them (None when the
    watchlist isn't on this strategy, which skips the scan with a warning)."""
    out, warnings = [], []
    for scan in scans:
        if scan.watchlist:
            listed = lists(scan.watchlist)
            if listed is None:
                warnings.append(
                    f"scan {scan.name} skipped: it needs the {scan.watchlist} watchlist, "
                    "which isn't on this strategy"
                )
                continue
            symbols = tuple(dict.fromkeys((*scan.symbols, *(s.upper() for s in listed))))
            scan = replace(scan, symbols=symbols[:MAX_SYMBOLS])
        out.append(scan)
    return out, warnings


def _ticker(text: str, name: str) -> str:
    symbol = text.strip().upper().lstrip("$")
    if not _TICKER.match(symbol):
        raise ValueError(f"scan {name}: {text!r} isn't a stock or ETF symbol")
    return symbol


def _num(value: float) -> str:
    return str(int(value)) if value == int(value) else str(value)


def _plain(value: float) -> int | float:
    return int(value) if value == int(value) else value
