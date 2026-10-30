import threading
from decimal import Decimal

import pytest
from ib_async import Order as IbOrder
from ib_async import Stock
from opentrader_ibkr import IbkrAdapter, IbkrConnector, IbkrError, contract_for, instrument_of
from opentrader_ibkr.fake import FakeIB

from opentrader.connectors import ConnectorRegistry
from opentrader.core import (
    AssetClass,
    Instrument,
    OrderIntent,
    OrderStatus,
    OrderType,
    Side,
    TimeInForce,
    resolve_instrument,
)
from opentrader.testing import BrokerContract, contract_approval

D = Decimal
CALL = "AAPL261120C00190000"


def adapter(fake=None, **kw):
    fake = fake or FakeIB(AAPL=100)
    return IbkrAdapter(ib_factory=lambda: fake, submit_wait=0.2, **kw), fake


def submit(a, intent):
    return a.submit(contract_approval(intent))


def buy(qty=1, symbol="AAPL", **kw):
    return OrderIntent("ibkr:paper", resolve_instrument(symbol), Side.BUY, D(qty), **kw)


class TestIbkrBrokerContract(BrokerContract):
    def make_broker(self):
        return adapter()[0]

    def resting_limit_price(self, broker, symbol):
        return D("50")

    def bracket_prices(self, broker, symbol):
        return D("50"), D("150")


def test_refuses_live_accounts_and_unknown_account_ids():
    with pytest.raises(IbkrError, match="use ibkr:live for those"):
        adapter(FakeIB(accounts=("DU1", "U7654321")))
    with pytest.raises(IbkrError, match="isn't one this login manages"):
        adapter(account="DU9")
    a, _ = adapter(FakeIB(accounts=("DU1", "DU2")), account="DU2")
    assert a.account_id == "DU2"


def test_says_what_to_check_when_tws_is_not_running():
    fake = FakeIB()
    fake.refuse = True
    with pytest.raises(IbkrError, match="TWS or IB Gateway at 127.0.0.1:4002"):
        adapter(fake)


def test_account_reads_usd_values():
    a, fake = adapter()
    submit(a, buy(10))
    account = a.account()
    assert account.account_ref == "ibkr:paper" and account.currency == "USD"
    assert account.cash == D(99000) and account.equity == D(100000)
    assert account.buying_power == D(99000)


def test_reconnects_after_tws_restarts():
    a, fake = adapter()
    fake.disconnect()
    assert a.account().equity == D(100000)
    assert fake.connects == 2


def test_unknown_symbols_are_rejected_orders():
    a, _ = adapter()
    order = submit(a, buy(1, "ZZZZ"))
    assert order.status is OrderStatus.REJECTED and "ZZZZ" in order.broker_payload["reason"]


def test_rejections_carry_ibkrs_reason():
    a, _ = adapter()
    order = submit(a, buy(5000))
    assert order.status is OrderStatus.REJECTED
    assert "insufficient funds" in order.broker_payload["reason"]


def test_order_fields_reach_ibkr():
    a, fake = adapter()
    intent = buy(
        3, order_type=OrderType.LIMIT, limit_price=D("100.5"), time_in_force=TimeInForce.GTC
    )
    order = submit(a, intent)
    (trade,) = fake.trades()
    o = trade.order
    assert (o.action, o.totalQuantity, o.orderType, o.lmtPrice, o.tif) == (
        "BUY",
        3.0,
        "LMT",
        100.5,
        "GTC",
    )
    assert o.account == "DU1234567" and o.orderRef == order.order_id
    assert order.order_id.startswith("ot-") and order.status is OrderStatus.FILLED


def test_bracket_legs_are_attached_and_named_after_the_buy():
    a, fake = adapter()
    order = submit(a, buy(2, stop_loss=D(90), take_profit=D(120), time_in_force=TimeInForce.GTC))
    legs = {o.order_id: o for o in a.orders() if o.parent_id == order.order_id}
    assert set(legs) == {f"{order.order_id}/stop", f"{order.order_id}/target"}
    fake.prices["AAPL"] = D(89)
    after = {o.order_id: o.status for o in a.orders()}
    assert after[f"{order.order_id}/stop"] is OrderStatus.FILLED
    assert after[f"{order.order_id}/target"] is OrderStatus.CANCELED
    assert a.positions() == []


def test_options_use_ibkr_local_symbols_and_per_share_cost():
    assert contract_for(resolve_instrument(CALL)).localSymbol == "AAPL  261120C00190000"
    assert (
        contract_for(resolve_instrument("F261120P00012000")).localSymbol == "F     261120P00012000"
    )
    a, fake = adapter(FakeIB(AAPL=190, **{CALL: 2.5}))
    intent = buy(
        2, CALL, order_type=OrderType.LIMIT, limit_price=D("2.60"), time_in_force=TimeInForce.GTC
    )
    order = submit(a, intent)
    assert order.status is OrderStatus.FILLED
    assert fake.trades()[-1].order.tif == "DAY"  # options go out as day orders
    (pos,) = a.positions()
    assert pos.instrument.option is not None and pos.instrument.symbol == CALL
    assert pos.avg_price == D("2.6") and pos.market_value == D(500)
    with pytest.raises(ValueError, match="option"):
        submit(a, buy(1, CALL, order_type=OrderType.LIMIT, limit_price=D(3), stop_loss=D(1)))


