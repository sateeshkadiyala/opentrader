from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader.builtin import PaperBroker, PaperConnector
from opentrader.connectors import ConnectorRegistry
from opentrader.core import (
    Approval,
    BrokerPort,
    Instrument,
    OrderIntent,
    OrderStatus,
    OrderType,
    Quote,
    Side,
)
from opentrader.core.approval import issue

D = Decimal
NOW = datetime(2026, 10, 15, 14, 30, tzinfo=UTC)


class Prices:
    def __init__(self, **prices):
        self.prices = {k: (D(str(v)) if v is not None else None) for k, v in prices.items()}

    def quote(self, instrument):
        p = self.prices.get(instrument.symbol)
        return Quote(instrument, bid=p, ask=p, last=p, ts=NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


def approved(side, qty, symbol="AAPL", **kw):
    intent = OrderIntent("paper:main", Instrument(symbol), side, D(qty), **kw)
    return issue(intent, Approval("user:test", NOW, ()))


def broker(cash="10000", **prices):
    return PaperBroker(
        Prices(**(prices or {"AAPL": 100})), starting_cash=D(cash), clock=lambda: NOW
    )


def test_implements_broker_port():
    assert isinstance(broker(), BrokerPort)


def test_market_buy_fills_and_updates_cash_and_position():
    b = broker()
    order = b.submit(approved(Side.BUY, 10))
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D(100)
    assert b.account().cash == D(9000) and b.account().equity == D(10000)
    (pos,) = b.positions()
    assert (pos.instrument.symbol, pos.quantity, pos.avg_price) == ("AAPL", D(10), D(100))


def test_average_price_and_full_exit():
    data = Prices(AAPL=100)
    b = PaperBroker(data, starting_cash=D(10000))
    b.submit(approved(Side.BUY, 10))
    data.prices["AAPL"] = D(110)
    b.submit(approved(Side.BUY, 10))
    assert b.positions()[0].avg_price == D(105)
    b.submit(approved(Side.SELL, 20))
    assert b.positions() == [] and b.account().cash == D(10000) - D(2100) + D(2200)


def test_rejects_short_sale_and_insufficient_cash():
    b = broker(cash="500")
    assert b.submit(approved(Side.SELL, 1)).status is OrderStatus.REJECTED
    rejected = b.submit(approved(Side.BUY, 10))
    assert rejected.status is OrderStatus.REJECTED
    assert "insufficient cash" in rejected.broker_payload["reason"]


def test_rejects_unsimulated_order_types():
    order = broker().submit(approved(Side.BUY, 1, order_type=OrderType.STOP, stop_price=D(105)))
    assert order.status is OrderStatus.REJECTED


def test_limit_order_rests_then_fills_when_marketable():
    data = Prices(AAPL=100)
    b = PaperBroker(data)
    order = b.submit(approved(Side.BUY, 5, order_type=OrderType.LIMIT, limit_price=D(95)))
    assert order.status is OrderStatus.OPEN
    data.prices["AAPL"] = D(94)
    (filled,) = b.orders(OrderStatus.FILLED)
    assert filled.avg_fill_price == D(95) and b.positions()[0].quantity == D(5)


def test_cancel_open_order():
    b = broker()
    order = b.submit(approved(Side.BUY, 5, order_type=OrderType.LIMIT, limit_price=D(50)))
    assert b.cancel(order.order_id).status is OrderStatus.CANCELED


def test_submit_requires_approved_order():
    with pytest.raises(TypeError):
        broker().submit(OrderIntent("paper:main", Instrument("AAPL"), Side.BUY, D(1)))


def test_state_survives_restart(tmp_path):
    path = tmp_path / "paper.json"
    b = PaperBroker(Prices(AAPL=100), starting_cash=D(1000), state_path=path)
    b.submit(approved(Side.BUY, 3))
    again = PaperBroker(Prices(AAPL=100), starting_cash=D(1000), state_path=path)
    assert again.account().cash == D(700) and again.positions()[0].quantity == D(3)


def test_connector_needs_market_data():
    reg = ConnectorRegistry()
    reg.register(PaperConnector())
    with pytest.raises(ValueError, match="market_data"):
        reg.open("paper", {}, "paper")
    assert isinstance(reg.open("paper", {}, "paper", market_data=Prices(AAPL=1)), PaperBroker)
