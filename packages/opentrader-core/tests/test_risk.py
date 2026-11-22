import dataclasses
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader.core import (
    Account,
    AssetClass,
    Instrument,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
)
from opentrader.governance import CheckResult, RiskContext, RiskEngine, RiskLimits

D = Decimal
NOON_ET = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)  # Thursday, 12:00 in New York
AAPL = Instrument("AAPL")


def intent(side=Side.BUY, qty="10", symbol="AAPL", limit=None, **kw):
    kind = OrderType.LIMIT if limit is not None else OrderType.MARKET
    lp = D(str(limit)) if limit is not None else None
    return OrderIntent("paper:main", Instrument(symbol, **kw), side, D(qty), kind, limit_price=lp)


def ctx(i=None, *, price="100", equity="100000", positions=(), open_orders=(), **kw):
    i = i or intent()
    p = D(price) if price is not None else None
    defaults = dict(
        intent=i,
        mode="paper",
        account=Account("paper:main", "USD", D(equity), D(equity), D(equity)),
        positions=list(positions),
        open_orders=list(open_orders),
        quote=Quote(i.instrument, p, p, p, NOON_ET) if p is not None else None,
        orders_today=0,
        start_of_day_equity=D(equity),
        now=NOON_ET,
    )
    defaults.update(kw)
    return RiskContext(**defaults)


def failures(context, limits=None, **overrides):
    limits = dataclasses.replace(limits or RiskLimits(), **overrides)
    report = RiskEngine(limits).check(context)
    return {c.name: c.detail for c in report.failures}


def test_ordinary_order_passes_every_check():
    report = RiskEngine(RiskLimits()).check(ctx())
    assert report.passed
    assert len(report.checks) == 17 and len(report.passed_names) == 17


def test_kill_switch_from_config_or_halt_file():
    assert "kill_switch" in failures(ctx(), kill_switch=True)
    assert "kill_switch" in failures(ctx(halted=True))


def test_live_account_blocked_unless_turned_on_for_that_account():
    from opentrader.governance import LiveAccount

    on = LiveAccount("paper:main", "N1", D("1000"), 5, NOON_ET, "user:local")
    numbered = Account("paper:main", "USD", D(1), D(1), D(1), account_number="N1")
    assert "strategy on paper:main" in failures(ctx(mode="live"))["account_mode"]
    assert "account_mode" not in failures(ctx(mode="live", live=on, account=numbered))
    assert (
        "allow_live"
        in failures(ctx(mode="live", live=on, account=numbered), allow_live=False)["account_mode"]
    )
    other = dataclasses.replace(numbered, account_number="N2")
    assert "N1" in failures(ctx(mode="live", live=on, account=other))["account_mode"]
    assert "account_mode" not in failures(ctx(), allow_live=False)  # paper never needs it


def test_instrument_allow_and_block_lists():
    assert "instrument" in failures(ctx(), blocked_symbols=frozenset({"AAPL"}))
    assert "instrument" in failures(ctx(), symbols=frozenset({"MSFT"}))
    assert "instrument" not in failures(ctx(), symbols=frozenset({"AAPL"}))
    crypto = intent(symbol="BTC-USD", asset_class=AssetClass.CRYPTO)
    assert "instrument" in failures(ctx(crypto))


def test_market_hours_only_when_enforced():
    evening = datetime(2026, 10, 15, 23, 0, tzinfo=UTC)  # 19:00 in New York
    saturday = datetime(2026, 10, 17, 16, 0, tzinfo=UTC)
    assert "market_hours" not in failures(ctx(now=evening))
    assert "market_hours" in failures(ctx(now=evening), market_hours_only=True)
    assert "market_hours" in failures(ctx(now=saturday), market_hours_only=True)
    assert "market_hours" not in failures(ctx(), market_hours_only=True)


def test_needs_a_quote():
    f = failures(ctx(price=None))
    assert "no quote" in f["price"] and "order_notional" in f


def test_limit_price_band():
    assert "price" in failures(ctx(intent(limit=120)))
    assert "price" not in failures(ctx(intent(limit=103)))


