"""Commands, watchlists and automations: plain-text parts a plugin can bring. A command is a
prompt you type as /NAME in chat, a watchlist a list of symbols the agent can read, and an
automation a job template that `automations add` writes into automation.toml, marked with
its plugin, so it follows the desk and goes when its pack goes."""

from __future__ import annotations

import io
import urllib.parse
import zipfile
from dataclasses import replace
from datetime import time

import pytest

from opentrader import cli
from opentrader.cli.common import desk_jobs, extras
from opentrader.cli.plugins import plugin_host
from opentrader.journal import Journal
from opentrader.playbooks import load_library
from opentrader.playbooks.extras import ExtraError, Extras, read_automation, read_watchlist
from opentrader.playbooks.packs import PackError, install_pack, read_pack
from opentrader.playbooks.tools import watchlist_tools
from opentrader.surfaces.chat import WebChat
from opentrader.surfaces.market_ui import MarketPanel
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.teams.loader import load_teams
from opentrader.triggers.config import AutomationConfig, Job
from opentrader.triggers.jobsfile import JobsFileError, add_job, remove_jobs

HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}
TECHS = 'description = "Big tech"\nsymbols = ["aapl", "MSFT", "AAPL", "brk.b"]\n'
SCAN = "---\ndescription: Scan a watchlist\nwatchlist: techs\n---\nWhich of these {args}?\n"
WATCH = (
    'description = "A morning look at the techs"\nat = "09:40"\ndays = "weekdays"\n'
    'prompt = "Look over my watchlist for setups."\nwatchlist = "techs"\n'
)


def zipped(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in files.items():
            z.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), body)
    return buf.getvalue()


PACK = zipped(
    {
        "pack.toml": 'name = "tech-pack"\n',
        "commands/scan.md": SCAN,
        "watchlists/techs.toml": TECHS,
        "automations/tech-watch.toml": WATCH,
    }
)


def install(home, data=PACK):
    with read_pack(data, load_library(home), load_teams(home)) as p:
        return install_pack(p, home, source="tech.zip")


# -- the parts ----------------------------------------------------------------------------


def test_built_in_commands_expand_with_their_words():
    found = extras()
    assert {"brief", "review"} <= set(found.commands)
    assert "friday-review" in found.automations
    prompt = found.expand("/review  NVDA")
    assert prompt is not None and prompt.startswith("Review NVDA for me.")
    assert found.expand("hello /brief") is None  # only at the start
    with pytest.raises(ExtraError, match="type it as /review SYMBOL"):
        found.expand("/review")
    with pytest.raises(ExtraError, match="no command /nope"):
        found.expand("/nope")
    assert found.expand("/brief and my crypto").endswith("\n\nand my crypto")


def test_a_command_reads_its_watchlist(tmp_path):
    (tmp_path / "commands").mkdir()
    (tmp_path / "watchlists").mkdir()
    (tmp_path / "commands/scan.md").write_text(SCAN)
    found = Extras()
    found.add_folder(tmp_path, "yours")
    with pytest.raises(ExtraError, match="needs the techs watchlist"):
        found.expand("/scan")
    (tmp_path / "watchlists/techs.toml").write_text(TECHS)
    found.add_folder(tmp_path, "yours")
    assert found.expand("/scan break out") == (
        "Which of these break out?\n\nWatchlist techs: AAPL, MSFT, BRK.B"
    )


@pytest.mark.parametrize(
    "body, why",
    [
        ('symbols = ["AAPL", "rm -rf"]\n', "isn't a symbol"),
        ("symbols = []\n", "symbols must be a list"),
        ('symbols = ["A"]\nurl = "x"\n', "unknown settings url"),
    ],
)
def test_a_bad_watchlist_is_refused(tmp_path, body, why):
    path = tmp_path / "w.toml"
    path.write_text(body)
    with pytest.raises(ExtraError, match=why):
        read_watchlist(path)


@pytest.mark.parametrize(
    "body, why",
    [
        (WATCH + 'model = "anthropic:x"\n', "unknown settings model"),
        (WATCH.replace("09:40", "9am"), "at must be HH:MM"),
        (WATCH.replace("weekdays", "fortnightly"), "days must be"),
    ],
)
def test_an_automation_cant_pick_a_model_or_a_bad_time(tmp_path, body, why):
    path = tmp_path / "a.toml"
    path.write_text(body)
    with pytest.raises(ExtraError, match=why):
        read_automation(path)


