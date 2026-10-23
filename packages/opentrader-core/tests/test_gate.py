import dataclasses
import json
from datetime import UTC, datetime
from decimal import Decimal

from opentrader.builtin import PaperBroker
from opentrader.core import Instrument, OrderIntent, OrderStatus, OrderType, Quote, Side
from opentrader.governance import GATE_APPROVED, OrderGate, RiskLimits, trade_tools
from opentrader.journal import Journal
from opentrader.models import AssistantTurn, ToolCall
from opentrader.runtime import Engine, Session, TierPolicy
from opentrader.tools import ToolRegistry

D = Decimal
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)


class Prices:
    def __init__(self, **prices):
        self.prices = {k: D(str(v)) for k, v in prices.items()}

    def quote(self, instrument):
        p = self.prices[instrument.symbol]
        return Quote(instrument, p, p, p, NOW)

    def bars(self, instrument, timeframe, start, end):
        return []


class Approver:
    def __init__(self, answer=True):
        self.answer = answer
        self.tickets = []

    def __call__(self, ticket):
        self.tickets.append(ticket)
        return self.answer


def setup(answer=True, limits=None, halt_path=None, **prices):
    data = Prices(**(prices or {"AAPL": 100}))
    broker = PaperBroker(data, clock=lambda: NOW)
    journal = Journal(clock=lambda: NOW)
    approver = Approver(answer)
    gate = OrderGate(
        broker, data, journal, limits, approver, halt_path=halt_path, clock=lambda: NOW
    )
    return gate, broker, journal, approver


def buy(qty="10", limit=None, symbol="AAPL"):
    kind = OrderType.LIMIT if limit is not None else OrderType.MARKET
    lp = D(str(limit)) if limit is not None else None
    return OrderIntent(
        "paper:main", Instrument(symbol), Side.BUY, D(qty), kind, limit_price=lp, rationale="test"
    )


def kinds(journal, ticket_id):
    return [e.kind for e in journal.events(ticket_id=ticket_id)]


def test_approved_order_fills_and_every_step_is_journaled():
    gate, broker, journal, approver = setup()
    res = gate.propose(buy())
    assert res.outcome == "submitted" and res.order.status is OrderStatus.FILLED
    [ticket] = approver.tickets
    assert ticket.est_notional == D("1000") and ticket.report.passed
    assert kinds(journal, res.ticket_id) == ["proposal", "risk_check", "approval", "order", "fill"]
    assert broker.positions()[0].quantity == D("10")
    approval = journal.events(kind="approval")[0].payload["approval"]
    assert approval["approved_by"] == "user:local" and "kill_switch" in approval["checks_passed"]


def test_blocked_order_never_reaches_the_user_or_broker():
    gate, broker, journal, approver = setup()
    res = gate.propose(buy(qty="500"))  # $50,000 against a $10,000 per-order limit
    assert res.outcome == "blocked" and "order_notional" in res.message
    assert approver.tickets == [] and broker.orders() == []
    assert kinds(journal, res.ticket_id) == ["proposal", "risk_check"]


def test_declined_ticket_places_nothing():
    gate, broker, journal, _ = setup(answer=False)
    res = gate.propose(buy())
    assert res.outcome == "declined" and broker.orders() == []
    assert kinds(journal, res.ticket_id)[-1] == "decline"


def test_no_approver_means_no_order():
    gate, broker, _, _ = setup()
    gate.approver = None
    assert gate.propose(buy()).outcome == "no_approver" and broker.orders() == []


def test_halt_file_blocks_orders(tmp_path):
    halt = tmp_path / "HALT"
    halt.touch()
    gate, _, _, _ = setup(halt_path=halt)
    assert "kill_switch" in gate.propose(buy()).message


def test_orders_per_day_counts_approved_orders():
    gate, _, _, _ = setup(limits=RiskLimits(max_orders_per_day=1, max_position_pct=D(100)))
    assert gate.propose(buy("1")).outcome == "submitted"
    assert "orders_per_day" in gate.propose(buy("1")).message


def test_resting_limit_order_fill_is_synced_to_the_journal():
    gate, broker, journal, _ = setup()
    res = gate.propose(buy(limit=98))
    assert res.order.status is OrderStatus.OPEN
    assert gate.sync() == []
    gate.data.prices["AAPL"] = D("97")
    [filled] = gate.sync()
    assert filled.status is OrderStatus.FILLED
    assert kinds(journal, res.ticket_id)[-2:] == ["order", "fill"]
    assert gate.sync() == []


