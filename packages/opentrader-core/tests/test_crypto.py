import dataclasses
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader.builtin import PaperBroker
from opentrader.core import (
    Account,
    Approval,
    AssetClass,
    Instrument,
    OrderIntent,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    crypto_pair,
    floor_quantity,
    is_crypto_symbol,
    resolve_instrument,
)
from opentrader.core.approval import issue
from opentrader.governance import OrderGate, RiskContext, RiskEngine, RiskLimits
from opentrader.governance.standing import StandingRules
from opentrader.governance.tools import trade_tools
from opentrader.journal import Journal, trade_results

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)  # Thursday noon in New York
SATURDAY_NIGHT = datetime(2026, 10, 18, 3, 0, tzinfo=UTC)
CRYPTO = RiskLimits(asset_classes=frozenset({AssetClass.EQUITY, AssetClass.CRYPTO}))
BTC = resolve_instrument("BTC/USD")


# -- symbols ---------------------------------------------------------------------------------


def test_pairs_resolve_as_crypto_and_tickers_do_not():
    assert BTC == Instrument("BTC/USD", AssetClass.CRYPTO)
    assert resolve_instrument("eth-usd").symbol == "ETH/USD"
    for ticker in ("BTC", "BTCUSD", "BRK-B", "ETH/BTC", "BTC/USDT"):
        assert resolve_instrument(ticker).asset_class is AssetClass.EQUITY
        assert not is_crypto_symbol(ticker)
    with pytest.raises(ValueError):
        crypto_pair("BTC")
    assert floor_quantity(D("0.12345678")) == D("0.123456")
    assert floor_quantity(D("-1")) == D(0)


# -- risk checks -----------------------------------------------------------------------------


def buy(qty="0.1", side=Side.BUY, limit=None, symbol="BTC/USD"):
    lp = D(limit) if limit is not None else None
    kind = OrderType.LIMIT if lp is not None else OrderType.MARKET
    return OrderIntent("paper:main", resolve_instrument(symbol), side, D(qty), kind, limit_price=lp)


def context(i, *, positions=(), cash="100000", bp=None, price="60000", now=NOW, age=0, **kw):
    quote_ts = (
        now.replace(minute=0)
        if age == 0
        else datetime.fromtimestamp(now.timestamp() - age * 60, UTC)
    )
    p = D(price)
    return RiskContext(
        intent=i,
        mode="paper",
        account=Account("paper:main", "USD", D(cash), D(kw.pop("equity", cash)), D(bp or cash)),
        positions=list(positions),
        open_orders=kw.pop("open_orders", []),
        quote=Quote(i.instrument, p - 5, p + 5, p, quote_ts),
        orders_today=0,
        start_of_day_equity=D(cash),
        now=now,
    )


def failures(c, limits=CRYPTO, **overrides):
    report = RiskEngine(dataclasses.replace(limits, **overrides)).check(c)
    return {r.name: r.detail for r in report.failures}


def holding(qty, avg="50000", value=None):
    return Position("paper:main", BTC, D(qty), D(avg), D(value) if value else D(qty) * D(avg))


def test_crypto_is_off_until_allowed():
    assert 'add "crypto"' in failures(context(buy()), RiskLimits())["instrument"]
    assert failures(context(buy())) == {}


def test_crypto_trades_around_the_clock_with_fresh_quotes():
    weekend = context(buy(), now=SATURDAY_NIGHT, age=0)
    assert failures(weekend, market_hours_only=True) == {}
    stale = context(buy(), now=SATURDAY_NIGHT, age=60)
    assert "60 minutes old" in failures(stale)["quote_age"]
    stock = OrderIntent("paper:main", Instrument("AAPL"), Side.BUY, D(1))
    assert "market_hours" in failures(context(stock, now=SATURDAY_NIGHT), market_hours_only=True)


def test_crypto_exposure_is_capped():
    # 0.1 BTC at the 60005 ask = $6,000.50, 6% of equity; holding $5,000 more makes 11%
    assert failures(context(buy())) == {}
    held = [holding("0.1")]
    assert "11.0%" in failures(context(buy(), positions=held))["crypto"]
    assert failures(context(buy(), positions=held), max_crypto_pct=D(12)) == {}


