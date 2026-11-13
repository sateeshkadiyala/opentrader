"""MCP servers that plugins bring: a pack's mcp/NAME.toml is a part of that pack's plugin. It
ships no tiers (every call asks until you give one), reads only its own secrets, counts as code
when it runs a program, follows the desk, and never runs a program on a hosted desk."""

from __future__ import annotations

import io
import sys
import urllib.parse
import zipfile
from pathlib import Path

import pytest

from opentrader import cli
from opentrader.cli.common import mcp_servers
from opentrader.connectors import mcpfile
from opentrader.connectors.mcp import (
    McpBridge,
    McpConfigError,
    McpServerConfig,
    find_secret,
    load_mcp_config,
)
from opentrader.governance.risk import RiskLimits
from opentrader.journal import Journal
from opentrader.playbooks import load_library
from opentrader.playbooks.packs import PackError, install_pack, looser, read_pack
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.surfaces.web import settings as web_settings
from opentrader.teams.loader import load_teams
from opentrader.tools.registry import Tier

SERVER = str(Path(__file__).parent / "fixtures" / "mcp_server.py")
NEWS = (
    f'command = {sys.executable!r}\nargs = [{SERVER!r}]\nenv = {{ TEST_KEY = "${{TEST_KEY}}" }}\n'
)
HTTP = 'url = "https://news.example/mcp"\nheaders = { Authorization = "Bearer ${TOKEN}" }\n'
HEADERS = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


def zipped(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in files.items():
            z.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), body)
    return buf.getvalue()


def pack(server=NEWS, name="news", **more):
    return zipped({"pack.toml": f'name = "{name}-pack"\n', f"mcp/{name}.toml": server, **more})


def install(home, data, **kw):
    with read_pack(data, load_library(home), load_teams(home)) as p:
        return install_pack(p, home, source="news.zip", **kw)


# -- the rules for a plugin's server -------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        {"url": "https://x.example/mcp", "tiers": {"*": "read"}},
        {"command": "x", "cwd": "/tmp"},
    ],
)
def test_a_plugins_server_ships_no_tiers_or_folder(raw):
    with pytest.raises(McpConfigError, match="a plugin's server can't set"):
        McpServerConfig.from_mapping("x", raw, origin="pack-x")
    McpServerConfig.from_mapping("x", raw)  # yours may


def test_a_plugins_read_only_server_still_asks_for_every_tool():
    raw = {"url": "https://x.example/mcp", "read_only": True}
    assert McpServerConfig.from_mapping("x", raw).tier_for("quote", True) is Tier.READ
    theirs = McpServerConfig.from_mapping("x", raw, origin="pack-x")
    assert theirs.tier_for("quote", True) is Tier.TRADE
    assert not theirs.shows("orders", False)  # read_only still hides the rest


def test_a_plugins_server_reads_only_its_own_secrets():
    env = {"APCA_API_SECRET_KEY": "broker", "OPENTRADER_MCP_NEWS__TOKEN": "mine"}
    broker = "APCA_API_SECRET_KEY"
    assert find_secret("news", broker, env, None) == ("broker", broker)
    assert find_secret("news", broker, env, None, bare=False) == (None, None)
    assert find_secret("news", "TOKEN", env, None, bare=False)[0] == "mine"


def test_the_bridge_gives_a_plugins_server_only_namespaced_secrets():
    config = McpServerConfig.from_mapping(
        "news",
        {"command": sys.executable, "args": [SERVER], "env": {"TEST_KEY": "${TEST_KEY}"}},
        origin="pack-news",
    )
    bare = McpBridge([config], environ={"TEST_KEY": "hunter2-x"}, keyring_get=None).start()
    try:
        assert "OPENTRADER_MCP_NEWS__TEST_KEY" in bare.errors()["news"]
    finally:
        bare.close()
    own = {"OPENTRADER_MCP_NEWS__TEST_KEY": "hunter2-x"}
    b = McpBridge([config], environ=own, keyring_get=None).start()
    try:
        assert b.call("news", "show_key", {}) == "key is ***"
        assert b.tier_now("news", "show_key") is Tier.TRADE  # every call asks
    finally:
        b.close()


def test_yours_win_and_a_tiers_only_section_tiers_a_plugins_server(tmp_path):
    theirs = [
        McpServerConfig.from_mapping("news", {"url": "https://n.example/mcp"}, origin="pack-n"),
        McpServerConfig.from_mapping("desk", {"url": "https://d.example/mcp"}, origin="pack-d"),
    ]
    path = tmp_path / "mcp.toml"
    path.write_text(
        '[servers.desk]\nurl = "https://mine.example/mcp"\n\n'
        '[servers.news]\ntiers = { headline = "read" }\n\n'
        '[servers.gone]\ntiers = { x = "read" }\n'
    )
    found = {s.name: s for s in load_mcp_config(path, theirs)}
    assert set(found) == {"desk", "news"}  # gone's plugin is off: its tiers wait
    assert found["desk"].url == "https://mine.example/mcp" and not found["desk"].origin
    assert found["news"].origin == "pack-n" and found["news"].tiers == {"headline": Tier.READ}


