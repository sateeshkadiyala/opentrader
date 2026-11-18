import threading
import urllib.parse
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.core import (
    Account,
    AssetClass,
    Instrument,
    OptionDetails,
    OptionRight,
    Order,
    OrderIntent,
    OrderStatus,
    Side,
)
from opentrader.journal import Journal, results_tools
from opentrader.journal import challenges as challenges_module
from opentrader.journal.challenges import (
    challenges,
    parse_name,
    score,
    start_challenge,
    stop_challenge,
)
from opentrader.surfaces.web import Snapshot, WebApp

D = Decimal
ACCOUNT = "paper:main"
START = datetime(2026, 10, 1, 14, tzinfo=UTC)


class Desk:
    """A journal written the way the gate writes it, on a clock the test moves."""

    def __init__(self, journal=None):
        self.journal = journal or Journal(check_same_thread=False)
        self.now = START
        self.journal._clock = lambda: self.now
        self.n = 0

    def at(self, days):
        self.now = START + timedelta(days=days)
        return self

    def fill(
        self, side, qty, price, symbol="AAPL", playbook=None, proposed=None, instrument=None, **kw
    ):
        """`proposed`: the day the ticket was proposed, when before the fill."""
        self.n += 1
        oid, ticket = f"o-{self.n}", f"t-{self.n}"
        intent = OrderIntent(ACCOUNT, instrument or Instrument(symbol), side, D(qty), **kw)
        if side is Side.BUY or playbook:
            now = self.now
            if proposed is not None:
                self.at(proposed)
            self.journal.record(
                "proposal",
                {"intent": intent, "playbook": playbook},
                account_ref=ACCOUNT,
                ticket_id=ticket,
            )
            self.now = now
        order = Order(oid, intent, OrderStatus.FILLED, D(qty), D(price))
        self.journal.record(
            "order", {"order": order}, order_id=oid, account_ref=ACCOUNT, ticket_id=ticket
        )
        self.journal.record(
            "fill",
            {"quantity": str(qty), "price": str(price)},
            order_id=oid,
            account_ref=ACCOUNT,
            ticket_id=ticket,
        )

    def buy(self, qty, price, stop="auto", **kw):
        if stop == "auto":
            stop = D(price) * D("0.98")  # 2% under: risks 2% of the price
        self.fill(Side.BUY, qty, price, stop_loss=None if stop is None else D(stop), **kw)

    def sell(self, qty, price, **kw):
        self.fill(Side.SELL, qty, price, **kw)

    def snapshot(self, equity):
        self.journal.record("equity_snapshot", {"equity": str(equity)}, account_ref=ACCOUNT)

    def start(self, **kw):
        settings = dict(
            name="october",
            account_ref=ACCOUNT,
            starting_equity=D(10000),
            days=30,
            goal_pct=D(5),
            max_drawdown_pct=D(5),
            max_risk_pct=D(2),
        )
        return start_challenge(self.journal, now=self.now, **{**settings, **kw})


def test_names_and_settings_are_checked():
    assert parse_name(" October-Swing ") == "october-swing"
    for bad in ("", "a b", "x" * 41, "../etc", "naïve"):
        with pytest.raises(ValueError):
            parse_name(bad)
    desk = Desk()
    for kw, why in (
        ({"days": 0}, "days must be"),
        ({"days": 400}, "days must be"),
        ({"goal_pct": D(0)}, "goal must be"),
        ({"goal_pct": D("NaN")}, "goal must be"),
        ({"max_drawdown_pct": D(101)}, "max drawdown must be"),
        ({"max_risk_pct": D(-1)}, "max risk must be"),
        ({"starting_equity": D(0)}, "no equity"),
    ):
        with pytest.raises(ValueError, match=why):
            desk.start(**kw)
    desk.start()
    with pytest.raises(ValueError, match="already a challenge called october"):
        desk.start()
    with pytest.raises(ValueError, match="already has a challenge running: october"):
        desk.start(name="another")
    desk.at(31)
    assert desk.start(name="november").name == "november"  # the first one is over


def test_only_trades_opened_during_it_count_and_the_goal_shows_progress():
    desk = Desk()
    desk.buy(10, 100)  # held before the challenge
    desk.at(1)
    c = desk.start()
    desk.at(2).sell(10, 120)  # closes the old lot: not this challenge's
    desk.at(3).buy(20, 100)
    desk.at(5).sell(20, 112)  # +$240
    s = score(desk.journal, c, desk.now)
    assert s.trades.trades == 1 and s.equity == D(10240) and s.return_pct == D("2.4")
    assert s.state == "running" and s.progress == D(48) and not s.goal_reached
    # the broker's equity now (open positions included) wins while it runs
    s = score(desk.journal, c, desk.now, equity=D(10600))
    assert s.goal_reached and s.progress == 100 and s.state == "running"
    assert c.rules()[1:] == [
        "never fall more than 5% from the high",
        "risk at most 2% on a trade",
        "every buy has a stop-loss",
    ]