def test_crypto_is_not_traded_here():
    a, _ = adapter()
    with pytest.raises(ValueError, match="crypto"):
        submit(a, buy(1, "BTC/USD"))


def test_orders_placed_in_tws_are_listed_by_permanent_id():
    a, fake = adapter()

    def place_in_tws():
        fake.placeOrder(
            Stock("AAPL", "SMART", "USD"),
            IbOrder(action="SELL", totalQuantity=1, orderType="STP", auxPrice=80, tif="GTC"),
        )

    fake.positions["AAPL"] = (D(5), D(90))
    fake.contracts["AAPL"] = Stock("AAPL", "SMART", "USD")
    a._loop.run(place_in_tws)
    (order,) = a.orders()
    assert order.order_id.isdigit() and order.intent.order_type is OrderType.STOP
    assert order.intent.stop_price == D(80) and order.intent.source == "broker"
    assert a.cancel(order.order_id).status is OrderStatus.CANCELED


def test_unsupported_contracts_are_skipped():
    from ib_async import Future

    with pytest.raises(ValueError):
        instrument_of(Future("ES", "202612", "CME"))
    assert instrument_of(Stock("MSFT", "SMART", "USD")) == Instrument("MSFT", AssetClass.EQUITY)


def test_calls_from_many_threads_share_one_connection():
    a, fake = adapter()
    errors = []

    def work():
        try:
            for _ in range(5):
                a.account()
                a.orders()
        except Exception as exc:  # pragma: no cover - shown on failure
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and fake.connects == 1


def test_connector_registers_and_opens_without_keys(memory_keychain):
    fake = FakeIB()
    registry = ConnectorRegistry()
    registry.register(IbkrConnector(ib_factory=lambda: fake))
    connector = registry.get("ibkr")
    assert connector.descriptor.ports and AssetClass.OPTION in connector.descriptor.asset_classes
    assert all(not f.required for f in connector.descriptor.auth_fields)
    adapter_ = connector.open({"port": "7497", "client_id": "3"}, "paper", account="paper")
    assert adapter_.account_ref == "ibkr:paper" and fake.client_id == 3
    with pytest.raises(ValueError, match="unknown IBKR mode"):
        connector.open({}, "margin")
    with pytest.raises(ValueError, match="whole numbers"):
        connector.open({"port": "abc"}, "paper")
    ok = IbkrConnector(ib_factory=lambda: FakeIB()).validate({}, "paper")
    assert ok.ok and ok.identity == "IBKR paper account DU1234567"
    refused = FakeIB()
    refused.refuse = True
    bad = IbkrConnector(ib_factory=lambda: refused).validate({}, "paper")
    assert not bad.ok and "IB Gateway" in bad.error


def test_entry_point_is_installed():
    registry = ConnectorRegistry()
    registry.discover()
    assert "ibkr" in {d.id for d in registry.descriptors()}


def test_a_taken_client_id_moves_to_the_next_one():
    fake = FakeIB()
    fake.taken = {17, 18}
    a, _ = adapter(fake)
    assert fake.client_id == 19
    fake.disconnect()
    a.account()
    assert fake.client_id == 19  # reconnects with the id that worked
    full = FakeIB()
    full.taken = set(range(17, 30))
    with pytest.raises(IbkrError, match="could not reach"):
        adapter(full)


def test_the_connector_shares_one_connection_per_account():
    fakes = []

    def make():
        fakes.append(FakeIB())
        return fakes[-1]

    connector = IbkrConnector(ib_factory=make)
    first = connector.open({}, "paper", account="paper")
    assert connector.open({}, "paper", account="paper") is first
    assert connector.open({"client_id": "40"}, "paper", account="paper") is not first
    assert len(fakes) == 2


