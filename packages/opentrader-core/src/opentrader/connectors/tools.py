"""Generate agent tools from opened adapters, so a new connector gets tools for free.

Tools are named by port, not by vendor (`get_quote`, `get_positions`), so the agent's vocabulary
stays the same whichever broker or feed is plugged in. Read tools only: order placement is a
trade-tier tool that belongs to the governance layer.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

from ..core.models import AssetClass, Instrument, OrderStatus, Timeframe
from ..core.ports import BrokerPort, MarketDataPort
from ..tools.registry import Tier, tool

MAX_BAR_DAYS = 365


def to_jsonable(value: Any) -> Any:
    """Turn domain objects into plain JSON values for the model."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: to_jsonable(getattr(value, f.name))
            for f in dataclasses.fields(value)
            if f.compare  # skips raw vendor payloads
        }
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, list | tuple):
        return [to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: to_jsonable(v) for k, v in value.items()}
    return value


def instrument(symbol: str) -> Instrument:
    """Phase 0 resolves plain symbols to US equities."""
    return Instrument(symbol.strip().upper(), AssetClass.EQUITY)


def market_data_tools(data: MarketDataPort) -> list[Callable[..., Any]]:
    @tool(Tier.READ)
    def get_quote(symbol: str) -> dict:
        """Get the latest quote for a stock.

        Args:
            symbol: Ticker symbol, for example AAPL.
        """
        return to_jsonable(data.quote(instrument(symbol)))

    @tool(Tier.READ)
    def get_bars(symbol: str, timeframe: str = "1d", days: int = 30) -> list:
        """Get recent price bars (open, high, low, close, volume) for a stock.

        Args:
            symbol: Ticker symbol, for example AAPL.
            timeframe: Bar size: 1m, 5m, 15m, 1h, 1d or 1w.
            days: How many calendar days back to fetch, at most 365.
        """
        tf = Timeframe(timeframe)
        end = datetime.now(UTC)
        start = end - timedelta(days=max(1, min(days, MAX_BAR_DAYS)))
        bars = data.bars(instrument(symbol), tf, start, end)
        return [
            {
                "ts": b.ts.isoformat(),
                **{k: str(getattr(b, k)) for k in ("open", "high", "low", "close", "volume")},
            }
            for b in bars
        ]

    return [get_quote, get_bars]


def broker_tools(broker: BrokerPort) -> list[Callable[..., Any]]:
    @tool(Tier.READ)
    def get_account() -> dict:
        """Get the account's cash, equity, buying power and mode (paper or live)."""
        return {"mode": broker.mode, **to_jsonable(broker.account())}

    @tool(Tier.READ)
    def get_positions() -> list:
        """Get the account's open positions."""
        return to_jsonable(broker.positions())

    @tool(Tier.READ)
    def get_orders(status: str = "") -> list:
        """Get the account's orders.

        Args:
            status: Optional filter: open, filled, canceled, rejected, and so on.
        """
        return to_jsonable(broker.orders(OrderStatus(status) if status else None))

    return [get_account, get_positions, get_orders]
