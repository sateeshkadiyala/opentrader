"""The built-in adapters against the shared contracts in `opentrader.testing`."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader.builtin import CsvMarketData, PaperBroker
from opentrader.builtin.csvdata import CsvConnector
from opentrader.builtin.paper import PaperConnector
from opentrader.core import Quote
from opentrader.testing import BrokerContract, ConnectorContract, MarketDataContract

NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)


class FixedPrices:
    def quote(self, instrument):
        p = Decimal("100")
        return Quote(instrument, p, p, p, NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


class TestPaperBroker(BrokerContract):
    def make_broker(self):
        return PaperBroker(FixedPrices(), clock=lambda: NOW)

    def resting_limit_price(self, broker, symbol):
        return Decimal("50")

    def bracket_prices(self, broker, symbol):
        return Decimal("50"), Decimal("150")


class TestPaperBrokerWithStateFile(TestPaperBroker):
    @pytest.fixture
    def broker(self, tmp_path):
        return PaperBroker(FixedPrices(), state_path=tmp_path / "paper.json", clock=lambda: NOW)


CSV = (
    "date,open,high,low,close,volume\n"
    "2026-10-13,230,233,229,231.5,1000\n"
    "2026-10-14,231.5,234,230.5,233.25,1200\n"
)


class TestCsvMarketData(MarketDataContract):
    unknown_symbol = "ZZZZ"

    @pytest.fixture
    def data(self, tmp_path):
        (tmp_path / "AAPL.csv").write_text(CSV)
        return CsvMarketData(tmp_path)

    def window(self):
        return datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 15, tzinfo=UTC)


class TestPaperConnector(ConnectorContract):
    def make_connector(self):
        return PaperConnector()


class TestCsvConnector(ConnectorContract):
    def make_connector(self):
        return CsvConnector()
