"""Backtests: run a strategy, or replay past signals, over daily history with the same risk
limits that size live tickets. See `engine.py` for how fills are simulated."""

from __future__ import annotations

import csv
import json
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ..core.models import Bar, Instrument, Side, Signal, Timeframe
from ..core.paths import replace_file
from ..core.ports import MarketDataPort
from ..governance.risk import RiskLimits
from ..journal.sqlite import Journal
from ..journal.tools import summary_json
from ..triggers.signals import signal_from_json
from .engine import DEFAULT_COSTS, BacktestResult, Costs, Skip, simulate
from .strategies import (
    NEW_YORK,
    STRATEGIES,
    Plan,
    SignalReplay,
    Strategy,
    StrategyError,
    make_strategy,
    parse_params,
)

__all__ = [
    "STRATEGIES",
    "BacktestError",
    "BacktestResult",
    "BacktestStore",
    "Costs",
    "StrategyError",
    "journal_signals",
    "load_signals_csv",
    "parse_params",
    "result_json",
    "run_backtest",
]

MAX_SYMBOLS = 30
MAX_YEARS = 20
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


class BacktestError(ValueError):
    """A backtest that can't run as asked; the message says why, in the user's terms."""


def symbols_from(text: str | Sequence[str]) -> list[str]:
    items = text.replace(",", " ").split() if isinstance(text, str) else list(text)
    out: list[str] = []
    for item in items:
        sym = item.strip().upper()
        if not SYMBOL.match(sym):
            raise BacktestError(f"{item!r} is not a ticker symbol")
        if sym not in out:
            out.append(sym)
    if len(out) > MAX_SYMBOLS:
        raise BacktestError(f"at most {MAX_SYMBOLS} symbols per backtest")
    return out


def run_backtest(
    data: MarketDataPort,
    strategy: str,
    symbols: Sequence[str],
    *,
    start: date,
    end: date,
    limits: RiskLimits,
    equity: Decimal = Decimal(100000),
    params: Mapping[str, Any] | None = None,
    costs: Costs = DEFAULT_COSTS,
    playbook: str | None = None,
    signals: Sequence[Signal] | None = None,
    entry_days: int = 3,
) -> BacktestResult:
    """Fetch daily bars and simulate. `strategy` is a name from STRATEGIES, or "signals" to
    replay `signals` (symbols then default to the ones the signals name)."""
    if end <= start:
        raise BacktestError("the end date must be after the start date")
    if (end - start).days > MAX_YEARS * 366:
        raise BacktestError(f"at most {MAX_YEARS} years per backtest")
    if equity <= 0:
        raise BacktestError("starting equity must be positive")
    replay: SignalReplay | None = None
    rules: Strategy | None = None
    notes: list[str] = []
    try:
        if strategy == "signals":
            values = dict(params or {})
            unknown = set(values) - {"entry_days", "max_days"}
            if unknown:
                raise StrategyError(
                    f"signals takes entry_days and max_days, not {', '.join(sorted(unknown))}"
                )
            replay = SignalReplay(
                [s for s in signals or () if start <= s.ts.date() <= end],
                entry_days=int(float(values.get("entry_days", entry_days))),
                max_days=int(float(values.get("max_days", 0))),
            )
            if symbols:
                symbols = [s for s in symbols_from(symbols) if s in replay.symbols]
            else:
                symbols = [s for s in replay.symbols if SYMBOL.match(s)]
                others = [s for s in replay.symbols if not SYMBOL.match(s)]
                if others:
                    notes.append(
                        f"calls on {', '.join(others)} skipped: backtests cover stocks and ETFs"
                    )
            if not replay.signals:
                raise BacktestError("no buy or sell calls in that date range")
        else:
            rules = make_strategy(strategy, params)
    except StrategyError as exc:
        raise BacktestError(str(exc)) from None
    symbols = symbols_from(symbols)
    if not symbols:
        raise BacktestError("name at least one symbol")
    warmup = rules.warmup if rules else 0
    fetch_from = start - timedelta(days=int(warmup * 1.5) + 10)
    bars: dict[str, list[Bar]] = {}
    data = _split_adjusted(data)
    for sym in symbols:
        try:
            series = data.bars(
                Instrument(sym),
                Timeframe.D1,
                datetime.combine(fetch_from, time(), UTC),
                datetime.combine(end + timedelta(days=1), time(), UTC),
            )
        except Exception as exc:  # one bad symbol shouldn't sink the rest
            notes.append(f"{sym}: no price history ({type(exc).__name__}: {exc})")
            continue
        series = sorted((b for b in series if b.ts.date() <= end), key=lambda b: b.ts)
        if not any(b.ts.date() >= start for b in series):
            notes.append(f"{sym}: no price history in the date range")
            continue
        before = sum(1 for b in series if b.ts.date() < start)
        if before < warmup:
            notes.append(f"{sym}: only {before} days before the start for a {warmup}-day warmup")
        bars[sym] = series
    if not bars:
        raise BacktestError("no price history for any symbol; " + "; ".join(notes))
    plans: dict[str, Plan] = {}
    for sym, series in bars.items():
        plans[sym] = replay.plan_for(sym, series) if replay else rules.plan(series)  # type: ignore[union-attr]
    if replay:
        for signal, why in replay.unusable:
            notes.append(f"{signal.instrument.symbol} call on {signal.ts.date()}: {why}")
    return simulate(
        bars,
        plans,
        start=start,
        end=end,
        limits=limits,
        equity=equity,
        costs=costs,
        strategy=strategy,
        settings=(replay or rules).describe(),  # type: ignore[union-attr]
        playbook=playbook,
        notes=notes,
    )