def test_order_notional_and_buying_power():
    big = ctx(intent(qty="200"), equity="1000000")  # $20,000 order
    assert "over the $10,000.00" in failures(big)["order_notional"]
    poor = ctx(intent(qty="10"), equity="500")
    assert "buying_power" in failures(poor)


def test_position_size_counts_what_is_already_held():
    held = Position("paper:main", AAPL, D("200"), D("100"), D("20000"))
    f = failures(ctx(intent(qty="60"), positions=[held]))  # 20k held + 6k = 26%
    assert "26.0%" in f["position_size"]
    assert "position_size" not in failures(ctx(intent(side=Side.SELL, qty="60"), positions=[held]))


def test_open_positions_limit_only_for_new_symbols():
    positions = [Position("paper:main", Instrument(s), D(1), D(1), D(1)) for s in "ABC"]
    assert "open_positions" in failures(ctx(positions=positions), max_open_positions=3)
    adding = [*positions[:2], Position("paper:main", AAPL, D(1), D(1), D(100))]
    assert "open_positions" not in failures(ctx(positions=adding), max_open_positions=3)


def test_orders_per_day():
    assert "orders_per_day" in failures(ctx(orders_today=20))


def test_daily_loss_blocks_buys_not_sells():
    down = dict(equity="96000", start_of_day_equity=D("100000"))
    assert "down 4.0%" in failures(ctx(**down))["daily_loss"]
    held = Position("paper:main", AAPL, D("10"), D("100"), D("1000"))
    assert "daily_loss" not in failures(ctx(intent(side=Side.SELL), positions=[held], **down))


def test_duplicate_open_order():
    same = Order("o1", intent(limit=99), OrderStatus.OPEN)
    assert "o1" in failures(ctx(intent(limit=99), open_orders=[same]))["duplicate"]
    assert "duplicate" not in failures(ctx(intent(limit=98), open_orders=[same]))


def test_extra_rules_add_but_a_broken_rule_blocks():
    def no_fridays(c, limits):
        return CheckResult("no_fridays", c.now.weekday() != 4)

    def broken(c, limits):
        raise RuntimeError("oops")

    report = RiskEngine(RiskLimits(), [no_fridays, broken]).check(ctx())
    assert report.passed_names[-1] == "no_fridays"
    assert [c.name for c in report.failures] == ["broken"]


def test_limits_from_toml(tmp_path):
    path = tmp_path / "risk.toml"
    path.write_text(
        'max_order_notional = 2500\nsymbols = ["aapl", "msft"]\nmarket_hours_only = true\n'
    )
    limits = RiskLimits.load(path)
    assert limits.max_order_notional == D("2500")
    assert limits.symbols == frozenset({"AAPL", "MSFT"})
    assert limits.market_hours_only is True
    assert RiskLimits.load(tmp_path / "missing.toml") == RiskLimits()


def test_limits_reject_unknown_or_mistyped_settings():
    with pytest.raises(ValueError, match="unknown risk settings: max_oder"):
        RiskLimits.from_mapping({"max_oder": 1})
    with pytest.raises(ValueError, match="true or false"):
        RiskLimits.from_mapping({"kill_switch": "no"})


def test_nan_quote_counts_as_no_quote():
    nan = D("NaN")
    i = intent()
    f = failures(ctx(i, quote=Quote(i.instrument, nan, nan, nan, NOON_ET)))
    assert "no quote" in f["price"]


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"max_order_notional": True}, "must be a number"),
        ({"max_order_notional": "lots"}, "must be a number"),
        ({"max_position_pct": -5}, "zero or more"),
        ({"max_open_positions": 2.5}, "whole number"),
    ],
)
def test_limits_reject_bad_numbers(settings, message):
    with pytest.raises(ValueError, match=message):
        RiskLimits.from_mapping(settings)


def test_hard_limits_cap_what_settings_can_loosen():
    with pytest.raises(ValueError, match="max_position_pct can be at most 100"):
        RiskLimits.from_mapping({"max_position_pct": 150})
    with pytest.raises(ValueError, match="hard limit"):
        RiskLimits(price_band_pct=D(21))
    assert RiskLimits.from_mapping({"max_daily_loss_pct": 50}).max_daily_loss_pct == 50