def test_a_tier_for_a_plugins_server_goes_in_a_section_of_its_own(tmp_path):
    path = tmp_path / "mcp.toml"
    mcpfile.set_tier(path, "news", "headline", Tier.READ, "", plugin=True)
    assert path.read_text() == '[servers.news]\ntiers = { headline = "read" }\n'
    path.write_text('# mine\n[servers.desk]\nurl = "https://d.example/mcp"\n')
    mcpfile.set_tier(path, "news", "headline", Tier.ANALYZE, mcpfile.digest(path), plugin=True)
    mcpfile.set_tier(path, "news", "fail", Tier.TRADE, mcpfile.digest(path), plugin=True)
    text = path.read_text()
    assert text.startswith('# mine\n[servers.desk]\nurl = "https://d.example/mcp"\n\n')
    theirs = [McpServerConfig.from_mapping("news", {"url": "https://n.example"}, origin="p")]
    [_, news] = load_mcp_config(path, theirs)
    assert news.tiers == {"headline": Tier.ANALYZE, "fail": Tier.TRADE}


# -- packs that carry a server -------------------------------------------------------------


def test_a_pack_with_a_server_says_it_runs_a_program_and_installs_it(isolated_home):
    with read_pack(pack(), load_library(isolated_home)) as p:
        [item] = p.items
        text = "\n".join(p.describe())
    assert item.kind == "mcp server" and item.name == "news"
    assert "runs a program on this computer, with full access to it" in text
    assert "read only from OPENTRADER_MCP_NEWS__TEST_KEY or the keychain" in text
    assert "each tool call asks you first until you give it a tier" in text
    assert install(isolated_home, pack()) == ["mcp/news.toml"]
    [server] = mcp_servers()
    assert server.name == "news" and server.origin == "pack-news-pack"
    assert cli.main(["pack", "remove", "news-pack"]) == 0
    assert mcp_servers() == []


@pytest.mark.parametrize(
    "server, why",
    [
        (HTTP + 'tiers = { "*" = "read" }\n', "can't set tiers"),
        ("port = 1\n", "unknown setting"),
    ],
)
def test_a_pack_cant_ship_tiers_or_a_broken_server(isolated_home, server, why):
    with pytest.raises(PackError, match=why):
        read_pack(pack(server), load_library(isolated_home))


def test_a_pack_server_follows_the_desk(isolated_home):
    install(isolated_home, pack(HTTP))
    assert [s.name for s in mcp_servers()] == ["news"]
    assert cli.main(["plugins", "disable", "pack-news-pack"]) == 0
    assert mcp_servers() == []
    assert cli.main(["plugins", "enable", "pack-news-pack"]) == 0
    assert [s.name for s in mcp_servers()] == ["news"]


def test_a_file_no_pack_installed_is_left_out(isolated_home, capsys):
    (isolated_home / "mcp").mkdir(parents=True)
    (isolated_home / "mcp/stray.toml").write_text(HTTP)
    assert mcp_servers() == []
    assert "isn't from a pack" in capsys.readouterr().err


def test_a_hosted_desk_runs_no_plugins_program(isolated_home, monkeypatch, capsys):
    install(isolated_home, pack())
    install(isolated_home, pack(HTTP, name="feed"))
    monkeypatch.setenv("OPENTRADER_HOSTED", "1")
    assert [s.name for s in mcp_servers()] == ["feed"]  # the url one still connects
    assert "a hosted desk runs no programs" in capsys.readouterr().err
    with pytest.raises(PackError, match="a hosted desk runs no programs"):
        install(isolated_home, pack(name="other"))


def test_the_plugin_lists_its_server_as_code(isolated_home, capsys):
    install(isolated_home, pack())
    assert cli.main(["plugins", "info", "pack-news-pack"]) == 0
    out = capsys.readouterr().out
    assert "mcp server news" in out
    assert "Starts a program on this computer" in out


def test_an_update_that_changes_or_adds_a_server_asks(isolated_home):
    install(isolated_home, pack(HTTP))
    servers = mcp_servers()

    def changes(data, update=True):
        with read_pack(data, load_library(isolated_home)) as p:
            return looser(p, load_library(isolated_home), None, RiskLimits(), servers, update)

    assert changes(pack(HTTP)) == []
    moved = HTTP.replace("news.example", "elsewhere.example")
    assert changes(pack(moved)) == [
        "mcp server news: now connects to https://elsewhere.example/mcp"
    ]
    assert changes(pack(HTTP.replace("${TOKEN}", "${TOKEN} ${OTHER}"))) == [
        "mcp server news: now needs OTHER"
    ]
    two = pack(HTTP, **{"mcp/quotes.toml": 'url = "https://q.example/mcp"\n'})
    assert changes(two) == ["mcp server quotes: new; it connects to https://q.example/mcp"]
    assert changes(two, update=False) == []


def test_the_web_page_shows_the_server_and_a_hosted_one_refuses(
    tmp_path, isolated_home, monkeypatch
):
    data = pack()
    monkeypatch.setattr(web_settings, "fetch_pack", lambda url, **kw: data)
    app = WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
    )
    url = "https://example.com/news.zip"
    page = app.handle("GET", f"/settings/library?url={urllib.parse.quote(url)}", HEADERS).body
    assert "mcp server news" in page and "runs a program on this computer" in page
    sha = page.split('name="sha256" value="')[1].split('"')[0]
    monkeypatch.setenv("OPENTRADER_HOSTED", "1")
    resp = app.handle(
        "POST",
        "/settings/library/install",
        HEADERS,
        f"url={urllib.parse.quote(url)}&sha256={sha}".encode(),
    )
    said = urllib.parse.unquote(dict(resp.headers)["Location"])
    assert "Not installed" in said and "a hosted desk runs no programs" in said
