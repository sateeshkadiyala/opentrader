"""Real money per strategy: turned on for one strategy on one account, never for another."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import unquote

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.cli.strategies import archive_strategy, make_strategy, set_account
from opentrader.core import Instrument, OrderIntent, Quote, Side
from opentrader.firstrun import settings_of
from opentrader.governance import LiveAccounts, OrderGate
from opentrader.journal import Journal
from opentrader.surfaces.strategy_ui import LiveCheck, RealMoney, StrategyInfo, StrategyPanel
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.surfaces.web.frame import Strategies

D = Decimal
NOW = datetime.now(UTC)
REF = "alpaca:live"
HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), NOW)

    def bars(self, *args):
        return []


class LiveBroker(PaperBroker):
    mode = "live"

    def __init__(self):
        super().__init__(Prices(), account_ref=REF, clock=lambda: NOW)

    def account(self):
        return dataclasses.replace(super().account(), account_number="N1")


def buy(qty="4"):
    return OrderIntent(REF, Instrument("AAPL"), Side.BUY, D(qty), rationale="test")


def test_real_money_is_on_for_one_strategy_only():
    shared = Journal(clock=lambda: NOW)
    LiveAccounts(shared.view("wheel")).enable(REF, "N1", D(500), 3, strategy="wheel")
    main = OrderGate(LiveBroker(), Prices(), shared, approver=lambda t: True, clock=lambda: NOW)
    res = main.propose(buy())
    assert res.outcome == "blocked" and "not on for the main strategy" in res.message
    wheel_journal = shared.view("wheel")
    wheel_journal.scope = None  # the guardrails read every strategy's events
    wheel = OrderGate(
        LiveBroker(), Prices(), wheel_journal, approver=lambda t: True, clock=lambda: NOW
    )
    assert wheel.limits_for(REF).max_order_notional == D(500)
    assert wheel.propose(buy()).outcome == "submitted"
    assert "per-order limit" in wheel.propose(buy("6")).message  # its own caps
    live = LiveAccounts(shared)
    assert live.get(REF) is None and live.get(REF, "wheel") is not None
    assert [a.describe() for a in live.all()] == [
        "wheel on alpaca:live (account N1): orders up to $500.00, 3 a day"
    ]
    assert live.disable(REF) is False  # main never had it
    assert live.disable_everywhere(REF) == ["wheel"] and live.all() == []


def test_the_command_takes_a_strategy(isolated_home, tmp_path, monkeypatch, capsys):
    make_strategy("wheel")
    path = str(tmp_path / "journal.db")
    monkeypatch.setattr(cli.risk, "_open", lambda connectors, ref, explicit, **kw: LiveBroker())
    monkeypatch.setattr("builtins.input", lambda prompt: "N1")
    assert cli.main(["live", "--journal", path, "enable", REF, "--strategy", "nope"]) == 2
    assert cli.main(["live", "--journal", path, "enable", REF, "--strategy", "wheel"]) == 0
    out = capsys.readouterr().out
    assert "the wheel strategy's agent" in out and "--strategy wheel" in out
    assert LiveAccounts(Journal(path)).get(REF, "wheel") is not None
    assert LiveAccounts(Journal(path)).get(REF, "main") is None
    assert cli.main(["live", "--journal", path]) == 0
    assert "wheel on alpaca:live (account N1)" in capsys.readouterr().out
    assert cli.main(["live", "--journal", path, "disable", REF]) == 0  # main: wasn't on
    assert "was not on for main" in capsys.readouterr().out
    assert cli.main(["live", "--journal", path, "disable", REF, "--all"]) == 0
    assert "off on alpaca:live for wheel" in capsys.readouterr().out


def test_moving_archiving_and_remaking_keep_real_money_off(isolated_home, tmp_path):
    path = str(tmp_path / "journal.db")
    make_strategy("wheel")
    lines = set_account("wheel", REF, path)
    assert settings_of("wheel")["broker"] == REF
    assert any("stay blocked until you turn real money on" in line for line in lines)
    assert LiveAccounts(Journal(path)).get(REF, "wheel") is None  # moving turns nothing on
    LiveAccounts(Journal(path)).enable(REF, "N1", strategy="wheel")
    # moving off a real-money account turns it off there
    lines = set_account("wheel", "alpaca:paper", path)
    assert any("real money is off for wheel on alpaca:live" in line for line in lines)
    assert LiveAccounts(Journal(path)).get(REF, "wheel") is None
    # archiving turns it off, and a new strategy of the same name starts without it
    set_account("wheel", REF, path)
    LiveAccounts(Journal(path)).enable(REF, "N1", strategy="wheel")
    said = archive_strategy("wheel", path)
    assert "real money is off for it on alpaca:live" in said
    assert LiveAccounts(Journal(path)).get(REF, "wheel") is None
    LiveAccounts(Journal(path)).enable(REF, "N1", strategy="wheel")  # say, by hand
    lines = make_strategy("wheel", journal_path=path)
    assert any("earlier strategy of this name" in line for line in lines)
    assert LiveAccounts(Journal(path)).get(REF, "wheel") is None


# -- the strategy page's Real money card ---------------------------------------------------


def web(state, calls, tmp_path):
    def go_live(name, cap, per_day, typed):
        if typed != "N1":
            raise ValueError("type N1 exactly to turn it on")
        calls.append(("on", name, cap, per_day))
        return "Real money is on for Wheel on alpaca:live."

    panel = StrategyPanel(
        info=lambda name: StrategyInfo(name, state["account"]),
        accounts=lambda: ["paper"],
        real_money=lambda name: RealMoney(
            state["account"],
            state["account"] == REF,
            state["on"],
            "orders up to $1,000.00, 5 a day",
            "2026-11-22 14:05 UTC",
        ),
        set_account=lambda name, ref: calls.append(("move", name, ref)) or [f"{name} now on {ref}"],
        account_choices=lambda: ["paper", "alpaca:paper", REF],
        live_check=lambda name: LiveCheck(REF, "N1", "$12,000.00", "$3,000.00"),
        go_live=go_live,
        stop_live=lambda name: calls.append(("off", name)) or "Real money is off for Wheel.",
    )
    return WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        strategies=Strategies(lambda: "wheel", lambda: []),
        strategy_pages=panel,
    )


def get(app, path):
    return app.handle("GET", path, HOST).body


def post(app, path, body):
    return dict(app.handle("POST", path, HOST, body.encode()).headers).get("Location", "")


def test_the_card_moves_checks_and_turns_real_money_on_and_off(tmp_path):
    state = {"account": "paper", "on": False}
    calls: list = []
    app = web(state, calls, tmp_path)
    page = get(app, "/strategy")
    assert "trades paper money on paper" in page and 'action="/strategy/account"' in page
    assert f'value="{REF}">{REF} (real money)' in page and "Check the account" not in page
    assert "Moved" not in unquote(post(app, "/strategy/account", f"account={REF}"))
    assert calls == [("move", "wheel", REF)]
    # on a real-money account, off: check it first, then type its number
    state["account"] = REF
    page = get(app, "/strategy")
    assert "real money is off for this strategy" in page and "Check the account" in page
    page = get(app, "/strategy?live=check&max=500&per_day=3")
    assert "REAL-MONEY account: N1" in page and "Type N1 to turn it on" in page
    assert 'name="max" value="500"' in page and 'name="go_live"' in page
    where = post(app, "/strategy/live", "on=1&max=500&per_day=3&typed=N2")
    assert "Real money is still off: type N1 exactly" in unquote(where) and calls[-1][0] == "move"
    where = post(app, "/strategy/live", "on=1&max=500&per_day=3&typed=N1")
    assert "Real money is on for Wheel" in unquote(where)
    assert calls[-1] == ("on", "wheel", "500", "3")
    # on: the state, and one press turns it off
    state["on"] = True
    page = get(app, "/strategy")
    assert "On since 2026-11-22 14:05 UTC" in page and "Turn real money off" in page
    assert "Check the account" not in page
    assert "Real money is off" in unquote(post(app, "/strategy/live", "on=0"))
    assert calls[-1] == ("off", "wheel")


def test_turning_real_money_on_from_afar_needs_a_fresh_code():
    asked: list[str] = []
    remote = SimpleNamespace(check_code=lambda code, ip, what: asked.append(what) or "need a code")
    fake = SimpleNamespace(remote=remote, _safe_back=lambda b: b)
    resp = WebApp._second_factor(fake, "/strategy/live", {"on": "1", "typed": "N1"}, "1.2.3.4")
    assert resp is not None and asked == ["real money on"]
    assert "still off" in unquote(dict(resp.headers)["Location"])
    # turning it off never needs one
    assert WebApp._second_factor(fake, "/strategy/live", {"on": "0"}, "1.2.3.4") is None