def _split_adjusted(data: MarketDataPort) -> MarketDataPort:
    """History with splits adjusted out: a feed whose bars are raw by default (as live trading
    wants them) offers a `split_adjusted()` copy, since a 4-for-1 split would otherwise read
    as a 75% crash."""
    adjusted = getattr(data, "split_adjusted", None)
    return adjusted() if callable(adjusted) else data


def journal_signals(
    journal: Journal, source: str | None = None, author: str | None = None
) -> list[Signal]:
    """Signals the journal received. `source` keeps those whose source contains it (such as
    `telegram` or a group's name), `author` those posted by that name; both ignore case."""
    out = []
    for event in journal.events(kind="signal"):
        signal = signal_from_json(event.payload["signal"])
        if source and source.lower() not in signal.source.lower():
            continue
        if author and (signal.author or "").lstrip("@").lower() != author.lstrip("@").lower():
            continue
        out.append(signal)
    return out


def load_signals_csv(path: Path) -> list[Signal]:
    """Calls from a CSV with a header `date,symbol,side,entry,stop,target` (entry, stop and
    target may be blank; `date` is ISO, with a time if the call came during the day)."""
    signals = []
    with path.open(newline="", encoding="utf-8") as fh:
        for n, row in enumerate(csv.DictReader(fh), start=2):
            try:
                ts = datetime.fromisoformat((row.get("date") or "").strip())
                side = Side((row.get("side") or "").strip().lower())
                symbol = symbols_from(row.get("symbol") or "")[0]
                entry, stop, target = (_price(row.get(k)) for k in ("entry", "stop", "target"))
            except (ValueError, IndexError, InvalidOperation, BacktestError) as exc:
                raise BacktestError(f"{path.name} line {n}: {exc}") from None
            if ts.tzinfo is None:  # New York time; a bare date counts as before the open
                ts = ts.replace(tzinfo=NEW_YORK)
            signals.append(
                Signal(
                    f"csv-{n}",
                    "csv",
                    Instrument(symbol),
                    side,
                    ts,
                    entry=entry,
                    stop=stop,
                    targets=(target,) if target else (),
                )
            )
    return signals