def test_it_passes_or_misses_when_the_window_ends():
    desk = Desk()
    c = desk.start(days=10)
    desk.at(2).buy(40, 100)
    desk.at(4).sell(40, 113)  # +$520, 5.2%
    assert score(desk.journal, c, START + timedelta(days=10)).state == "passed"
    desk2 = Desk()
    c2 = desk2.start(days=10)
    desk2.at(2).buy(10, 100)
    desk2.at(4).sell(10, 110)
    later = START + timedelta(days=11)
    assert score(desk2.journal, c2, later).state == "missed"
    # equity offered after the end is ignored: it's scored at the end
    assert score(desk2.journal, c2, later, equity=D(99999)).equity == D(10100)


def test_falling_past_the_drawdown_limit_fails_it_at_once():
    desk = Desk()
    c = desk.start()
    desk.at(1).buy(40, 100)
    desk.at(2).sell(40, 104)  # high: 10,160
    desk.at(3).buy(40, 100)
    desk.at(4).sell(40, 87)  # down $520: 9,640, 5.1% under the high
    s = score(desk.journal, c, desk.now)
    assert s.state == "failed" and s.max_drawdown_pct > 5
    assert "fell 5.1% from its high, past the 5% limit" in s.why
    # a daily snapshot (open positions marked down) counts too
    desk2 = Desk()
    c2 = desk2.start()
    desk2.at(1).journal.record("equity_snapshot", {"equity": "9400"}, account_ref=ACCOUNT)
    assert score(desk2.journal, c2, desk2.now).state == "failed"


def test_rule_breaks_fail_it_and_say_which_trade():
    desk = Desk()
    c = desk.start(playbook="swing")
    desk.at(1).buy(10, 100, stop=None, playbook="swing")
    desk.at(2).buy(100, 100, stop=95, playbook="swing")  # risks $500, 5% of 10,000
    desk.at(3).buy(1, 100, playbook="momentum")
    desk.at(4).buy(1, 100)
    s = score(desk.journal, c, desk.now)
    assert (
        s.state == "failed" and s.why == "a rule was broken: Oct 2 AAPL: bought with no stop-loss"
    )
    assert s.breaks[1:] == (
        "Oct 3 AAPL: risked 5.0% of the account, over 2%",
        "Oct 4 AAPL: bought with the momentum playbook, not swing",
        "Oct 5 AAPL: bought with no playbook, not swing",
    )
    # the same buys break nothing when the challenge doesn't ask for those rules
    loose = Desk()
    c2 = loose.start(require_stop=False, max_risk_pct=None)
    loose.at(1).buy(10, 100, stop=None)
    loose.at(2).buy(100, 100, stop=95)
    assert score(loose.journal, c2, loose.now).breaks == ()


def test_stopping_early_scores_it_as_it_stood():
    desk = Desk()
    desk.start()
    desk.at(2).buy(10, 100)
    desk.at(3).sell(10, 105)
    c = stop_challenge(desk.journal, "october", desk.now)
    assert c.over(desk.now) and score(desk.journal, c, desk.now).state == "stopped"
    desk.at(4).buy(10, 100, stop=None)  # after the stop: no break
    assert score(desk.journal, c, desk.now).breaks == ()
    with pytest.raises(ValueError, match="already over"):
        stop_challenge(desk.journal, "october", desk.now)
    with pytest.raises(ValueError, match="no challenge called nope"):
        stop_challenge(desk.journal, "nope", desk.now)


def test_the_agent_can_read_the_running_challenge():
    desk = Desk()
    _, get_challenge = results_tools(desk.journal, clock=lambda: desk.now)
    assert get_challenge() == {"running": None, "last": None}
    desk.start(playbook="swing")
    desk.at(1).buy(10, 100, stop=None, playbook="swing")
    (out,) = get_challenge()["running"]
    assert out["name"] == "october" and out["state"] == "failed"
    assert out["rule_breaks"] == ["Oct 2 AAPL: bought with no stop-loss"]
    assert out["max_risk_per_trade_pct"] == 2.0 and out["playbook"] == "swing"
    desk.at(40)
    assert get_challenge() == {"running": None, "last": {"name": "october", "result": "failed"}}


