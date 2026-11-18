"""Strategies under the hood: a folder each (main is the home itself), the journal tagging
every event with its strategy, and `opentrader run` serving every strategy."""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.cli.automation import _run_words, run_lock
from opentrader.cli.common import automation_path, every_automation_path
from opentrader.core import Instrument, OrderIntent, Quote, Side
from opentrader.core.paths import (
    StrategyError,
    strategy,
    strategy_home,
    strategy_names,
)
from opentrader.firstrun import FILLED, apply_settings, load_settings, update_settings
from opentrader.governance import OrderGate, RiskLimits
from opentrader.journal import Journal, scoped
from opentrader.playbooks.packs import remove_pack
from opentrader.plugins.desk import read_desk
from opentrader.triggers import Inbox
from opentrader.triggers.config import AutomationConfig


def make(name, home):
    (home / "strategies" / name).mkdir(parents=True)
    return home / "strategies" / name


# -- where a strategy's files are ---------------------------------------------------------


def test_main_is_the_home_and_nothing_moves_on_disk(isolated_home):
    assert strategy() == "main" and strategy_names() == ["main"]
    assert strategy_home() == isolated_home
    assert automation_path() == isolated_home / "automation.toml"
    assert not (isolated_home / "strategies").exists()


def test_the_strategy_comes_from_the_env_then_the_picked_one(isolated_home, monkeypatch):
    swing = make("swing", isolated_home)
    make("wheel", isolated_home)
    (isolated_home / "strategies" / "Bad Name").mkdir()
    (isolated_home / "strategies" / "notes.txt").write_text("not a strategy")
    assert strategy_names() == ["main", "swing", "wheel"]
    (isolated_home / "strategies" / "current").write_text("wheel\n")
    assert strategy() == "wheel"
    monkeypatch.setenv("OPENTRADER_STRATEGY", "swing")
    assert strategy() == "swing" and strategy_home() == swing
    assert automation_path() == swing / "automation.toml"


@pytest.mark.parametrize("name", ["nope", "../x", "Main", "-x", "current", "all"])
def test_an_unknown_or_bad_strategy_never_starts_an_empty_one(isolated_home, name):
    with pytest.raises(StrategyError):
        strategy_home(name)
    assert not (isolated_home / "strategies").exists()


def test_a_strategy_keeps_its_own_account_and_shares_the_model(isolated_home, monkeypatch):
    update_settings(model="ollama:qwen3", saved_keys=[], broker="ibkr:paper", playbook="swing")
    swing = make("swing", isolated_home)
    monkeypatch.setenv("OPENTRADER_STRATEGY", "swing")
    assert load_settings() == {"model": "ollama:qwen3", "saved_keys": []}  # main's isn't its
    update_settings(broker="alpaca:paper", kit="swing-alpaca", model="anthropic:x")
    assert "model" not in (swing / "settings.toml").read_text()
    assert load_settings()["broker"] == "alpaca:paper"
    assert load_settings()["model"] == "anthropic:x"  # one model for every strategy
    env: dict[str, str] = {}
    apply_settings(env)
    assert env["OPENTRADER_BROKER"] == "alpaca:paper" and "OPENTRADER_PLAYBOOK" not in env
    monkeypatch.delenv("OPENTRADER_STRATEGY")
    assert load_settings()["broker"] == "ibkr:paper"  # main's own are as they were


# -- the journal ------------------------------------------------------------------------------


def test_an_old_journal_gets_the_column_and_its_events_are_mains(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,"
        " session_id TEXT NOT NULL, kind TEXT NOT NULL, account_ref TEXT, ticket_id TEXT,"
        " order_id TEXT, payload TEXT NOT NULL);"
        "INSERT INTO events (ts, session_id, kind, payload)"
        " VALUES ('2026-11-02T15:00:00+00:00', 's', 'signal', '{}');"
    )
    db.commit()
    db.close()
    journal = Journal(path, strategy="swing")
    [old] = journal.events()
    assert old.strategy == "main"
    journal.record("signal", {})
    assert [e.strategy for e in journal.events()] == ["main", "swing"]
    assert [e.id for e in journal.view("main").events()] == [old.id]
    with pytest.raises(sqlite3.IntegrityError):  # still append-only
        journal._db.execute("UPDATE events SET strategy = 'x'")
    Journal(path).close()  # a second open finds the column there


