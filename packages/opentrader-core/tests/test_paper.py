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


# -- regressions from the phase 0 review --------------------------------------------------


def test_open_sell_orders_reserve_shares_so_they_cannot_oversell():
    b = broker(AAPL=100)
    b.submit(approved(Side.BUY, 10))
    first = b.submit(approved(Side.SELL, 10, order_type=OrderType.LIMIT, limit_price=D(104)))
    second = b.submit(approved(Side.SELL, 10, order_type=OrderType.LIMIT, limit_price=D(105)))
    assert first.status is OrderStatus.OPEN
    assert second.status is OrderStatus.REJECTED and "free" in second.broker_payload["reason"]
    b._data.prices["AAPL"] = D(106)
    assert [p.quantity for p in b.positions()] == []
    assert b.account().cash == D(10_000) - D(1000) + D(1040)


def test_open_buy_orders_reserve_buying_power():
    b = broker(cash="1000", AAPL=100)
    resting = b.submit(approved(Side.BUY, 6, order_type=OrderType.LIMIT, limit_price=D(90)))
    assert resting.status is OrderStatus.OPEN
    assert b.account().buying_power == D(460) and b.account().cash == D(1000)
    second = b.submit(approved(Side.BUY, 6, order_type=OrderType.LIMIT, limit_price=D(90)))
    assert second.status is OrderStatus.REJECTED
    market = b.submit(approved(Side.BUY, 5))  # $500 against $460 free
    assert market.status is OrderStatus.REJECTED
    b._data.prices["AAPL"] = D(90)
    assert b.positions()[0].quantity == D(6) and b.account().buying_power == D(460)


def test_restart_keeps_resting_orders_and_fills(tmp_path):
    path = tmp_path / "paper.json"
    b = PaperBroker(Prices(AAPL=100), state_path=path, clock=lambda: NOW)
    b.submit(approved(Side.BUY, 2))
    resting = b.submit(approved(Side.BUY, 3, order_type=OrderType.LIMIT, limit_price=D(95)))
    again = PaperBroker(Prices(AAPL=94), state_path=path, clock=lambda: NOW)
    assert len(again.fills) == 1 and again.fills[0].price == D(100)
    filled = {o.order_id: o for o in again.orders()}[resting.order_id]
    assert filled.status is OrderStatus.FILLED and filled.avg_fill_price == D(95)
    assert again.positions()[0].quantity == D(5)
    third = PaperBroker(Prices(AAPL=100), state_path=path, clock=lambda: NOW)
    assert len(third.fills) == 2 and len(third.orders()) == 2


def test_cancel_after_restart_and_unknown_order(tmp_path):
    path = tmp_path / "paper.json"
    b = PaperBroker(Prices(AAPL=100), state_path=path)
    resting = b.submit(approved(Side.BUY, 1, order_type=OrderType.LIMIT, limit_price=D(50)))
    again = PaperBroker(Prices(AAPL=100), state_path=path)
    assert again.cancel(resting.order_id).status is OrderStatus.CANCELED
    with pytest.raises(LookupError):
        again.cancel("nope")


def test_bad_or_missing_quotes_do_not_lock_the_account():
    class Flaky(Prices):
        broken = False

        def quote(self, instrument):
            if self.broken and instrument.symbol == "BAD":
                raise LookupError("no price")
            if self.broken and instrument.symbol == "NAN":
                n = D("NaN")
                return Quote(instrument, bid=n, ask=n, last=n, ts=NOW)
            return super().quote(instrument)

    data = Flaky(BAD=100, NAN=100)
    b = PaperBroker(data, clock=lambda: NOW)
    b.submit(approved(Side.BUY, 1, symbol="NAN"))
    b.submit(approved(Side.BUY, 1, symbol="BAD", order_type=OrderType.LIMIT, limit_price=D(50)))
    data.broken = True
    account = b.account()  # NAN is marked at cost; the BAD order keeps resting
    assert account.equity == account.cash + D(100)
    assert [o.status for o in b.orders()].count(OrderStatus.OPEN) == 1


def bracket(b, qty=10, stop="90", target="120"):
    return b.submit(
        approved(
            Side.BUY,
            qty,
            stop_loss=D(stop) if stop else None,
            take_profit=D(target) if target else None,
        )
    )


def legs(b, parent):
    return {o.intent.order_type: o for o in b.orders() if o.parent_id == parent.order_id}


def test_bracket_places_both_legs_once_the_buy_fills():
    b = broker()
    parent = bracket(b)
    assert parent.status is OrderStatus.FILLED
    sides = legs(b, parent)
    assert sides[OrderType.STOP].intent.stop_price == D(90)
    assert sides[OrderType.LIMIT].intent.limit_price == D(120)
    assert all(o.status is OrderStatus.OPEN and o.intent.side is Side.SELL for o in sides.values())
    # the two legs hold the 10 shares once, not twice
    assert b.submit(approved(Side.SELL, 1)).status is OrderStatus.REJECTED


