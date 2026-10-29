import dataclasses
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.connectors.tools import market_data_tools
from opentrader.core import (
    Account,
    Approval,
    AssetClass,
    Instrument,
    OptionQuote,
    OptionRight,
    OptionsDataPort,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    describe_contract,
    multiplier,
    occ_symbol,
    parse_occ,
    resolve_instrument,
)
from opentrader.core.approval import issue
from opentrader.governance import OrderGate, RiskContext, RiskEngine, RiskLimits
from opentrader.governance.tools import trade_tools
from opentrader.journal import Journal, trade_results

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)  # Thursday noon in New York
CALL = "AAPL261120C00190000"
PUT = "AAPL261120P00180000"
OPTIONS = RiskLimits(asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION}))


def opt(symbol=CALL):
    return resolve_instrument(symbol)


# -- symbols ---------------------------------------------------------------------------------


def test_occ_symbols():
    o = parse_occ(CALL)
    assert (o.underlying, o.expiry.date(), o.strike, o.right) == (
        "AAPL",
        date(2026, 11, 20),
        D(190),
        OptionRight.CALL,
    )
    assert occ_symbol("aapl", date(2026, 11, 20), OptionRight.PUT, D("182.5")) == (
        "AAPL261120P00182500"
    )
    assert resolve_instrument("aapl").asset_class is AssetClass.EQUITY
    assert multiplier(opt()) == 100 and multiplier(Instrument("AAPL")) == 1
    assert describe_contract(opt(PUT)) == "AAPL Nov 20 '26 180 put"
    for bad in ("AAPL", "AAPL261320C00190000", "AAPL261120X00190000", "AAPL261120C00000000"):
        with pytest.raises(ValueError):
            parse_occ(bad)
    with pytest.raises(ValueError):
        occ_symbol("AAPL", date(2026, 11, 20), OptionRight.CALL, D("190.0001"))


def test_option_intents_are_whole_contracts_without_brackets():
    with pytest.raises(ValueError, match="whole"):
        OrderIntent("a", opt(), Side.BUY, D("1.5"), OrderType.LIMIT, limit_price=D(1))
    with pytest.raises(ValueError, match="stop-loss"):
        OrderIntent("a", opt(), Side.BUY, D(1), OrderType.LIMIT, limit_price=D(1), stop_loss=D(1))


# -- risk checks -----------------------------------------------------------------------------


def order(side=Side.BUY, qty=1, limit="2.50", symbol=CALL):
    lp = D(limit) if limit is not None else None
    kind = OrderType.LIMIT if lp is not None else OrderType.MARKET
    return OrderIntent("paper:main", opt(symbol), side, D(qty), kind, limit_price=lp)


def context(i, *, positions=(), equity="100000", bp=None, bid="2.40", ask="2.60", **kw):
    now = kw.pop("now", NOW)
    return RiskContext(
        intent=i,
        mode="paper",
        account=Account("paper:main", "USD", D(equity), D(equity), D(bp or equity)),
        positions=list(positions),
        open_orders=kw.pop("open_orders", []),
        quote=Quote(i.instrument, D(bid), D(ask), D(ask), now),
        orders_today=0,
        start_of_day_equity=D(equity),
        now=now,
    )


def failures(c, limits=OPTIONS, **overrides):
    report = RiskEngine(dataclasses.replace(limits, **overrides)).check(c)
    return {r.name: r.detail for r in report.failures}


def position(symbol, qty, avg="2.00"):
    inst = resolve_instrument(symbol)
    value = D(avg) * D(qty) * multiplier(inst)
    return Position("paper:main", inst, D(qty), D(avg), value)


def test_options_are_off_until_allowed():
    assert 'add "option"' in failures(context(order()), RiskLimits())["instrument"]
    assert failures(context(order())) == {}


def test_notional_counts_the_multiplier():
    assert context(order(qty=2)).notional == D(500)  # a limit order at 2.50, x100, x2


def test_allow_and_block_lists_use_the_stock():
    assert (
        "block list"
        in failures(context(order()), blocked_symbols=frozenset({"AAPL"}))["instrument"]
    )
    assert failures(context(order()), symbols=frozenset({"AAPL"})) == {}


def test_options_need_a_limit_near_the_mid():
    assert "limit price" in failures(context(order(limit=None)))["price"]
    assert failures(context(order(limit="2.50"))) == {}  # the mid, though 4% under the ask
    assert "band" in failures(context(order(limit="4.00")))["price"]


