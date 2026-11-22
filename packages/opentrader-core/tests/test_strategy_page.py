"""The strategy page and New strategy: copying, archiving, the rules form, and the pages."""

from __future__ import annotations

import pytest

from opentrader import cli
from opentrader.cli.common import library
from opentrader.cli.strategies import archive_strategy, make_strategy, strategy_info
from opentrader.cli.ui import strategy_panel
from opentrader.core.paths import StrategyError, strategy_names
from opentrader.firstrun import settings_of, update_settings
from opentrader.journal import Journal
from opentrader.playbooks.loader import PlaybookError
from opentrader.playbooks.rules import read_form, rule_values, save_rules
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.surfaces.web.frame import Strategies
from opentrader.triggers.config import AutomationConfig

HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


# -- making, copying and archiving ---------------------------------------------------------


def test_a_copy_takes_the_setup_and_never_real_money(isolated_home, capsys):
    assert cli.main(["strategy", "new", "wheel", "--template", "options-wheel"]) == 0
    update_settings(None, model="ollama:qwen3", saved_keys=[])
    lines = make_strategy("wheel-2", copy_from="wheel")
    assert "copied wheel's rules, plugins, sources and schedule" in "\n".join(lines)
    copy = settings_of("wheel-2")
    assert (copy["kit"], copy["broker"], copy["playbook"]) == (
        "options-wheel",
        "alpaca:paper",
        "wheel",
    )
    assert copy["model"] == "ollama:qwen3"  # shared, not copied
    [job] = AutomationConfig.load(isolated_home / "strategies" / "wheel-2" / "automation.toml").jobs
    assert job.automation == "wheel-check"
    # a copy of a real-money strategy starts on paper
    update_settings(None, broker="alpaca:live")  # main
    lines = make_strategy("from-main", copy_from="main")
    assert settings_of("from-main")["broker"] == "paper"
    assert any("trades real money; this copy is on paper" in line for line in lines)
    # and a new strategy can't be put on a real-money account
    with pytest.raises(StrategyError, match="real-money account"):
        make_strategy("live-one", account="alpaca:live")
    with pytest.raises(StrategyError, match="not both"):
        make_strategy("both", template="options-wheel", copy_from="wheel")
    with pytest.raises(StrategyError, match="no strategy"):
        make_strategy("ghost", copy_from="nope")
    assert "live-one" not in strategy_names() and "ghost" not in strategy_names()
    make_strategy("on-alpaca", account="alpaca:paper")
    assert settings_of("on-alpaca")["broker"] == "alpaca:paper"


def test_archive_puts_a_strategy_away(isolated_home, capsys):
    make_strategy("swing")
    assert cli.main(["strategy", "use", "swing"]) == 0
    said = archive_strategy("swing")
    assert "archived swing" in said and "swing" not in strategy_names()
    shelf = isolated_home / "strategies" / ".archived"
    assert [p.name.startswith("swing-") for p in shelf.iterdir()] == [True]
    assert not (isolated_home / "strategies" / "current").exists()  # back on main
    with pytest.raises(StrategyError, match="can't be archived"):
        archive_strategy("main")
    assert cli.main(["strategy", "archive", "nope"]) == 2


def test_strategy_info_reads_its_files(isolated_home):
    make_strategy("wheel", template="options-wheel")
    info = strategy_info("wheel")
    assert (info.account, info.playbook, info.kit) == ("alpaca:paper", "wheel", "options-wheel")
    assert [j.name for j in info.jobs] == ["wheel-check"] and "Mondays" in info.jobs[0].when
    assert info.watchlists == ("wheel",) and info.problems == ()


# -- the rules form --------------------------------------------------------------------------


def test_the_rules_form_writes_your_copy_and_keeps_what_it_doesnt_show(isolated_home):
    swing = library().get_playbook("swing")
    assert rule_values(swing)["max_position_pct"] == "15"
    assert rule_values(swing)["require_stop_loss"] == "1"
    form = {
        "description": "Swing, smaller",
        "persona": "Trade less.",
        "max_position_pct": "7.5%",
        "max_open_positions": "4",
        "max_order_notional": "$2,500",
        "require_stop_loss": "1",
    }
    description, persona, risk = read_form(form)
    assert risk == {
        "max_position_pct": 7.5,
        "max_open_positions": 4,
        "max_order_notional": 2500,
        "require_stop_loss": True,
    }
    path = save_rules(swing, description, persona, risk, isolated_home)
    assert path == isolated_home / "playbooks" / "swing" / "PLAYBOOK.md"
    mine = library().get_playbook("swing")
    assert mine.source == "yours" and mine.description == "Swing, smaller"
    assert mine.persona == "Trade less." and mine.skills == swing.skills
    assert mine.risk["max_position_pct"] == 7.5 and "market_hours_only" not in mine.risk
    for bad, why in (
        ({**form, "max_open_positions": "2.5"}, "whole number"),
        ({**form, "max_position_pct": "-1"}, "above 0"),
        ({**form, "max_position_pct": "lots"}, "isn't a number"),
        ({**form, "description": " "}, "what the rules are for"),
    ):
        with pytest.raises(PlaybookError, match=why):
            read_form(bad)


