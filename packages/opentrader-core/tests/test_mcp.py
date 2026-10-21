"""The MCP bridge against a real MCP server (tests/fixtures/mcp_server.py), stdio and HTTP."""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from opentrader import cli
from opentrader.connectors.mcp import (
    McpBridge,
    McpConfigError,
    McpServerConfig,
    McpToolError,
    load_mcp_config,
    masker,
    resolve_secrets,
    tool_name,
)
from opentrader.models.gateway import ToolCall
from opentrader.runtime.engine import TierPolicy
from opentrader.tools.registry import Tier, ToolRegistry

SERVER = str(Path(__file__).parent / "fixtures" / "mcp_server.py")
NO_KEYCHAIN = {"keyring_get": lambda service, user: None}


def stdio(name: str = "desk", **extra) -> McpServerConfig:
    return McpServerConfig.from_mapping(
        name, {"command": sys.executable, "args": [SERVER], **extra}
    )


@pytest.fixture(scope="module")
def bridge():
    config = stdio(env={"TEST_KEY": "${TEST_KEY}"}, tiers={"headline": "read"})
    b = McpBridge(
        [config],
        environ={"TEST_KEY": "hunter2-secret", "PATH": "/usr/bin"},
        **NO_KEYCHAIN,
    ).start()
    yield b
    b.close()


# --- config -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({}, "exactly one of command"),
        ({"command": "x", "url": "https://a"}, "exactly one of command"),
        ({"url": "ftp://a"}, "url must start"),
        ({"command": "x", "args": "a b"}, "args must be a list"),
        ({"command": "x", "headers": {"A": "b"}}, "headers are for url servers"),
        ({"url": "https://a", "env": {"A": "b"}}, "env, args and cwd are for command"),
        ({"command": "x", "tiers": {"t": "admin"}}, "is not one of"),
        ({"command": "x", "timeout": 0}, "timeout must be"),
        ({"command": "x", "timeout": 9999}, "timeout must be"),
        ({"command": "x", "tools": "all"}, "tools must be a list"),
        ({"command": "x", "secret": "y"}, "unknown setting"),
        ({"command": "x", "env": {"A": 1}}, "table of strings"),
    ],
)
def test_bad_server_settings_are_refused(raw, message):
    with pytest.raises(McpConfigError, match=message):
        McpServerConfig.from_mapping("desk", raw)


def test_server_names_must_be_short_and_lowercase():
    for bad in ("Desk", "a b", "x" * 25, "_x", ""):
        with pytest.raises(McpConfigError, match="names are"):
            McpServerConfig.from_mapping(bad, {"command": "x"})


def test_tools_without_a_tier_are_trade_tier():
    config = stdio(tiers={"headline": "read", "*": "analyze"})
    assert config.tier_for("headline") is Tier.READ
    assert config.tier_for("other") is Tier.ANALYZE
    assert stdio().tier_for("anything") is Tier.TRADE


def test_load_config_file(tmp_path):
    assert load_mcp_config(tmp_path / "missing.toml") == []
    path = tmp_path / "mcp.toml"
    path.write_text('[servers.news]\nurl = "https://x.test/mcp"\ntiers = { "*" = "READ" }\n')
    [server] = load_mcp_config(path)
    assert server.name == "news" and server.transport == "http"
    assert server.tier_for("x") is Tier.READ
    path.write_text('[news]\nurl = "https://x.test/mcp"\n')
    with pytest.raises(McpConfigError, match="unknown section"):
        load_mcp_config(path)
    path.write_text("[servers\n")
    with pytest.raises(McpConfigError, match="mcp.toml"):
        load_mcp_config(path)


def test_secrets_resolve_from_server_env_then_plain_env_then_keychain():
    config = McpServerConfig.from_mapping(
        "news",
        {"url": "https://x.test", "headers": {"Authorization": "Bearer ${TOKEN}", "X": "${ID}"}},
    )
    assert config.secret_names() == ["TOKEN", "ID"]
    env = {"OPENTRADER_MCP_NEWS_TOKEN": "scoped", "TOKEN": "plain"}
    saved = {("opentrader", "mcp:news:ID"): "from-keychain"}
    values = resolve_secrets(config, env, lambda s, u: saved.get((s, u)))
    assert values == {"TOKEN": "scoped", "ID": "from-keychain"}
    with pytest.raises(McpConfigError, match="opentrader mcp secret news ID"):
        resolve_secrets(config, env, lambda s, u: None)