def test_challenge_command(capsys, tmp_path):
    journal = str(tmp_path / "journal.db")
    desk = ["--data", "csv", "--data-dir", str(tmp_path), "--paper-state", ""]
    assert cli.main(["challenge", "--journal", journal, *desk]) == 0
    assert "no challenge running" in capsys.readouterr().out
    start = ["challenge", "start", "october", "--goal", "4", "--days", "20", "--max-risk", "1"]
    assert cli.main([*start, "--journal", journal, *desk]) == 0
    out = capsys.readouterr().out
    assert "started october on paper" in out and "reach +4% by" in out
    assert "risk at most 1% on a trade" in out
    assert cli.main(["challenge", "status", "--journal", journal, *desk]) == 0
    out = capsys.readouterr().out
    assert "october on paper" in out and "running, 19 days left" in out
    assert "+0.00% of +4%" in out
    assert cli.main([*start, "--journal", journal, *desk]) == 2
    assert "already a challenge called october" in capsys.readouterr().err
    assert cli.main(["challenge", "stop", "october", "--journal", journal, *desk]) == 0
    assert "stopped october" in capsys.readouterr().out
    assert cli.main(["challenge", "list", "--journal", journal, *desk]) == 0
    assert "stopped early" in capsys.readouterr().out
    live = ["challenge", "start", "real", "--broker", "alpaca:live", "--journal", journal]
    assert cli.main(live) == 2
    assert "paper accounts only" in capsys.readouterr().err
    assert cli.main(["challenge", "start", "a b", "--journal", journal, *desk]) == 2
    assert "a name is 1 to 40 letters" in capsys.readouterr().err
    nope = ["challenge", "start", "y", "--playbook", "nope", "--journal", journal, *desk]
    assert cli.main(nope) == 2 and "unknown playbook 'nope'" in capsys.readouterr().err
    for bad in ("150", "abc", "nan"):
        with pytest.raises(SystemExit):
            cli.main(["challenge", "start", "x", "--goal", bad])


def test_challenge_flags_go_before_or_after_the_subcommand(capsys, tmp_path):
    journal = str(tmp_path / "journal.db")
    desk = ["--data", "csv", "--data-dir", str(tmp_path), "--paper-state", ""]
    assert cli.main(["challenge", "start", "a", *desk, "--journal", journal]) == 0
    capsys.readouterr()
    assert cli.main(["challenge", "--journal", journal, "list"]) == 0
    assert "a " in capsys.readouterr().out
    assert cli.main(["challenge", "--journal", journal, *desk, "status", " A "]) == 0
    assert "a on paper" in capsys.readouterr().out
    assert cli.main(["challenge", "--journal", journal, "status", "a b"]) == 2
    assert "a name is 1 to 40 letters" in capsys.readouterr().err
    assert cli.main(["challenge", *desk, "start", "b", "--journal", journal]) == 2
    assert "already has a challenge running: a" in capsys.readouterr().err


def test_a_fail_seen_with_the_broker_equity_stays_failed():
    desk = Desk()
    c = desk.start(days=10, require_stop=False, max_risk_pct=None)
    desk.at(1).buy(40, 100, stop=None)
    desk.at(2).sell(40, 113)  # +5.2%
    desk.at(3).buy(90, 100, stop=None)  # held open, falls to 50
    s = score(desk.journal, c, desk.now, equity=D(6020))
    assert s.state == "failed" and "fell 42.8% from its high" in s.why
    score(desk.journal, c, desk.now, equity=D(6020))  # recorded once
    assert len(desk.journal.events(kind="challenge_failed")) == 1
    # over: the broker's equity now is past the end and the journal alone looks like a pass
    s = score(desk.journal, c, START + timedelta(days=10), equity=D(99999))
    assert s.state == "failed" and "fell 42.8%" in s.why and s.max_drawdown_pct > 42
    assert s.equity == D(6020)  # what it failed at, not the closed trades alone


def test_at_the_end_open_losses_in_the_last_snapshot_count():
    desk = Desk()
    c = desk.start(days=10, max_drawdown_pct=None, require_stop=False, max_risk_pct=None)
    desk.at(1).buy(40, 100, stop=None)
    desk.at(2).sell(40, 113)  # +$520
    desk.at(3).buy(90, 100, stop=None)
    desk.at(4).snapshot(10000)  # the open position is down $520
    desk.at(5).buy(1, 50, symbol="MSFT", stop=None)
    desk.at(6).sell(1, 51, symbol="MSFT")  # +$1 after the snapshot
    s = score(desk.journal, c, START + timedelta(days=10))
    assert s.equity == D(10001) and s.state == "missed"