def test_a_bought_option_risks_its_whole_premium():
    # 10 contracts at 2.50 is $2,500: over 2% of $100,000
    assert "can all be lost" in failures(context(order(qty=10)))["risk_at_stop"]
    assert failures(context(order(qty=8))) == {}


def test_long_option_exposure_is_capped():
    held = [position("AAPL261120C00200000", 40, "2.25")]  # $9,000 of calls already
    assert "options_exposure" in failures(context(order(qty=8), positions=held))
    assert failures(context(order(qty=8), positions=held), max_options_pct=D(20)) == {}


def test_expired_and_expiring_contracts():
    late = datetime(2026, 11, 21, 16, 0, tzinfo=UTC)
    assert "expired" in failures(context(order(), now=late))["option"]
    expiry_day = datetime(2026, 11, 20, 16, 0, tzinfo=UTC)
    assert "expires today" in failures(context(order(), now=expiry_day))["option"]
    assert failures(context(order(), now=expiry_day), allow_same_day_expiry=True) == {}
    # closing on expiry day is always allowed
    held = [position(CALL, 1)]
    assert failures(context(order(Side.SELL), positions=held, now=expiry_day)) == {}


def test_closing_cannot_flip_a_position():
    held = [position(CALL, 2)]
    assert failures(context(order(Side.SELL, 2), positions=held)) == {}
    assert "at most that many" in failures(context(order(Side.SELL, 3), positions=held))["option"]


def test_writing_is_covered_only():
    shares = [position("AAPL", 150, "180")]
    assert failures(context(order(Side.SELL, 1), positions=shares)) == {}
    detail = failures(context(order(Side.SELL, 2), positions=shares))["option"]
    assert "200 shares" in detail and "naked" in detail
    short = [*shares, position("AAPL261120C00200000", -1)]
    assert "option" in failures(context(order(Side.SELL, 1), positions=short))
    assert (
        "turned off"
        in failures(context(order(Side.SELL, 1), positions=shares), allow_covered_options=False)[
            "option"
        ]
    )
    # a cash-secured put needs strike x 100 of buying power
    put = order(Side.SELL, 2, symbol=PUT)
    assert failures(context(put, bp="36000")) == {}
    assert "cash-secured" in failures(context(put, bp="35999"))["option"]


def test_buying_back_a_short_passes_the_sizing_checks():
    held = [position(CALL, -3), position("AAPL", 300, "180")]
    assert failures(context(order(Side.BUY, 3), positions=held), max_options_pct=D(0)) == {}


# -- the paper broker ------------------------------------------------------------------------


class Chain:
    """Prices for stocks and contracts, and a chain built from the contracts."""

    def __init__(self, **prices):
        self.prices = {k: D(str(v)) for k, v in prices.items()}

    def quote(self, instrument):
        p = self.prices[instrument.symbol]
        if instrument.option is not None:
            return Quote(instrument, p - D("0.05"), p + D("0.05"), p, NOW)
        return Quote(instrument, p, p, p, NOW)

    def bars(self, instrument, timeframe, start, end):
        return []

    def option_expirations(self, underlying):
        return sorted(
            {
                parse_occ(s).expiry.date()
                for s in self.prices
                if s != underlying and s.startswith(underlying)
            }
        )

    def option_chain(self, underlying, expiry):
        out = []
        for s, p in self.prices.items():
            if s.startswith(underlying) and s != underlying:
                if parse_occ(s).expiry.date() == expiry:
                    out.append(OptionQuote(opt(s), p - D("0.05"), p + D("0.05"), p, 10, 100))
        return out


def submit(broker, side, qty, symbol=CALL, limit=None):
    kind = OrderType.LIMIT if limit is not None else OrderType.MARKET
    lp = D(str(limit)) if limit is not None else None
    intent = OrderIntent(
        "paper:main",
        opt(symbol) if len(symbol) > 6 else Instrument(symbol),
        side,
        D(qty),
        kind,
        limit_price=lp,
    )
    return broker.submit(issue(intent, Approval("user:test", NOW, ())))


def paper(clock=lambda: NOW, **prices):
    data = Chain(**({"AAPL": 190, CALL: "2.50", PUT: "3.00"} | prices))
    return PaperBroker(data, starting_cash=D(100000), clock=clock), data


def test_paper_buys_and_sells_contracts_at_100_shares_each():
    broker, data = paper()
    o = submit(broker, Side.BUY, 2)
    assert o.status is OrderStatus.FILLED and o.avg_fill_price == D("2.55")
    assert broker.cash == D(100000) - D(510)
    (pos,) = broker.positions()
    assert pos.instrument.option is not None and pos.market_value == D(500)  # mid 2.50
    data.prices[CALL] = D("3.50")
    o = submit(broker, Side.SELL, 2)
    assert o.avg_fill_price == D("3.45") and broker.cash == D(100000) - D(510) + D(690)
    assert broker.positions() == []


