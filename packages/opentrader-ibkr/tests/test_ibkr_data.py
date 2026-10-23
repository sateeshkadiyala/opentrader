from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from ib_async import BarData
from opentrader_ibkr import IbkrAdapter, IbkrConnector, IbkrError
from opentrader_ibkr.fake import PACING, FakeIB

from opentrader.core import (
    Instrument,
    MarketDataPort,
    OptionsDataPort,
    OrderIntent,
    Quote,
    Side,
    Timeframe,
    resolve_instrument,
)
from opentrader.testing import MarketDataContract

D = Decimal
NOW = datetime(2026, 10, 21, 15, 0, tzinfo=UTC)  # a Wednesday, 11:00 in New York
CALL = "AAPL261120C00190000"
PUT = "AAPL261120P00190000"
OPTIONS = {
    CALL: 4.2,
    PUT: 3.1,
    "AAPL261120C00200000": 1.5,
    "AAPL261120P00200000": 9.8,
    "AAPL261218C00190000": 7.0,
}


def daily(*days):
    return [
        BarData(date=d, open=100.0, high=102.0, low=99.0, close=101.0, volume=5000.0) for d in days
    ]


def adapter(fake=None, **kw):
    fake = fake or FakeIB(AAPL=100)
    fake.now = NOW
    return IbkrAdapter(ib_factory=lambda: fake, submit_wait=0.2, clock=lambda: NOW, **kw), fake


class TestIbkrMarketDataContract(MarketDataContract):
    unknown_symbol = "ZZZZ"

    def make_market_data(self):
        a, fake = adapter()
        fake.history["AAPL"] = daily(date(2026, 10, 19), date(2026, 10, 20))
        return a

    def window(self):
        return NOW - timedelta(days=30), NOW


def test_one_adapter_serves_quotes_bars_and_chains():
    a, _ = adapter()
    assert isinstance(a, MarketDataPort) and isinstance(a, OptionsDataPort)


def test_live_quotes_are_stamped_when_they_arrived():
    a, fake = adapter()
    q = a.quote(Instrument("AAPL"))
    assert (q.bid, q.ask, q.last) == (D("99.95"), D("100.05"), D("100"))
    assert q.ts == NOW and a.delayed is False
    assert fake.data_type == 4  # live where subscribed, delayed where not


def test_delayed_quotes_are_stamped_fifteen_minutes_old():
    fake = FakeIB(AAPL=100)
    fake.live_data = False
    a, _ = adapter(fake)
    q = a.quote(Instrument("AAPL"))
    assert q.last == D("100") and q.ts == NOW - timedelta(minutes=15)
    assert a.delayed is True
    fake.live_data = True  # a subscription comes on: the next quote is live again
    assert a.quote(Instrument("AAPL")).ts == NOW and a.delayed is False


def test_the_quote_age_check_refuses_a_delayed_quote_while_the_market_is_open():
    from opentrader.governance import OrderGate
    from opentrader.journal import Journal

    fake = FakeIB(AAPL=100)
    fake.live_data = False
    a, _ = adapter(fake)
    later = NOW + timedelta(seconds=10)  # the order is checked a moment after the quote
    gate = OrderGate(
        a, a, Journal(clock=lambda: later), approver=lambda t: True, clock=lambda: later
    )
    intent = OrderIntent("ibkr:paper", Instrument("AAPL"), Side.BUY, D(1), rationale="t")
    result = gate.propose(intent)
    assert result.outcome == "blocked" and "the quote is 15 minutes old" in result.message
    fake.live_data = True
    assert gate.propose(intent).outcome == "submitted"


def test_no_subscription_and_no_delayed_data_is_a_plain_error():
    fake = FakeIB(AAPL=100)
    fake.live_data, fake.delayed_data = False, False
    a, _ = adapter(fake)
    with pytest.raises(IbkrError, match="no market data subscription for AAPL") as err:
        a.quote(Instrument("AAPL"))
    assert "Client Portal" in str(err.value) and "4002" not in str(err.value)


def test_a_session_elsewhere_taking_the_data_is_explained():
    a, fake = adapter()
    fake.data_errors["AAPL"] = (10197, "No market data during competing live session")
    with pytest.raises(IbkrError, match="another session logged in with the same username"):
        a.quote(Instrument("AAPL"))


def test_unknown_symbols_and_crypto():
    a, _ = adapter()
    with pytest.raises(LookupError, match="ZZZZ"):
        a.quote(Instrument("ZZZZ"))
    with pytest.raises(ValueError, match="crypto"):
        a.quote(resolve_instrument("BTC/USD"))


def test_daily_bars_are_dated_in_new_york_and_ask_ibkr_for_the_window():
    a, fake = adapter()
    fake.history["AAPL"] = daily(date(2026, 9, 1), date(2026, 10, 19), date(2026, 10, 20))
    bars = a.bars(Instrument("AAPL"), Timeframe.D1, NOW - timedelta(days=10), NOW)
    assert [b.ts.date() for b in bars] == [date(2026, 10, 19), date(2026, 10, 20)]
    assert bars[0].ts.utcoffset() == timedelta(hours=-4)  # midnight in New York (EDT)
    assert (bars[0].open, bars[0].close, bars[0].volume) == (D(100), D(101), D(5000))
    (req,) = fake.history_requests
    assert req == {
        "symbol": "AAPL",
        "end": "",  # the window ends now
        "duration": "10 D",
        "bar_size": "1 day",
        "what": "TRADES",
        "rth": True,
    }


