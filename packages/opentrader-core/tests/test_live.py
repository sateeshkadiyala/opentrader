"""Live trading, turned on per account: the opt-in, its caps, and every way a live ticket asks."""

from __future__ import annotations

import dataclasses
import sys
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import Instrument, OrderIntent, OrderStatus, Quote, Side
from opentrader.governance import (
    LiveAccounts,
    OrderGate,
    RiskLimits,
    StandingRules,
    is_live_ref,
    trade_tools,
)
from opentrader.journal import Journal
from opentrader.triggers.inbox import Inbox

D = Decimal
NOW = datetime.now(UTC)  # the inbox claims tickets against the real clock
REF = "alpaca:live"


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), NOW)

    def bars(self, *args):
        return []


class LiveBroker(PaperBroker):
    """The paper simulator dressed up as a live account with a number."""

    mode = "live"

    def __init__(self, number="N1"):
        super().__init__(Prices(), account_ref=REF, clock=lambda: NOW)
        self.number = number

    def account(self):
        return dataclasses.replace(super().account(), account_number=self.number)


def buy(qty="5"):
    return OrderIntent(REF, Instrument("AAPL"), Side.BUY, D(qty), rationale="test")


def setup(number="N1", answer=True, **gate_kw):
    journal = Journal(clock=lambda: NOW)
    broker = LiveBroker(number)
    tickets = []

    def approver(ticket):
        tickets.append(ticket)
        return answer

    gate = OrderGate(broker, Prices(), journal, approver=approver, clock=lambda: NOW, **gate_kw)
    return gate, journal, tickets


def test_live_refs():
    assert is_live_ref("alpaca:live") and is_live_ref("alpaca:LIVE-ira")
    assert not is_live_ref("alpaca:paper") and not is_live_ref("alpaca:lively")
    assert not is_live_ref("alpaca")


def test_orders_are_blocked_until_live_trading_is_on_for_the_account():
    gate, journal, tickets = setup()
    res = gate.propose(buy())
    assert res.outcome == "blocked" and "opentrader live enable alpaca:live" in res.message
    assert tickets == []

    LiveAccounts(journal).enable(REF, "N1")
    res = gate.propose(buy())
    assert res.outcome == "submitted" and res.order.status is OrderStatus.FILLED
    assert tickets[-1].mode == "live"

    assert LiveAccounts(journal).disable(REF)
    assert gate.propose(buy()).outcome == "blocked"
    assert not LiveAccounts(journal).disable(REF)


def test_a_different_login_under_the_same_ref_is_refused():
    gate, journal, _ = setup(number="N2")
    LiveAccounts(journal).enable(REF, "N1")
    res = gate.propose(buy())
    assert res.outcome == "blocked" and "account N1" in res.message


def test_the_accounts_caps_tighten_risk_toml_and_sizing():
    # no closed-market cushion: the sizes below are exact at any hour
    gate, journal, _ = setup(limits=RiskLimits(market_gap_pct=D(0)))
    LiveAccounts(journal).enable(REF, "N1", max_order_notional=D(1000), max_orders_per_day=1)
    big = gate.propose(buy("20"))  # $2,000 against the account's $1,000 cap
    assert big.outcome == "blocked" and "$1,000.00 per-order limit" in big.message
    assert gate.size_buy(buy())["max_shares"] == 10
    assert gate.limits_for(REF).max_order_notional == D(1000)
    assert gate.propose(buy()).outcome == "submitted"
    second = gate.propose(buy())
    assert second.outcome == "blocked" and "orders_per_day" in second.message


def test_standing_rules_never_approve_a_live_ticket():
    journal = Journal(clock=lambda: NOW)
    rules = StandingRules(journal)
    rules.add(D(5000))
    gate = OrderGate(LiveBroker(), Prices(), journal, standing=rules, clock=lambda: NOW)
    LiveAccounts(journal).enable(REF, "N1")
    assert gate.propose(buy()).outcome == "no_approver"


def test_the_agent_is_told_the_account_is_live():
    gate, journal, _ = setup()
    tool = {t.__name__: t for t in trade_tools(gate, REF)}["get_risk_limits"]
    assert "not turned on" in tool()["live_account"]
    LiveAccounts(journal).enable(REF, "N1", max_order_notional=D(500))
    out = tool()
    assert out["live_account"].startswith("real money") and out["max_order_value"] == D(500)


def test_enable_checks_its_inputs():
    accounts = LiveAccounts(Journal())
    with pytest.raises(ValueError, match="not a live account"):
        accounts.enable("alpaca:paper", None)
    with pytest.raises(ValueError, match="25,000"):
        accounts.enable(REF, None, max_order_notional=D(30000))
    with pytest.raises(ValueError, match="1 to 50"):
        accounts.enable(REF, None, max_orders_per_day=0)
    accounts.enable(REF, None)
    accounts.enable("alpaca:live-ira", "N9", D(200), 2)
    assert [a.account_ref for a in accounts.all()] == [REF, "alpaca:live-ira"]
    assert "orders up to $200.00, 2 a day" in accounts.all()[1].describe()