def test_market_closed_dates_parse_from_toml(tmp_path):
    path = tmp_path / "risk.toml"
    path.write_text('market_hours_only = true\nmarket_closed_dates = [2026-10-15, "2026-12-31"]\n')
    limits = RiskLimits.load(path)
    assert {d.isoformat() for d in limits.market_closed_dates} == {"2026-10-15", "2026-12-31"}
    assert "market_hours" in failures(ctx(), limits)
    assert limits.describe()["market_closed_dates"] == "2026-10-15, 2026-12-31"
    assert RiskLimits().describe()["blocked_symbols"] == "none"
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        RiskLimits.from_mapping({"market_closed_dates": ["soon"]})


def test_old_quotes_block_while_the_market_is_open():
    old = Quote(AAPL, D(100), D(100), D(100), datetime(2026, 10, 15, 15, 30, tzinfo=UTC))
    assert "30 minutes old" in failures(ctx(quote=old))["quote_age"]
    assert "quote_age" not in failures(ctx(quote=old), max_quote_age_minutes=45)
    assert "quote_age" not in failures(ctx(quote=old), check_quote_age=False)
    saturday = datetime(2026, 10, 17, 16, 0, tzinfo=UTC)
    report = RiskEngine(RiskLimits()).check(ctx(quote=old, now=saturday))
    assert next(c for c in report.checks if c.name == "quote_age").detail.startswith(
        "market closed"
    )


def test_a_quote_exactly_at_the_age_limit_is_too_old():
    # IBKR stamps a delayed quote exactly 15 minutes old; that must not pass the 15 limit
    delayed = Quote(AAPL, D(100), D(100), D(100), datetime(2026, 10, 15, 15, 45, tzinfo=UTC))
    assert "15 minutes old" in failures(ctx(quote=delayed))["quote_age"]
    assert "quote_age" not in failures(ctx(quote=delayed), max_quote_age_minutes=16)


def test_quote_age_tightens_and_has_a_hard_cap():
    with pytest.raises(ValueError, match="hard limit"):
        RiskLimits(max_quote_age_minutes=600)
    loose = RiskLimits(check_quote_age=False, max_quote_age_minutes=60)
    tight = loose.tightened({"check_quote_age": True, "max_quote_age_minutes": 5})
    assert tight.check_quote_age and tight.max_quote_age_minutes == 5
    assert not loose.tightened({"check_quote_age": False}).check_quote_age
    assert RiskLimits().tightened({"check_quote_age": False}).check_quote_age


def test_a_single_symbol_string_is_refused_not_split_into_letters():
    for name in ("blocked_symbols", "symbols", "asset_classes", "market_closed_dates"):
        with pytest.raises(ValueError, match="must be a list"):
            RiskLimits.from_mapping({name: "TSLA"})
        with pytest.raises(ValueError, match="must be a list"):
            RiskLimits().tightened({name: "TSLA"})
    assert RiskLimits.from_mapping({"blocked_symbols": ["tsla"]}).blocked_symbols == {"TSLA"}


def test_asset_classes_that_do_not_overlap_are_an_error_not_a_silent_block():
    with pytest.raises(ValueError, match="do not overlap"):
        RiskLimits().tightened({"asset_classes": ["crypto"]})
    empty = RiskLimits(asset_classes=frozenset())
    assert empty.describe()["asset_classes"] == "none"


def bracketed(stop=None, target=None, qty="10", limit=None):
    i = intent(qty=qty, limit=limit)
    return dataclasses.replace(
        i,
        stop_loss=D(stop) if stop else None,
        take_profit=D(target) if target else None,
    )


def test_risk_at_the_stop_is_measured_against_equity():
    # 100 shares, entry 100, stop 97: $300 at risk on $100,000 is 0.3%
    report = RiskEngine(RiskLimits()).check(ctx(bracketed("97", qty="100")))
    detail = next(c.detail for c in report.checks if c.name == "risk_at_stop")
    assert report.passed and detail == "risks $300.00 (0.30% of equity)"
    # 100 shares with a stop at 70 risk $3,000, 3% of equity, over the 2% default
    assert "the limit is 2%" in failures(ctx(bracketed("70", qty="100")))["risk_at_stop"]
    assert "risk_at_stop" not in failures(ctx(bracketed("70", qty="100")), max_risk_per_trade_pct=5)


