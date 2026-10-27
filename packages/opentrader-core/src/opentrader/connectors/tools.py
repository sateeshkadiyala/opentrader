"""Generate agent tools from opened adapters, so a new connector gets tools for free.

Tools are named by port, not by vendor (`get_quote`, `get_positions`), so the agent's vocabulary
stays the same whichever broker or feed is plugged in. Read tools only: order placement is a
trade-tier tool that belongs to the governance layer.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Protocol

from ..core.models import Instrument, OptionRight, OrderStatus, Timeframe
from ..core.options import (
    OptionQuote,
    OptionsDataPort,
    is_option_symbol,
    resolve_instrument,
)
from ..core.ports import BrokerPort, MarketDataPort
from ..tools.registry import Tier, tool

MAX_BAR_DAYS = 365
MAX_STRIKES = 40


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
    """A ticker is a US stock; an OCC symbol (AAPL250117C00190000) is an option contract."""
    return resolve_instrument(symbol)


def market_data_tools(data: MarketDataPort) -> list[Callable[..., Any]]:
    @tool(Tier.READ)
    def get_quote(symbol: str) -> dict:
        """Get the latest quote for a stock, or for an option contract by its OCC symbol.
        Option prices are per share; one contract is 100 shares.

        Args:
            symbol: Ticker symbol, for example AAPL, or an option symbol such as
                AAPL250117C00190000.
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
        if is_option_symbol(symbol):
            raise ValueError("bars are for stocks; use get_quote for an option contract")
        bars = data.bars(instrument(symbol), tf, start, end)
        return [
            {
                "ts": b.ts.isoformat(),
                **{k: str(getattr(b, k)) for k in ("open", "high", "low", "close", "volume")},
            }
            for b in bars
        ]

    tools = [get_quote, get_bars]
    if isinstance(data, OptionsDataPort):
        tools += option_tools(data)
    return tools


def _option_row(q: OptionQuote) -> dict[str, Any]:
    o = q.instrument.option
    assert o is not None
    row: dict[str, Any] = {
        "contract": q.instrument.symbol,
        "strike": str(o.strike.normalize()),
        "right": o.right.value,
        "bid": None if q.bid is None else str(q.bid),
        "ask": None if q.ask is None else str(q.ask),
        "last": None if q.last is None else str(q.last),
    }
    for key in ("volume", "open_interest"):
        if getattr(q, key) is not None:
            row[key] = getattr(q, key)
    if q.implied_volatility is not None:
        row["implied_volatility"] = str(round(q.implied_volatility, 4))
    if q.delta is not None:
        row["delta"] = str(round(q.delta, 3))
    return row


def _right(q: OptionQuote) -> OptionRight | None:
    return q.instrument.option.right if q.instrument.option else None


def _strike(q: OptionQuote) -> Decimal:
    return q.instrument.option.strike if q.instrument.option else Decimal(0)


class _OptionsFeed(MarketDataPort, OptionsDataPort, Protocol):
    """A feed that quotes and serves option chains, as option_tools needs."""


def option_tools(data: _OptionsFeed) -> list[Callable[..., Any]]:
    @tool(Tier.READ)
    def get_option_expirations(symbol: str) -> list:
        """List the expiration dates of a stock's listed options, nearest first.

        Args:
            symbol: The stock's ticker, for example AAPL.
        """
        return [d.isoformat() for d in data.option_expirations(symbol.strip().upper())]

    @tool(Tier.READ)
    def get_option_chain(
        symbol: str, expiration: str, right: str = "both", strikes: int = 10
    ) -> dict:
        """Get the option contracts of one expiration, around the stock's price: each
        contract's OCC symbol, strike, bid, ask, last, volume, open interest and implied
        volatility (and delta when the feed has it). Prices are per share; a contract is 100
        shares, so a 2.50 ask costs $250 per contract.

        Args:
            symbol: The stock's ticker, for example AAPL.
            expiration: An expiration date, YYYY-MM-DD, from get_option_expirations.
            right: call, put or both.
            strikes: How many strikes nearest the stock's price to return per side.
        """
        underlying = symbol.strip().upper()
        when = date.fromisoformat(expiration.strip())
        wanted = {"both": None, "call": OptionRight.CALL, "put": OptionRight.PUT}
        if right.lower() not in wanted:
            raise ValueError("right must be call, put or both")
        side = wanted[right.lower()]
        count = max(1, min(int(strikes), MAX_STRIKES))
        chain = [
            q
            for q in data.option_chain(underlying, when)
            if q.instrument.option is not None
            and (side is None or q.instrument.option.right is side)
        ]
        try:
            q = data.quote(Instrument(underlying))
            spot = q.last or q.ask or q.bid
        except Exception:
            spot = None
        out: dict[str, Any] = {
            "underlying": underlying,
            "underlying_price": None if spot is None else str(spot),
            "expiration": when.isoformat(),
            "contract_multiplier": 100,
        }
        for kind in (OptionRight.CALL, OptionRight.PUT):
            if side not in (None, kind):
                continue
            rows = [q for q in chain if _right(q) is kind]
            if spot is not None:
                rows.sort(key=lambda q: abs(_strike(q) - spot))
                rows = rows[:count]
            else:
                rows = rows[: count * 2]
            rows.sort(key=_strike)
            out[f"{kind.value}s"] = [_option_row(q) for q in rows]
        if not chain:
            out["note"] = f"no {right} contracts listed for {underlying} on {when}"
        return out

    return [get_option_expirations, get_option_chain]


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
