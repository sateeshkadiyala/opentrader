"""Yahoo Finance market data for opentrader (unofficial; personal and development use)."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from opentrader.connectors import ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import AssetClass, Bar, Instrument, Port, Quote, Timeframe

INTERVALS = {
    Timeframe.M1: "1m",
    Timeframe.M5: "5m",
    Timeframe.M15: "15m",
    Timeframe.H1: "60m",
    Timeframe.D1: "1d",
    Timeframe.W1: "1wk",
}


def _dec(value: Any) -> Decimal:
    return Decimal(str(round(float(value), 6)))


def _finite(value: Any) -> bool:
    try:
        return value is not None and math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _default_ticker(symbol: str) -> Any:
    import yfinance

    return yfinance.Ticker(symbol)


class YFinanceMarketData:
    def __init__(self, ticker_factory: Callable[[str], Any] = _default_ticker) -> None:
        self._ticker = ticker_factory

    def quote(self, instrument: Instrument) -> Quote:
        info = self._ticker(instrument.symbol).fast_info
        last = info.last_price
        if not _finite(last) or float(last) <= 0:
            raise LookupError(f"no price for {instrument.symbol} from Yahoo Finance")
        return Quote(
            instrument, bid=None, ask=None, last=_dec(last), ts=self._last_trade_time(instrument)
        )

    def _last_trade_time(self, instrument: Instrument) -> datetime:
        """When the latest price was set, from the newest one-minute bar. Yahoo's quotes can
        be delayed, so stamping them with the current time would hide how old they are."""
        frame = self._ticker(instrument.symbol).history(period="5d", interval="1m")
        for ts, row in reversed(list(frame.iterrows())):
            if _finite(row["Close"]):
                stamp = ts.to_pydatetime()
                return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
        raise LookupError(f"no recent trades for {instrument.symbol} from Yahoo Finance")

    def bars(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        frame = self._ticker(instrument.symbol).history(
            start=start, end=end, interval=INTERVALS[timeframe], auto_adjust=False
        )
        bars = []
        for ts, row in frame.iterrows():
            if not all(_finite(row[k]) for k in ("Open", "High", "Low", "Close")):
                continue  # Yahoo leaves gaps (holidays, halts) as NaN rows
            stamp = ts.to_pydatetime()
            bars.append(
                Bar(
                    instrument,
                    timeframe,
                    stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC),
                    _dec(row["Open"]),
                    _dec(row["High"]),
                    _dec(row["Low"]),
                    _dec(row["Close"]),
                    _dec(row["Volume"]) if _finite(row["Volume"]) else Decimal(0),
                )
            )
        return bars


class YFinanceConnector:
    descriptor = ConnectorDescriptor(
        id="yfinance",
        title="Yahoo Finance (unofficial)",
        ports=frozenset({Port.MARKET_DATA}),
        asset_classes=frozenset({AssetClass.EQUITY}),
        modes=frozenset({"paper", "live"}),
        description="Delayed quotes and bars with no API key. Personal and development use only.",
        docs_url="https://github.com/ranaroussi/yfinance",
    )

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        try:
            YFinanceMarketData().quote(Instrument("SPY"))
        except Exception as exc:
            return ValidationResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        return ValidationResult(ok=True, identity="Yahoo Finance")

    def open(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> YFinanceMarketData:
        return YFinanceMarketData()