# -- the pages -------------------------------------------------------------------------------


def web(tmp_path, switched=None):
    names = {"current": "main"}

    def switch(name):
        if name not in strategy_names():
            return "no such strategy"
        names["current"] = name
        if switched is not None:
            switched.append(name)
        return None

    return WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        strategies=Strategies(lambda: names["current"], lambda: [], switch),
        strategy_pages=strategy_panel(None, False),
    )


def get(app, path):
    return app.handle("GET", path, HOST).body


def post(app, path, body):
    resp = app.handle("POST", path, HOST, body.encode())
    return resp, dict(resp.headers).get("Location", "")


def test_the_strategy_page_says_what_it_needs_and_how_it_decides(isolated_home, tmp_path):
    from urllib.parse import unquote

    make_strategy("wheel", template="options-wheel")
    switched = []
    app = web(tmp_path, switched)
    page = get(app, "/strategy")
    assert "<title>Main" in page and "Ready: " in page
    assert "Something to bring ideas" in page and 'href="/settings/automation">Add a source' in page
    assert "No playbook" in page and "Off. This strategy trades paper money on paper" in page
    assert "Archive" not in page  # main can't be archived
    assert 'href="/strategy/new?copy=main">Duplicate' in page
    # on the wheel: its template's checklist, its rules as a form, its schedule
    assert post(app, "/strategy/use", "name=wheel&back=/strategy")[1].startswith("/strategy")
    page = get(app, "/strategy")
    assert "Turn on options" in page and 'href="/settings/risk"' in page
    assert 'name="max_position_pct" value="10"' in page and "View as text" in page
    assert "wheel-check (10:15 New York, Mondays)" in page
    assert "Archive it" in page
    assert "name: wheel" in get(app, "/strategy/rules")
    # saving the rules
    form = "playbook=wheel&description=Wheel%2C+tighter&max_position_pct=5&persona=Small."
    resp, where = post(app, "/strategy/rules", form)
    assert "Saved your copy of the wheel rules" in unquote(where)
    assert library().get_playbook("wheel").risk["max_position_pct"] == 5
    resp, where = post(app, "/strategy/rules", "playbook=wheel&description=x&max_position_pct=0")
    assert "Not saved" in unquote(where)


def test_new_strategy_makes_one_and_opens_it(isolated_home, tmp_path):
    from urllib.parse import unquote

    switched = []
    app = web(tmp_path, switched)
    page = get(app, "/strategy/new")
    assert "Options wheel" in page and "Copy Main" in page and "Start empty" in page
    assert 'name="new_strategy" value="1"' in page
    copy = get(app, "/strategy/new?copy=main")
    assert 'value="copy:main" checked' in copy and 'value="main-2"' in copy
    resp, where = post(app, "/strategy/new", "name=wheel&from=kit%3Aoptions-wheel&account=")
    assert where.startswith("/strategy?msg=") and "Made Wheel" in unquote(where)
    assert switched == ["wheel"] and settings_of("wheel")["kit"] == "options-wheel"
    resp, where = post(app, "/strategy/new", "name=wheel&from=empty")
    assert "Not made: there is already a strategy" in unquote(where)
    resp, where = post(app, "/strategy/new", "name=Bad+Name&from=empty")
    assert "Not made" in unquote(where)
    # archive the one shown: back to main first
    resp, where = post(app, "/strategy/archive", "name=wheel")
    assert "Archived wheel" in unquote(where) and switched[-1] == "main"
    assert "wheel" not in strategy_names()


def test_a_new_strategy_from_afar_needs_a_fresh_code():
    from types import SimpleNamespace

    from opentrader.surfaces.web.html import _remote_html

    asked: list[str] = []
    remote = SimpleNamespace(check_code=lambda code, ip, what: asked.append(what) or "need a code")
    fake = SimpleNamespace(remote=remote, _safe_back=lambda b: b)
    form = {"name": "wheel", "from": "kit:options-wheel"}
    resp = WebApp._second_factor(fake, "/strategy/new", form, "1.2.3.4")
    assert resp is not None and asked == ["new strategy"]
    assert dict(resp.headers)["Location"].startswith("/strategy/new?from=kit%3Aoptions-wheel")
    page = '<form method="post" action="/strategy/new" class="newstrat">'
    page += '<input type="hidden" name="new_strategy" value="1">'
    assert 'name="code"' in _remote_html(page, "t")


def test_the_switcher_reads_the_journal_the_ui_was_rebuilt_with(isolated_home, tmp_path):
    """Switching strategies builds the UI again with a new journal and closes the old one;
    the switcher's inbox counts must not keep reading the closed one."""
    from opentrader.cli.ui import strategy_cards

    make_strategy("wheel")
    path = str(tmp_path / "journal.db")
    old = Journal(path, check_same_thread=False)
    assert [c.name for c in strategy_cards(old, None)] == ["main", "wheel"]
    old.close()
    new = Journal(path, check_same_thread=False)
    assert [c.waiting for c in strategy_cards(new, None)] == [0, 0]