def test_stopping_early_never_passes():
    desk = Desk()
    desk.start(days=30)
    desk.at(1).buy(40, 100)
    desk.at(2).sell(40, 113)  # goal reached
    c = stop_challenge(desk.journal, "october", desk.now)
    s = score(desk.journal, c, desk.now)
    assert s.goal_reached and s.state == "stopped"
    assert score(desk.journal, c, START + timedelta(days=40)).state == "stopped"


def test_equity_after_a_trade_builds_on_the_last_snapshot():
    desk = Desk()
    c = desk.start()
    desk.at(1).buy(50, 100)  # $5,000, stop at 98: 1% at risk
    desk.at(1).buy(1, 50, symbol="MSFT")
    desk.at(2).snapshot(10600)  # AAPL up to 112
    desk.at(3).sell(1, 51, symbol="MSFT")  # +$1
    s = score(desk.journal, c, desk.now)
    assert s.state == "running" and s.equity == D(10601) and s.max_drawdown_pct == 0


def test_a_buy_without_a_stop_risks_its_whole_cost():
    desk = Desk()
    c = desk.start(require_stop=False)
    desk.at(1).buy(100, 100, stop=None)
    assert score(desk.journal, c, desk.now).breaks == (
        "Oct 2 AAPL: risked 100.0% of the account, over 2%",
    )


def test_crypto_needs_no_stop_and_risks_its_cost():
    desk = Desk()
    c = desk.start()
    btc = Instrument("BTC/USD", AssetClass.CRYPTO)
    desk.at(1).buy("0.003", 60000, stop=None, instrument=btc)  # $180, 1.8%
    assert score(desk.journal, c, desk.now).breaks == ()
    desk.at(2).buy("0.01", 60000, stop=None, instrument=btc)  # $600, 6%
    assert score(desk.journal, c, desk.now).breaks == (
        "Oct 3 BTC/USD: risked 6.0% of the account, over 2%",
    )


def test_a_ticket_proposed_before_the_start_keeps_its_playbook():
    desk = Desk()
    desk.at(1)
    c = desk.start(playbook="swing")
    desk.at(2).buy(1, 100, playbook="swing", proposed=0)
    assert score(desk.journal, c, desk.now).breaks == ()


def test_sells_close_the_challenges_own_shares_first():
    desk = Desk()
    desk.buy(10, 100)  # held before the challenge
    desk.at(1)
    c = desk.start()
    desk.at(2).buy(10, 150)
    desk.at(3).sell(10, 99)  # this challenge's trade: -$510, past the 5% limit
    s = score(desk.journal, c, desk.now)
    assert s.trades.trades == 1 and s.equity == D(9490) and s.state == "failed"
    desk.at(4).sell(10, 120)  # the old shares: not scored
    assert score(desk.journal, c, desk.now).trades.trades == 1


def option(right):
    """An AAPL contract at the 100 strike: AAPL261120C or AAPL261120P."""
    details = OptionDetails("AAPL", datetime(2026, 11, 20, tzinfo=UTC), D(100), right)
    return Instrument(f"AAPL261120{right.value[0].upper()}", AssetClass.OPTION, option=details)


def test_writing_an_option_is_checked_too():
    put, call = option(OptionRight.PUT), option(OptionRight.CALL)
    desk = Desk()
    c = desk.start(max_risk_pct=D(50))
    desk.at(1).sell(1, 2, instrument=put)  # owes up to $9,800: 98%
    desk.at(2).sell(1, 3, instrument=call)  # no shares to cover it
    desk.at(3).buy(1, 1, stop=None, instrument=call)  # buying it back opens nothing
    assert score(desk.journal, c, desk.now).breaks == (
        "Oct 2 AAPL261120P: risked 98.0% of the account, over 50%",
        "Oct 3 AAPL261120C: sold a call not covered by shares",
    )
    covered = Desk()
    covered.buy(100, 100)  # shares held from before
    covered.buy(1, 2, stop=None, instrument=call)  # a call held from before
    covered.at(1)
    c2 = covered.start()
    covered.at(2).sell(1, 3, instrument=call)  # sells the old call: not a new trade
    covered.at(3).sell(1, 3, instrument=call)  # writes one, covered by the shares
    s = score(covered.journal, c2, covered.now)
    assert s.breaks == () and s.trades.trades == 0


