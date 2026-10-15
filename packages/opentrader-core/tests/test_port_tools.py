from datetime import UTC, datetime
from decimal import Decimal

from opentrader.builtin import PaperBroker
from opentrader.connectors.tools import broker_tools, market_data_tools, to_jsonable
from opentrader.core import Bar, Instrument, Quote, Side, Timeframe
from opentrader.tools import Tier, ToolRegistry

NOW = datetime(2026, 10, 15, tzinfo=UTC)


class Data:
    def __init__(self):
        self.bar_calls = []

    def quote(self, inst):
        return Quote(inst, Decimal("99.5"), Decimal("100.5"), Decimal("100"), NOW)

    def bars(self, inst, tf, start, end):
        self.bar_calls.append((inst.symbol, tf, (end - start).days))
        return [Bar(inst, tf, NOW, *(Decimal(x) for x in ("1", "2", "0.5", "1.5", "10")))]


def registry(data, broker=None):
    reg = ToolRegistry()
    reg.register_all(market_data_tools(data) + (broker_tools(broker) if broker else []))
    return reg


def test_generated_tools_are_read_tier_with_schemas():
    reg = registry(Data(), PaperBroker(Data()))
    assert reg.names() == [
        "get_quote",
        "get_bars",
        "get_account",
        "get_positions",
        "get_orders",
    ]
    assert {reg.get(n).tier for n in reg.names()} == {Tier.READ}
    assert "symbol" in reg.get("get_quote").schema["function"]["parameters"]["properties"]


def test_get_quote_normalizes_symbol_and_serializes():
    quote = registry(Data()).get("get_quote").func(" aapl ")
    assert quote["instrument"]["symbol"] == "AAPL"
    assert quote["last"] == "100" and quote["ts"] == NOW.isoformat()


def test_get_bars_caps_the_range():
    data = Data()
    rows = registry(data).get("get_bars").func("MSFT", "1d", 5000)
    assert rows[0]["close"] == "1.5"
    assert data.bar_calls == [("MSFT", Timeframe.D1, 365)]


def test_broker_tools_report_mode_and_positions():
    from opentrader.core import Approval, OrderIntent
    from opentrader.core.approval import issue

    b = PaperBroker(Data())
    b.submit(
        issue(
            OrderIntent("paper:main", Instrument("AAPL"), Side.BUY, Decimal(2)),
            Approval("u", NOW, ()),
        )
    )
    reg = registry(Data(), b)
    assert reg.get("get_account").func()["mode"] == "paper"
    assert reg.get("get_positions").func()[0]["quantity"] == "2"
    assert reg.get("get_orders").func("filled")[0]["status"] == "filled"


def test_to_jsonable_skips_raw_payloads():
    from opentrader.core import Order, OrderIntent, OrderStatus

    intent = OrderIntent("paper:main", Instrument("AAPL"), Side.BUY, Decimal(1))
    order = Order("o1", intent, OrderStatus.OPEN, broker_payload={"secret": "x"})
    assert "broker_payload" not in to_jsonable(order)