def test_two_processes_syncing_one_fill_journal_it_once(tmp_path):
    """The web UI's sync and the run loop's, on one journal file, at the same moment."""
    import threading

    from opentrader.core import Account, Order

    path = tmp_path / "journal.db"
    intent = OrderIntent(
        "paper:main", Instrument("AAPL"), Side.BUY, D(10), OrderType.LIMIT, limit_price=D(100)
    )
    Journal(path).record(
        "order",
        {"order": Order("o-1", intent, OrderStatus.OPEN)},
        account_ref="paper:main",
        ticket_id="t-1",
        order_id="o-1",
    )

    class Broker:
        def account(self):
            return Account("paper:main", "USD", D(9000), D(10000), D(10000))

        def orders(self, status=None):
            return [Order("o-1", intent, OrderStatus.FILLED, D(10), D(100))]

    ui, run = Journal(path, check_same_thread=False), Journal(path, check_same_thread=False)
    ui_gate, run_gate = OrderGate(Broker(), None, ui), OrderGate(Broker(), None, run)
    read = ui.events
    other = threading.Thread(target=run_gate.sync)

    def events(*args, **kw):
        found = read(*args, **kw)
        if kw.get("order_id") == "o-1" and kw.get("limit") == 1 and not other.is_alive():
            other.start()  # the run loop's sync, right after the UI's read
            other.join(0.5)
        return found

    ui.events = events
    ui_gate.sync()
    other.join(10)
    fills = Journal(path).events(kind="fill", order_id="o-1")
    assert len(fills) == 1


def test_cancel_is_journaled_under_the_ticket():
    gate, _, journal, _ = setup()
    res = gate.propose(buy(limit=98))
    gate.cancel(res.order.order_id)
    assert journal.events(ticket_id=res.ticket_id)[-1].payload["order"]["status"] == "canceled"


def test_start_of_day_equity_is_snapshotted_once():
    gate, _, journal, _ = setup()
    gate.propose(buy("1"))
    gate.propose(buy("2"))
    assert journal.count("equity_snapshot") == 1


# -- the trade tool inside the agent loop ------------------------------------------------


class ScriptedGateway:
    def __init__(self, turns):
        self.turns = list(turns)

    def complete(self, *, model, messages, tools=None, **settings):
        return self.turns.pop(0)


def propose_call(**args):
    return ToolCall("c1", "propose_order", args, json.dumps(args))


def run_agent(gate, args, policy_approver=None):
    reg = ToolRegistry()
    reg.register_all(trade_tools(gate, "paper:main"))
    gw = ScriptedGateway([AssistantTurn(None, (propose_call(**args),)), AssistantTurn("done")])
    policy = TierPolicy(approver=policy_approver, gate_approved=GATE_APPROVED)
    session = Session(model="fake:model")
    result = Engine(gw, reg, policy).run(session, "buy some apple")
    return result, json.loads(next(m for m in session.messages if m["role"] == "tool")["content"])


def test_agent_proposal_goes_through_the_gate_ticket():
    gate, broker, _, approver = setup()
    result, tool_msg = run_agent(gate, {"symbol": "aapl", "side": "buy", "quantity": 3})
    assert result.tool_runs[0].decision.decided_by == "gate"
    assert tool_msg["result"]["outcome"] == "submitted"
    assert tool_msg["result"]["order"]["status"] == "filled"
    assert len(approver.tickets) == 1 and broker.positions()[0].quantity == D("3")


def test_agent_sees_why_an_order_was_blocked():
    gate, broker, _, _ = setup()
    _, tool_msg = run_agent(gate, {"symbol": "AAPL", "side": "buy", "quantity": 1000})
    assert tool_msg["result"]["outcome"] == "blocked"
    assert "order_notional" in tool_msg["result"]["failed_checks"]
    assert broker.orders() == []


def test_bad_arguments_come_back_as_errors():
    gate, broker, _, _ = setup()
    _, tool_msg = run_agent(gate, {"symbol": "AAPL", "side": "hold", "quantity": 1})
    assert tool_msg["ok"] is False and "hold" in tool_msg["result"]
    assert broker.orders() == []


def test_cancel_tool_still_needs_the_users_yes():
    gate, broker, _, _ = setup()
    order = gate.propose(buy(limit=98)).order
    reg = ToolRegistry()
    reg.register_all(trade_tools(gate, "paper:main"))
    cancel = ToolCall("c2", "cancel_order", {"order_id": order.order_id}, "")
    gw = ScriptedGateway([AssistantTurn(None, (cancel,)), AssistantTurn("ok")])
    policy = TierPolicy(approver=lambda spec, call: False, gate_approved=GATE_APPROVED)
    result = Engine(gw, reg, policy).run(Session(model="m"), "cancel it")
    assert result.tool_runs[0].decision.reason == "declined by the user"
    assert broker.orders()[0].status is OrderStatus.OPEN


