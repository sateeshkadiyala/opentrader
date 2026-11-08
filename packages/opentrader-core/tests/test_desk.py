"""The desk file: which plugins are on this desk, enforced where connectors and the library
load, and changed from the CLI and the Marketplace."""

from __future__ import annotations

from importlib.metadata import entry_points

import pytest

from opentrader import cli
from opentrader.cli import common
from opentrader.cli.common import connector_registry, library, team_library
from opentrader.cli.plugins import plugin_host
from opentrader.connectors import ConnectorOffError, ConnectorRegistry
from opentrader.connectors import registry as registry_module
from opentrader.journal import Journal
from opentrader.plugins.desk import DeskFile, DeskFileError, read_desk, what_is_off
from opentrader.plugins.host import find_packages
from opentrader.plugins.market import listings
from opentrader.surfaces.market_ui import MarketPanel
from opentrader.surfaces.web import Snapshot, WebApp

HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


def desk(home, *plugins):
    home.mkdir(parents=True, exist_ok=True)
    (home / "desk.toml").write_text(
        "plugins = [" + ", ".join(f'"{p}"' for p in plugins) + "]\n", encoding="utf-8"
    )


EVERYTHING_BUT_ALPACA = (
    "paper", "csv", "email", "starter", "ibkr", "schwab", "yfinance", "telegram", "discord", "slack"
)  # fmt: skip


# -- the file --------------------------------------------------------------------------------


def test_no_desk_file_means_every_plugin_is_on(isolated_home):
    d = read_desk(isolated_home)
    assert d.plugins is None and d.has("anything") and d.has("yours")
    assert what_is_off(d, find_packages()).connectors == {}


@pytest.mark.parametrize(
    "text, error",
    [
        ("plugins = [", "not valid TOML"),
        ('plugins = "paper"', "must be a list of plugin ids"),
        ('plugins = ["Bad Id"]', "is not a plugin id"),
        ("plugins = []\nlive = true", "unknown keys live"),
    ],
)
def test_a_desk_file_that_cant_be_used_stops_rather_than_turning_everything_on(
    isolated_home, capsys, text, error
):
    isolated_home.mkdir(parents=True)
    (isolated_home / "desk.toml").write_text(text)
    with pytest.raises(DeskFileError, match=error):
        read_desk(isolated_home)
    assert cli.main(["connectors"]) == 2
    assert error in capsys.readouterr().err
    assert cli.main(["halt"]) == 0  # what doesn't load plugins still works


def test_yours_is_always_on(isolated_home):
    desk(isolated_home)
    assert read_desk(isolated_home).has("yours") and not read_desk(isolated_home).has("paper")


# -- enforced where things load --------------------------------------------------------------


def test_a_plugin_off_the_desk_is_never_imported(isolated_home, monkeypatch):
    desk(isolated_home, *EVERYTHING_BUT_ALPACA)
    loaded: list[str] = []

    class Spy:  # an entry point that notes when it is imported
        def __init__(self, ep):
            self.ep = ep

        def __getattr__(self, name):
            return getattr(self.ep, name)

        def load(self):
            loaded.append(self.ep.name)
            return self.ep.load()

    def spied(**kw):
        return [Spy(ep) for ep in entry_points(**kw)]

    monkeypatch.setattr(registry_module, "entry_points", spied)
    monkeypatch.setattr(common, "entry_points", spied)
    registry = connector_registry()
    library()
    team_library()
    assert "alpaca" not in loaded and "ibkr" in loaded
    assert "alpaca" not in {d.id for d in registry.descriptors()}
    with pytest.raises(ConnectorOffError) as caught:
        registry.get("alpaca")
    assert str(caught.value) == (
        "alpaca comes with the alpaca plugin, which is off on this desk; "
        "add it with `opentrader plugins enable alpaca`"
    )


def test_opening_an_off_connector_says_which_plugin_to_turn_on(isolated_home, capsys):
    desk(isolated_home, "csv", "starter")  # paper is off
    assert cli.main(["connectors", "--check", "paper:main"]) != 0
    out = capsys.readouterr()
    assert "opentrader plugins enable paper" in out.out + out.err
    from opentrader.cli.common import open_connectors

    problems: list[str] = []
    data, broker = open_connectors("yfinance", None, None, "paper:main", problems)
    assert broker is None and any("plugins enable paper" in p for p in problems)


def test_the_skip_is_by_distribution():
    off = what_is_off(DeskFile(frozenset({"paper"})), find_packages())
    assert off.distributions["opentrader-alpaca"] == "alpaca"
    assert off.connectors["telegram-user"] == "telegram"
    registry = ConnectorRegistry()

    class Dist:
        name = "opentrader-alpaca"

    class Ep:
        name = "alpaca"
        dist = Dist()

        def load(self):
            raise AssertionError("imported a plugin that is off")

    assert registry.discover([Ep()], skip=off.skips) == []  # type: ignore[list-item]
    assert registry.discovery_errors == []