# --- asking --------------------------------------------------------------------------------


def live_ticket():
    gate, journal, tickets = setup()
    LiveAccounts(journal).enable(REF, "N1")
    gate.propose(buy())
    return tickets[0]


def test_the_terminal_wants_live_typed(monkeypatch, capsys):
    ticket = live_ticket()
    answers = iter(["y", "live"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert cli.ask_ticket(ticket) is False
    assert "LIVE ORDER: real money in alpaca:live" in capsys.readouterr().out
    assert cli.ask_ticket(ticket) is True


def test_a_tap_never_places_a_live_ticket_and_the_web_needs_the_box(monkeypatch, tmp_path):
    journal = Journal(clock=lambda: NOW)
    LiveAccounts(journal).enable(REF, "N1")
    inbox = Inbox(journal, clock=lambda: NOW)
    queued = OrderGate(LiveBroker(), Prices(), journal, queue=inbox.add, clock=lambda: NOW)
    ticket_id = queued.propose(buy()).ticket_id
    gate = OrderGate(LiveBroker(), Prices(), journal, clock=lambda: NOW)
    monkeypatch.setattr(cli.automation, "_inbox_gate", lambda args, journal, item: gate)
    place = cli.tap_placer(SimpleNamespace(), journal, inbox)
    item = inbox.get(ticket_id, NOW)
    text = place(item, "telegram:me")
    assert "live order (real money)" in text and "Still in the inbox" in text
    assert inbox.get(ticket_id, NOW).status == "pending"
    assert place(item, "web:local", live_ok=True).startswith("Placed")
    assert inbox.get(ticket_id, NOW).status == "approved"


def test_inbox_approve_yes_never_places_a_live_ticket(monkeypatch, capsys):
    journal = Journal(clock=lambda: NOW)
    LiveAccounts(journal).enable(REF, "N1")
    inbox = Inbox(journal, clock=lambda: NOW)
    queued = OrderGate(LiveBroker(), Prices(), journal, queue=inbox.add, clock=lambda: NOW)
    ticket_id = queued.propose(buy()).ticket_id
    gate = OrderGate(LiveBroker(), Prices(), journal, clock=lambda: NOW)
    monkeypatch.setattr(cli.automation, "_inbox_gate", lambda args, journal, item: gate)
    monkeypatch.setattr(cli.automation, "_need_journal", lambda path: journal)
    monkeypatch.setattr(cli.automation, "Inbox", lambda j: inbox)
    args = SimpleNamespace(ticket=ticket_id, yes=True)
    assert cli.approve_inbox(args, "x") == 1
    assert "never approved by --yes" in capsys.readouterr().out
    # and the ticket is free for the run without --yes right away, not claimed for 15 minutes
    assert inbox.claim(ticket_id, "user:local") is not None


# --- the command -------------------------------------------------------------------------


def test_live_enable_list_and_disable(tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "journal.db")
    monkeypatch.setattr(cli.risk, "_open", lambda connectors, ref, explicit, **kw: LiveBroker())
    answers = iter(["nope", "N1"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert cli.main(["live", "--journal", path]) == 0
    assert "off for every strategy" in capsys.readouterr().out
    assert cli.main(["live", "--journal", path, "enable", REF]) == 1
    out = capsys.readouterr().out
    assert "REAL-MONEY account: N1" in out and "Not turned on" in out
    assert cli.main(["live", "--journal", path, "enable", REF, "--max-order", "750"]) == 0
    assert "orders up to $750.00, 5 a day" in capsys.readouterr().out
    assert cli.main(["live", "--journal", path]) == 0
    assert "main on alpaca:live (account N1)" in capsys.readouterr().out
    assert cli.main(["live", "--journal", path, "enable", "alpaca:paper"]) == 2
    assert cli.main(["live", "--journal", path, "disable", REF]) == 0
    assert "off for main on alpaca:live" in capsys.readouterr().out
    assert LiveAccounts(Journal(path)).all() == []


@pytest.mark.parametrize("cap", ["nan", "inf", "Infinity", "snan"])
def test_live_enable_refuses_a_cap_that_is_not_a_number(tmp_path, monkeypatch, capsys, cap):
    monkeypatch.setattr(cli.risk, "_open", lambda connectors, ref, explicit, **kw: LiveBroker())
    path = str(tmp_path / "journal.db")
    assert cli.main(["live", "--journal", path, "enable", REF, "--max-order", cap]) == 2
    assert "must be numbers" in capsys.readouterr().err
    with pytest.raises(ValueError, match="per-order cap"):
        LiveAccounts(Journal(path)).enable(REF, "N1", D(cap))


def test_live_enable_refuses_a_paper_account(tmp_path, monkeypatch, capsys):
    paper = PaperBroker(Prices(), account_ref=REF)
    monkeypatch.setattr(cli.risk, "_open", lambda connectors, ref, explicit, **kw: paper)
    assert cli.main(["live", "--journal", str(tmp_path / "j.db"), "enable", REF]) == 2
    assert "opened a paper account" in capsys.readouterr().err


def test_live_needs_a_journal(monkeypatch, capsys):
    monkeypatch.delenv("OPENTRADER_JOURNAL", raising=False)
    assert cli.live_accounts("", SimpleNamespace(live_command=None)) == 2
    assert "journal" in capsys.readouterr().err
    assert sys.modules["opentrader.governance.live"]


# --- the web UI --------------------------------------------------------------------------


def test_the_web_inbox_asks_for_the_real_money_box(tmp_path):
    from opentrader.surfaces.web import Snapshot, WebApp

    journal = Journal(check_same_thread=False)
    LiveAccounts(journal).enable(REF, "N1")
    calls, closes = [], []

    def place(item, by, **kw):
        calls.append(kw)
        return "Not placed."

    def close(symbol, **kw):
        closes.append(kw)
        return "Not closed."

    web = WebApp(
        journal,
        snapshot=lambda: Snapshot(error="no broker"),
        place=place,
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        close=close,
    )
    inbox = Inbox(journal)
    gate = OrderGate(LiveBroker(), Prices(), journal, queue=inbox.add)
    ticket_id = gate.propose(buy()).ticket_id
    headers = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}
    page = web.handle("GET", "/signals", headers).body
    assert "LIVE: real money in alpaca:live" in page and 'name="real_money"' in page
    form = {"content-type": "application/x-www-form-urlencoded"}
    web.handle("POST", "/inbox/approve", {**headers, **form}, f"ticket={ticket_id}".encode())
    web.handle(
        "POST",
        "/inbox/approve",
        {**headers, **form},
        f"ticket={ticket_id}&real_money=1".encode(),
    )
    assert calls == [{"live_ok": False}, {"live_ok": True}]
    for body in (b"symbol=AAPL", b"symbol=AAPL&real_money=1"):
        web.handle("POST", "/positions/close", {**headers, **form}, body)
    assert closes == [{}, {"live_ok": True}]


def test_the_web_chat_needs_the_box_to_approve_a_live_ticket():
    import threading

    from opentrader.surfaces.chat import WebChat, ticket_card

    ticket = live_ticket()
    assert ticket_card(ticket)["live"] == "1"
    chat = WebChat(lambda c: None, lambda t: "ticket", wait=5)
    result = []
    worker = threading.Thread(target=lambda: result.append(chat.ask_ticket(ticket)))
    worker.start()
    for _ in range(100):
        asks = [e for e in chat.state().entries if e.role == "ask"]
        if asks:
            break
        threading.Event().wait(0.02)
    ask_id = asks[0].ask_id
    assert "tick Real money" in chat.answer(ask_id, True)
    assert chat.answer(ask_id, True, real_money=True) == "Approved."
    worker.join(5)
    assert result == [True]


def web_trader(tmp_path):
    """The web UI's order ticket on a live account (live trading on for it)."""
    from opentrader.surfaces.trading import UiTrader
    from opentrader.surfaces.web import WebApp

    journal = Journal(check_same_thread=False)
    LiveAccounts(journal).enable(REF, "N1")
    broker = LiveBroker()
    gates = []

    def gate():
        # an approver that would say yes to anything: the trader must still want the box
        gates.append(OrderGate(broker, Prices(), journal, approver=lambda t: True))
        return gates[-1]

    trader = UiTrader(gate)
    web = WebApp(
        journal,
        snapshot=lambda: cli._read_snapshot(Prices(), broker),
        place=lambda item, by, **kw: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        trading=trader,
        key="k3y",
        port=8700,
    )
    return web, journal, broker, trader


def test_the_web_order_ticket_needs_the_box_on_a_live_account(tmp_path):
    import urllib.parse

    web, journal, broker, trader = web_trader(tmp_path)
    assert trader.place(buy("2"), seen=D(100)).startswith("Not placed: this is a live account")
    assert not journal.events(kind="approval")
    headers = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}
    form = b"kind=order&page=AAPL&side=buy&order_type=market&quantity=2"
    location = dict(web.handle("POST", "/trade/preview", headers, form).headers)["Location"]
    token = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["review"][0]
    page = web.handle("GET", location, headers).body
    assert "LIVE: real money in alpaca:live" in page and 'name="real_money"' in page
    assert "Approve: real money" in page
    resp = web.handle("POST", "/trade/confirm", headers, f"review={token}".encode())
    assert "tick Real money" in urllib.parse.unquote(dict(resp.headers)["Location"])
    assert not journal.events(kind="approval") and not broker.positions()
    # still under review: tick the box and approve
    body = f"review={token}&real_money=1".encode()
    resp = web.handle("POST", "/trade/confirm", headers, body)
    assert "Bought 2 AAPL at 100.00." in urllib.parse.unquote(dict(resp.headers)["Location"])
    [approval] = journal.events(kind="approval")
    assert approval.payload["approval"]["approved_by"] == "web:local"
    assert trader.place(buy("1"), seen=D(100), live_ok=True).startswith("Placed")
    # the account's caps still apply: $1,000 an order by default
    assert "per-order limit" in trader.place(buy("20"), seen=D(100), live_ok=True)


def test_a_live_review_in_the_inbox_needs_the_box_too(tmp_path):
    import urllib.parse

    web, journal, broker, _ = web_trader(tmp_path)
    headers = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}
    form = b"kind=order&page=AAPL&side=buy&order_type=market&quantity=2"
    location = dict(web.handle("POST", "/trade/preview", headers, form).headers)["Location"]
    token = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["review"][0]
    page = web.handle("GET", "/signals", headers).body
    assert "From the order ticket" in page and "LIVE: real money in alpaca:live" in page
    assert 'name="real_money"' in page and "Approve: real money" in page
    body = f"review={token}&back=/signals".encode()
    resp = web.handle("POST", "/trade/confirm", headers, body)
    where = urllib.parse.unquote(dict(resp.headers)["Location"])
    assert where.startswith("/signals?msg=Nothing placed: tick Real money"), where
    assert not journal.events(kind="approval") and not broker.positions()
    assert "Approve: real money" in web.handle("GET", "/signals", headers).body  # still there
    resp = web.handle("POST", "/trade/confirm", headers, body + b"&real_money=1")
    where = urllib.parse.unquote(dict(resp.headers)["Location"])
    assert where.startswith("/signals?placed=") and "Bought 2 AAPL at 100.00." in where
    assert len(journal.events(kind="approval")) == 1


def test_a_web_stop_on_a_live_account_needs_the_box_too(tmp_path):
    from opentrader.core import OrderType, TimeInForce

    web, journal, broker, trader = web_trader(tmp_path)
    trader.place(buy("5"), seen=D(100), live_ok=True)
    stop = OrderIntent(
        REF,
        Instrument("AAPL"),
        Side.SELL,
        D(5),
        OrderType.STOP,
        stop_price=D(95),
        time_in_force=TimeInForce.GTC,
    )
    assert trader.place(stop, seen=D(100)).startswith("Not placed: this is a live account")
    assert trader.place(stop, seen=D(100), live_ok=True).startswith("Placed")
    assert [o.status for o in broker.orders()][-1] is OrderStatus.OPEN


# --- paper-only (the hosted gateway's customers) -------------------------------------------


def test_paper_only_refuses_live_enable_and_ignores_an_account_turned_on_before(
    tmp_path, monkeypatch, capsys
):
    path = str(tmp_path / "journal.db")
    gate, journal, tickets = setup()
    LiveAccounts(journal).enable(REF, "N1")  # before the process was paper-only
    monkeypatch.setenv("OPENTRADER_PAPER_ONLY", "1")
    res = gate.propose(buy())
    assert res.outcome == "blocked" and "paper-only" in res.message and tickets == []
    assert LiveAccounts(journal).get(REF) is None and LiveAccounts(journal).all() == []
    with pytest.raises(ValueError, match="paper-only"):
        LiveAccounts(journal).enable(REF, "N1")
    tool = {t.__name__: t for t in trade_tools(gate, REF)}["get_risk_limits"]
    assert "not turned on" in tool()["live_account"]
    # the command refuses before opening the broker or asking anything
    monkeypatch.setattr(cli.risk, "_open", lambda *a, **kw: pytest.fail("opened the broker"))
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked"))
    assert cli.main(["live", "--journal", path, "enable", REF]) == 2
    assert "paper-only" in capsys.readouterr().err
    assert cli.main(["live", "--journal", path, "disable", REF]) == 0  # turning off still works


@pytest.mark.parametrize("value", ["", "0"])
def test_paper_only_is_off_unless_set(monkeypatch, value):
    from opentrader.governance import paper_only

    monkeypatch.setenv("OPENTRADER_PAPER_ONLY", value)
    assert not paper_only()
    gate, journal, _ = setup()
    LiveAccounts(journal).enable(REF, "N1")
    assert gate.propose(buy()).outcome == "submitted"
    monkeypatch.setenv("OPENTRADER_PAPER_ONLY", "yes")
    assert paper_only()
