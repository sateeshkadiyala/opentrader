"""Option spreads: verticals and iron condors as one ticket, through the gate, the paper
broker, the journal, results, the tool and the web UI. Clocks are fixed."""

import dataclasses
import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader.builtin import PaperBroker
from opentrader.connectors.tools import to_jsonable
from opentrader.core import (
    Account,
    Approval,
    AssetClass,
    Instrument,
    OptionLeg,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    multiplier,
    resolve_instrument,
)
from opentrader.core.approval import issue
from opentrader.core.serialize import intent_from_json, order_from_json
from opentrader.core.spreads import (
    analyze,
    closing,
    collateral,
    describe_intent,
    net_mid,
    net_natural,
    pair_shorts,
    shape_of,
)
from opentrader.desks.loader import ORDER_TOOLS, READ_ONLY_TOOLS
from opentrader.governance import OrderGate, RiskContext, RiskEngine, RiskLimits
from opentrader.governance.tools import GATE_APPROVED, spread_intent, trade_tools
from opentrader.journal import Journal, trade_results
from opentrader.surfaces.chat import order_card
from opentrader.triggers import Inbox

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)  # Thursday noon in New York
C190, C200, C210 = "AAPL261120C00190000", "AAPL261120C00200000", "AAPL261120C00210000"
P170, P180 = "AAPL261120P00170000", "AAPL261120P00180000"
C200_DEC = "AAPL261218C00200000"
PRICES = {"AAPL": "190", C190: "2.50", C200: "1.00", C210: "0.40", P180: "3.00", P170: "1.20"}
OPTIONS = RiskLimits(asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION}))