# -- regressions from the phase 0 review --------------------------------------------------


def test_cancelling_a_filled_order_does_not_journal_the_fill_again():
    gate, _, journal, _ = setup()
    order = gate.propose(buy("1")).order
    gate.cancel(order.order_id)
    gate.cancel(order.order_id)
    gate.sync()
    assert journal.count("fill") == 1 and journal.count("order") == 1


def test_resting_buys_count_toward_position_size_and_open_positions():
    limits = RiskLimits(max_position_pct=D(25), max_open_positions=2, max_order_notional=D(50_000))
    gate, _, _, _ = setup(limits=limits, AAPL=100, MSFT=100, NVDA=100)
    assert gate.propose(buy("200", limit=97)).outcome == "submitted"  # $19,400 resting, 19%
    assert "position_size" in gate.propose(buy("100", limit=96)).message  # would be 29%
    assert gate.propose(buy("10", limit=97, symbol="MSFT")).outcome == "submitted"
    assert "open_positions" in gate.propose(buy("10", limit=97, symbol="NVDA")).message


def test_sync_takes_the_opening_equity_snapshot():
    gate, _, journal, _ = setup()
    gate.sync()
    assert journal.count("equity_snapshot") == 1
    gate.propose(buy("1"))
    assert journal.count("equity_snapshot") == 1


# -- standing approval rules -----------------------------------------------------------------


def with_rules(limits=None, **prices):
    from opentrader.governance import StandingRules

    gate, broker, journal, approver = setup(limits=limits, **prices)
    gate.standing = StandingRules(journal, clock=lambda: NOW)
    shown = []
    gate.on_auto_approve = lambda ticket, rule: shown.append((ticket, rule))
    return gate, broker, journal, approver, shown


def test_a_standing_rule_approves_without_asking():
    gate, broker, journal, approver, shown = with_rules()
    rule = gate.standing.add(D(1000))
    res = gate.propose(buy())  # $1,000 at 100
    assert res.outcome == "submitted" and res.approved_by == f"rule:{rule.rule_id}"
    assert "auto-approved" in res.message and approver.tickets == []
    assert [r for _, r in shown] == [rule]
    approval = journal.events(kind="approval")[0].payload["approval"]
    assert approval["approved_by"] == f"rule:{rule.rule_id}" and "$1,000.00" in approval["note"]
    assert gate.propose(buy(qty="11")).approved_by == "user:local"  # over the rule's limit
    assert len(approver.tickets) == 1


def test_a_rule_never_waves_through_a_blocked_order(tmp_path):
    gate, broker, _, approver, shown = with_rules()
    gate.standing.add(D(25_000))
    res = gate.propose(buy(qty="150"))  # $15,000 against the $10,000 per-order limit
    assert res.outcome == "blocked" and shown == [] and broker.orders() == []
    halt = tmp_path / "HALT"
    halt.touch()
    gate.halt_path = halt
    assert gate.propose(buy(qty="1")).outcome == "blocked" and shown == []


def test_per_day_limit_and_revoke_send_orders_back_to_the_user():
    gate, _, _, approver, shown = with_rules(limits=RiskLimits(max_position_pct=D(100)))
    rule = gate.standing.add(D(1000), max_per_day=1)
    assert gate.propose(buy(qty="1")).approved_by == f"rule:{rule.rule_id}"
    assert gate.propose(buy(qty="2")).approved_by == "user:local"
    other = gate.standing.add(D(1000))
    assert gate.propose(buy(qty="3")).approved_by == f"rule:{other.rule_id}"
    gate.standing.revoke(other.rule_id)
    assert gate.propose(buy(qty="4")).approved_by == "user:local"
    assert len(shown) == 2 and len(approver.tickets) == 2


def test_market_hours_follow_the_holiday_calendar():
    thanksgiving = datetime(2026, 11, 26, 17, 0, tzinfo=UTC)  # noon in New York
    gate, broker, _, _ = setup(limits=RiskLimits(market_hours_only=True))
    gate._clock = lambda: thanksgiving
    res = gate.propose(buy())
    assert res.outcome == "blocked" and "Thanksgiving" in res.message


# -- brackets -----------------------------------------------------------------------------