def _price(value: str | None) -> Decimal | None:
    value = (value or "").strip()
    if not value:
        return None
    price = Decimal(value)
    if not price.is_finite() or price <= 0:
        raise ValueError(f"{value} is not a price")
    return price


def _num(value: Decimal | None, places: int = 2) -> float | None:
    return None if value is None else round(float(value), places)


def result_json(result: BacktestResult, trades: int = 50) -> dict[str, Any]:
    """A backtest as plain JSON: for the agent tool, the saved runs and the UI."""
    skipped: dict[str, int] = {}
    for s in result.skipped:
        skipped[s.reason] = skipped.get(s.reason, 0) + 1
    return {
        "strategy": result.strategy,
        "settings": result.settings,
        "symbols": list(result.symbols),
        "start": result.start.isoformat(),
        "end": result.end.isoformat(),
        "starting_equity": _num(result.starting_equity),
        "final_equity": _num(result.final_equity),
        "return_pct": _num(result.return_pct),
        "cagr_pct": _num(result.cagr_pct),
        "max_drawdown_pct": _num(result.max_drawdown_pct),
        "sharpe": _num(result.sharpe),
        "exposure_pct": _num(result.exposure_pct, 1),
        "buy_and_hold_pct": _num(result.benchmark_pct),
        "average_days_held": _num(result.average_days_held, 1),
        "fees": _num(result.fees),
        "summary": summary_json(result.summary),
        "exits": _count(t.exit for t in result.trades),
        "sized_by": dict(result.sized_by),
        "skipped_entries": skipped,
        "notes": list(result.notes),
        "trades": [
            {
                "symbol": t.symbol,
                "opened": t.opened_at.date().isoformat(),
                "closed": t.closed_at.date().isoformat(),
                "quantity": f"{t.quantity.normalize():f}",
                "entry": str(t.entry_price),
                "exit": str(t.exit_price),
                "pnl": _num(t.pnl),
                "r": _num(t.r_multiple),
                "exit_by": t.exit,
                "why": result.reasons.get((t.symbol, t.opened_at), ""),
            }
            for t in result.trades[-trades:]
        ],
        "trade_count": len(result.trades),
        "equity_curve": [[d.isoformat(), _num(v)] for d, v in result.equity],
    }


def _count(items: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        out[item] = out.get(item, 0) + 1
    return out


@dataclass(frozen=True)
class SavedRun:
    run_id: str
    saved: datetime
    data: dict[str, Any]


class BacktestStore:
    """Finished backtests as JSON files, one per run, newest listed first."""

    ID = re.compile(r"^[0-9a-f]{12}$")

    def __init__(self, folder: Path, keep: int = 50) -> None:
        self.folder = folder
        self.keep = keep

    def save(self, result: BacktestResult) -> str:
        self.folder.mkdir(parents=True, exist_ok=True)
        run_id = secrets.token_hex(6)
        data = result_json(result, trades=500)
        data["saved"] = datetime.now(UTC).isoformat()
        tmp = self.folder / f".{run_id}.tmp"
        tmp.write_text(json.dumps(data), encoding="utf-8")
        replace_file(tmp, self.folder / f"{run_id}.json")
        for old in self.list()[self.keep :]:
            (self.folder / f"{old.run_id}.json").unlink(missing_ok=True)
        return run_id

    def list(self) -> list[SavedRun]:
        if not self.folder.is_dir():
            return []
        runs = [r for p in self.folder.glob("*.json") if (r := self.load(p.stem))]
        return sorted(runs, key=lambda r: r.saved, reverse=True)

    def load(self, run_id: str) -> SavedRun | None:
        if not self.ID.match(run_id):
            return None
        try:
            data = json.loads((self.folder / f"{run_id}.json").read_text(encoding="utf-8"))
            return SavedRun(run_id, datetime.fromisoformat(data["saved"]), data)
        except (OSError, ValueError, KeyError):
            return None


__all__ += ["SavedRun", "Skip"]
