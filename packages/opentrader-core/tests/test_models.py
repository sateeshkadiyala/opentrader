from decimal import Decimal

import pytest

from opentrader.core import AssetClass, Instrument, OrderIntent, OrderType, Side

AAPL = Instrument("AAPL")


def intent(**kw):
    base = dict(account_ref="paper:main", instrument=AAPL, side=Side.BUY, quantity=Decimal(10))
    return OrderIntent(**(base | kw))


def test_market_order_is_valid():
    assert intent().order_type is OrderType.MARKET


@pytest.mark.parametrize("qty", [Decimal(0), Decimal(-1)])
def test_quantity_must_be_positive(qty):
    with pytest.raises(ValueError, match="positive"):
        intent(quantity=qty)


def test_limit_order_needs_limit_price():
    with pytest.raises(ValueError, match="limit price"):
        intent(order_type=OrderType.LIMIT)
    assert intent(order_type=OrderType.LIMIT, limit_price=Decimal("190.5")).limit_price


def test_market_order_rejects_stray_prices():
    with pytest.raises(ValueError):
        intent(limit_price=Decimal(1))
    with pytest.raises(ValueError):
        intent(stop_price=Decimal(1))


def test_stop_limit_needs_both_prices():
    with pytest.raises(ValueError, match="stop price"):
        intent(order_type=OrderType.STOP_LIMIT, limit_price=Decimal(1))


def test_option_instrument_requires_details():
    with pytest.raises(ValueError):
        Instrument("AAPL250117C00200000", asset_class=AssetClass.OPTION)
    with pytest.raises(ValueError):
        Instrument("", asset_class=AssetClass.EQUITY)


def test_models_are_immutable():
    with pytest.raises(AttributeError):
        AAPL.symbol = "MSFT"  # type: ignore[misc]