def test_paper_covered_calls_hold_back_the_shares():
    broker, _ = paper()
    assert submit(broker, Side.SELL, 1).status is OrderStatus.REJECTED  # no shares
    submit(broker, Side.BUY, 150, "AAPL")
    o = submit(broker, Side.SELL, 1)
    assert o.status is OrderStatus.FILLED
    (call,) = [p for p in broker.positions() if p.instrument.option]
    assert call.quantity == -1 and call.market_value == D(-250)
    # 100 shares now cover the call; only 50 can be sold
    assert submit(broker, Side.SELL, 51, "AAPL").status is OrderStatus.REJECTED
    assert submit(broker, Side.SELL, 50, "AAPL").status is OrderStatus.FILLED
    assert submit(broker, Side.BUY, 2).status is OrderStatus.REJECTED  # would flip to long
    assert submit(broker, Side.BUY, 1).status is OrderStatus.FILLED


def test_paper_cash_secured_puts_set_cash_aside():
    broker, _ = paper()
    o = submit(broker, Side.SELL, 5, PUT)
    assert o.status is OrderStatus.FILLED
    account = broker.account()
    assert account.buying_power == account.cash - D(90000)
    assert submit(broker, Side.SELL, 1, PUT).status is OrderStatus.REJECTED


def test_paper_exercises_or_expires_contracts_held_past_expiry():
    now = [NOW]
    broker, data = paper(clock=lambda: now[0])
    submit(broker, Side.BUY, 2)
    submit(broker, Side.SELL, 1, PUT)
    data.prices["AAPL"] = D(195)
    cash = broker.cash
    now[0] = datetime(2026, 11, 23, 15, 0, tzinfo=UTC)
    # the call is exercised into 200 shares at 190; the put expires worthless
    (shares,) = broker.positions()
    assert (shares.instrument.symbol, shares.quantity, shares.avg_price) == ("AAPL", 200, 190)
    assert broker.cash == cash - D(38000)
    settled = [o for o in broker.orders() if o.intent.source in ("expiry", "exercise")]
    assert len(settled) == 3 and all(o.parent_id for o in settled)


# -- the gate, tools and results -------------------------------------------------------------


def make_gate(broker, data, journal, limits=OPTIONS):
    return OrderGate(broker, data, journal, limits, lambda t: True, clock=lambda: NOW)


def test_option_tools_and_tickets_end_to_end():
    broker, data = paper()
    journal = Journal()
    gate = make_gate(broker, data, journal)
    tools = {t.__name__: t for t in trade_tools(gate, "paper:main")}
    assert "propose_option_order" in tools
    out = tools["propose_option_order"](CALL, "buy", 2, 2.55, "earnings run-up")
    assert out["outcome"] == "submitted" and out["order"]["status"] == "filled"
    with pytest.raises(ValueError, match="propose_option_order"):
        tools["propose_order"](CALL, "buy", 1)
    with pytest.raises(ValueError, match="whole"):
        tools["propose_option_order"](CALL, "buy", 1.5, 2.5)
    limits = tools["get_risk_limits"](CALL, limit_price=2.5)
    assert limits["buy"]["max_contracts"] >= 1 and limits["options"]["max_long_premium"]
    blocked = tools["propose_option_order"](CALL, "buy", 30, 2.5)
    assert blocked["outcome"] == "blocked" and "risk_at_stop" in blocked["failed_checks"]
    data.prices[CALL] = D("3.00")
    tools["propose_option_order"](CALL, "sell", 2, 2.95)
    (trade,) = trade_results(journal).trades
    assert trade.multiplier == 100 and trade.pnl == D(80)  # 2 x 100 x (2.95 - 2.55)
    assert trade.r_multiple == D(80) / D(510)


def test_without_options_allowed_there_is_no_option_order_tool():
    broker, data = paper()
    gate = make_gate(broker, data, Journal(), RiskLimits())
    names = [t.__name__ for t in trade_tools(gate, "paper:main")]
    assert "propose_option_order" not in names