def test_the_agent_reads_watchlists_with_a_tool(tmp_path):
    (tmp_path / "techs.toml").write_text(TECHS)
    [get] = watchlist_tools({"techs": read_watchlist(tmp_path / "techs.toml")})
    assert get() == {"watchlists": [{"name": "techs", "description": "Big tech", "count": 3}]}
    assert get("techs")["symbols"] == ("AAPL", "MSFT", "BRK.B")
    with pytest.raises(ValueError, match="no watchlist 'x'"):
        get("x")


def test_the_web_chat_sends_the_commands_prompt():
    sent = []

    class Desk:
        session = type("S", (), {"messages": []})()
        gate = None
        model = "fake:x"
        engine = type("E", (), {"run": lambda self, s, t: sent.append(t) or Result()})()

    class Result:
        text, stop_reason = "ok", "end"

    chat = WebChat(lambda c: Desk(), str, expand=lambda t: extras().expand(t))
    assert chat.send("/nope") == "No command /nope (yours: /brief, /review)."
    assert chat.send("/review TSLA") is None
    chat._thread.join(5)
    assert sent[0].startswith("Review TSLA for me.")
    assert chat.state().entries[0].text == "/review TSLA"  # you see what you typed


# -- automation.toml ----------------------------------------------------------------------


def test_a_weekly_job_runs_on_its_weekday_when_the_market_is_open():
    from datetime import datetime

    from opentrader.governance.calendar import MARKET_TZ, MarketCalendar

    weekly = Job("fri", time(15, 30), "x", "fridays")
    cal = MarketCalendar()
    on = weekly.scheduled_for(datetime(2026, 11, 13, 16, tzinfo=MARKET_TZ), cal)
    assert on == datetime(2026, 11, 13, 15, 30, tzinfo=MARKET_TZ)
    assert weekly.scheduled_for(datetime(2026, 11, 12, 16, tzinfo=MARKET_TZ), cal) is None
    good_friday = datetime(2026, 4, 3, 16, tzinfo=MARKET_TZ)
    assert weekly.scheduled_for(good_friday, cal) is None
    assert (
        AutomationConfig.from_mapping(
            {"jobs": [{"name": "w", "at": "09:00", "prompt": "x", "days": "mondays"}]}
        )
        .jobs[0]
        .days
        == "mondays"
    )


def job(name="watch", **kw):
    return Job(name, time(9, 40), 'Say "hi"\nthen go', "weekdays", **kw)


def test_adding_and_removing_a_job_keeps_your_file(tmp_path):
    path = tmp_path / "automation.toml"
    mine = '# my notes\n[inbox]\nttl_minutes = 60\n\n[[jobs]]\nname = "mine"\nat = "10:00"\n'
    mine += 'prompt = "x"\n\n# the next table\n[run]\ntoken_budget = 1000\n'
    path.write_text(mine)
    add_job(path, job(plugin="pack-tech-pack", automation="tech-watch", watchlist="techs"))
    config = AutomationConfig.load(path)
    assert [j.name for j in config.jobs] == ["mine", "watch"]
    assert (
        config.jobs[1].prompt == 'Say "hi"\nthen go' and config.jobs[1].plugin == "pack-tech-pack"
    )
    assert config.inbox_ttl.total_seconds() == 3600 and config.token_budget == 1000
    with pytest.raises(JobsFileError, match="already in"):
        add_job(path, job())
    assert remove_jobs(path, lambda j: j.plugin == "pack-tech-pack") == ["watch"]
    assert path.read_text() == mine


def test_a_file_that_doesnt_read_is_left_alone(tmp_path):
    path = tmp_path / "automation.toml"
    path.write_text("jobs = [")
    with pytest.raises(JobsFileError, match="doesn't read, so nothing changed"):
        add_job(path, job())
    path.write_text('jobs = [{ name = "x", at = "10:00", prompt = "y", plugin = "p" }]\n')
    with pytest.raises(JobsFileError, match="can't edit: remove x"):
        remove_jobs(path, lambda j: True)
    assert path.read_text().startswith("jobs = [")


