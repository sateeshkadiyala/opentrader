"""The web UI's MCP page: mcp.toml tier edits, the panel's rules, and the page itself, against
the real test MCP servers (tests/fixtures)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

import httpx
import pytest

from opentrader.connectors import mcpfile
from opentrader.connectors.mcp import McpBridge, McpToolError, load_mcp_config
from opentrader.journal import Journal
from opentrader.surfaces.mcp_ui import McpPanel
from opentrader.surfaces.web import Snapshot, WebApp
from opentrader.testing import owner_only
from opentrader.tools.registry import Tier

FIXTURES = Path(__file__).parent / "fixtures"
SERVER = str(FIXTURES / "mcp_server.py")
OAUTH_SERVER = str(FIXTURES / "mcp_oauth_server.py")
ENV = {"TEST_KEY": "hunter2-secret", "PATH": "/usr/bin"}
HOST = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}


def wait_for(predicate, timeout=30.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class Store(dict):
    def get(self, server):
        return dict.get(self, server)

    def set(self, server, value):
        self[server] = value

    def delete(self, server):
        return self.pop(server, None) is not None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def desk_file(tmp_path, extra=""):
    path = tmp_path / "mcp.toml"
    path.write_text(
        "# my servers\n"
        "[servers.desk]\n"
        f"command = {json.dumps(sys.executable)}\n"
        f"args = [{json.dumps(SERVER)}]\n"
        'env = { TEST_KEY = "${TEST_KEY}" }\n'
        'tiers = { headline = "read" }  # trusted\n'
        "\n"
        "[servers.other]\n"
        'url = "https://x.test/mcp?token=abc123"  # never reached in these tests\n' + extra
    )
    return path


def panel_for(path, store=None, **kw):
    bridges = []
    store = store if store is not None else Store()

    def bridge():
        b = McpBridge(
            load_mcp_config(path), environ=ENV, keyring_get=lambda s, u: None, oauth_store=store
        )
        bridges.append(b)
        return b

    panel = McpPanel(
        path,
        bridge=bridge,
        store=store,
        open_browser=lambda url: None,
        environ=ENV,
        keyring_get=lambda s, u: None,
        **kw,
    )
    return panel, bridges


@pytest.fixture
def desk(tmp_path):
    path = desk_file(tmp_path)
    panel, bridges = panel_for(path)
    panel.views()  # starts the bridge in the background
    assert wait_for(lambda: not panel.busy())
    yield panel, path, bridges[0]
    bridges[0].close()


# --- mcp.toml edits ---------------------------------------------------------------------


def test_tier_edit_keeps_the_rest_of_the_file(tmp_path):
    path = desk_file(tmp_path)
    os.chmod(path, 0o600)
    before = path.read_text()
    mcpfile.set_tier(path, "desk", "show_key", Tier.TRADE, mcpfile.digest(path))
    text = path.read_text()
    assert 'tiers = { headline = "read", show_key = "trade" }  # trusted' in text
    assert text.replace('{ headline = "read", show_key = "trade" }', '{ headline = "read" }') == (
        before
    )
    assert owner_only(path)
    # a server with no tiers yet gets a line at the end of its section
    mcpfile.set_tier(path, "other", "a.b", Tier.TRADE, mcpfile.digest(path))
    raw = tomllib.loads(path.read_text())
    assert raw["servers"]["other"]["tiers"] == {"a.b": "trade"}
    assert raw["servers"]["other"]["url"].endswith("token=abc123")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["mcp.toml"]  # no temp files left


def test_tier_edit_in_a_tiers_table_and_refusals(tmp_path):
    path = tmp_path / "mcp.toml"
    path.write_text(
        '[servers.x]\nurl = "https://x.test/mcp"\n\n[servers.x.tiers]\n'
        'quote = "read"   # fine\n\n# next\n[servers.y]\nurl = "https://y.test/mcp"\n'
    )
    mcpfile.set_tier(path, "x", "quote", Tier.TRADE, mcpfile.digest(path))
    mcpfile.set_tier(path, "x", "news", Tier.ANALYZE, mcpfile.digest(path))
    text = path.read_text()
    assert 'quote = "trade"   # fine\nnews = "analyze"\n\n# next\n' in text
    assert tomllib.loads(text)["servers"]["x"]["tiers"] == {"quote": "trade", "news": "analyze"}
    with pytest.raises(ValueError, match="changed since"):
        mcpfile.set_tier(path, "x", "quote", Tier.READ, "stale")
    with pytest.raises(ValueError, match="no server"):
        mcpfile.set_tier(path, "z", "quote", Tier.READ, mcpfile.digest(path))
    odd = tmp_path / "odd.toml"
    odd.write_text('servers.x.url = "https://x.test/mcp"\n')  # dotted keys: not edited
    with pytest.raises(ValueError, match="by hand"):
        mcpfile.set_tier(odd, "x", "quote", Tier.TRADE, mcpfile.digest(odd))
    assert odd.read_text() == 'servers.x.url = "https://x.test/mcp"\n'


# --- the panel's rules ------------------------------------------------------------------


def test_views_show_status_tools_and_secret_names_only(desk):
    panel, _, _ = desk
    views, _, problem = panel.views()
    assert problem == ""
    by = {v.name: v for v in views}
    d = by["desk"]
    assert d.status == "up" and d.secrets == (("TEST_KEY", "TEST_KEY"),)
    tools = {t.name: t for t in d.tools}
    assert tools["headline"].tier is Tier.READ and tools["headline"].source == "set in mcp.toml"
    assert (
        tools["show_key"].tier is Tier.TRADE
        and "asks before every call" in tools["show_key"].source
    )
    assert tools["bad.name"].tier is None and "skipped" in tools["bad.name"].hidden
    assert by["other"].status == "down" and by["other"].where == "https://x.test/mcp"
    assert "hunter2" not in repr(views)


def test_stricter_is_allowed_looser_needs_a_confirm(desk):
    panel, path, bridge = desk
    [headline] = [t for t in bridge.tools() if t.tool == "headline"]  # an open chat's tool
    assert headline.__opentrader_tier__ is Tier.READ
    seen = mcpfile.digest(path)
    change = panel.set_tier("desk", "headline", "trade", False, seen)
    assert (change.old, change.new, change.looser) == (Tier.READ, Tier.TRADE, False)
    assert load_mcp_config(path)[0].tiers["headline"] is Tier.TRADE
    # the open chat's copy, handed out as read, now refuses instead of running unasked
    with pytest.raises(McpToolError, match="start a new chat"):
        headline(symbol="aapl")
    assert {t.tool: t.__opentrader_tier__ for t in bridge.tools()}["headline"] is Tier.TRADE
    with pytest.raises(ValueError, match="Tick the box"):
        panel.set_tier("desk", "show_key", "read", False, mcpfile.digest(path))
    assert "show_key" not in load_mcp_config(path)[0].tiers
    change = panel.set_tier("desk", "show_key", "read", True, mcpfile.digest(path))
    assert change.looser and load_mcp_config(path)[0].tiers["show_key"] is Tier.READ
    with pytest.raises(ValueError, match="changed since"):
        panel.set_tier("desk", "fail", "trade", False, seen)
    with pytest.raises(ValueError, match="isn't a tier"):
        panel.set_tier("desk", "fail", "admin", False, mcpfile.digest(path))
    with pytest.raises(ValueError, match="no tool"):
        panel.set_tier("desk", "nope", "trade", False, mcpfile.digest(path))


def test_reconnect_and_a_server_added_later(desk):
    panel, path, bridge = desk
    first = bridge.states["desk"]
    assert "Reconnecting" in panel.reconnect("desk")
    assert wait_for(lambda: not panel.busy())
    assert bridge.states["desk"] is not first and bridge.states["desk"].up
    assert bridge.call("desk", "headline", {"symbol": "nvda"}) == "3 headlines for NVDA"
    with path.open("a") as fh:
        fh.write(
            f"\n[servers.late]\ncommand = {json.dumps(sys.executable)}\n"
            f"args = [{json.dumps(SERVER)}]\n"
        )
    assert {v.name: v.status for v in panel.views()[0]}["late"] == "new"
    panel.reconnect("late")
    assert wait_for(lambda: not panel.busy())
    assert {v.name: v.status for v in panel.views()[0]}["late"] == "up"
    assert "no server" in panel.reconnect("ghost")


def _robinhood_panel(tmp_path, read_only):
    path = tmp_path / "mcp.toml"
    path.write_text(
        '[servers.robinhood]\nurl = "https://agent.robinhood.com/mcp/trading"\noauth = true\n'
        f"read_only = {'true' if read_only else 'false'}\n"
    )
    panel, bridges = panel_for(path)
    bridge = panel.bridge()
    panel._bridge = bridge
    bridge._started = True  # as if it had connected: its tools as Robinhood lists them
    bridge.states["robinhood"].tools = [
        {"name": "get_positions", "read_only_hint": True},
        {"name": "place_order", "read_only_hint": False},
    ]
    return panel, path


def test_robinhood_order_tools_stay_hidden_or_strict(tmp_path):
    panel, path = _robinhood_panel(tmp_path, read_only=True)
    tools = {t.name: t for t in panel.views()[0][0].tools}
    assert tools["get_positions"].tier is Tier.READ
    assert tools["place_order"].tier is None and "hidden" in tools["place_order"].hidden
    with pytest.raises(ValueError, match="hidden"):
        panel.set_tier("robinhood", "place_order", "read", True, mcpfile.digest(path))
    # the read-only tool can be made stricter
    panel.set_tier("robinhood", "get_positions", "trade", False, mcpfile.digest(path))
    # with read_only turned off by hand, the order tool asks; the browser can't loosen it
    panel, path = _robinhood_panel(tmp_path, read_only=False)
    tools = {t.name: t for t in panel.views()[0][0].tools}
    assert tools["place_order"].tier is Tier.TRADE and not tools["place_order"].can_loosen
    with pytest.raises(ValueError, match="can't be loosened from the browser"):
        panel.set_tier("robinhood", "place_order", "read", True, mcpfile.digest(path))
    assert "tiers" not in tomllib.loads(path.read_text())["servers"]["robinhood"]
    assert load_mcp_config(path)[0].read_only is False  # never changed here either way


# --- the page ---------------------------------------------------------------------------


def web_app(tmp_path, panel):
    journal = Journal(check_same_thread=False)
    web = WebApp(
        journal,
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=lambda e: e.kind,
        mcp=panel,
        key="k3y",
        port=8700,
    )
    return web, journal


def test_mcp_page_and_its_forms(desk, tmp_path):
    panel, path, _ = desk
    web, journal = web_app(tmp_path, panel)
    body = web.handle("GET", "/settings/mcp", HOST).body
    assert "<strong>desk</strong>" in body and "● up" in body and "● down" in body
    assert "<code>headline</code>" in body and "Let it run without asking" in body
    assert "hunter2" not in body and "abc123" not in body
    assert 'TEST_KEY</code> <span class="muted">from TEST_KEY' in body
    assert "MCP servers" in web.handle("GET", "/settings", HOST).body

    def post(path_, form, **extra):
        return web.handle("POST", path_, {**HOST, **extra}, form.encode())

    seen = mcpfile.digest(path)
    resp = post("/settings/mcp/tier", f"server=desk&tool=show_key&tier=read&seen={seen}")
    assert "Tick%20the%20box" in dict(resp.headers)["Location"]
    resp = post("/settings/mcp/tier", f"server=desk&tool=show_key&tier=read&confirm=1&seen={seen}")
    assert "is%20now%20read" in dict(resp.headers)["Location"]
    [event] = journal.events(kind="mcp_tier_changed")
    assert event.payload == {
        "by": "web:local",
        "server": "desk",
        "tool": "show_key",
        "old": "trade",
        "new": "read",
        "looser": True,
    }
    # the usual checks: another site's form, or no key, changes nothing
    seen = mcpfile.digest(path)
    form = f"server=desk&tool=show_key&tier=trade&seen={seen}"
    assert post("/settings/mcp/tier", form, origin="https://evil.example").status == 403
    no_key = web.handle("POST", "/settings/mcp/tier", {"host": "127.0.0.1:8700"}, form.encode())
    assert no_key.status == 401
    assert load_mcp_config(path)[0].tiers["show_key"] is Tier.READ
    resp = post("/settings/mcp/reconnect", "server=desk")
    assert "Reconnecting%20desk" in dict(resp.headers)["Location"]
    assert 'data-soon="1"' in web.handle("GET", "/settings/mcp", HOST).body
    assert wait_for(lambda: not panel.busy())
    assert "use%20oauth" in dict(post("/settings/mcp/login", "server=desk").headers)["Location"]


def test_mcp_page_without_a_file_or_with_a_broken_one(tmp_path):
    panel, _ = panel_for(tmp_path / "none.toml")
    web, _ = web_app(tmp_path, panel)
    assert "No MCP servers in" in web.handle("GET", "/settings/mcp", HOST).body
    (tmp_path / "none.toml").write_text("[servers.Bad]\ncommand = 'x'\n")
    assert "names are" in web.handle("GET", "/settings/mcp", HOST).body
    web, _ = web_app(tmp_path, None)
    assert "off in this UI" in web.handle("GET", "/settings/mcp", HOST).body


# --- sign-in, as `opentrader mcp login` ---------------------------------------------------


@pytest.fixture(scope="module")
def oauth_server():
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, OAUTH_SERVER, str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.skip("the OAuth test server did not start")
    yield f"http://127.0.0.1:{port}/mcp"
    proc.kill()
    proc.wait()


def test_sign_in_from_the_page(oauth_server, tmp_path):
    path = tmp_path / "mcp.toml"
    path.write_text(
        f'[servers.rh]\nurl = "{oauth_server}"\noauth = true\noauth_port = {_free_port()}\n'
        "read_only = true\n"
    )
    store = Store()
    opened = []

    def browser(url):  # signs in the way a person would: follow it back to 127.0.0.1
        opened.append(url)
        threading.Thread(target=lambda: httpx.get(url, follow_redirects=True), daemon=True).start()

    panel, bridges = panel_for(path, store)
    panel.open_browser = browser
    web, _ = web_app(tmp_path, panel)
    body = web.handle("GET", "/settings/mcp", HOST).body
    assert wait_for(lambda: not panel.busy())
    body = web.handle("GET", "/settings/mcp", HOST).body
    assert "not signed in" in body and ">Sign in</button>" in body
    assert "run `opentrader mcp login rh`" in body  # the chat's bridge is off until then
    resp = web.handle("POST", "/settings/mcp/login", HOST, b"server=rh")
    assert "Signing%20in%20to%20rh" in dict(resp.headers)["Location"]
    assert wait_for(lambda: not panel.busy())
    assert opened and opened[0].startswith("http://127.0.0.1")
    assert json.loads(store["rh"])["tokens"]["access_token"]
    body = web.handle("GET", "/settings/mcp", HOST).body
    assert "Signed in to rh" in body and "● up" in body and "Sign in again" in body
    assert json.loads(store["rh"])["tokens"]["access_token"] not in body
    assert "place_order" in body and "hidden: read_only is on" in body
    assert [t.__name__ for t in bridges[0].tools()] == ["rh__get_positions"]
    bridges[0].close()
