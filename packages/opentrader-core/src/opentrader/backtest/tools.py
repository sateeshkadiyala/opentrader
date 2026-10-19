"""The agent's backtest tool. Analysis only: it reads history and never touches an order."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from ..core.ports import MarketDataPort
from ..governance.risk import RiskLimits
from ..journal.sqlite import Journal
from ..tools.registry import Tier, tool
from . import STRATEGIES, BacktestError, journal_signals, parse_params, result_json, run_backtest
from .strategies import StrategyError

MAX_TRADES = 15


def backtest_tools(
    data: MarketDataPort,
    limits: RiskLimits,
    journal: Journal | None = None,
    playbook: str | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[Callable[..., Any]]:
    names = ", ".join(STRATEGIES)

    @tool(Tier.ANALYZE)
    def backtest(
        strategy: str,
        symbols: str = "",
        start: str = "",
        end: str = "",
        settings: str = "",
        equity: float = 100000,
        signal_source: str = "",
    ) -> dict:
        """Test a trading strategy on daily price history, sized by the user's own risk limits,
        and report return, drawdown, win rate, average R and the last trades. Fills are
        simulated at the next open with slippage; this is history, not a forecast.

        Args:
            strategy: sma-cross, breakout, rsi-dip, or signals to replay the trade calls the
                journal received (from TradingView, Telegram, Discord or by hand).
            symbols: Comma-separated tickers, such as "AAPL,MSFT". For signals, blank means
                every symbol the calls named.
            start: First day, YYYY-MM-DD. Blank means three years ago.
            end: Last day, YYYY-MM-DD. Blank means today.
            settings: Strategy settings as key=value pairs, such as "fast=10,slow=30".
            equity: Starting account value.
            signal_source: For signals, only calls whose source contains this, such as
                "telegram" or a group's name.
        """
        today = clock().date()
        try:
            first = _day(start) if start else today - timedelta(days=3 * 365)
            last = _day(end) if end else today
            params = parse_params([settings]) if settings else {}
            if strategy == "signals":
                if journal is None:
                    raise BacktestError("the journal is off, so there are no past signals")
                signals = journal_signals(journal, signal_source or None)
            else:
                signals = None
            result = run_backtest(
                data,
                strategy,
                [s for s in symbols.replace(",", " ").split()],
                start=first,
                end=min(last, today),
                limits=limits,
                equity=Decimal(str(equity)),
                params=params,
                playbook=playbook,
                signals=signals,
            )
        except (BacktestError, StrategyError) as exc:
            raise ValueError(f"{exc} (strategies: {names}, signals)") from None
        out = result_json(result, trades=MAX_TRADES)
        out.pop("equity_curve")
        return out

    return [backtest]


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise BacktestError(f"{text!r} is not a date like 2024-01-31") from None