def test_crypto_is_bought_with_cash_not_margin():
    c = context(buy("1.5"), cash="70000", bp="140000", equity="700000")
    assert "can't be bought on margin" in failures(c, max_order_notional=D(100000))["buying_power"]


def test_crypto_cannot_be_sold_short():
    assert (
        "can't be sold short"
        in failures(context(buy("0.2", Side.SELL), positions=[holding("0.1")]))["crypto"]
    )
    assert failures(context(buy("0.1", Side.SELL), positions=[holding("0.1")])) == {}


def test_stop_required_accounts_refuse_crypto_buys_with_a_reason():
    assert (
        "crypto can't carry one" in failures(context(buy()), require_stop_loss=True)["risk_at_stop"]
    )


# -- paper broker, gate and tools ------------------------------------------------------------


class Prices:
    def __init__(self, **prices):
        self.prices = {k.replace("_", "/"): D(str(v)) for k, v in prices.items()}

    def quote(self, instrument):
        p = self.prices[instrument.symbol]
        return Quote(instrument, p - 5, p + 5, p, NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


def paper():
    data = Prices(BTC_USD=60000, AAPL=190)
    return PaperBroker(data, starting_cash=D(100000), clock=lambda: NOW), data


def submit(broker, intent):
    return broker.submit(issue(intent, Approval("user:test", NOW, ())))


def test_paper_trades_crypto_in_fractions():
    broker, data = paper()
    o = submit(broker, buy("0.015"))
    assert o.status is OrderStatus.FILLED and o.avg_fill_price == D(60005)
    assert broker.cash == D(100000) - D("900.075")
    (pos,) = broker.positions()
    assert pos.instrument == BTC and pos.quantity == D("0.015")
    assert submit(broker, buy("0.02", Side.SELL)).status is OrderStatus.REJECTED  # no shorts
    stop = OrderIntent("paper:main", BTC, Side.SELL, D("0.015"), OrderType.STOP, stop_price=D(1))
    assert submit(broker, stop).status is OrderStatus.REJECTED
    data.prices["BTC/USD"] = D(62000)
    assert submit(broker, buy("0.015", Side.SELL)).status is OrderStatus.FILLED
    assert broker.positions() == []


def test_crypto_through_the_tools_end_to_end():
    broker, data = paper()
    journal = Journal()
    limits = dataclasses.replace(CRYPTO, max_crypto_pct=D(5))
    gate = OrderGate(broker, data, journal, limits, lambda t: True, clock=lambda: NOW)
    tools = {t.__name__: t for t in trade_tools(gate, "paper:main")}
    shown = tools["get_risk_limits"]("BTC/USD")
    assert shown["crypto"]["max_crypto_value"] == D("5000.00")
    sized = shown["buy"]
    assert sized["limited_by"] == "max_crypto_exposure"
    assert sized["max_quantity"] == floor_quantity(D(5000) / D(60005))
    out = tools["propose_order"]("BTC/USD", "buy", float(sized["max_quantity"]), rationale="test")
    assert out["outcome"] == "submitted" and out["order"]["status"] == "filled"
    assert out["order"]["intent"]["time_in_force"] == "gtc"
    blocked = tools["propose_order"]("ETH-USD", "buy", 1)
    assert blocked["outcome"] == "blocked" and "price" in blocked["failed_checks"]  # no quote
    for kwargs in ({"stop_loss": 50000}, {"order_type": "stop", "stop_price": 50000}):
        with pytest.raises(ValueError, match="market and limit orders only"):
            tools["propose_order"](
                "BTC/USD", "buy" if "stop_loss" in kwargs else "sell", 0.1, **kwargs
            )
    data.prices["BTC/USD"] = D(66000)
    qty = float(sized["max_quantity"])
    assert tools["propose_order"]("BTC/USD", "sell", qty)["outcome"] == "submitted"
    (trade,) = trade_results(journal).trades
    assert trade.pnl == (D(65995) - D(60005)) * sized["max_quantity"]


def test_standing_rules_never_approve_crypto():
    broker, data = paper()
    journal = Journal()
    rules = StandingRules(journal)
    rules.add(max_notional=D(20000), by="user:test")
    asked = []
    gate = OrderGate(
        broker,
        data,
        journal,
        CRYPTO,
        lambda t: asked.append(t) or True,
        standing=rules,
        clock=lambda: NOW,
    )
    gate.propose(buy("0.01"))
    assert len(asked) == 1