def test_chat_trades_on_ibkr_paper_end_to_end(monkeypatch, capsys, tmp_path):
    import opentrader_ibkr

    from opentrader import cli
    from opentrader.journal import Journal
    from opentrader.models import AssistantTurn, ToolCall

    fake = FakeIB(AAPL=100)  # quotes come from IBKR too, stamped as they arrive
    original = opentrader_ibkr.IbkrConnector.__init__
    monkeypatch.setattr(
        opentrader_ibkr.IbkrConnector,
        "__init__",
        lambda self, ib_factory=None: original(self, lambda: fake),
    )
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path / "home"))
    args = {"symbol": "AAPL", "side": "buy", "quantity": 3}
    turns = [AssistantTurn(None, (ToolCall("c1", "propose_order", args, ""),)), AssistantTurn("ok")]

    class Gateway:
        def complete(self, **kwargs):
            return turns.pop(0)

    monkeypatch.setattr(cli.desk, "AisuiteGateway", Gateway)
    inputs = iter(["buy 3 apple", "y", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    journal = tmp_path / "journal.db"
    argv = ["chat", "--model", "m", "--broker", "ibkr:paper", "--journal", str(journal)]
    assert cli.main(argv) == 0
    assert "paper account ibkr:paper" in capsys.readouterr().out
    assert fake.positions["AAPL"][0] == D(3)
    (order,) = Journal(journal).events(kind="order")
    assert order.account_ref == "ibkr:paper" and order.payload["order"]["status"] == "filled"


# --- live accounts ---------------------------------------------------------------------


def test_live_opens_only_a_live_login_on_the_live_port():
    fake = FakeIB(accounts=("U7654321",))
    a = IbkrConnector(ib_factory=lambda: fake).open({}, "live", account="live")
    assert (a.mode, a.account_ref, fake.port) == ("live", "ibkr:live", 4001)
    assert a.account().account_number == "U7654321"
    for accounts in (("DU1",), ("DU1", "U7654321")):
        with pytest.raises(IbkrError, match="use ibkr:paper for those"):
            adapter(FakeIB(accounts=accounts), mode="live")
    paper, fake = adapter()
    assert paper.mode == "paper" and paper.account().account_number == "DU1234567"
    ok = IbkrConnector(ib_factory=lambda: FakeIB(accounts=("U1",))).validate({}, "live")
    assert ok.ok and ok.identity == "IBKR live account U1"


def test_live_orders_wait_for_live_enable():
    from datetime import UTC, datetime

    from opentrader.core import Quote
    from opentrader.governance import LiveAccounts, OrderGate
    from opentrader.journal import Journal

    now = datetime.now(UTC)

    class Prices:
        def quote(self, instrument):
            return Quote(instrument, D(100), D(100), D(100), now)

        def bars(self, *args):
            return []

    fake = FakeIB(accounts=("U7654321",), AAPL=100)
    a, _ = adapter(fake, mode="live", account_label="live")
    journal = Journal(clock=lambda: now)
    gate = OrderGate(a, Prices(), journal, approver=lambda t: True, clock=lambda: now)
    intent = OrderIntent("ibkr:live", Instrument("AAPL"), Side.BUY, D(2), rationale="t")
    blocked = gate.propose(intent)
    assert blocked.outcome == "blocked" and "live enable ibkr:live" in blocked.message
    LiveAccounts(journal).enable("ibkr:live", "U7654321")
    assert gate.propose(intent).outcome == "submitted"
    assert fake.positions["AAPL"][0] == D(2)


def test_positions_are_read_for_the_chosen_account_on_a_multi_account_login():
    fake = FakeIB(accounts=("DU1", "DU2"), AAPL=100)
    a, _ = adapter(fake, account="DU2")
    submit(a, buy(3))
    (position,) = a.positions()
    assert position.quantity == D(3) and fake.subscribed == "DU2"
    fake.disconnect()  # TWS restarts overnight: the subscription must come back
    assert [p.quantity for p in a.positions()] == [D(3)]


def test_orders_from_other_clients_are_listed_and_cancelable():
    a, fake = adapter()
    fake.positions["AAPL"] = (D(5), D(90))
    fake.contracts["AAPL"] = Stock("AAPL", "SMART", "USD")

    def place_elsewhere():  # the web UI's connection, on another client id
        fake.place_from_client(
            a._client_id + 1,
            Stock("AAPL", "SMART", "USD"),
            IbOrder(action="SELL", totalQuantity=1, orderType="LMT", lmtPrice=150, tif="GTC"),
        )

    a._loop.run(place_elsewhere)
    (order,) = a.orders()
    assert order.status is OrderStatus.OPEN and order.intent.limit_price == D(150)
    assert a.cancel(order.order_id).status is OrderStatus.CANCELED


def test_an_order_that_filled_while_we_were_away_keeps_its_fill():
    # what ib_async's completedOrder builds on reconnect: the status alone, filled=0
    from datetime import UTC, datetime

    from ib_async import Execution, Fill, Trade
    from ib_async import OrderStatus as IbStatus

    adapter = IbkrAdapter.__new__(IbkrAdapter)
    adapter.account_ref = "ibkr:paper"
    o = IbOrder(
        action="BUY",
        totalQuantity=10,
        orderType="MKT",
        orderRef="ot-abc",
        account="DU1",
        permId=7,
        filledQuantity=10,
    )
    status = IbStatus(orderId=0, status="Filled")
    trade = Trade(Stock("AAPL", "SMART", "USD"), o, status, [], [])
    order = adapter._order(trade, {})
    assert order.status is OrderStatus.FILLED
    assert order.filled_quantity == Decimal(10)

    when = datetime(2026, 10, 29, 15, tzinfo=UTC)
    fills = [
        Fill(Stock("AAPL"), Execution(shares=4, price=100.0), None, when),
        Fill(Stock("AAPL"), Execution(shares=6, price=101.0), None, when),
    ]
    o.filledQuantity = 1.7976931348623157e308  # ib_async's "unset"
    trade = Trade(Stock("AAPL", "SMART", "USD"), o, status, fills, [])
    order = adapter._order(trade, {})
    assert order.filled_quantity == Decimal(10)
    assert order.avg_fill_price == Decimal("100.6")