def test_bracket_prices_must_sit_either_side_of_the_entry():
    assert "not below the entry" in failures(ctx(bracketed("100")))["risk_at_stop"]
    assert "not above the entry" in failures(ctx(bracketed("95", "99")))["risk_at_stop"]
    # a limit entry is measured from the limit, not the quote
    assert "risk_at_stop" not in failures(ctx(bracketed("95", "110", limit="98")))


def test_a_stop_loss_can_be_required():
    assert "risk_at_stop" not in failures(ctx())
    assert "need a stop-loss" in failures(ctx(), require_stop_loss=True)["risk_at_stop"]
    tight = RiskLimits().tightened({"require_stop_loss": True, "max_risk_per_trade_pct": 1})
    assert tight.require_stop_loss and tight.max_risk_per_trade_pct == 1
    with pytest.raises(ValueError, match="hard limit"):
        RiskLimits(max_risk_per_trade_pct=D(30))


def test_sell_stops_must_sit_below_the_quote():
    stop = OrderIntent("paper:main", AAPL, Side.SELL, D(5), OrderType.STOP, stop_price=D(101))
    assert "would trigger at once" in failures(ctx(stop))["price"]
    ok = dataclasses.replace(stop, stop_price=D(95))
    assert "price" not in failures(ctx(ok))


def test_stop_orders_at_different_prices_are_not_duplicates():
    resting = OrderIntent("paper:main", AAPL, Side.SELL, D(5), OrderType.STOP, stop_price=D(95))
    open_order = Order("o1", resting, OrderStatus.OPEN)
    new = dataclasses.replace(resting, stop_price=D(90))
    assert "duplicate" not in failures(ctx(new, open_orders=[open_order]))
    assert "duplicate" in failures(ctx(resting, open_orders=[open_order]))


def test_bracket_intent_rules():
    with pytest.raises(ValueError, match="only be attached to a buy"):
        OrderIntent("p", AAPL, Side.SELL, D(1), stop_loss=D(90))
    with pytest.raises(ValueError, match="below the take-profit"):
        OrderIntent("p", AAPL, Side.BUY, D(1), stop_loss=D(110), take_profit=D(100))
    with pytest.raises(ValueError, match="market or limit entry"):
        OrderIntent("p", AAPL, Side.BUY, D(1), OrderType.STOP, stop_price=D(1), stop_loss=D(1))


def test_riskfile_edits_keep_comments_and_other_keys(tmp_path):
    from opentrader.governance import riskfile

    path = tmp_path / "risk.toml"
    path.write_text(
        "# mine\n"
        "blocked_symbols = [\n  'GME', # meme\n  'AMC',\n]\n"
        'symbols = ["A#B"]   # a symbol with a hash\n'
        "max_daily_loss_pct = 3.0\n"
    )
    plan = riskfile.plan_change(
        path, {"blocked_symbols": "GME, AMC, BBBY", "symbols": "A#B", "max_daily_loss_pct": "2.5"}
    )
    assert [(c.name, c.looser) for c in plan.changes] == [
        ("blocked_symbols", False),
        ("max_daily_loss_pct", False),
    ]
    assert riskfile.save(path, plan) is True
    text = path.read_text()
    assert text.startswith("# mine\nblocked_symbols = [")
    assert 'symbols = ["A#B"]   # a symbol with a hash\n' in text
    assert "max_daily_loss_pct = 2.5\n" in text
    limits = RiskLimits.load(path)
    assert limits.blocked_symbols == {"GME", "AMC", "BBBY"} and limits.symbols == {"A#B"}


def test_riskfile_says_which_changes_loosen():
    from opentrader.governance.riskfile import _looser

    now = RiskLimits(symbols=frozenset({"AAPL"}))
    for name, value, looser in (
        ("max_order_notional", Decimal(20000), True),
        ("max_order_notional", Decimal(500), False),
        ("kill_switch", True, False),
        ("require_stop_loss", True, False),
        ("allow_covered_options", False, False),
        ("allow_same_day_expiry", True, True),
        ("symbols", frozenset(), True),
        ("symbols", frozenset({"AAPL", "MSFT"}), True),
        ("blocked_symbols", frozenset({"GME"}), False),
    ):
        new = dataclasses.replace(now, **{name: value})
        assert _looser(now, name, new) is looser, (name, value)


