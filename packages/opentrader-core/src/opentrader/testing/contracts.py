"""Contract tests every adapter must pass, packaged so plugin authors can run them too.

Subclass a contract in your plugin's tests and fill in the hooks:

    from opentrader.testing import BrokerContract

    class TestMyBroker(BrokerContract):
        def make_broker(self):
            return MyBroker(...)            # a paper or sandbox account, never live money

        def resting_limit_price(self, broker, symbol):
            return Decimal("1.00")          # a buy limit far below the market, so it rests

pytest then runs every `test_` method of the contract against your adapter. To build the
adapter from other fixtures (such as `tmp_path`), override the `broker` or `data` fixture
instead of `make_broker` or `make_market_data`. The contracts
describe behaviour the rest of opentrader relies on (the order gate, the journal, the
generated tools), not any one vendor's quirks. They need pytest installed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from ..core.approval import Approval, ApprovedOrder, issue, new_client_id
from ..core.models import (
    Bar,
    Instrument,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Quote,
    Side,
    Timeframe,
    TimeInForce,
)
from ..core.ports import BrokerPort, FindsOrders, MarketDataPort


def contract_approval(intent: OrderIntent) -> ApprovedOrder:
    """An approved order for contract tests only. Real orders are issued by the order gate."""
    approval = Approval("test:contract", datetime.now(UTC), ("contract-test",))
    return issue(intent, approval)


class BrokerContract:
    """Behaviour every `BrokerPort` adapter must have. Point it at paper or sandbox accounts."""

    symbol = "AAPL"
    quantity = Decimal("1")

    # -- hooks -----------------------------------------------------------------------
    def make_broker(self) -> BrokerPort:
        raise NotImplementedError

    def resting_limit_price(self, broker: BrokerPort, symbol: str) -> Decimal:
        """A buy limit price low enough that the order stays open."""
        raise NotImplementedError

    def bracket_prices(self, broker: BrokerPort, symbol: str) -> tuple[Decimal, Decimal]:
        """A stop-loss and a take-profit far from the market, so neither leg fills. Leave it
        unimplemented if the broker has no bracket orders, and the bracket test is skipped."""
        raise NotImplementedError

    def settle(self, broker: BrokerPort, order: Order) -> Order:
        """Wait for a just-submitted order to reach a steady state. Override for async brokers."""
        return order

    # -- helpers ---------------------------------------------------------------------
    @pytest.fixture
    def broker(self) -> BrokerPort:
        return self.make_broker()

    def intent(self, broker: BrokerPort, **kw: Any) -> OrderIntent:
        defaults: dict[str, Any] = dict(
            account_ref=broker.account().account_ref,
            instrument=Instrument(self.symbol),
            side=Side.BUY,
            quantity=self.quantity,
        )
        defaults.update(kw)
        return OrderIntent(**defaults)

    def resting_order(self, broker: BrokerPort) -> Order:
        price = self.resting_limit_price(broker, self.symbol)
        intent = self.intent(broker, order_type=OrderType.LIMIT, limit_price=price)
        return self.settle(broker, broker.submit(contract_approval(intent)))

    # -- the contract ----------------------------------------------------------------
    def test_implements_the_port(self, broker):
        assert isinstance(broker, BrokerPort)
        assert broker.mode in ("paper", "live")

    def test_account_is_consistent(self, broker):
        account = broker.account()
        assert account.account_ref and account.currency
        assert account.equity >= 0 and account.buying_power >= 0 and account.cash >= 0

    def test_positions_belong_to_the_account(self, broker):
        ref = broker.account().account_ref
        assert all(p.account_ref == ref for p in broker.positions())

    def test_refuses_an_unapproved_order(self, broker):
        before = len(broker.orders())
        with pytest.raises(TypeError):
            broker.submit(self.intent(broker))  # type: ignore[arg-type]
        assert len(broker.orders()) == before

    def test_market_buy_is_accepted_and_tracked(self, broker):
        intent = self.intent(broker)
        order = self.settle(broker, broker.submit(contract_approval(intent)))
        assert order.order_id
        assert order.intent.instrument == intent.instrument and order.intent.side is Side.BUY
        assert order.status is not OrderStatus.REJECTED, order.broker_payload
        assert order.order_id in {o.order_id for o in broker.orders()}

    def test_filled_buy_shows_in_positions(self, broker):
        order = self.settle(broker, broker.submit(contract_approval(self.intent(broker))))
        if order.status is not OrderStatus.FILLED:
            pytest.skip("the market order did not fill (market closed?)")
        assert order.filled_quantity == self.quantity and order.avg_fill_price
        held = {p.instrument.symbol: p.quantity for p in broker.positions()}
        assert held.get(self.symbol, Decimal(0)) >= self.quantity

    def test_resting_limit_order_is_open_and_filterable(self, broker):
        order = self.resting_order(broker)
        assert order.status is OrderStatus.OPEN
        open_ids = {o.order_id for o in broker.orders(OrderStatus.OPEN)}
        assert order.order_id in open_ids
        assert order.order_id not in {o.order_id for o in broker.orders(OrderStatus.FILLED)}

    def test_finds_an_order_by_its_client_id(self, broker):
        """For a broker with `find` (see `FindsOrders`): an order whose answer was lost can
        be found again, and a client id it never got finds nothing."""
        if not isinstance(broker, FindsOrders):
            pytest.skip("this broker can't look orders up by client id")
        sent = contract_approval(self.intent(broker))
        order = self.settle(broker, broker.submit(sent))
        found = broker.find(sent.client_id)
        assert found is not None and found.order_id == order.order_id
        assert broker.find(new_client_id()) is None

    def test_cancel_closes_an_open_order(self, broker):
        order = self.resting_order(broker)
        canceled = self.settle(broker, broker.cancel(order.order_id))
        assert canceled.order_id == order.order_id
        assert canceled.status is OrderStatus.CANCELED
        assert order.order_id not in {o.order_id for o in broker.orders(OrderStatus.OPEN)}

    def test_bracket_buy_places_its_legs_once_filled(self, broker):
        try:
            stop, target = self.bracket_prices(broker, self.symbol)
        except NotImplementedError:
            pytest.skip("this broker has no bracket orders")
        intent = self.intent(
            broker, stop_loss=stop, take_profit=target, time_in_force=TimeInForce.GTC
        )
        order = self.settle(broker, broker.submit(contract_approval(intent)))
        assert order.status is not OrderStatus.REJECTED, order.broker_payload
        if order.status is not OrderStatus.FILLED:
            pytest.skip("the market order did not fill (market closed?)")
        legs = [o for o in broker.orders() if o.parent_id == order.order_id]
        found = {(o.intent.order_type, o.intent.stop_price or o.intent.limit_price) for o in legs}
        assert found == {(OrderType.STOP, stop), (OrderType.LIMIT, target)}
        for leg in legs:
            assert leg.intent.side is Side.SELL and leg.intent.quantity == order.filled_quantity
            assert leg.status is OrderStatus.OPEN

    def test_cancel_of_an_unknown_order_raises_lookup_error(self, broker):
        with pytest.raises(LookupError):
            broker.cancel("no-such-order")


class MarketDataContract:
    """Behaviour every `MarketDataPort` adapter must have."""

    symbol = "AAPL"
    timeframe = Timeframe.D1
    lookback = timedelta(days=30)
    unknown_symbol: str | None = None  # set to a symbol the feed cannot price, to test errors

    def make_market_data(self) -> MarketDataPort:
        raise NotImplementedError

    def window(self) -> tuple[datetime, datetime]:
        """The bar window to request; override to match fixture data."""
        end = datetime.now(UTC)
        return end - self.lookback, end

    @pytest.fixture
    def data(self) -> MarketDataPort:
        return self.make_market_data()

    def test_implements_the_port(self, data):
        assert isinstance(data, MarketDataPort)

    def test_quote_has_a_price(self, data):
        quote = data.quote(Instrument(self.symbol))
        assert isinstance(quote, Quote) and quote.instrument.symbol == self.symbol
        prices = [p for p in (quote.bid, quote.ask, quote.last) if p is not None]
        assert prices and all(isinstance(p, Decimal) and p > 0 for p in prices)
        assert quote.ts.tzinfo is not None

    def test_bars_are_sane_and_in_order(self, data):
        start, end = self.window()
        bars = data.bars(Instrument(self.symbol), self.timeframe, start, end)
        assert bars, "expected at least one bar in the window"
        assert all(isinstance(b, Bar) and b.timeframe is self.timeframe for b in bars)
        assert all(b.ts.tzinfo is not None for b in bars)
        assert [b.ts for b in bars] == sorted(b.ts for b in bars)
        for b in bars:
            assert b.low <= min(b.open, b.close) and b.high >= max(b.open, b.close)
            assert b.volume >= 0

    def test_unknown_symbol_raises_lookup_error(self, data):
        if self.unknown_symbol is None:
            pytest.skip("no unknown symbol configured for this feed")
        with pytest.raises(LookupError):
            data.quote(Instrument(self.unknown_symbol))