def test_starter_off_takes_its_playbooks_skills_and_team_away(isolated_home):
    assert "swing" in library().playbooks and "swing-team" in team_library().teams
    desk(isolated_home, "paper", "csv", "yfinance")
    assert "swing" not in library().playbooks and "trade-plan" not in library().skills
    assert "swing-team" not in team_library().teams


def test_a_pack_off_the_desk_hides_what_it_installed(isolated_home):
    for kind, name in (("playbooks", "breakout"), ("skills", "range")):
        folder = isolated_home / kind / name
        folder.mkdir(parents=True)
        file = "PLAYBOOK.md" if kind == "playbooks" else "SKILL.md"
        (folder / file).write_text(f"---\nname: {name}\ndescription: d\n---\nHi.\n")
    (isolated_home / "playbooks/mine").mkdir(parents=True)
    (isolated_home / "playbooks/mine/PLAYBOOK.md").write_text(
        "---\nname: mine\ndescription: d\n---\nHi.\n"
    )
    (isolated_home / "packs.toml").write_text(
        '[breakouts]\nsource = "b.zip"\ninstalled_at = "2026-11-08"\n'
        'paths = ["playbooks/breakout", "skills/range"]\n'
    )
    assert {"breakout", "mine"} <= set(library().playbooks)
    desk(isolated_home, "paper", "starter")  # pack-breakouts is off
    lib = library()
    assert "breakout" not in lib.playbooks and "range" not in lib.skills
    assert "mine" in lib.playbooks  # yours is always on


# -- the CLI ---------------------------------------------------------------------------------


def test_plugins_disable_and_enable(isolated_home, capsys):
    assert cli.main(["plugins", "disable", "alpaca"]) == 0
    out = capsys.readouterr().out
    assert "Alpaca is off this desk" in out and "desk.toml" in out
    written = read_desk(isolated_home)
    assert written.plugins is not None and "alpaca" not in written.plugins
    assert {"paper", "telegram", "starter"} <= written.plugins  # nothing else turned off
    assert cli.main(["plugins"]) == 0
    assert "off this desk: opentrader plugins enable alpaca" in capsys.readouterr().out
    assert cli.main(["plugins", "info", "alpaca"]) == 0
    info = capsys.readouterr().out
    assert "off this desk" in info and "connector alpaca: broker, market_data" in info
    assert cli.main(["plugins", "enable", "alpaca"]) == 0
    assert "Its code runs from now on" in capsys.readouterr().out
    assert "alpaca" in (read_desk(isolated_home).plugins or ())
    assert cli.main(["plugins", "disable", "yours"]) == 1
    assert "always on" in capsys.readouterr().err
    assert cli.main(["plugins", "enable", "nope"]) == 1


def test_a_package_installed_after_the_desk_file_stays_off(isolated_home):
    desk(isolated_home, *EVERYTHING_BUT_ALPACA)  # as if alpaca came later
    host = plugin_host()
    assert not host.get("alpaca").on and host.get("ibkr").on
    assert host.get("alpaca").problems == []  # nothing loaded, nothing to complain about
    # what it brings still shows, from the catalog
    [part] = host.get("alpaca").parts
    assert part.kind == "connector" and "broker" in part.detail["ports"]
    assert {i.id: i.state for i in listings(host)}["alpaca"] == "off"


# -- the Marketplace -------------------------------------------------------------------------


def web(tmp_path, switch=True):
    from opentrader.cli.plugins import switch_plugin

    def flip(plugin_id: str, on: bool) -> tuple[bool, str]:
        return switch_plugin(plugin_host(), plugin_id, on)

    panel = MarketPanel(plugin_host, lambda: [], switch=flip if switch else None)
    return WebApp(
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


def page(app, path):
    r = app.handle("GET", path, HOST)
    assert r.status == 200
    return r.body if isinstance(r.body, str) else r.body.decode()


def test_the_marketplace_takes_a_plugin_off_the_desk_and_adds_it_back(tmp_path, isolated_home):
    app = web(tmp_path)
    html = page(app, "/marketplace/plugin?id=telegram")
    assert "On this desk: its parts load" in html and ">Take off this desk</button>" in html
    r = app.handle("POST", "/marketplace/desk", HOST, b"id=telegram&on=0")
    assert r.status == 303 and "id%3Dtelegram" not in dict(r.headers)["Location"]
    assert "Telegram%20is%20off%20this%20desk" in dict(r.headers)["Location"]
    assert "telegram" not in (read_desk(isolated_home).plugins or ())
    html = page(app, "/marketplace/plugin?id=telegram")
    assert "Off this desk: nothing of it loads" in html and "Add to this desk" in html
    assert "runs Python code on this computer" in html
    assert "Off this desk" in page(app, "/marketplace")
    app.handle("POST", "/marketplace/desk", HOST, b"id=telegram&on=1")
    assert "telegram" in (read_desk(isolated_home).plugins or ())


def test_a_hosted_desk_is_changed_by_the_operator_not_the_page(tmp_path):
    html = page(web(tmp_path, switch=False), "/marketplace/plugin?id=telegram")
    assert "<code>opentrader plugins disable telegram</code>" in html
    assert "Take off this desk" not in html