class Chain:
    """Contracts quoted 0.05 either side of their price; stocks at their price."""

    def __init__(self, **prices):
        self.prices = {k: D(str(v)) for k, v in (PRICES | prices).items()}

    def quote(self, instrument):
        p = self.prices[instrument.symbol]
        if instrument.option is not None:
            return Quote(instrument, p - D("0.05"), p + D("0.05"), p, NOW)
        return Quote(instrument, p, p, p, NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


def spread(buy, sell, net, qty=1):
    return spread_intent("paper:main", buy, sell, qty, D(str(net)))


def debit(net="1.60", qty=1):  # the 190/200 call debit spread
    return spread([C190], [C200], net, qty)


def credit(net="1.70", qty=1):  # the 180/170 put credit spread
    return spread([P170], [P180], net, qty)


def condor(net="2.20", qty=1):
    return spread([P170, C210], [P180, C200], net, qty)


# -- shapes and max loss ---------------------------------------------------------------------


def test_verticals_are_debit_or_credit_by_their_legs():
    d, c = analyze(debit()), analyze(credit())
    assert d.kind == "call debit spread" and d.debit and debit().side is Side.BUY
    assert c.kind == "put credit spread" and not c.debit and credit().side is Side.SELL
    # buying the higher call is a credit; buying the higher put a debit
    assert analyze(spread([C200], [C190], "8")).kind == "call credit spread"
    assert analyze(spread([P180], [P170], "2")).kind == "put debit spread"
    assert describe_intent(debit()) == "AAPL Nov 20 '26 190/200 call debit spread"


def test_max_loss_and_gain():
    d = analyze(debit("1.60", qty=3))  # pays 1.60 on a 10-wide spread
    assert (d.width, d.max_loss, d.max_gain) == (D(10), D(480), D(2520))
    c = analyze(credit("1.70", qty=2))  # takes 1.70 on a 10-wide spread
    assert (c.max_loss, c.max_gain) == (D(1660), D(340))
    # an iron condor can lose its wider wing less the credit: 180/170 is 10, 200/210 is 10
    ic = analyze(condor("2.20"))
    assert ic.kind == "iron condor" and (ic.max_loss, ic.max_gain) == (D(780), D(220))
    wide = analyze(spread([P170, "AAPL261120C00220000"], [P180, C200], "2.20"))
    assert wide.width == D(20) and wide.max_loss == D(1780)


@pytest.mark.parametrize(
    "buy,sell,match",
    [
        ([C190], [C190.replace("AAPL", "MSFT")], "same underlying"),
        ([C190], [C200_DEC], "same day"),
        ([C190, C200], [], "buys one contract and sells"),
        ([C190], [P180], "two calls or two puts"),
        ([C190], [C190], "different contracts"),
        ([C190, C200, C210], [], "two legs"),
        ([P170, C200], [P180, C210], "long put < short put"),
        ([P170, P180], [C200, C210], "buys one put and sells one put"),
    ],
)
def test_shapes_that_are_refused(buy, sell, match):
    with pytest.raises(ValueError, match=match):
        spread(buy, sell, "1")


def test_net_prices_that_cant_make_money_or_dont_fit_are_refused():
    with pytest.raises(ValueError, match="not under the 10"):
        debit("10")
    with pytest.raises(ValueError, match="not under the 10"):
        credit("10.5")
    with pytest.raises(ValueError, match="positive"):
        debit("0")
    legs = debit().legs
    with pytest.raises(ValueError, match="is a buy"):  # a debit spread can't be sold
        analyze(dataclasses.replace(debit(), side=Side.SELL))
    with pytest.raises(ValueError, match="ratio"):
        shape_of((legs[0], OptionLeg(legs[1].instrument, Side.SELL, 2)))
    with pytest.raises(ValueError, match="whole"):
        spread_intent("paper:main", [C190], [C200], 1.5, D(1))
    with pytest.raises(ValueError, match="lists"):
        spread_intent("paper:main", C190, [C200], 1, D(1))


def test_net_prices_from_the_legs():
    quotes = [Chain().quote(resolve_instrument(s)) for s in (C190, C200)]
    assert net_mid(debit(), quotes) == D("1.50")
    assert net_natural(debit(), quotes) == D("1.60")  # 2.55 ask less 0.95 bid
    flipped = spread([C200], [C190], "1.40")
    assert net_mid(flipped, quotes[::-1]) == D("1.50")
    assert net_natural(flipped, quotes[::-1]) == D("1.40")  # 2.45 bid less 1.05 ask


def test_closing_flips_every_leg():
    legs = closing(debit())
    assert [(leg.instrument.symbol, leg.side) for leg in legs] == [
        (C190, Side.SELL),
        (C200, Side.BUY),
    ]


def test_pairing_shorts_with_longs_held():
    pairs, unpaired = pair_shorts({C190: D(1), C200: D(-2), P180: D(-1), P170: D(1)})
    by_short = {p.short.symbol: p for p in pairs}
    assert by_short[C200].long.symbol == C190 and by_short[C200].collateral == 0
    assert by_short[P180].collateral == D(1000)  # the 180/170 put spread can lose 10 x 100
    assert unpaired == {C200: D(1)}
    # a long that expires first covers nothing
    assert pair_shorts({C200_DEC: D(-1), C190: D(1)})[1] == {C200_DEC: D(1)}


# -- the journal -----------------------------------------------------------------------------


def test_spreads_round_trip_through_the_journal_format():
    intent = condor()
    data = json.loads(json.dumps(to_jsonable(intent)))
    assert intent_from_json(data) == intent
    order = Order("o1", intent, OrderStatus.FILLED, D(1), D("2.20"), NOW, leg_prices=(D(1),) * 4)
    assert order_from_json(json.loads(json.dumps(to_jsonable(order)))) == order
    # a journal row from before spreads has no legs and no leg prices
    old = to_jsonable(Order("o2", debit(), OrderStatus.OPEN))
    old["intent"] = {k: v for k, v in old["intent"].items() if k != "legs"}
    old.pop("leg_prices")
    old["intent"]["instrument"] = to_jsonable(Instrument("AAPL"))
    assert order_from_json(old).intent.legs == () and order_from_json(old).leg_prices == ()


def test_a_spread_intent_needs_its_first_leg_and_a_net_limit():
    legs = debit().legs
    with pytest.raises(ValueError, match="first leg"):
        OrderIntent(
            "a", Instrument("AAPL"), Side.BUY, D(1), OrderType.LIMIT, limit_price=D(1), legs=legs
        )
    with pytest.raises(ValueError, match="net limit"):
        OrderIntent("a", legs[0].instrument, Side.BUY, D(1), legs=legs)
    with pytest.raises(ValueError, match="no stop-loss"):  # paper would stop the first leg alone
        dataclasses.replace(debit(), stop_loss=D("0.5"))


# -- risk checks -----------------------------------------------------------------------------


def context(i, *, positions=(), equity="100000", cash=None, takes_spreads=True, **kw):
    data = Chain(**kw.pop("prices", {}))
    return RiskContext(
        intent=i,
        mode="paper",
        account=Account("paper:main", "USD", D(cash or equity), D(equity), D(cash or equity)),
        positions=list(positions),
        open_orders=kw.pop("open_orders", []),
        quote=data.quote(i.instrument),
        orders_today=0,
        start_of_day_equity=D(equity),
        now=NOW,
        leg_quotes=tuple(data.quote(leg.instrument) for leg in i.legs),
        broker_takes_spreads=takes_spreads,
    )


def failures(c, limits=OPTIONS, **overrides):
    report = RiskEngine(dataclasses.replace(limits, **overrides)).check(c)
    return {r.name: r.detail for r in report.failures}


def position(symbol, qty, avg="2.00"):
    inst = resolve_instrument(symbol)
    return Position("paper:main", inst, D(qty), D(avg), D(avg) * D(qty) * multiplier(inst))


def test_spreads_need_options_allowed_and_a_broker_that_takes_them():
    assert 'add "option"' in failures(context(debit()), RiskLimits())["instrument"]
    assert "doesn't take spreads" in failures(context(debit(), takes_spreads=False))["option"]
    assert failures(context(debit())) == {}
    assert failures(context(credit())) == {}
    assert failures(context(condor())) == {}


def test_the_net_limit_is_checked_against_the_legs_mid():
    assert failures(context(debit("1.60"))) == {}  # 6.7% over the 1.50 mid
    assert "band" in failures(context(debit("1.95")))["price"]  # 30% over
    assert failures(context(debit("1.00"))) == {}  # a debit under the mid rests
    assert "band" in failures(context(credit("1.20")))["price"]  # a credit far under the mid
    assert failures(context(credit("2.50"))) == {}  # a credit over the mid rests
    c = context(debit())
    c = dataclasses.replace(c, leg_quotes=(c.leg_quotes[0], None))
    assert "no bid and ask" in failures(c)["price"]


def test_max_risk_per_trade_is_the_max_loss():
    # 12 debit spreads at 1.60 lose at most $1,920, under 2% of $100,000; 13 lose $2,080
    assert failures(context(debit(qty=12))) == {}
    assert "can lose $2,080.00" in failures(context(debit(qty=13)))["risk_at_stop"]
    # a credit spread risks the width less the credit: 3 x 830 = $2,490
    assert "can lose $2,490.00" in failures(context(credit(qty=3)))["risk_at_stop"]
    assert (
        "$830.00 is over the $800.00"
        in failures(context(credit()), max_order_notional=D(800))["order_notional"]
    )


def test_options_exposure_counts_max_loss():
    assert "options_exposure" in failures(context(credit(qty=2)), max_options_pct=D("1.5"))
    assert failures(context(credit(qty=1)), max_options_pct=D("1.5")) == {}
    # spreads held count what they can still lose: a 180/170 put spread is $1,000
    held = [position(P180, -1, "3.00"), position(P170, 1, "1.20")]
    assert "options_exposure" in failures(
        context(credit(), positions=held), max_options_pct=D("1.5")
    )
    # and so do open spreads, at their max loss
    resting = Order("o1", credit(), OrderStatus.OPEN)
    assert "options_exposure" in failures(
        context(credit("1.80"), open_orders=[resting]), max_options_pct=D("1.5")
    )


def test_covered_option_rules_dont_block_a_defined_risk_spread():
    # no shares and little cash: a covered call or cash-secured put would be refused
    assert failures(context(credit(), cash="5000", equity="100000")) == {}
    assert failures(context(spread([C210], [C200], "0.50")), allow_covered_options=False) == {}


def test_live_caps_and_buying_power_apply():
    assert "buying_power" in failures(context(credit(), cash="500"))
    assert "position_size" in failures(context(credit()), max_position_pct=D("0.5"))
    assert "open_positions" in failures(
        context(debit(), positions=[position("AAPL", 1)]), max_open_positions=2
    )


def test_the_same_spread_again_counts_toward_the_position_limit():
    # one credit spread risks $830, under 1% of $100,000; a second on the same contracts,
    # resting or held, would put $1,660 at stake
    tight = {"max_position_pct": D(1)}
    assert "position_size" not in failures(context(credit()), **tight)
    resting = [Order("o1", credit("1.75"), OrderStatus.OPEN)]
    assert (
        "already at stake"
        in failures(context(credit(), open_orders=resting), **tight)["position_size"]
    )
    held = [position(P180, -1, "2.95"), position(P170, 1, "1.25")]  # $1,000 wide plus the long
    assert (
        "already at stake" in failures(context(credit(), positions=held), **tight)["position_size"]
    )
    # a spread on other contracts is a position of its own
    other = [Order("o1", spread([C210], [C200], "0.50"), OrderStatus.OPEN)]
    assert "position_size" not in failures(context(credit(), open_orders=other), **tight)


def test_a_spread_opens_every_leg_or_closes_every_leg():
    held = [position(C190, 1, "2.00")]  # the 190 call alone
    closes_one = spread([C200], [C190], "1.40")  # sells the 190 call held, opens a short 200
    assert "close some legs and open" in failures(context(closes_one, positions=held))["option"]


def test_closing_a_spread_passes_the_sizing_checks():
    held = [position(C190, 5, "1.60"), position(C200, -5, "0.10")]
    close = spread([C200], [C190], "1.40", qty=5)  # the debit spread's legs, the other way
    assert failures(context(close, positions=held), max_risk_per_trade_pct=D("0.1")) == {}
    too_many = spread([C200], [C190], "1.40", qty=6)
    assert "holding 5" in failures(context(too_many, positions=held))["option"]


def test_selling_the_long_leg_alone_would_leave_the_short_bare():
    held = [position(C190, 1), position(C200, -1, "1.00")]
    sell_long = OrderIntent(
        "paper:main", resolve_instrument(C190), Side.SELL, D(1), OrderType.LIMIT, limit_price=D(2.5)
    )
    assert "naked calls" in failures(context(sell_long, positions=held))["option"]
    # with 100 shares behind the short call, the long can go
    stock = [*held, position("AAPL", 100, "150")]
    assert failures(context(sell_long, positions=stock)) == {}
    put_held = [position(P170, 1, "1.20"), position(P180, -1, "3.00")]
    sell_put = dataclasses.replace(
        sell_long, instrument=resolve_instrument(P170), limit_price=D(1.2)
    )
    assert "naked puts" in failures(context(sell_put, positions=put_held, cash="10000"))["option"]


def test_a_long_leg_on_an_open_sell_no_longer_covers_the_short():
    held = [position(C190, 2), position(C200, -2, "1.00"), position("AAPL", 100, "150")]
    sell_one = OrderIntent(
        "paper:main", resolve_instrument(C190), Side.SELL, D(1), OrderType.LIMIT, limit_price=D(3)
    )
    assert failures(context(sell_one, positions=held)) == {}  # the 100 shares cover one short
    resting = [Order("o1", sell_one, OrderStatus.OPEN)]
    # with that sale resting, the shares hold the short call it uncovers: they can't be sold
    sell_shares = OrderIntent("paper:main", Instrument("AAPL"), Side.SELL, D(100))
    assert (
        "cover written calls"
        in failures(context(sell_shares, positions=held, open_orders=resting))["option"]
    )
    # nor can the other long go too, which would leave two short calls on 100 shares
    assert (
        "naked calls" in failures(context(sell_one, positions=held, open_orders=resting))["option"]
    )


def test_a_short_call_a_long_call_covers_doesnt_hold_the_shares():
    held = [position("AAPL", 100, "150"), position(C190, 1), position(C200, -1, "1.00")]
    sell_shares = OrderIntent("paper:main", Instrument("AAPL"), Side.SELL, D(100))
    assert "option" not in failures(context(sell_shares, positions=held))


def test_duplicates_compare_the_legs():
    resting = Order("o1", debit(), OrderStatus.OPEN)
    assert "duplicate" in failures(context(debit(), open_orders=[resting]))
    other = spread([C190], [C210], "1.60")  # same first leg, side and price
    assert "duplicate" not in failures(context(other, open_orders=[resting]))


# -- the paper broker ------------------------------------------------------------------------


def paper(**prices):
    data = Chain(**prices)
    return PaperBroker(data, starting_cash=D(100000), clock=lambda: NOW), data


def submit(broker, intent):
    return broker.submit(issue(intent, Approval("user:test", NOW, ())))


def held(broker):
    return {p.instrument.symbol: p.quantity for p in broker.positions()}


def test_paper_fills_a_debit_spread_whole_at_the_net_limit():
    broker, _ = paper()
    o = submit(broker, debit("1.65", qty=2))
    assert o.status is OrderStatus.FILLED and o.avg_fill_price == D("1.65")
    assert o.leg_prices == (D("2.60"), D("0.95"))  # 2.55 ask + the 0.05 left; 0.95 bid
    assert held(broker) == {C190: D(2), C200: D(-2)}
    assert broker.cash == D(100000) - D(330)


def test_paper_leaves_an_unreachable_spread_resting_then_fills_it():
    broker, data = paper()
    o = submit(broker, debit("1.50"))  # the legs net 1.60 at their touch
    assert o.status is OrderStatus.OPEN and held(broker) == {}
    assert broker.account().buying_power == D(100000) - D(150)  # the debit is set aside
    data.prices[C200] = D("1.20")  # now 2.55 - 1.15 = 1.40
    (order,) = broker.orders()
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D("1.50")
    assert sum(order.leg_prices[:1]) - order.leg_prices[1] == D("1.50")
    assert held(broker) == {C190: D(1), C200: D(-1)}


def test_paper_credit_spreads_set_aside_only_what_they_can_lose():
    broker, _ = paper()
    o = submit(broker, credit("1.70", qty=2))
    assert o.status is OrderStatus.FILLED and o.leg_prices == (D("1.25"), D("2.95"))
    assert held(broker) == {P170: D(2), P180: D(-2)}
    account = broker.account()
    assert account.cash == D(100000) + D(340)
    assert account.buying_power == account.cash - D(2000)  # 2 x 10 wide x 100, not 2 x 18,000
    # the long put covers the short one: it can't be sold alone without the cash behind it
    poor, _ = paper()
    poor.cash = D(2000)
    assert submit(poor, credit("1.70")).status is OrderStatus.FILLED
    sell_long = OrderIntent(
        "paper:main", resolve_instrument(P170), Side.SELL, D(1), OrderType.LIMIT, limit_price=D(1)
    )
    rejected = submit(poor, sell_long)
    assert rejected.status is OrderStatus.REJECTED and "cash" in rejected.broker_payload["reason"]


def test_paper_iron_condor_and_its_close():
    broker, data = paper()
    o = submit(broker, condor("2.20"))
    assert o.status is OrderStatus.FILLED
    assert held(broker) == {P170: D(1), C210: D(1), P180: D(-1), C200: D(-1)}
    for symbol in (P170, C210, P180, C200):
        data.prices[symbol] = D("0.50")
    close = dataclasses.replace(
        condor(), side=Side.BUY, limit_price=D("0.20"), legs=closing(condor())
    )
    close = dataclasses.replace(close, instrument=close.legs[0].instrument)
    done = submit(broker, close)
    assert done.status is OrderStatus.FILLED and held(broker) == {}
    assert broker.cash == D(100000) + D(220) - D(20)


def test_paper_iron_condor_sets_aside_one_wing():
    # it can lose $1,000 less the $220 credit, so $1,500 carries it: the price ends past one
    # wing only, and the paper broker must not set aside both wings once it fills
    broker, _ = paper()
    broker.cash = D(1500)
    o = submit(broker, condor("2.20"))
    assert o.status is OrderStatus.FILLED, o.broker_payload
    assert broker.account().buying_power == D(1720) - D(1000)
    # and one that rests until the quotes reach it isn't refused when they do
    broker, data = paper()
    broker.cash = D(1500)
    assert submit(broker, condor("3.50")).status is OrderStatus.OPEN
    data.prices[P180] = D(5)
    (order,) = broker.orders()
    assert order.status is OrderStatus.FILLED, order.broker_payload
    # pairs on different expiries can each lose their own width
    pairs, _ = pair_shorts({P180: D(-1), P170: D(1), C200_DEC: D(-1), "AAPL261218C00210000": D(1)})
    assert collateral(pairs) == D(2000)


def test_paper_refuses_what_it_cant_carry():
    broker, _ = paper()
    broker.cash = D(100)
    assert submit(broker, credit()).status is OrderStatus.REJECTED  # $830 at risk, $100 held
    broker, _ = paper()
    buy = OrderIntent("paper:main", resolve_instrument(C190), Side.BUY, D(1))
    assert submit(broker, buy).status is OrderStatus.FILLED
    mixed = submit(broker, spread([C200], [C190], "1.40"))  # closes the 190, opens the 200
    assert mixed.status is OrderStatus.REJECTED
    assert "every leg" in mixed.broker_payload["reason"] and held(broker) == {C190: D(1)}


# -- the gate, the tool, results -------------------------------------------------------------


def make_gate(broker, data, journal, **kw):
    return OrderGate(broker, data, journal, OPTIONS, lambda t: True, clock=lambda: NOW, **kw)


def test_the_spread_tool_end_to_end_with_results():
    broker, data = paper()
    journal = Journal()
    tools = {t.__name__: t for t in trade_tools(make_gate(broker, data, journal), "paper:main")}
    assert "propose_option_spread" in tools
    out = tools["propose_option_spread"]([C190], [C200], 2, 1.6, "calls into earnings")
    assert out["outcome"] == "submitted" and out["order"]["status"] == "filled"
    assert out["order"]["leg_prices"] == ["2.55", "0.95"]
    (fill,) = journal.events(kind="fill")
    assert [leg["symbol"] for leg in fill.payload["legs"]] == [C190, C200]
    # close it: the same contracts the other way round, for a credit
    data.prices.update({C190: D("6.00"), C200: D("2.00")})
    out = tools["propose_option_spread"]([C200], [C190], 2, 3.9)
    assert out["outcome"] == "submitted", out
    results = trade_results(journal)
    assert results.open_lots == ()
    by_symbol = {t.symbol: t for t in results.trades}
    long, short = by_symbol[C190], by_symbol[C200]
    assert long.pnl == D(2) * 100 * (D("5.95") - D("2.55"))
    assert short.short and short.pnl == D(2) * 100 * (D("0.95") - D("2.05"))
    assert long.pnl + short.pnl == D(2) * 100 * (D("3.90") - D("1.60"))
    assert long.r_multiple is None  # a leg alone isn't what the trade risked


def test_the_tool_reports_blocked_spreads_and_is_an_order_tool():
    broker, data = paper()
    tools = {t.__name__: t for t in trade_tools(make_gate(broker, data, Journal()), "paper:main")}
    out = tools["propose_option_spread"]([C190], [C200], 13, 1.6)
    assert out["outcome"] == "blocked" and "risk_at_stop" in out["failed_checks"]
    with pytest.raises(ValueError, match="same underlying"):
        tools["propose_option_spread"]([C190], ["MSFT261120C00200000"], 1, 1)
    assert "propose_option_spread" in GATE_APPROVED and "propose_option_spread" in ORDER_TOOLS
    assert "propose_option_spread" not in READ_ONLY_TOOLS
    gate = make_gate(broker, data, Journal())
    gate.set_limits(RiskLimits())
    assert "propose_option_spread" not in [t.__name__ for t in trade_tools(gate, "paper:main")]
    assert "spreads" in tools["get_risk_limits"]()["options"]


def test_standing_rules_never_approve_a_spread():
    from opentrader.governance import StandingRules

    broker, data = paper()
    journal = Journal()
    rules = StandingRules(journal)
    gate = OrderGate(broker, data, journal, OPTIONS, None, standing=rules, clock=lambda: NOW)
    assert gate.propose(debit()).outcome == "no_approver"


# -- what people see -------------------------------------------------------------------------


def test_the_ticket_card_shows_legs_net_and_max_loss_and_gain():
    card = order_card(credit(qty=2), "t-1", "paper", est_notional=D(340), equity=D(100000))
    assert card["symbol"] == "AAPL Nov 20 '26 170/180 put credit spread"
    assert card["how"] == "net credit 1.70" and card["net"] == "$340.00 credit"
    assert card["legs"] == "buy 2 AAPL Nov 20 '26 170 put, sell 2 AAPL Nov 20 '26 180 put"
    assert (card["max_loss"], card["max_gain"]) == ("$1,660.00", "$340.00")
    assert card["link"] == "AAPL" and "est" not in card


def test_the_inbox_shows_a_spread_ticket(tmp_path):
    from opentrader import cli
    from opentrader.surfaces.web import Snapshot, WebApp

    journal = Journal(check_same_thread=False)
    broker, data = paper()
    inbox = Inbox(journal)
    gate = OrderGate(broker, data, journal, OPTIONS, queue=inbox.add, clock=lambda: NOW)
    assert gate.propose(condor()).outcome == "queued"
    (item,) = inbox.pending(NOW)
    assert item.intent == condor()
    web = WebApp(
        journal,
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
    )
    body = web._ticket_card(item, NOW)  # the inbox's card, at a fixed time
    assert "170/180/200/210 iron condor" in body and "net credit 2.20" in body
    assert "Legs: buy 1 AAPL Nov 20 &#x27;26 170 put" in body
    assert "Max loss</dt><dd>$780.00" in body and "Max gain</dt><dd>$220.00" in body
    assert 'href="/symbol?s=AAPL"' in body
    assert "Legs: buy 1 AAPL Nov 20 '26 170 put" in cli.format_ticket(gate.check(condor()))


def test_a_challenge_scores_a_spread_by_its_max_loss():
    from datetime import timedelta

    from opentrader.journal.challenges import score, start_challenge

    journal = Journal()
    journal._clock = lambda: NOW
    c = start_challenge(
        journal,
        now=NOW - timedelta(days=1),
        name="october",
        account_ref="paper:main",
        starting_equity=D(10000),
        days=30,
        goal_pct=D(5),
        max_drawdown_pct=D(50),
        max_risk_pct=D(2),
    )
    broker, data = paper()
    assert make_gate(broker, data, journal).propose(credit()).outcome == "submitted"
    (why,) = score(journal, c, NOW).breaks
    assert why == (
        "Oct 15 AAPL Nov 20 '26 170/180 put credit spread: risked 8.3% of the account, over 2%"
    )


def test_paper_keeps_a_resting_spread_in_its_file(tmp_path):
    data = Chain()
    path = tmp_path / "paper.json"
    first = PaperBroker(data, state_path=path, clock=lambda: NOW)
    assert submit(first, debit("1.50")).status is OrderStatus.OPEN
    data.prices[C200] = D("1.20")
    again = PaperBroker(data, state_path=path, clock=lambda: NOW)
    (order,) = again.orders()
    assert order.status is OrderStatus.FILLED and order.intent == debit("1.50")
    assert held(again) == {C190: D(1), C200: D(-1)}


class Resting:
    """A broker that rests every order until the test changes it in `book`."""

    mode = "paper"

    def __init__(self):
        self.book: dict[str, Order] = {}

    def account(self):
        return Account("paper:main", "USD", D(100_000), D(100_000), D(100_000))

    def positions(self):
        return []

    def orders(self, status=None):
        return list(self.book.values())

    def submit(self, order):
        placed = Order(f"o-{len(self.book) + 1}", order.intent, OrderStatus.OPEN)
        self.book[placed.order_id] = placed
        return placed


def test_a_spread_that_expires_part_filled_books_what_filled():
    broker, journal = Resting(), Journal(clock=lambda: NOW)
    gate = make_gate(broker, Chain(), journal)
    order = broker.submit(issue(debit(qty=5), Approval("test", NOW, ()), "c-1"))
    gate._record_order(order, "t-1")
    # 2 of the 5 spreads fill, then the day order expires with the rest unfilled
    broker.book[order.order_id] = dataclasses.replace(
        order,
        status=OrderStatus.EXPIRED,
        filled_quantity=D(2),
        avg_fill_price=D("1.60"),
        leg_prices=(D("2.50"), D("0.90")),
    )
    gate.sync()
    [fill] = [e.payload for e in journal.events(kind="fill")]
    assert fill["quantity"] == "2" and fill["partial"] is True
    assert [leg["quantity"] for leg in fill["legs"]] == ["2", "2"]
    gate.sync()
    assert len(journal.events(kind="fill")) == 1