def test_masker_hides_every_secret_value():
    mask = masker({"A": "abcd1234", "B": "abcd12345678", "C": "x"})
    assert mask("abcd12345678 and abcd1234 and x") == "*** and *** and x"


def test_a_secret_cut_in_half_by_the_length_limit_is_still_hidden():
    from types import SimpleNamespace as NS

    from opentrader.connectors.mcp import MAX_RESULT_CHARS, result_text

    secret = "sk_live_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    text = "x" * (MAX_RESULT_CHARS - 20) + secret + "y" * 100
    result = NS(content=[NS(type="text", text=text)], structuredContent=None)
    out = result_text(result, masker({"API_KEY": secret}))
    assert secret[:12] not in out and "more characters cut" in out


def test_tool_names_are_prefixed_and_checked():
    assert tool_name("news", "search") == "news__search"
    assert tool_name("news", "bad.name") is None
    assert tool_name("news", "x" * 70) is None


# --- a real server over stdio --------------------------------------------------------------


def test_bridged_tools_register_with_schema_and_tier(bridge):
    registry = ToolRegistry()
    registry.register_all(bridge.tools())
    assert set(registry.names()) == {
        "desk__headline",
        "desk__show_key",
        "desk__broker_env",
        "desk__fail",
    }
    spec = registry.get("desk__headline")
    assert spec.tier is Tier.READ
    fn = spec.schema["function"]
    assert fn["description"].startswith("[MCP server desk] Latest headlines")
    assert fn["parameters"]["required"] == ["symbol"]
    assert registry.get("desk__fail").tier is Tier.TRADE
    assert bridge.skipped() == {"desk": ["bad.name"]}


def test_calling_a_tool_returns_its_text(bridge):
    [headline] = [t for t in bridge.tools() if t.tool == "headline"]
    assert headline(symbol="nvda", limit=None) == "3 headlines for NVDA"
    assert headline(symbol="nvda", limit=5) == "5 headlines for NVDA"


def test_secrets_reach_the_server_but_not_the_model(bridge):
    assert bridge.call("desk", "show_key", {}) == "key is ***"
    with pytest.raises(McpToolError) as err:
        bridge.call("desk", "fail", {"reason": "nope"})
    assert "failed: nope ***" in str(err.value)
    assert "hunter2" not in str(err.value)


def test_broker_keys_are_not_passed_to_servers(monkeypatch):
    monkeypatch.setenv("APCA_API_SECRET_KEY", "broker-secret")
    b = McpBridge([stdio()], **NO_KEYCHAIN).start()
    try:
        assert b.call("desk", "broker_env", {}) == "clean"
    finally:
        b.close()


def test_allow_list_limits_the_tools():
    b = McpBridge([stdio(tools=["headline"])], **NO_KEYCHAIN).start()
    try:
        assert [t.__name__ for t in b.tools()] == ["desk__headline"]
    finally:
        b.close()


def test_a_server_that_cannot_start_is_reported_not_raised():
    servers = [
        McpServerConfig.from_mapping("gone", {"command": "no-such-command-xyz"}),
        McpServerConfig.from_mapping("locked", {"command": "x", "env": {"K": "${NOPE}"}}),
        stdio(),
    ]
    b = McpBridge(servers, environ={}, **NO_KEYCHAIN).start()
    try:
        errors = b.errors()
        assert errors["gone"] == "command not found: no-such-command-xyz"
        assert "opentrader mcp secret locked NOPE" in errors["locked"]
        assert {t.server for t in b.tools()} == {"desk"}
        with pytest.raises(McpToolError, match="not running"):
            b.call("gone", "x", {})
    finally:
        b.close()


def test_calls_after_close_fail_cleanly():
    b = McpBridge([stdio()], **NO_KEYCHAIN).start()
    [tool] = [t for t in b.tools() if t.tool == "headline"]
    b.close()
    with pytest.raises(McpToolError, match="not running"):
        tool(symbol="x")