def test_automations_add_marks_its_plugin_and_follows_the_desk(isolated_home, capsys):
    path = isolated_home / "automation.toml"
    args = ["automations", "--config", str(path)]
    assert cli.main([*args, "add", "friday-review", "--at", "16:00", "--name", "fri"]) == 0
    [added] = AutomationConfig.load(path).jobs
    assert (added.name, added.at, added.plugin, added.automation) == (
        "fri",
        time(16, 0),
        "starter",
        "friday-review",
    )
    assert cli.main(args) == 0
    assert "friday-review · 15:30 New York, Fridays · added as fri" in capsys.readouterr().out
    assert [j.name for j in desk_jobs(AutomationConfig.load(path)).jobs] == ["fri"]
    assert cli.main(["plugins", "disable", "starter"]) == 0
    assert desk_jobs(AutomationConfig.load(path)).jobs == ()
    assert "skipped: its plugin starter is off this desk" in capsys.readouterr().err
    assert cli.main([*args, "add", "friday-review"]) == 2  # off: not on this desk
    assert cli.main(["plugins", "enable", "starter"]) == 0
    assert cli.main([*args, "remove", "fri"]) == 0
    assert AutomationConfig.load(path).jobs == ()
    path.write_text('[[jobs]]\nname = "mine"\nat = "10:00"\nprompt = "x"\nplugin = "gone"\n')
    assert desk_jobs(AutomationConfig.load(path)).jobs == ()
    assert "its plugin gone isn't installed" in capsys.readouterr().err
    assert cli.main([*args, "remove", "mine"]) == 2  # one you wrote yourself stays


# -- packs --------------------------------------------------------------------------------


def test_a_pack_brings_all_three_and_takes_its_jobs_when_it_goes(isolated_home, capsys):
    with read_pack(PACK, load_library(isolated_home)) as p:
        text = "\n".join(p.describe())
    assert "command scan: Scan a watchlist" in text and "type /scan in chat" in text
    assert "watchlist techs: Big tech" in text and "3: AAPL, MSFT, BRK.B" in text
    assert "09:40 New York, weekdays days, once you add it" in text
    assert install(isolated_home) == [
        "commands/scan.md",
        "watchlists/techs.toml",
        "automations/tech-watch.toml",
    ]
    assert extras().expand("/scan run") is not None
    path = isolated_home / "automation.toml"
    assert cli.main(["automations", "--config", str(path), "add", "tech-watch"]) == 0
    [added] = desk_jobs(AutomationConfig.load(path)).jobs
    assert added.plugin == "pack-tech-pack"
    assert added.prompt.endswith("\n\nWatchlist techs: AAPL, MSFT, BRK.B")
    assert cli.main(["plugins", "info", "pack-tech-pack"]) == 0
    out = capsys.readouterr().out
    assert "command scan" in out and "automation tech-watch" in out
    assert "Adds a watchlist of 3 symbols" in out
    assert cli.main(["plugins", "disable", "pack-tech-pack"]) == 0
    assert "scan" not in extras().commands and desk_jobs(AutomationConfig.load(path)).jobs == ()
    assert cli.main(["plugins", "enable", "pack-tech-pack"]) == 0
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OPENTRADER_AUTOMATION", str(path))
        assert cli.main(["pack", "remove", "tech-pack"]) == 0
    assert "job tech-watch in automation.toml" in capsys.readouterr().out
    assert (
        AutomationConfig.load(path).jobs == () and not (isolated_home / "commands/scan.md").exists()
    )


@pytest.mark.parametrize(
    "files, why",
    [
        ({"commands/x/y.md": SCAN}, "one commands/NAME.md file"),
        ({"watchlists/Bad.toml": TECHS}, "one watchlists/NAME.toml file"),
        ({"automations/a.toml": WATCH + "x = 1\n"}, "unknown settings x"),
    ],
)
def test_a_pack_with_a_broken_part_is_refused(isolated_home, files, why):
    with pytest.raises(PackError, match=why):
        read_pack(zipped(files), load_library(isolated_home))


# -- the Marketplace ----------------------------------------------------------------------


def test_the_plugin_page_adds_an_automation(isolated_home, tmp_path):
    added = []
    panel = MarketPanel(plugin_host, add_automation=lambda *a: added.append(a) or "Added job fri.")
    app = WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda *a, **k: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        market=panel,
    )
    html = app.handle("GET", "/marketplace/plugin?id=starter", HOST).body
    assert "<code>/brief</code>, <code>/review</code>" in html
    assert 'action="/marketplace/automation"' in html and 'value="15:30"' in html
    assert '<option value="fridays" selected>Fridays</option>' in html
    assert "Runs the agent 15:30 New York, Fridays, once you add it" in html
    form = {"automation": "friday-review", "name": "fri", "at": "16:00", "days": "daily"}
    r = app.handle("POST", "/marketplace/automation", HOST, urllib.parse.urlencode(form).encode())
    assert added == [("friday-review", "fri", "16:00", "daily")]
    where = urllib.parse.unquote(dict(r.headers)["Location"])
    assert where.startswith("/marketplace/plugin?id=starter") and "Added job fri." in where
    app.market = replace(panel, add_automation=None)
    html = app.handle("GET", "/marketplace/plugin?id=starter", HOST).body
    assert "<code>opentrader automations add friday-review</code>" in html
