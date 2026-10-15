from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader.builtin import CsvConnector, CsvMarketData
from opentrader.core import Instrument, MarketDataPort, Timeframe

CSV = """date,open,high,low,close,volume
2026-10-13,10,11,9,10.5,100
2026-10-14,10.5,12,10,11.75,150
"""


@pytest.fixture
def data(tmp_path):
    (tmp_path / "ABC.csv").write_text(CSV)
    return CsvMarketData(tmp_path)


def test_quote_is_latest_close(data):
    assert isinstance(data, MarketDataPort)
    assert data.quote(Instrument("abc".upper())).last == Decimal("11.75")


def test_bars_filtered_by_range(data):
    start = datetime(2026, 10, 14, tzinfo=UTC)
    end = datetime(2026, 10, 15, tzinfo=UTC)
    (bar,) = data.bars(Instrument("ABC"), Timeframe.D1, start, end)
    assert bar.close == Decimal("11.75")


def test_unknown_symbol_and_intraday_raise(data):
    with pytest.raises(KeyError):
        data.quote(Instrument("ZZZ"))
    with pytest.raises(ValueError):
        data.bars(Instrument("ABC"), Timeframe.H1, datetime.now(UTC), datetime.now(UTC))


def test_validate(tmp_path):
    assert CsvConnector().validate({"directory": str(tmp_path)}, "paper").ok
    assert not CsvConnector().validate({"directory": str(tmp_path / "nope")}, "paper").ok
