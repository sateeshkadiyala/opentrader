"""MCP servers behind OAuth (tests/fixtures/mcp_oauth_server.py), read_only servers, and the
`opentrader mcp add|login|logout` commands."""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from opentrader import cli
from opentrader.connectors import mcp as mcp_module
from opentrader.connectors.mcp import (
    KeychainOAuthStore,
    McpBridge,
    McpConfigError,
    McpServerConfig,
    McpToolError,
    _Callback,
    _TokenStorage,
    load_mcp_config,
)
from opentrader.tools.registry import Tier

SERVER = str(Path(__file__).parent / "fixtures" / "mcp_oauth_server.py")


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


def _browser(url: str) -> None:
    """Signs in the way a person would: open the page and follow it back to opentrader."""
    threading.Thread(target=lambda: httpx.get(url, follow_redirects=True), daemon=True).start()


@pytest.fixture(scope="module")
def oauth_server():
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, SERVER, str(port), "2"],  # access tokens last 2 seconds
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


def broker(url: str, **extra) -> McpServerConfig:
    return McpServerConfig.from_mapping(
        "rh", {"url": url, "oauth": True, "oauth_port": _free_port(), **extra}
    )


# --- config -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, message",
    [
        ({"command": "x", "oauth": True}, "oauth is for url servers"),
        (
            {"url": "https://a", "oauth": True, "headers": {"Authorization": "x"}},
            "not both",
        ),
        ({"url": "https://a", "oauth_port": 9000}, "oauth_port is for oauth servers"),
        ({"url": "https://a", "oauth": True, "oauth_port": 80}, "1024 to 65535"),
        ({"url": "https://a", "oauth": "yes"}, "true or false"),
        ({"url": "https://a", "read_only": 1}, "true or false"),
    ],
)
def test_bad_oauth_settings_are_refused(raw, message):
    with pytest.raises(McpConfigError, match=message):
        McpServerConfig.from_mapping("x", raw)


def test_read_only_servers_show_only_read_only_tools_and_run_them_as_read():
    plain = McpServerConfig.from_mapping("x", {"url": "https://a"})
    assert plain.shows("order", False) and plain.tier_for("quote", True) is Tier.TRADE
    ro = McpServerConfig.from_mapping(
        "x", {"url": "https://a", "read_only": True, "tiers": {"news": "analyze"}}
    )
    assert ro.shows("quote", True) and not ro.shows("order", False)
    assert ro.tier_for("quote", True) is Tier.READ
    assert ro.tier_for("news", True) is Tier.ANALYZE  # the user's tier wins
    assert ro.tier_for("order", False) is Tier.TRADE


# --- token storage ------------------------------------------------------------------------


def test_token_storage_keeps_expiry_and_drops_a_registration_for_another_port():
    from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

    store = Store()
    storage = _TokenStorage(store, "rh", "http://127.0.0.1:8769/callback")

    async def run():
        await storage.set_tokens(OAuthToken(access_token="a", expires_in=60, refresh_token="r"))
        await storage.set_client_info(
            OAuthClientInformationFull(
                client_id="c1", redirect_uris=["http://127.0.0.1:8769/callback"]
            )
        )
        again = _TokenStorage(store, "rh", "http://127.0.0.1:8769/callback")
        tokens = await again.get_tokens()
        assert tokens.refresh_token == "r" and again.expires_at > time.time() + 50
        assert (await again.get_client_info()).client_id == "c1"
        moved = _TokenStorage(store, "rh", "http://127.0.0.1:9000/callback")
        assert await moved.get_client_info() is None

    asyncio.run(run())
    store["rh"] = "not json"
    assert asyncio.run(_TokenStorage(store, "rh", "x").get_tokens()) is None


def test_a_refresh_without_a_new_refresh_token_keeps_the_old_one():
    from mcp.shared.auth import OAuthToken

    store = Store()
    storage = _TokenStorage(store, "rh", "http://127.0.0.1:8769/callback")

    async def run():
        await storage.set_tokens(OAuthToken(access_token="a1", expires_in=60, refresh_token="r1"))
        refreshed = OAuthToken(access_token="a2", expires_in=60)  # RFC 6749 6: not rotated
        await storage.set_tokens(refreshed)
        assert refreshed.refresh_token == "r1"  # the SDK keeps using this object in memory
        tokens = await _TokenStorage(store, "rh", "x").get_tokens()
        assert (tokens.access_token, tokens.refresh_token) == ("a2", "r1")

    asyncio.run(run())


def test_keychain_store_round_trip(memory_keychain):
    store = KeychainOAuthStore()
    assert store.get("rh") is None
    store.set("rh", "{}")
    assert store.get("rh") == "{}"
    assert memory_keychain.get_password("opentrader", "mcp:rh:oauth") == "{}"
    assert store.delete("rh") and not store.delete("rh")