def test_written_options_and_expiry_show_in_results():
    now = [NOW]
    broker, data = paper(clock=lambda: now[0])
    journal = Journal()
    gate = OrderGate(broker, data, journal, OPTIONS, lambda t: True, clock=lambda: now[0])
    tools = {t.__name__: t for t in trade_tools(gate, "paper:main")}
    tools["propose_option_order"](PUT, "sell", 1, 2.95)
    now[0] = datetime(2026, 11, 23, 15, 0, tzinfo=UTC)
    gate.sync()
    (trade,) = trade_results(journal).trades
    assert trade.short and trade.exit == "expiry" and trade.pnl == D("295")


def test_chain_tools():
    _, data = paper(**{"AAPL261120C00200000": "1.10"})
    assert isinstance(data, OptionsDataPort)
    tools = {t.__name__: t for t in market_data_tools(data)}
    assert tools["get_option_expirations"]("aapl") == ["2026-11-20"]
    chain = tools["get_option_chain"]("AAPL", "2026-11-20", "call", 1)
    assert chain["underlying_price"] == "190" and [r["contract"] for r in chain["calls"]] == [CALL]
    assert "puts" not in chain
    assert tools["get_quote"](CALL)["bid"] == "2.45"
    with pytest.raises(ValueError):
        tools["get_option_chain"]("AAPL", "2026-11-20", "straddle")


def test_options_command(monkeypatch, capsys):
    _, data = paper()
    monkeypatch.setattr(cli.results, "open_data", lambda *a: data)
    assert cli.main(["options", "aapl"]) == 0
    out = capsys.readouterr().out
    assert "AAPL at 190, options expiring 2026-11-20" in out and CALL in out and PUT in out
    assert cli.main(["options", "AAPL", "--expiry", "2026-12-18"]) == 1


def test_the_web_desk_values_contracts():
    from opentrader.surfaces.web import Snapshot
    from opentrader.surfaces.web.parts import _positions

    held = position(CALL, 2, "2.00")
    quote = Quote(held.instrument, D("2.95"), D("3.05"), D("3.00"), NOW)
    html = _positions(Snapshot(None, [held], {CALL: quote}))
    assert "AAPL Nov 20 &#x27;26 190 call" in html and 'href="/symbol?s=AAPL"' in html
    assert "$600.00" in html and "+$200.00" in html  # 2 x 100 x 3.00, and the gain on $400


def resting(i, order_id="o1"):
    return Order(order_id, i, OrderStatus.OPEN)


def test_a_cash_secured_put_is_secured_by_cash_less_puts_already_written():
    put = order(Side.SELL, 1, symbol=PUT)  # $18,000 to set aside
    margin = context(put, equity="10000", bp="40000")  # cash $10,000, margin buying power $40,000
    assert "$10,000.00 of cash is free" in failures(margin)["option"]
    written = context(put, equity="30000", positions=[position(PUT, -1)])
    assert "after $18,000.00 for puts" in failures(written)["option"]
    waiting = context(put, equity="30000", open_orders=[resting(order(Side.SELL, 1, symbol=PUT))])
    assert "after $18,000.00 for puts" in failures(waiting)["option"]
    assert failures(context(put, equity="36000", positions=[position(PUT, -1)])) == {}


def test_shares_on_an_open_sell_cannot_also_cover_a_call():
    shares = [position("AAPL", 100, "180")]
    stop = OrderIntent(
        "paper:main", Instrument("AAPL"), Side.SELL, D(100), OrderType.STOP, stop_price=D(170)
    )
    detail = failures(context(order(Side.SELL, 1), positions=shares, open_orders=[resting(stop)]))
    assert "0 are free" in detail["option"]


def test_selling_the_shares_under_a_written_call_is_refused():
    covered = [position("AAPL", 150, "180"), position(CALL, -1)]

    def sell(qty, open_orders=()):
        i = OrderIntent(
            "paper:main", Instrument("AAPL"), Side.SELL, D(qty), OrderType.LIMIT, limit_price=D(185)
        )
        return context(
            i, positions=covered, bid="184.9", ask="185.1", open_orders=list(open_orders)
        )

    assert failures(sell(50)) == {}
    assert "buy the calls back first" in failures(sell(51))["option"]
    # an open call write counts as one written
    assert "option" in failures(
        sell(50, [resting(order(Side.SELL, 1, symbol="AAPL261120C00200000"))])
    )


def test_a_second_close_cannot_open_the_other_way():
    held = [position(CALL, 1)]
    first = resting(order(Side.SELL, 1, limit="2.50"))
    detail = failures(
        context(order(Side.SELL, 1, limit="2.45"), positions=held, open_orders=[first])
    )
    assert "at most 0, as 1 are on open orders" in detail["option"]