def test_agent_buys_with_a_stop_and_target_and_the_legs_are_journaled():
    gate, broker, journal, approver = setup()
    args = {"symbol": "AAPL", "side": "buy", "quantity": 10, "stop_loss": 95, "take_profit": 110}
    _, tool_msg = run_agent(gate, args)
    assert tool_msg["result"]["outcome"] == "submitted"
    (ticket,) = approver.tickets
    assert ticket.intent.stop_loss == D(95) and ticket.intent.time_in_force.value == "gtc"
    gate.sync()
    legs = journal.events(kind="order", ticket_id=ticket.ticket_id)
    types = sorted(e.payload["order"]["intent"]["order_type"] for e in legs)
    assert types == ["limit", "market", "stop"]  # the buy and both legs, under one ticket
    # the stop fills: journaled as a fill on the same ticket, and the target is canceled
    gate.data.prices["AAPL"] = D(94)
    changed = gate.sync()
    assert {o.status for o in changed} == {OrderStatus.FILLED, OrderStatus.CANCELED}
    fills = journal.events(kind="fill", ticket_id=ticket.ticket_id)
    assert [e.payload["price"] for e in fills] == ["100", "94"]
    assert broker.positions() == []


def test_agent_can_protect_shares_it_holds_with_a_sell_stop():
    gate, broker, _, _ = setup()
    gate.propose(buy("10"))
    args = {
        "symbol": "AAPL",
        "side": "sell",
        "quantity": 10,
        "order_type": "stop",
        "stop_price": 95,
    }
    _, tool_msg = run_agent(gate, args)
    assert tool_msg["result"]["order"]["status"] == "open"
    _, tool_msg = run_agent(gate, {**args, "side": "buy"})
    assert "for selling shares you hold" in tool_msg["result"]


def test_a_bracket_risking_too_much_is_blocked():
    gate, broker, _, _ = setup(limits=RiskLimits(max_risk_per_trade_pct=D("0.5")))
    args = {"symbol": "AAPL", "side": "buy", "quantity": 50, "stop_loss": 80}
    _, tool_msg = run_agent(gate, args)
    assert "risk_at_stop" in tool_msg["result"]["failed_checks"]
    assert broker.orders() == []


def test_the_daily_loss_baseline_is_the_brokers_last_close():
    gate, broker, journal, approver = setup()
    opened = broker.account

    def account():  # down 4% since yesterday's close before this process saw any equity
        return dataclasses.replace(opened(), last_close_equity=D("104200"))

    broker.account = account
    res = gate.propose(buy())
    assert res.outcome == "blocked" and "daily_loss: down 4.0%" in res.message


def test_an_order_that_replaces_exits_is_checked_without_them_and_sent_once_they_are_gone():
    roomy = RiskLimits(max_order_notional=D(50000), max_position_pct=D(50))
    gate, broker, journal, approver = setup(limits=roomy)
    assert gate.propose(buy(qty="300")).outcome == "submitted"  # $30,000 of AAPL
    stop = OrderIntent(
        "paper:main", Instrument("AAPL"), Side.SELL, D(300), OrderType.STOP, stop_price=D(90)
    )
    gate.set_limits(RiskLimits())  # $10,000 an order: a stop or a close only reduces, so passes
    stop_id = gate.propose(stop).order.order_id
    close = OrderIntent("paper:main", Instrument("AAPL"), Side.SELL, D(300), rationale="test")
    # with the stop still there a second sell of the same shares could go short: capped
    assert "order_notional" in gate.propose(close).message
    # replacing it, the approver must cancel it first
    res = gate.propose(close, replacing=[stop_id])
    assert res.outcome == "declined" and "still open" in res.message
    assert broker.positions()[0].quantity == D(300)
    gate.approver = lambda ticket: gate.cancel(stop_id).status is OrderStatus.CANCELED
    res = gate.propose(close, replacing=[stop_id])
    assert res.outcome == "submitted" and broker.positions() == []


def test_a_market_buy_while_closed_is_ticketed_and_ruled_at_its_cushioned_value():
    from opentrader.governance import StandingRules

    saturday = datetime(2026, 10, 17, 16, 0, tzinfo=UTC)
    data = Prices(AAPL=100)
    journal = Journal(clock=lambda: saturday)
    approver = Approver()
    gate = OrderGate(
        PaperBroker(data, clock=lambda: saturday),
        data,
        journal,
        None,
        approver,
        clock=lambda: saturday,
    )
    # 10 at $100 is $1,000 now, but it is checked at $1,050 since it fills at Monday's open
    ticket = gate.check(buy())
    assert ticket.est_price == D("105") and ticket.est_notional == D("1050")
    gate.standing = StandingRules(journal, clock=lambda: saturday)
    gate.standing.add(D(1020))
    res = gate.propose(buy())
    assert res.approved_by == "user:local" and approver.tickets[-1].est_notional == D("1050")