def test_orders_that_only_reduce_skip_the_per_order_cap():
    held = Position("paper:main", AAPL, D("300"), D("100"), D("30000"))
    close = ctx(intent(side=Side.SELL, qty="300"), positions=[held])  # $30,000 sell
    assert "order_notional" not in failures(close)
    # selling more than is held opens a short: capped as usual
    assert "order_notional" in failures(ctx(intent(side=Side.SELL, qty="301"), positions=[held]))
    # an open sell of the same shares already takes them: a second one could go short
    resting = Order("o1", intent(side=Side.SELL, qty="300", limit=101), OrderStatus.OPEN)
    again = ctx(intent(side=Side.SELL, qty="300"), positions=[held], open_orders=[resting])
    assert "over the $10,000.00" in failures(again)["order_notional"]
    # a bracket's stop and target legs take the shares once
    legs = [
        dataclasses.replace(
            resting,
            order_id=leg,
            parent_id="buy1",
            intent=intent(side=Side.SELL, qty="100", limit=101),
        )
        for leg in ("stop1", "target1")
    ]
    rest = ctx(intent(side=Side.SELL, qty="200"), positions=[held], open_orders=legs)
    assert "order_notional" not in failures(rest)
    assert "order_notional" in failures(
        dataclasses.replace(rest, intent=intent(side=Side.SELL, qty="201"))
    )


def test_daily_loss_lets_a_short_be_bought_back_but_no_more():
    down = dict(equity="96000", start_of_day_equity=D("100000"))
    short = Position("paper:main", AAPL, D("-10"), D("100"), D("-1000"))
    assert "daily_loss" not in failures(ctx(intent(qty="10"), positions=[short], **down))
    assert "daily_loss" in failures(ctx(intent(qty="11"), positions=[short], **down))
    cover = Order("o1", intent(qty="10", limit=99), OrderStatus.OPEN)
    twice = ctx(intent(qty="10"), positions=[short], open_orders=[cover], **down)
    assert "daily_loss" in failures(twice)


def test_the_price_band_only_catches_limits_that_would_trade_at_once():
    held = Position("paper:main", AAPL, D("10"), D("90"), D("900"))
    target = ctx(intent(side=Side.SELL, limit=120), positions=[held])  # a target 20% up
    assert "price" not in failures(target)
    assert "band" in failures(ctx(intent(side=Side.SELL, limit=80), positions=[held]))["price"]
    assert "price" not in failures(ctx(intent(limit=80)))  # a buy waiting 20% down
    assert "band" in failures(ctx(intent(limit=120)))["price"]


SATURDAY = datetime(2026, 10, 17, 16, 0, tzinfo=UTC)


def detail(context, name, limits=None):
    report = RiskEngine(limits or RiskLimits()).check(context)
    return next(c for c in report.checks if c.name == name)


def test_a_market_order_into_a_wide_spread_is_refused():
    wide = Quote(AAPL, D("95"), D("105"), D("100"), NOON_ET)  # a 10% spread
    assert "the spread is 10.0%" in failures(ctx(quote=wide))["price"]
    assert "use a limit order" in failures(ctx(quote=wide))["price"]
    assert "price" not in failures(ctx(quote=wide), max_spread_pct=D(12))
    assert "price" not in failures(ctx(intent(limit="100"), quote=wide))  # a limit is fine
    tight = Quote(AAPL, D("99.9"), D("100.1"), D("100"), NOON_ET)
    assert detail(ctx(quote=tight), "price").detail == "quote 100.1"


def test_a_market_buy_with_no_ask_says_it_priced_on_the_last_trade():
    no_ask = Quote(AAPL, D("99"), None, D("100"), NOON_ET)
    assert detail(ctx(quote=no_ask), "price").detail == "no ask; priced on the last trade 100"