def test_intraday_bars_keep_their_times_and_an_earlier_end_is_sent():
    a, fake = adapter()
    t0 = datetime(2026, 10, 20, 14, 0, tzinfo=UTC)
    fake.history["AAPL"] = [
        BarData(date=t0 + timedelta(minutes=5 * i), open=1, high=2, low=0.5, close=1.5, volume=-1)
        for i in range(3)
    ]
    end = datetime(2026, 10, 20, 20, 0, tzinfo=UTC)
    bars = a.bars(Instrument("AAPL"), Timeframe.M5, end - timedelta(hours=8), end)
    assert [b.ts for b in bars] == [t0, t0 + timedelta(minutes=5), t0 + timedelta(minutes=10)]
    assert all(b.volume == 0 for b in bars)  # IBKR's -1 is "no volume"
    (req,) = fake.history_requests
    assert (req["end"], req["duration"], req["bar_size"]) == (end, "28800 S", "5 mins")


def test_bar_errors_are_plain():
    a, fake = adapter()
    fake.data_errors["history"] = PACING
    with pytest.raises(IbkrError, match="pacing market data requests"):
        a.bars(Instrument("AAPL"), Timeframe.D1, NOW - timedelta(days=5), NOW)
    del fake.data_errors["history"]
    fake.live_data = False  # IBKR has no delayed history
    with pytest.raises(IbkrError, match="no market data subscription for AAPL"):
        a.bars(Instrument("AAPL"), Timeframe.D1, NOW - timedelta(days=5), NOW)


def test_option_expirations_and_a_chain_with_greeks():
    a, fake = adapter(FakeIB(AAPL=192, **OPTIONS))
    fake.greeks[CALL] = (0.31, 0.55)
    assert a.option_expirations("aapl") == [date(2026, 11, 20), date(2026, 12, 18)]
    chain = a.option_chain("AAPL", date(2026, 11, 20))
    assert [q.instrument.symbol for q in chain] == sorted(s for s in OPTIONS if "261120" in s)
    call = next(q for q in chain if q.instrument.symbol == CALL)
    assert (call.bid, call.ask, call.last, call.volume) == (D("4.15"), D("4.25"), D("4.2"), 1200)
    assert (call.implied_volatility, call.delta, call.ts) == (D("0.31"), D("0.55"), NOW)
    assert call.instrument.option.strike == D(190)
    assert a.option_chain("AAPL", date(2027, 1, 15)) == []
    with pytest.raises(LookupError):
        a.option_expirations("ZZZZ")


def test_a_chain_quotes_only_the_strikes_nearest_the_price(monkeypatch):
    import opentrader_ibkr

    monkeypatch.setattr(opentrader_ibkr, "CHAIN_STRIKES", 1)
    a, _ = adapter(FakeIB(AAPL=199, **OPTIONS))
    chain = a.option_chain("AAPL", date(2026, 11, 20))
    assert {q.instrument.option.strike for q in chain} == {D(200)}


def test_delayed_option_quotes_are_marked_too():
    fake = FakeIB(AAPL=192, **OPTIONS)
    fake.live_data = False
    a, _ = adapter(fake)
    chain = a.option_chain("AAPL", date(2026, 11, 20))
    assert chain and all(q.ts == NOW - timedelta(minutes=15) for q in chain)
    q = a.quote(resolve_instrument(CALL))
    assert q.last == D("4.2") and q.ts == NOW - timedelta(minutes=15) and a.delayed
    fake.delayed_data = False
    with pytest.raises(IbkrError, match="no market data subscription for AAPL"):
        a.option_chain("AAPL", date(2026, 11, 20))


# --- wiring ----------------------------------------------------------------------------


@pytest.fixture
def patched(monkeypatch, tmp_path):
    """The CLI's IBKR connector, on a fake gateway."""
    import opentrader_ibkr

    fake = FakeIB(AAPL=100)
    original = opentrader_ibkr.IbkrConnector.__init__
    monkeypatch.setattr(
        opentrader_ibkr.IbkrConnector,
        "__init__",
        lambda self, ib_factory=None: original(self, lambda: fake),
    )
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path / "home"))
    return fake


def test_the_ibkr_broker_serves_its_own_data_unless_another_feed_is_named(patched):
    from opentrader import cli

    assert IbkrConnector.descriptor.ports >= {
        cli.Port.BROKER,
        cli.Port.MARKET_DATA,
    }
    data, broker = cli.open_connectors(None, None, None, "ibkr:paper")
    assert isinstance(broker, IbkrAdapter) and data is broker
    data, broker = cli.open_connectors("yfinance", None, None, "ibkr:paper")
    assert type(data).__name__ == "YFinanceMarketData" and isinstance(broker, IbkrAdapter)
    data, broker = cli.open_connectors("ibkr:paper", None, None, "paper:main")
    assert isinstance(data, IbkrAdapter) and broker is not data
    assert isinstance(data.quote(Instrument("AAPL")), Quote)


def test_doctor_says_when_ibkr_quotes_are_delayed(patched, capsys):
    from opentrader import cli

    patched.live_data = False
    argv = ["doctor", "--broker", "ibkr:paper", "--symbol", "AAPL", "--skip-model"]
    cli.main(argv)
    out = capsys.readouterr().out
    assert "quote AAPL 100" in out and "(delayed: no live market data subscription)" in out
