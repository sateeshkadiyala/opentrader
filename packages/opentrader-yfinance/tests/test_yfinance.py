from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest
from opentrader_yfinance import YFinanceConnector, YFinanceMarketData

from opentrader.connectors import Connector, ConnectorRegistry
from opentrader.core import Instrument, MarketDataPort, Timeframe
from opentrader.testing import MarketDataContract

AAPL = Instrument("AAPL")


class FakeTicker:
    def __init__(self, symbol):
        self.symbol = symbol
        self.fast_info = SimpleNamespace(last_price=231.456789)
        self.calls = []

    def history(self, **kwargs):
        self.calls.append(kwargs)
        index = pd.DatetimeIndex(
            [datetime(2026, 10, 13, tzinfo=UTC), datetime(2026, 10, 14, tzinfo=UTC)]
        )
        return pd.DataFrame(
            {
                "Open": [230.0, 231.0],
                "High": [232.0, 233.5],
                "Low": [229.1, 230.2],
                "Close": [231.0, 232.75],
                "Volume": [1_000_000, 1_200_000],
            },
            index=index,
        )


def make():
    tickers = {}

    def factory(symbol):
        return tickers.setdefault(symbol, FakeTicker(symbol))

    return YFinanceMarketData(factory), tickers


def test_adapter_implements_market_data_port():
    data, _ = make()
    assert isinstance(data, MarketDataPort)


def test_quote_uses_last_price():
    data, _ = make()
    quote = data.quote(AAPL)
    assert quote.last == Decimal("231.456789") and quote.bid is None


def test_quote_without_price_raises():
    data, tickers = make()
    tickers["AAPL"] = FakeTicker("AAPL")
    tickers["AAPL"].fast_info = SimpleNamespace(last_price=None)
    with pytest.raises(LookupError):
        data.quote(AAPL)


def test_bars_map_columns_and_interval():
    data, tickers = make()
    start, end = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 15, tzinfo=UTC)
    bars = data.bars(AAPL, Timeframe.H1, start, end)
    assert [b.close for b in bars] == [Decimal("231.0"), Decimal("232.75")]
    assert bars[0].volume == Decimal("1000000.0") and bars[0].ts.tzinfo is not None
    assert tickers["AAPL"].calls[0]["interval"] == "60m"


def test_connector_registers_and_opens():
    reg = ConnectorRegistry()
    connector = YFinanceConnector()
    assert isinstance(connector, Connector)
    reg.register(connector)
    assert isinstance(reg.open("yfinance", {}, "paper"), YFinanceMarketData)


def test_entry_point_is_installed():
    reg = ConnectorRegistry()
    assert "yfinance" in reg.discover()


class TestYFinanceContract(MarketDataContract):
    unknown_symbol = "ZZZZ"

    def make_market_data(self):
        def factory(symbol):
            ticker = FakeTicker(symbol)
            if symbol == self.unknown_symbol:
                ticker.fast_info = SimpleNamespace(last_price=None)
            return ticker

        return YFinanceMarketData(factory)


def test_nan_or_zero_price_is_no_price():
    for bad in (float("nan"), 0.0):
        data, tickers = make()
        tickers["AAPL"] = FakeTicker("AAPL")
        tickers["AAPL"].fast_info = SimpleNamespace(last_price=bad)
        with pytest.raises(LookupError):
            data.quote(AAPL)


def test_nan_history_rows_are_skipped():
    class GappyTicker(FakeTicker):
        def history(self, **kwargs):
            frame = super().history(**kwargs)
            frame.iloc[0, frame.columns.get_loc("Close")] = float("nan")
            frame.iloc[1, frame.columns.get_loc("Volume")] = float("nan")
            return frame

    data = YFinanceMarketData(GappyTicker)
    start, end = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 15, tzinfo=UTC)
    bars = data.bars(AAPL, Timeframe.D1, start, end)
    assert [b.close for b in bars] == [Decimal("232.75")] and bars[0].volume == 0


def test_quote_time_is_the_last_trade_not_now():
    data, tickers = make()
    quote = data.quote(AAPL)
    assert quote.ts == datetime(2026, 10, 14, tzinfo=UTC)
    assert tickers["AAPL"].calls[-1] == {"period": "5d", "interval": "1m"}

    class NoTrades(FakeTicker):
        def history(self, **kwargs):
            return pd.DataFrame({"Close": []})

    with pytest.raises(LookupError, match="no recent trades"):
        YFinanceMarketData(NoTrades).quote(AAPL)


class OptionsTicker(FakeTicker):
    options = ("2026-11-20", "2026-12-18")

    def option_chain(self, expiry):
        def frame(strikes, prefix):
            return pd.DataFrame(
                {
                    "contractSymbol": [f"{prefix}{s}" for s in strikes],
                    "strike": strikes,
                    "lastPrice": [2.5, 1.0],
                    "bid": [2.4, float("nan")],
                    "ask": [2.6, 0.0],
                    "volume": [10.0, float("nan")],
                    "openInterest": [100, 5],
                    "impliedVolatility": [0.31, 0.4],
                    "lastTradeDate": [pd.Timestamp("2026-10-14 15:00", tz="UTC")] * 2,
                }
            )

        return SimpleNamespace(calls=frame([190.0, 200.0], "c"), puts=frame([180.0, 170.0], "p"))


def test_option_chain_and_contract_quotes():
    from opentrader.core import OptionsDataPort, resolve_instrument

    data = YFinanceMarketData(OptionsTicker)
    assert isinstance(data, OptionsDataPort)
    assert [d.isoformat() for d in data.option_expirations("AAPL")] == ["2026-11-20", "2026-12-18"]
    chain = data.option_chain("AAPL", datetime(2026, 11, 20).date())
    symbols = [q.instrument.symbol for q in chain]
    assert symbols[0] == "AAPL261120C00190000" and "AAPL261120P00170000" in symbols
    first = chain[0]
    assert (first.bid, first.ask, first.volume, first.open_interest) == (
        Decimal("2.4"),
        Decimal("2.6"),
        10,
        100,
    )
    assert chain[1].bid is None and chain[1].ask is None  # NaN and zero mean no price
    quote = data.quote(resolve_instrument("AAPL261120C00190000"))
    assert quote.last == Decimal("2.5")
    with pytest.raises(LookupError):
        data.option_chain("AAPL", datetime(2026, 11, 27).date())
    with pytest.raises(LookupError):
        data.quote(resolve_instrument("AAPL261120C00195000"))


def test_crypto_pairs_use_yahoo_dash_symbols():
    from opentrader.core import resolve_instrument

    data, tickers = make()
    btc = resolve_instrument("BTC/USD")
    assert data.quote(btc).last == Decimal("231.456789")
    data.bars(
        btc, Timeframe.D1, datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 15, tzinfo=UTC)
    )
    assert set(tickers) == {"BTC-USD"}