def test_a_market_buy_while_closed_is_checked_above_the_quote():
    weekend = ctx(
        intent(qty="96"), now=SATURDAY, quote=Quote(AAPL, D(100), D(100), D(100), SATURDAY)
    )
    # 96 at $100 is $9,600, under the $10,000 an order; 5% above the quote it's $10,080
    assert "$10,080.00 is over" in failures(weekend)["order_notional"]
    check = detail(weekend, "price")
    assert check.passed and "fills at the open: checked at 105.00, 5% above" in check.detail
    assert "order_notional" not in failures(weekend, market_gap_pct=D(0))
    open_now = ctx(intent(qty="96"))
    assert "order_notional" not in failures(open_now)
    # limits, sells and crypto aren't cushioned
    assert "order_notional" not in failures(ctx(intent(qty="96", limit="100"), now=SATURDAY))
    btc = intent(qty="0.096", symbol="BTC/USD", asset_class=AssetClass.CRYPTO)
    crypto = ctx(btc, price="100000", now=SATURDAY)
    assert RiskEngine(RiskLimits()).priced(crypto).gap_pct == 0


def test_the_sizing_tool_uses_the_same_cushion():
    from opentrader.governance.risk import max_buy_shares

    weekend = ctx(intent(qty="1"), now=SATURDAY)
    out = max_buy_shares(weekend, RiskLimits())
    assert out["max_shares"] == 95 and out["priced_at"] == D("105.00")
    assert out["priced_from"].startswith("the live quote plus 5%")
    wide = ctx(quote=Quote(AAPL, D("95"), D("105"), D("100"), NOON_ET))
    assert max_buy_shares(wide, RiskLimits())["error"].startswith("the spread is 10.0%")


def test_a_playbook_can_only_raise_the_cushion_and_narrow_the_spread():
    base = RiskLimits()
    assert base.tightened({"market_gap_pct": 10}).market_gap_pct == 10
    assert base.tightened({"market_gap_pct": 1}).market_gap_pct == 5
    assert base.tightened({"max_spread_pct": 1}).max_spread_pct == 1
    assert base.tightened({"max_spread_pct": 9}).max_spread_pct == 2
    with pytest.raises(ValueError, match="market_gap_pct can be at most 100"):
        RiskLimits.from_mapping({"market_gap_pct": 101})
    with pytest.raises(ValueError, match="max_spread_pct can be at most 50"):
        RiskLimits.from_mapping({"max_spread_pct": 51})


def test_a_closed_market_buys_stop_and_target_are_checked_against_the_price_now():
    from opentrader.governance.risk import max_buy_shares

    def weekend(stop=None, target=None):
        i = dataclasses.replace(
            intent(qty="5"),
            stop_loss=D(stop) if stop else None,
            take_profit=D(target) if target else None,
        )
        return ctx(i, now=SATURDAY, quote=Quote(AAPL, D(100), D(100), D(100), SATURDAY))

    # a stop above today's $100 would sell at once; the cushion (checked at $105) hid it
    assert "stop-loss 102 is not below the entry 100" in failures(weekend("102"))["risk_at_stop"]
    assert max_buy_shares(weekend("102"), RiskLimits())["error"].startswith("stop-loss 102")
    # a target above today's price is fine, though under the cushioned $105
    assert "risk_at_stop" not in failures(weekend("95", "104"))
    # the risk at the stop is still measured from the cushioned entry: 5 x ($105 - $95)
    assert detail(weekend("95"), "risk_at_stop").detail.startswith("risks $50.00")


def test_an_open_market_buy_waiting_for_the_open_counts_at_the_cushioned_price():
    from opentrader.governance.risk import max_buy_shares

    waiting = Order("o1", intent(qty="120"), OrderStatus.OPEN)  # placed last night
    weekend = ctx(
        intent(qty="120"),
        now=SATURDAY,
        quote=Quote(AAPL, D(100), D(100), D(100), SATURDAY),
        open_orders=[waiting],
    )
    # two buys of 120 at $105 are 25.2% of equity, as one buy of 240 would be
    assert "would be 25.2% of equity" in failures(weekend)["position_size"]
    out = max_buy_shares(weekend, RiskLimits(max_order_notional=D(100000)))
    assert out["max_shares"] == 118 and out["limited_by"] == "max_position_value"