def test_callback_reports_a_refused_sign_in():
    async def run():
        port = _free_port()
        callback = _Callback(port)
        await callback.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /callback?error=access_denied HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        assert b"not completed" in await reader.read()
        with pytest.raises(mcp_module.McpLoginRequired, match="access_denied"):
            await callback.wait(5)

    asyncio.run(run())


def test_callback_port_in_use_is_explained():
    async def run():
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            with pytest.raises(mcp_module.McpLoginRequired, match="oauth_port"):
                await _Callback(busy.getsockname()[1]).start()

    asyncio.run(run())


# --- against the OAuth server -------------------------------------------------------------


def test_sign_in_read_only_and_refresh(oauth_server):
    store = Store()
    config = broker(oauth_server, read_only=True)

    # a chat never opens a browser: no saved sign-in means the server is off
    b = McpBridge([config], oauth_store=store).start()
    try:
        assert b.errors() == {"rh": "not signed in to rh; run `opentrader mcp login rh`"}
    finally:
        b.close()

    b = McpBridge([config], oauth_store=store, login=_browser, connect_timeout=30).start()
    try:
        assert b.errors() == {}
        tools = {t.__name__: t for t in b.tools()}
        assert list(tools) == ["rh__get_positions"]  # place_order is hidden
        assert tools["rh__get_positions"].__opentrader_tier__ is Tier.READ
        assert b.call("rh", "get_positions", {}) == "AAPL 10"
        with pytest.raises(McpToolError, match="not one of the tools"):
            b.call("rh", "place_order", {"symbol": "AAPL", "quantity": 1})
    finally:
        b.close()
    saved = json.loads(store["rh"])
    assert saved["tokens"]["refresh_token"] and saved["client"]["client_id"]

    time.sleep(2.5)  # the access token has expired: the next run refreshes it on its own
    b = McpBridge([config], oauth_store=store).start()
    try:
        assert b.errors() == {}
        assert b.call("rh", "get_positions", {}) == "AAPL 10"
    finally:
        b.close()
    assert json.loads(store["rh"])["tokens"]["access_token"] != saved["tokens"]["access_token"]


def test_without_read_only_every_tool_shows_and_asks(oauth_server):
    store = Store()
    b = McpBridge(
        [broker(oauth_server)], oauth_store=store, login=_browser, connect_timeout=30
    ).start()
    try:
        tiers = {t.__name__: t.__opentrader_tier__ for t in b.tools()}
        assert tiers == {"rh__get_positions": Tier.TRADE, "rh__place_order": Tier.TRADE}
    finally:
        b.close()


# --- the CLI ------------------------------------------------------------------------------


def test_mcp_add_robinhood(tmp_path, monkeypatch, capsys):
    path = tmp_path / "mcp.toml"
    path.write_text('[servers.news]\nurl = "https://x.test/mcp"')
    monkeypatch.setenv("OPENTRADER_MCP", str(path))
    assert cli.main(["mcp", "add", "robinhood"]) == 0
    assert "opentrader mcp login robinhood" in capsys.readouterr().out
    servers = {s.name: s for s in load_mcp_config(path)}
    rh = servers["robinhood"]
    assert rh.url == "https://agent.robinhood.com/mcp/trading"
    assert rh.oauth and rh.read_only and not rh.tiers
    assert "news" in servers
    assert cli.main(["mcp", "add", "robinhood"]) == 0
    assert "already in" in capsys.readouterr().out
    assert cli.main(["mcp", "add", "nope"]) == 2


def test_mcp_login_and_logout_commands(
    oauth_server, tmp_path, monkeypatch, capsys, memory_keychain
):
    path = tmp_path / "mcp.toml"
    port = _free_port()
    path.write_text(
        f'[servers.rh]\nurl = "{oauth_server}"\noauth = true\noauth_port = {port}\n'
        "read_only = true\n"
        '[servers.plain]\nurl = "https://x.test/mcp"\n'
    )
    monkeypatch.setenv("OPENTRADER_MCP", str(path))
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path))
    monkeypatch.setattr("webbrowser.open", lambda url: _browser(url) or True)
    assert cli.main(["mcp", "login", "rh"]) == 0
    out = capsys.readouterr().out
    assert "Signed in to rh" in out
    assert "rh__get_positions" in out and "runs without asking" in out
    assert "place_order" in out and "hidden" in out
    assert json.loads(memory_keychain.get_password("opentrader", "mcp:rh:oauth"))["tokens"]
    assert cli.main(["mcp", "list"]) == 1  # plain is unreachable; rh still lists from saved tokens
    assert "rh__get_positions" in capsys.readouterr().out
    assert cli.main(["mcp", "login", "plain"]) == 2
    assert "does not use oauth" in capsys.readouterr().err
    assert cli.main(["mcp", "logout", "rh"]) == 0
    assert "Signed out" in capsys.readouterr().out
    assert memory_keychain.get_password("opentrader", "mcp:rh:oauth") is None
