from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from opentrader.core import Side
from opentrader.governance import HARD_MAX_AUTO_NOTIONAL, StandingRule, StandingRules
from opentrader.journal import Journal

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)
DAY = datetime(2026, 10, 15, 4, 0, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def store():
    clock = Clock()
    return StandingRules(Journal(clock=clock), clock=clock), clock


def order(rules, notional="400", symbol="AAPL", side=Side.BUY, mode="paper", account="paper:main"):
    return rules.match(
        mode=mode,
        account_ref=account,
        symbol=symbol,
        side=side,
        notional=D(notional) if notional is not None else None,
        day_start=DAY,
    )


def test_a_rule_covers_only_what_it_says():
    rules, _ = store()
    rule = rules.add(D(500), symbols=["aapl"], sides=[Side.BUY], account_ref="alpaca:paper")
    assert rule.symbols == {"AAPL"}
    assert order(rules, account="alpaca:paper") == rule
    assert order(rules, "501", account="alpaca:paper") is None
    assert order(rules, symbol="MSFT", account="alpaca:paper") is None
    assert order(rules, side=Side.SELL, account="alpaca:paper") is None
    assert order(rules, account="paper:main") is None
    assert order(rules, notional=None, account="alpaca:paper") is None


def test_live_accounts_are_never_covered():
    rules, _ = store()
    rules.add(D(500))
    assert order(rules, mode="live") is None


def test_hard_cap_and_bad_values_are_refused():
    rules, _ = store()
    with pytest.raises(ValueError, match="hard limit"):
        rules.add(HARD_MAX_AUTO_NOTIONAL + 1)
    for bad in (D(0), D(-5), D("NaN")):
        with pytest.raises(ValueError):
            rules.add(bad)
    with pytest.raises(ValueError):
        rules.add(D(5), max_per_day=0)
    with pytest.raises(ValueError):
        rules.add(D(5), expires_at=NOW - timedelta(seconds=1))
    with pytest.raises(ValueError):
        rules.add(D(5), sides=[])
    assert rules.records() == []


def test_revoke_and_expiry_are_replayed_from_the_journal():
    rules, clock = store()
    keep = rules.add(D(500), note="small paper trades")
    gone = rules.add(D(100))
    short = rules.add(D(50), expires_at=NOW + timedelta(hours=1))
    rules.revoke(gone.rule_id)
    with pytest.raises(KeyError, match="already revoked"):
        rules.revoke(gone.rule_id)
    with pytest.raises(KeyError, match="no standing rule"):
        rules.revoke("r-nope")
    clock.now = NOW + timedelta(hours=2)
    again = StandingRules(rules.journal, clock=clock)
    status = {r.rule.rule_id: r.status for r in again.records()}
    assert status == {keep.rule_id: "active", gone.rule_id: "revoked", short.rule_id: "expired"}
    assert again.active() == [keep]
    with pytest.raises(KeyError, match="already expired"):
        again.revoke(short.rule_id)


def test_rules_round_trip_through_the_payload():
    rule = StandingRule(
        "r-1",
        D("250.50"),
        NOW,
        symbols=frozenset({"AAPL"}),
        sides=frozenset({Side.SELL}),
        account_ref="alpaca:paper",
        max_per_day=2,
        expires_at=NOW + timedelta(days=1),
        note="n",
    )
    assert StandingRule.from_payload(rule.to_payload()) == rule
    assert "sells only" in rule.describe() and "at most 2 a day" in rule.describe()


def test_a_rule_can_be_limited_to_one_playbook():
    rules, _ = store()
    rule = rules.add(D(500), playbook="swing")
    assert "from the swing playbook" in rule.describe()
    assert StandingRule.from_payload(rule.to_payload()).playbook == "swing"
    assert (
        rules.match(
            mode="paper",
            account_ref="a",
            symbol="X",
            side=Side.BUY,
            notional=D(1),
            day_start=DAY,
            playbook="swing",
        )
        == rule
    )
    for other in (None, "scalp"):
        assert (
            rules.match(
                mode="paper",
                account_ref="a",
                symbol="X",
                side=Side.BUY,
                notional=D(1),
                day_start=DAY,
                playbook=other,
            )
            is None
        )