def test_a_view_reads_one_strategy_and_the_whole_journal_reads_all():
    journal = Journal(strategy="main")
    swing = journal.view("swing")
    journal.record("signal", {"n": 1})
    swing.record("signal", {"n": 2})
    assert [e.payload["n"] for e in journal.events()] == [1, 2]
    assert [e.payload["n"] for e in swing.events()] == [2]
    assert [e.payload["n"] for e in journal.view().events()] == [1]
    assert scoped(swing) is swing and scoped(journal).scope == "main"
    assert swing.count("signal") == 1 and journal.count("signal") == 2


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), datetime.now(UTC))

    def bars(self, instrument, timeframe, start, end):
        return []


def ticket(journal):
    data = Prices()
    inbox = Inbox(journal)
    limits = RiskLimits(market_gap_pct=D(0))
    gate = OrderGate(PaperBroker(data), data, journal, limits, queue=inbox.add)
    intent = OrderIntent(
        "paper:main", Instrument("AAPL"), Side.BUY, D(10), stop_loss=D(95), source="signal:s1"
    )
    return gate.propose(intent).ticket_id


def test_each_strategy_sees_only_its_own_inbox_and_the_guardrails_see_all():
    journal = Journal(strategy="main")
    mine = ticket(journal)
    theirs = ticket(journal.view("swing"))
    now = datetime.now(UTC)
    assert [i.ticket_id for i in Inbox(journal).pending(now)] == [mine]
    assert [i.ticket_id for i in Inbox(journal.view("swing")).pending(now)] == [theirs]
    # the gate's journal is the whole one: a cap counts every strategy's orders
    assert {e.ticket_id for e in journal.events(kind="proposal")} == {mine, theirs}


def test_an_event_about_a_ticket_belongs_to_the_strategy_it_started_in():
    journal = Journal(strategy="main")
    swing = journal.view("swing")
    swing.record("proposal", {}, ticket_id="t1", order_id=None)
    swing.record("order", {}, ticket_id="t1", order_id="o1")
    journal.record("inbox_claimed", {}, ticket_id="t1")  # another process's work on it
    journal.record("fill", {}, order_id="o1")
    assert {e.strategy for e in journal.events()} == {"swing"}
    assert len(swing.events()) == 4


# -- `opentrader strategy` ---------------------------------------------------------------------


def test_new_and_use_make_and_pick_a_strategy(isolated_home, capsys):
    assert cli.main(["plugins", "disable", "alpaca"]) == 0
    assert cli.main(["strategy", "new", "swing"]) == 0
    folder = isolated_home / "strategies" / "swing"
    assert folder.is_dir()
    if os.name == "posix":
        assert folder.stat().st_mode & 0o777 == 0o700
    assert not read_desk(folder).has("alpaca")  # what main turned off stays off
    assert "strategy use swing" in capsys.readouterr().out
    assert cli.main(["strategy", "new", "swing"]) == 2  # there already
    assert cli.main(["strategy", "new", "main"]) == 2
    assert cli.main(["strategy", "use", "swing"]) == 0
    assert strategy() == "swing"
    assert cli.main(["strategy", "list"]) == 0
    out = capsys.readouterr().out
    assert "* swing" in out and "  main" in out
    assert cli.main(["strategy", "show"]) == 0
    assert str(folder) in capsys.readouterr().out
    assert cli.main(["strategy", "use", "main"]) == 0
    assert strategy() == "main" and not (isolated_home / "strategies" / "current").exists()


