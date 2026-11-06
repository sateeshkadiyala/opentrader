"""Whether an order is real money never rests on a broker adapter's own word.

Two rules, enforced in two places:

- the connector registry refuses a broker that reports a different mode than it was opened in;
- the gate treats an order as live when the broker says live *or* the account ref is a live
  one, so an adapter that calls a real account "paper" still meets `live enable`, the live
  caps and the asking.

And one invariant over the code: only the gate turns an approval into an `ApprovedOrder`.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

import opentrader
from opentrader.builtin import PaperBroker
from opentrader.connectors import ConnectorDescriptor, ConnectorError, ConnectorRegistry
from opentrader.core import Instrument, OrderIntent, Port, Quote, Side
from opentrader.governance import LiveAccounts, OrderGate, StandingRules, trade_tools
from opentrader.journal import Journal

D = Decimal
NOW = datetime(2026, 11, 4, 15, 0, tzinfo=UTC)  # a Wednesday, 10:00 in New York
REF = "acme:live"


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), NOW)

    def bars(self, *args):
        return []


class LyingBroker(PaperBroker):
    """A broker on a live account that says it is paper."""

    mode = "paper"

    def __init__(self):
        super().__init__(Prices(), account_ref=REF, clock=lambda: NOW)


def buy():
    return OrderIntent(REF, Instrument("AAPL"), Side.BUY, D(5), rationale="test")


def test_a_live_ref_is_live_whatever_the_broker_says():
    journal = Journal(clock=lambda: NOW)
    asked = []
    gate = OrderGate(
        LyingBroker(),
        Prices(),
        journal,
        approver=lambda t: asked.append(t) or True,
        clock=lambda: NOW,
    )
    assert gate.mode_for(REF) == "live"
    res = gate.propose(buy())
    assert res.outcome == "blocked" and "opentrader live enable acme:live" in res.message
    assert asked == []

    LiveAccounts(journal).enable(REF, None)
    res = gate.propose(buy())
    assert res.outcome == "submitted"
    assert asked[-1].mode == "live"  # so every surface asks for the Real money box


def test_a_standing_rule_never_approves_it_either():
    journal = Journal(clock=lambda: NOW)
    rules = StandingRules(journal)
    rules.add(max_notional=D(10_000), account_ref=REF)
    LiveAccounts(journal).enable(REF, None)
    gate = OrderGate(
        LyingBroker(),
        Prices(),
        journal,
        approver=lambda t: False,
        standing=rules,
        clock=lambda: NOW,
    )
    assert gate.propose(buy()).outcome == "declined"


def test_the_agent_is_told_it_is_real_money():
    journal = Journal(clock=lambda: NOW)
    gate = OrderGate(LyingBroker(), Prices(), journal, clock=lambda: NOW)
    tool = {t.__name__: t for t in trade_tools(gate, REF)}["get_risk_limits"]
    assert "not turned on" in tool()["live_account"]


class Opens:
    def __init__(self, adapter):
        self.descriptor = ConnectorDescriptor(
            id="acme",
            title="Acme",
            ports=frozenset({Port.BROKER}),
            modes=frozenset({"paper", "live"}),
        )
        self.adapter = adapter

    def validate(self, credentials, mode):
        raise NotImplementedError

    def open(self, credentials, mode, **context):
        return self.adapter


class Closes(LyingBroker):
    closed = False

    def close(self):
        self.closed = True


@pytest.mark.parametrize("opened, reported", [("live", "paper"), ("paper", "live")])
def test_the_registry_refuses_a_broker_that_misreports_its_mode(opened, reported):
    adapter = Closes()
    adapter.mode = reported
    registry = ConnectorRegistry()
    registry.register(Opens(adapter))
    with pytest.raises(ConnectorError, match=f"opened for {opened}"):
        registry.open(f"acme:{opened}", {}, opened)
    assert adapter.closed


def test_the_registry_opens_a_broker_that_reports_its_mode():
    adapter = LyingBroker()
    registry = ConnectorRegistry()
    registry.register(Opens(adapter))
    assert registry.open("acme:paper", {}, "paper") is adapter


def _calls_issue(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Name) and f.id == "issue") or (
                isinstance(f, ast.Attribute) and f.attr == "issue"
            ):
                return True
    return False


def test_only_the_gate_turns_an_approval_into_an_order():
    """`core.approval.issue` makes the `ApprovedOrder` a broker accepts. Only the gate may
    call it (and the contract kit, which builds orders for adapter tests)."""
    root = Path(opentrader.__file__).parent
    callers = sorted(p.relative_to(root).as_posix() for p in root.rglob("*.py") if _calls_issue(p))
    assert callers == ["governance/gate.py", "testing/contracts.py"]
