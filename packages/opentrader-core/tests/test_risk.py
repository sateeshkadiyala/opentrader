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
    assert len(report.checks) == 13 and len(report.passed_names) == 13


def test_kill_switch_from_config_or_halt_file():
    assert "kill_switch" in failures(ctx(), kill_switch=True)
    assert "kill_switch" in failures(ctx(halted=True))


def test_live_account_blocked_unless_enabled():
    assert "account_mode" in failures(ctx(mode="live"))
    assert "account_mode" not in failures(ctx(mode="live"), allow_live=True)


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