def test_a_template_sets_up_the_new_strategy_and_leaves_main_alone(isolated_home, capsys):
    update_settings(model="ollama:qwen3", saved_keys=[])
    before = (isolated_home / "settings.toml").read_text()
    assert cli.main(["strategy", "new", "wheel", "--template", "options-wheel", "--use"]) == 0
    folder = isolated_home / "strategies" / "wheel"
    assert (isolated_home / "settings.toml").read_text() == before
    assert not (isolated_home / "automation.toml").exists()
    [job] = AutomationConfig.load(folder / "automation.toml").jobs
    assert job.automation == "wheel-check"
    assert strategy() == "wheel"
    assert load_settings()["kit"] == "options-wheel"
    assert os.environ.get("OPENTRADER_STRATEGY") is None  # the template's run put it back
    assert "OPENTRADER_BROKER" not in FILLED  # and filled no account into this process
    assert cli.main(["strategy", "new", "x", "--template", "nope"]) == 2
    assert not (isolated_home / "strategies" / "x").exists()


def test_strategy_flag_picks_one_and_an_unknown_one_stops_the_command(isolated_home, capsys):
    make("swing", isolated_home)
    assert cli.main(["--strategy", "nope", "jobs"]) == 2
    assert "no strategy 'nope'" in capsys.readouterr().err
    assert cli.main(["--strategy", "swing", "jobs"]) == 0
    assert os.environ["OPENTRADER_STRATEGY"] == "swing"


def test_a_picked_strategy_that_is_gone_can_still_be_switched_back(isolated_home, capsys):
    (isolated_home / "strategies").mkdir(parents=True)
    (isolated_home / "strategies" / "current").write_text("gone\n")
    assert cli.main(["jobs"]) == 2
    assert "strategy use main" in capsys.readouterr().err
    assert cli.main(["strategy", "list"]) == 0
    assert cli.main(["strategy", "use", "main"]) == 0
    assert cli.main(["jobs"]) == 0


def test_removing_a_pack_takes_its_jobs_out_of_every_strategy(isolated_home):
    swing = make("swing", isolated_home)
    job = '[[jobs]]\nname = "{n}"\nat = "09:00"\nprompt = "x"\nplugin = "pack-demo"\n'
    (isolated_home / "automation.toml").write_text(job.format(n="a"))
    (swing / "automation.toml").write_text(job.format(n="b"))
    (isolated_home / "packs.toml").write_text("[demo]\npaths = []\n")
    assert every_automation_path() == [
        isolated_home / "automation.toml",
        swing / "automation.toml",
    ]
    removed, _ = remove_pack("demo", isolated_home, every_automation_path())
    assert len([r for r in removed if r.startswith("job ")]) == 2
    assert not AutomationConfig.load(swing / "automation.toml").jobs


# -- `opentrader run` --------------------------------------------------------------------------


def test_each_strategy_has_its_own_run_lock(isolated_home, tmp_path, monkeypatch):
    make("swing", isolated_home)
    path = str(tmp_path / "j.db")
    main_lock = run_lock(path)
    assert main_lock is not None and run_lock(path) is None
    monkeypatch.setenv("OPENTRADER_STRATEGY", "swing")
    swing_lock = run_lock(path)
    assert swing_lock is not None and run_lock(path) is None
    main_lock.close()
    swing_lock.close()


def test_run_words_are_what_follows_run():
    assert _run_words(["--strategy", "run", "run", "--once"]) == ["--once"]
    assert _run_words(["run", "--every", "5"]) == ["--every", "5"]


def test_run_with_several_strategies_refuses_one_strategys_flags(isolated_home, capsys):
    make("swing", isolated_home)
    assert cli.main(["run", "--once", "--config", "x.toml", "--journal", "j.db"]) == 2
    assert "--strategy NAME" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="slow to start processes there")
def test_run_serves_every_strategy_each_in_its_own_loop(isolated_home, tmp_path, capfd):
    make("swing", isolated_home)
    journal = tmp_path / "j.db"
    assert cli.main(["run", "--once", "--journal", str(journal)]) == 0
    out = capfd.readouterr().out
    assert "2 strategies: main, swing" in out
    assert "[main ] opentrader run" in out and "[swing] opentrader run" in out
    # each took its own lock, so both ran; neither is held now
    assert run_lock(str(journal)) is not None
