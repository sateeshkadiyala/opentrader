"""Yahoo Finance market data for opentrader (unofficial; personal and development use)."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from opentrader.connectors import ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import (
    AssetClass,
    Bar,
    Instrument,
    OptionDetails,
    OptionQuote,
    OptionRight,
    Port,
    Quote,
    Timeframe,
    occ_symbol,
)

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


def _yahoo(instrument: Instrument) -> str:
    """Yahoo names crypto pairs with a dash: BTC-USD for BTC/USD."""
    if instrument.asset_class is AssetClass.CRYPTO:
        return instrument.symbol.replace("/", "-")
    return instrument.symbol


def _default_ticker(symbol: str) -> Any:
    import yfinance

    return yfinance.Ticker(symbol)


class YFinanceMarketData:
    def __init__(self, ticker_factory: Callable[[str], Any] = _default_ticker) -> None:
        self._ticker = ticker_factory

    def quote(self, instrument: Instrument) -> Quote:
        if instrument.option is not None:
            return self._option_quote(instrument)
        info = self._ticker(_yahoo(instrument)).fast_info
        last = info.last_price
        if not _finite(last) or float(last) <= 0:
            raise LookupError(f"no price for {instrument.symbol} from Yahoo Finance")
        return Quote(
            instrument, bid=None, ask=None, last=_dec(last), ts=self._last_trade_time(instrument)
        )

    def _last_trade_time(self, instrument: Instrument) -> datetime:
        """When the latest price was set, from the newest one-minute bar. Yahoo's quotes can
        be delayed, so stamping them with the current time would hide how old they are."""
        frame = self._ticker(_yahoo(instrument)).history(period="5d", interval="1m")
        for ts, row in reversed(list(frame.iterrows())):
            if _finite(row["Close"]):
                stamp = ts.to_pydatetime()
                return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
        raise LookupError(f"no recent trades for {instrument.symbol} from Yahoo Finance")

    def bars(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        frame = self._ticker(_yahoo(instrument)).history(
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

    # -- options ------------------------------------------------------------------------
    def option_expirations(self, underlying: str) -> list[date]:
        return sorted(date.fromisoformat(d) for d in self._ticker(underlying).options or ())

    def option_chain(self, underlying: str, expiry: date) -> list[OptionQuote]:
        if expiry not in self.option_expirations(underlying):
            raise LookupError(f"no {underlying} options expire on {expiry}")
        chain = self._ticker(underlying).option_chain(expiry.isoformat())
        out = []
        for frame, right in ((chain.calls, OptionRight.CALL), (chain.puts, OptionRight.PUT)):
            for _, row in frame.iterrows():
                if not _finite(row.get("strike")):
                    continue
                strike = _dec(row["strike"])
                # Yahoo's own contract symbol, rebuilt so it is always the OCC form
                symbol = occ_symbol(underlying, expiry, right, strike)
                stamp = row.get("lastTradeDate")
                ts = stamp.to_pydatetime() if hasattr(stamp, "to_pydatetime") else None
                out.append(
                    OptionQuote(
                        Instrument(
                            symbol,
                            AssetClass.OPTION,
                            option=_details(underlying, expiry, strike, right),
                        ),
                        bid=_positive(row.get("bid")),
                        ask=_positive(row.get("ask")),
                        last=_positive(row.get("lastPrice")),
                        volume=_count(row.get("volume")),
                        open_interest=_count(row.get("openInterest")),
                        implied_volatility=_dec(row["impliedVolatility"])
                        if _finite(row.get("impliedVolatility"))
                        else None,
                        ts=ts if ts is None or ts.tzinfo else ts.replace(tzinfo=UTC),
                    )
                )
        return out

    def _option_quote(self, instrument: Instrument) -> Quote:
        option = instrument.option
        assert option is not None
        for q in self.option_chain(option.underlying, option.expiry.date()):
            if q.instrument.symbol == instrument.symbol:
                if q.bid is None and q.ask is None and q.last is None:
                    break
                # Yahoo gives no time for an option's bid and ask (they can be 15 minutes
                # old), only for its last trade, which may be days old on a quiet contract.
                return Quote(instrument, q.bid, q.ask, q.last, datetime.now(UTC))
        raise LookupError(f"no price for {instrument.symbol} from Yahoo Finance")


def _positive(value: Any) -> Decimal | None:
    return _dec(value) if _finite(value) and float(value) > 0 else None


def _count(value: Any) -> int | None:
    return int(float(value)) if _finite(value) else None


def _details(underlying: str, expiry: date, strike: Decimal, right: OptionRight) -> OptionDetails:
    midnight = datetime(expiry.year, expiry.month, expiry.day, tzinfo=UTC)
    return OptionDetails(underlying, midnight, strike, right)


class YFinanceConnector:
    descriptor = ConnectorDescriptor(
        id="yfinance",
        title="Yahoo Finance (unofficial)",
        ports=frozenset({Port.MARKET_DATA}),
        asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION, AssetClass.CRYPTO}),
        modes=frozenset({"paper", "live"}),
        description="Delayed quotes and bars for stocks, options and crypto, with no API key. "
        "Personal and development use only.",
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