def test_unattended_sessions_never_run_unclassified_tools(bridge):
    registry = ToolRegistry()
    registry.register_all(bridge.tools())
    policy = TierPolicy(approver=None)
    read = policy.decide(registry.get("desk__headline"), ToolCall("1", "desk__headline", {}))
    trade = policy.decide(registry.get("desk__fail"), ToolCall("2", "desk__fail", {}))
    assert read.allowed and not trade.allowed
    asked = []
    ask = TierPolicy(approver=lambda spec, call: asked.append(spec.name) or False)
    assert not ask.decide(registry.get("desk__fail"), ToolCall("3", "desk__fail", {})).allowed
    assert asked == ["desk__fail"]


# --- streamable HTTP -------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def http_server():
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, SERVER, "--http", str(port)],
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
        pytest.skip("the HTTP test server did not start")
    yield f"http://127.0.0.1:{port}/mcp"
    proc.kill()
    proc.wait()


def test_http_server_with_secret_header(http_server):
    config = McpServerConfig.from_mapping(
        "web",
        {"url": http_server, "headers": {"Authorization": "Bearer ${WEB_TOKEN}"}},
    )
    b = McpBridge([config], environ={"WEB_TOKEN": "tok-123456"}, **NO_KEYCHAIN).start()
    try:
        assert b.errors() == {}
        assert b.call("web", "headline", {"symbol": "aapl"}) == "3 headlines for AAPL"
    finally:
        b.close()


def test_http_server_that_is_down_is_reported():
    config = McpServerConfig.from_mapping("web", {"url": f"http://127.0.0.1:{_free_port()}/mcp"})
    b = McpBridge([config], **NO_KEYCHAIN).start()
    try:
        assert "ConnectError" in b.errors()["web"]
    finally:
        b.close()


# --- the CLI ------------------------------------------------------------------------------


def test_desk_tools_include_mcp_tools(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path))
    monkeypatch.delenv("OPENTRADER_MCP", raising=False)
    assert cli.mcp_tools() == []
    (tmp_path / "mcp.toml").write_text(
        f"[servers.desk]\ncommand = {sys.executable!r}\nargs = [{SERVER!r}]\n"
        "[servers.gone]\ncommand = 'no-such-command-xyz'\n"
    )
    tools = cli.mcp_tools()
    assert {t.__name__ for t in tools} >= {"desk__headline"}
    assert "MCP server gone is off" in capsys.readouterr().err
    cli.mcp_tools()  # the same bridge: warned once
    assert capsys.readouterr().err == ""
    assert (tmp_path / "logs" / "mcp-desk.log").exists()


def test_broken_mcp_file_is_a_warning(tmp_path, monkeypatch, capsys):
    path = tmp_path / "broken.toml"
    path.write_text("[servers.x]\nport = 1\n")
    monkeypatch.setenv("OPENTRADER_MCP", str(path))
    assert cli.mcp_tools() == []
    assert "MCP bridge off" in capsys.readouterr().err


def test_mcp_list_and_call_commands(tmp_path, monkeypatch, capsys):
    path = tmp_path / "mcp.toml"
    path.write_text(
        f"[servers.desk]\ncommand = {sys.executable!r}\nargs = [{SERVER!r}]\n"
        'tiers = { headline = "read" }\n'
    )
    monkeypatch.setenv("OPENTRADER_MCP", str(path))
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path))
    assert cli.main(["mcp", "list"]) == 0
    out = capsys.readouterr().out
    assert "desk__headline" in out and "runs without asking" in out
    assert "desk__fail" in out and "asks every time" in out
    assert "bad.name" in out and "skipped" in out
    assert cli.main(["mcp", "call", "desk", "headline", '{"symbol": "spy"}']) == 0
    assert "3 headlines for SPY" in capsys.readouterr().out
    assert cli.main(["mcp", "call", "desk", "headline", "[1]"]) == 2
    assert cli.main(["mcp", "call", "nope", "headline"]) == 2
    assert cli.main(["mcp", "secret", "desk", "KEY"]) == 2
    assert "does not use ${KEY}" in capsys.readouterr().err