def test_days_are_the_markets():
    desk = Desk()
    desk.now = datetime(2026, 10, 1, 2, tzinfo=UTC)  # Sep 30 in New York
    c = desk.start(days=30, require_stop=True)
    assert c.rules()[0] == "reach +5% by Oct 30"
    desk.now = datetime(2026, 10, 2, 1, tzinfo=UTC)  # Oct 1, evening, in New York
    desk.buy(1, 100, stop=None)
    _, get_challenge = results_tools(desk.journal, clock=lambda: desk.now)
    (out,) = get_challenge()["running"]
    assert out["ends"] == "2026-10-30" and out["rules"][0] == "reach +5% by Oct 30"
    assert out["rule_breaks"] == ["Oct 1 AAPL: bought with no stop-loss"]


def test_two_starts_at_once_cant_both_pass(tmp_path, monkeypatch):
    path = tmp_path / "journal.db"
    first = Journal(path, check_same_thread=False)
    second = Journal(path, check_same_thread=False)
    real = challenges_module.challenges
    raised = []

    def start(journal):
        try:
            start_challenge(
                journal,
                name="october",
                account_ref=ACCOUNT,
                starting_equity=D(10000),
                days=30,
                goal_pct=D(5),
                now=START,
            )
        except ValueError as exc:
            raised.append(str(exc))

    def racing(journal):
        found = real(journal)
        if journal is first and not hasattr(racing, "other"):
            # the other start runs while this one is between its check and its write
            racing.other = threading.Thread(target=start, args=(second,))
            racing.other.start()
            racing.other.join(0.3)
        return found

    monkeypatch.setattr(challenges_module, "challenges", racing)
    start(first)
    racing.other.join(10)
    assert raised == ["there's already a challenge called october"]
    assert len(real(first)) == 1


def web(tmp_path, journal, mode="paper", equity=10000):
    equity = D(equity)
    account = Account(ACCOUNT, "USD", equity, equity, equity)
    return WebApp(
        journal,
        snapshot=lambda: Snapshot(account=account),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        broker_mode=lambda: mode,
        playbooks=["swing"],
    )


HEADERS = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


def get(app, path):
    return app.handle("GET", path, HEADERS)


def post(app, path, body):
    resp = app.handle("POST", path, HEADERS, body.encode())
    return urllib.parse.unquote(dict(resp.headers)["Location"])


def test_challenges_page(tmp_path):
    journal = Journal(check_same_thread=False)
    app = web(tmp_path, journal)
    assert 'href="/results/challenges"' in get(app, "/results").body
    page = get(app, "/results/challenges").body
    assert '<form method="post" action="/challenges/start"' in page
    assert '<option value="swing">swing</option>' in page
    assert 'href="/results" class="here"' in page  # Results stays lit in the menu
    said = post(app, "/challenges/start", "name=Oct+Swing&goal=5&days=30&max_drawdown=5")
    assert "a name is 1 to 40 letters" in said.lower()
    said = post(app, "/challenges/start", "name=oct&goal=abc&days=30")
    assert "Check the numbers" in said
    said = post(
        app, "/challenges/start", "name=oct&goal=5&days=30&max_risk=0&playbook=swing&stop=1"
    )
    assert "Started oct from $10,000.00" in said
    (c,) = challenges(journal)
    assert c.max_risk_pct is None and c.max_drawdown_pct is None and c.playbook == "swing"
    assert c.require_stop
    page = get(app, "/results/challenges").body
    assert 'role="progressbar"' in page and 'aria-valuenow="0"' in page
    assert "trade only with the swing playbook" in page and "/challenges/start" not in page
    said = post(app, "/challenges/stop", "name=oct")
    assert "Challenge stopped" in said
    page = get(app, "/results/challenges").body
    assert "<h2>Past challenges</h2>" in page and "Stopped early" in page
    assert "/challenges/start" in page  # a new one can start
    assert "already over" in post(app, "/challenges/stop", "name=oct")


def test_challenges_need_a_paper_account(tmp_path):
    journal = Journal(check_same_thread=False)
    live = web(tmp_path, journal, mode="live")
    page = get(live, "/results/challenges").body
    assert "Challenges run on a paper account" in page and "/challenges/start" not in page
    assert "paper account only" in post(live, "/challenges/start", "name=x&goal=5&days=30")
    assert challenges(journal) == []


def test_challenge_form_messages(tmp_path):
    journal = Journal(check_same_thread=False)
    page = get(web(tmp_path, journal, mode="live"), "/results/challenges").body
    assert "<code>--broker alpaca:paper</code>" in page
    said = post(web(tmp_path, journal), "/challenges/start", "name=oct&goal=5&days=abc")
    assert said.endswith("Check the numbers: whole days, percentages 0 to 100.")
    assert "int()" not in said and challenges(journal) == []