@pytest.mark.parametrize(
    ("price", "fills", "canceled"), [(89, "stop", "limit"), (121, "limit", "stop")]
)
def test_one_leg_filling_cancels_the_other(price, fills, canceled):
    data = Prices(AAPL=100)
    b = PaperBroker(data, starting_cash=D(10000), clock=lambda: NOW)
    parent = bracket(b)
    data.prices["AAPL"] = D(price)
    sides = {o.intent.order_type.value: o for o in b.orders() if o.parent_id == parent.order_id}
    assert sides[fills].status is OrderStatus.FILLED
    assert sides[canceled].status is OrderStatus.CANCELED
    assert b.positions() == []
    expected = D(89) if fills == "stop" else D(120)  # a stop fills at the market
    assert b.account().cash == D(10000) - D(1000) + expected * 10


def test_bracket_legs_survive_a_restart(tmp_path):
    path = tmp_path / "paper.json"
    first = PaperBroker(Prices(AAPL=100), state_path=path, clock=lambda: NOW)
    parent = bracket(first, target=None)
    again = PaperBroker(Prices(AAPL=100), state_path=path, clock=lambda: NOW)
    (leg,) = [o for o in again.orders() if o.parent_id == parent.order_id]
    assert leg.intent.stop_price == D(90) and leg.intent.order_type is OrderType.STOP
    reloaded = next(o for o in again.orders() if o.order_id == parent.order_id)
    assert reloaded.intent.stop_loss == D(90) and reloaded.intent.take_profit is None


def test_a_sell_stop_protects_shares_already_held():
    data = Prices(AAPL=100)
    b = PaperBroker(data, clock=lambda: NOW)
    b.submit(approved(Side.BUY, 10))
    stop = b.submit(approved(Side.SELL, 10, order_type=OrderType.STOP, stop_price=D(95)))
    assert stop.status is OrderStatus.OPEN
    data.prices["AAPL"] = D(96)
    assert b.orders(OrderStatus.OPEN)
    data.prices["AAPL"] = D(94)
    (filled,) = [o for o in b.orders(OrderStatus.FILLED) if o.order_id == stop.order_id]
    assert filled.avg_fill_price == D(94) and b.positions() == []


def test_a_kept_broker_sees_trades_made_on_its_file(tmp_path):
    # The web UI keeps one broker for its pages while `opentrader run` (or a click, through
    # another broker) trades the same file.
    path = tmp_path / "paper.json"
    shown = PaperBroker(Prices(AAPL=100), starting_cash=D(1000), state_path=path)
    trader = PaperBroker(Prices(AAPL=100), starting_cash=D(1000), state_path=path)
    assert shown.positions() == []
    trader.submit(approved(Side.BUY, 2))
    [position] = shown.positions()
    assert position.quantity == D(2) and shown.account().cash == D(800)
    shown.submit(approved(Side.SELL, 1))  # trades on the fresh state, not the stale one
    assert trader.positions()[0].quantity == D(1) and trader.account().cash == D(900)


def test_a_trade_made_while_another_broker_waits_on_a_quote_is_not_lost(tmp_path):
    # The web UI's broker fills a resting order while the CLI's buys on the same file; the
    # quote the UI waits on is where the other trade lands.
    path = tmp_path / "paper.json"
    hook = []

    class Slow(Prices):
        def quote(self, instrument):
            if hook:
                hook.pop()()
            return super().quote(instrument)

    data = Slow(AAPL=100, MSFT=50)
    ui = PaperBroker(data, starting_cash=D(10000), state_path=path, clock=lambda: NOW)
    cli = PaperBroker(data, starting_cash=D(10000), state_path=path, clock=lambda: NOW)
    ui.submit(approved(Side.BUY, 1, order_type=OrderType.LIMIT, limit_price=D(90)))
    data.prices["AAPL"] = D(89)
    hook.append(lambda: cli.submit(approved(Side.BUY, 10, "MSFT")))
    ui.account()
    fresh = PaperBroker(data, state_path=path, clock=lambda: NOW)
    assert {p.instrument.symbol: p.quantity for p in fresh.positions()} == {
        "AAPL": D(1),
        "MSFT": D(10),
    }
    assert fresh.account().cash == D(10000) - D(90) - D(500)
    assert not list(tmp_path.glob("*.tmp"))


def test_open_orders_on_an_expired_option_expire_and_free_their_cash():
    call = "AAPL261120C00190000"
    now = [datetime(2026, 11, 19, 16, 0, tzinfo=UTC)]

    class Data(Prices):
        def quote(self, instrument):
            if instrument.option is not None and now[0].date() > instrument.option.expiry.date():
                raise LookupError("contract expired")
            return super().quote(instrument)

    from opentrader.core import resolve_instrument

    b = PaperBroker(Data(AAPL=200, **{call: 5}), starting_cash=D(10000), clock=lambda: now[0])
    intent = OrderIntent(
        "paper:main", resolve_instrument(call), Side.BUY, D(2), OrderType.LIMIT, limit_price=D(4)
    )
    order = b.submit(issue(intent, Approval("user:test", now[0], ())))
    assert order.status is OrderStatus.OPEN and b.account().buying_power == D(9200)
    now[0] = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)
    assert [o.status for o in b.orders()] == [OrderStatus.EXPIRED]
    assert b.account().buying_power == D(10000)
