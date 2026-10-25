"""Connect with Alpaca: OAuth end to end against the fake, with no network."""

import socket
import threading
import urllib.parse

import httpx
import pytest
from opentrader_alpaca import (
    AUTHORIZE_URL,
    LIVE_URL,
    AlpacaAdapter,
    AlpacaAuthError,
    AlpacaConnector,
)
from opentrader_alpaca.fake import FakeAlpaca

from opentrader import cli
from opentrader.connectors import ConnectorRef, ConnectorRegistry, oauth, resolve_credentials
from opentrader.core import Instrument
from opentrader.journal import Journal
from opentrader.surfaces.connectors_ui import CALLBACK, ConnectorsPanel
from opentrader.surfaces.web import Snapshot, WebApp

DESC = AlpacaConnector.descriptor
PAPER = ConnectorRef("alpaca", "paper")
REDIRECT = "http://127.0.0.1:8700/settings/connectors/callback"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def fake(monkeypatch):
    fake = FakeAlpaca(AAPL=100)
    import opentrader_alpaca

    original = opentrader_alpaca.AlpacaConnector.__init__
    monkeypatch.setattr(
        opentrader_alpaca.AlpacaConnector,
        "__init__",
        lambda self, transport=None: original(self, fake.transport),
    )
    for var in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENTRADER_ALPACA_OAUTH_CLIENT_ID", fake.client_id)
    monkeypatch.setenv("OPENTRADER_ALPACA_OAUTH_CLIENT_SECRET", fake.client_secret)
    return fake


def sign_in(fake, memory_keychain, flows=None, ref=PAPER):
    connector = AlpacaConnector()
    app = oauth.oauth_app("alpaca")
    flows = flows or oauth.Flows(Clock())
    url = oauth.begin(connector, ref, "paper", app, REDIRECT, flows)
    code, state = oauth.code_from(fake.grant(url))
    return oauth.finish(connector, app, flows, state, code)


def test_sign_in_saves_a_token_and_calls_carry_the_bearer(fake, memory_keychain):
    memory_keychain.set_password("opentrader", "alpaca:paper:key_id", "PKOLD")
    memory_keychain.set_password("opentrader", "alpaca:paper:secret_key", "old-secret")
    memory_keychain.set_password("opentrader", "alpaca:paper:feed", "sip")
    ref, identity = sign_in(fake, memory_keychain)
    assert ref == PAPER and identity == "Alpaca paper account PA3FAKE0001"
    token = memory_keychain.saved[("opentrader", "alpaca:paper:oauth_token")]
    assert fake.tokens[token] == "paper"
    # the sign-in replaces the saved keys; a setting such as the feed stays
    assert ("opentrader", "alpaca:paper:secret_key") not in memory_keychain.saved
    assert memory_keychain.saved[("opentrader", "alpaca:paper:feed")] == "sip"

    creds = resolve_credentials(DESC, "paper", environ={})
    assert creds == {"oauth_token": token, "feed": "sip"}
    reg = ConnectorRegistry()
    reg.register(AlpacaConnector())
    broker = reg.open(PAPER, creds, "paper", account="paper")
    fake.requests.clear()
    assert broker.account().account_number == "PA3FAKE0001"
    assert broker.quote(Instrument("AAPL")).last
    for request in fake.requests:
        assert request.headers["Authorization"] == f"Bearer {token}"
        assert "APCA-API-KEY-ID" not in request.headers
    rows = cli.key_status(["alpaca:paper"])
    assert ("alpaca:paper", "Sign-in (OAuth)", "from the OS keychain") in rows
    assert not any("API secret key" in name for _, name, _ in rows)
    assert all(token not in where for _, _, where in rows)


def test_authorize_url_asks_paper_with_trading_and_data_and_a_state(fake):
    flows = oauth.Flows(Clock())
    url = oauth.begin(AlpacaConnector(), PAPER, "paper", oauth.oauth_app("alpaca"), REDIRECT, flows)
    parts = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(parts.query))
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == AUTHORIZE_URL
    assert q["env"] == "paper" and q["scope"] == "trading data"
    assert q["client_id"] == fake.client_id and q["redirect_uri"] == REDIRECT
    assert len(q["state"]) >= 30 and fake.client_secret not in url


def test_live_needs_live_enable_first_and_a_paper_token_stays_off_live(fake, memory_keychain):
    connector, app, flows = AlpacaConnector(), oauth.oauth_app("alpaca"), oauth.Flows(Clock())
    live = ConnectorRef("alpaca", "live")
    with pytest.raises(oauth.OAuthError, match="live enable alpaca:live"):
        oauth.begin(connector, live, "live", app, REDIRECT, flows)
    url = oauth.begin(connector, live, "live", app, REDIRECT, flows, live_enabled=True)
    assert "env=live" in url
    # a paper sign-in's token is refused by the live endpoint
    sign_in(fake, memory_keychain)
    token = memory_keychain.saved[("opentrader", "alpaca:paper:oauth_token")]
    adapter = AlpacaAdapter(oauth_token=token, trading_url=LIVE_URL, transport=fake.transport)
    with pytest.raises(AlpacaAuthError):
        adapter.account()


def test_state_is_checked_used_once_and_lasts_ten_minutes(fake, memory_keychain):
    connector, app = AlpacaConnector(), oauth.oauth_app("alpaca")
    clock = Clock()
    flows = oauth.Flows(clock)
    url = oauth.begin(connector, PAPER, "paper", app, REDIRECT, flows)
    code, state = oauth.code_from(fake.grant(url))
    with pytest.raises(oauth.OAuthError, match="isn't one this opentrader started"):
        oauth.finish(connector, app, flows, "forged-state", code)
    oauth.finish(connector, app, flows, state, code)
    with pytest.raises(oauth.OAuthError, match="isn't one this opentrader started"):
        oauth.finish(connector, app, flows, state, code)  # used once
    url = oauth.begin(connector, PAPER, "paper", app, REDIRECT, flows)
    code, state = oauth.code_from(fake.grant(url))
    clock.t += oauth.FLOW_SECONDS
    with pytest.raises(oauth.OAuthError, match="10 minutes"):
        oauth.finish(connector, app, flows, state, code)


def test_refusals_never_carry_a_secret_and_save_nothing(fake, memory_keychain):
    connector, flows = AlpacaConnector(), oauth.Flows(Clock())
    wrong = oauth.OAuthApp(fake.client_id, "not-the-secret")
    url = oauth.begin(connector, PAPER, "paper", wrong, REDIRECT, flows)
    code, state = oauth.code_from(fake.grant(url))
    with pytest.raises(oauth.OAuthError) as caught:
        oauth.finish(connector, wrong, flows, state, code)
    text = str(caught.value)
    assert "invalid_client" in text and "not-the-secret" not in text and code not in text
    assert "not-the-secret" not in repr(wrong)
    url = oauth.begin(connector, PAPER, "paper", wrong, REDIRECT, flows)
    state = oauth.code_from(fake.grant(url))[1]
    with pytest.raises(oauth.OAuthError, match="access_denied"):
        oauth.finish(connector, wrong, flows, state, "", error="access_denied")
    assert memory_keychain.saved == {}


def test_a_revoked_token_says_reconnect_and_never_shows_the_token(fake, memory_keychain):
    sign_in(fake, memory_keychain)
    token = memory_keychain.saved[("opentrader", "alpaca:paper:oauth_token")]
    fake.revoke(token)
    broker = AlpacaConnector().open(resolve_credentials(DESC, "paper", environ={}), "paper")
    with pytest.raises(AlpacaAuthError) as caught:
        broker.positions()
    assert "reconnect Alpaca" in str(caught.value) and token not in str(caught.value)
    check = AlpacaConnector().validate({"oauth_token": token}, "paper")
    assert not check.ok and "reconnect Alpaca" in check.error and token not in check.error


# -- the CLI -----------------------------------------------------------------------------


def test_cli_connect_oauth_by_paste_then_disconnect(monkeypatch, capsys, fake, memory_keychain):
    def paste(prompt=""):
        out = capsys.readouterr().out
        url = next(w for w in out.split() if w.startswith("https://app.alpaca.markets/"))
        return fake.grant(url)

    monkeypatch.setattr("builtins.input", paste)
    assert cli.main(["connect", "alpaca:paper", "--oauth", "--paste", "--journal", ""]) == 0
    out = capsys.readouterr().out
    assert "Connected: Alpaca paper account PA3FAKE0001" in out
    token = memory_keychain.saved[("opentrader", "alpaca:paper:oauth_token")]
    assert token not in out and fake.client_secret not in out
    assert cli.main(["connectors", "--check", "alpaca:paper"]) == 0
    out = capsys.readouterr().out
    assert "Sign-in (OAuth): from the OS keychain" in out and token not in out
    assert cli.main(["disconnect", "alpaca:paper"]) == 0
    assert "connected apps" in capsys.readouterr().out
    assert memory_keychain.saved == {}


def test_cli_connect_oauth_on_a_local_port(fake, memory_keychain, capsys):
    def browser(url):
        back = fake.grant(url)
        threading.Thread(target=lambda: httpx.get(back, trust_env=False, timeout=10)).start()

    assert cli.connect_oauth("alpaca:paper", "", port=0, open_browser=browser) == 0
    assert "Connected" in capsys.readouterr().out
    assert ("opentrader", "alpaca:paper:oauth_token") in memory_keychain.saved


def test_cli_refuses_live_without_live_enable_and_without_an_app(
    monkeypatch, capsys, fake, memory_keychain, tmp_path
):
    journal = str(tmp_path / "j.db")
    assert cli.main(["connect", "alpaca:live", "--oauth", "--paste", "--journal", journal]) == 2
    assert "opentrader live enable alpaca:live" in capsys.readouterr().err
    monkeypatch.delenv("OPENTRADER_ALPACA_OAUTH_CLIENT_ID")
    assert cli.main(["connect", "alpaca:paper", "--oauth", "--paste"]) == 2
    assert "OPENTRADER_ALPACA_OAUTH_CLIENT_ID" in capsys.readouterr().err
    assert memory_keychain.saved == {}


def test_operator_saves_the_app_to_the_store(monkeypatch, capsys, fake, memory_keychain):
    monkeypatch.delenv("OPENTRADER_ALPACA_OAUTH_CLIENT_ID")
    monkeypatch.setattr("builtins.input", lambda prompt="": fake.client_id)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": fake.client_secret)
    assert cli.main(["connect", "alpaca", "--oauth-app"]) == 0
    assert fake.client_secret not in capsys.readouterr().out
    assert oauth.oauth_app("alpaca") == oauth.OAuthApp(fake.client_id, fake.client_secret)


def test_keys_replace_a_sign_in(monkeypatch, capsys, fake, memory_keychain):
    sign_in(fake, memory_keychain)
    answers = iter(["PKTEST", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "secret")
    assert cli.main(["connect", "alpaca:paper"]) == 0
    assert "replace the Alpaca sign-in" in capsys.readouterr().out
    assert ("opentrader", "alpaca:paper:oauth_token") not in memory_keychain.saved
    assert "oauth_token" not in resolve_credentials(DESC, "paper", environ={})


def test_keys_are_refused_when_the_old_sign_in_cant_be_removed(
    monkeypatch, capsys, fake, memory_keychain
):
    sign_in(fake, memory_keychain)
    monkeypatch.setattr(oauth, "forget_token", lambda *a, **k: False)  # the delete failed
    answers = iter(["PKTEST", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "secret")
    assert cli.main(["connect", "alpaca:paper"]) == 1
    assert "couldn't be removed" in capsys.readouterr().err


# -- Settings, Connectors ------------------------------------------------------------------


def web_app(tmp_path, connected=None, **kw):
    panel = ConnectorsPanel(
        lambda: ["alpaca:paper"],
        lambda: _registry(),
        on_connected=(connected if connected is not None else []).append,
        flows=oauth.Flows(Clock()),
    )
    web = WebApp(
        Journal(check_same_thread=False),
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
        connectors=panel,
        **kw,
    )
    return web


def _registry():
    reg = ConnectorRegistry()
    reg.register(AlpacaConnector())
    return reg


HOST = {"host": "127.0.0.1:8700"}
COOKIE = {"cookie": "opentrader_ui_8700=k3y"}


def test_settings_connect_with_alpaca_round_trip(tmp_path, fake, memory_keychain):
    connected = []
    web = web_app(tmp_path, connected)
    page = web.handle("GET", "/settings/connectors", {**HOST, **COOKIE})
    assert "Connect with Alpaca" in page.body and "Not connected" in page.body
    resp = web.handle(
        "POST", "/settings/connectors/connect", {**HOST, **COOKIE}, b"ref=alpaca%3Apaper"
    )
    go = dict(resp.headers)["Location"]
    assert resp.status == 303 and go.startswith("/settings/connectors?go=")
    page = web.handle("GET", go, {**HOST, **COOKIE})
    authorize = page.body.split('href="')[-1].split('"')[0].replace("&amp;", "&")
    assert "Continue to Alpaca" in page.body and authorize.startswith(AUTHORIZE_URL)
    back = urllib.parse.urlsplit(fake.grant(authorize))
    assert f"http://{back.netloc}{back.path}" == "http://127.0.0.1:8700" + CALLBACK
    # Alpaca's redirect carries no login cookie (it's SameSite=Strict): the state lets it in
    done = web.handle("GET", f"{back.path}?{back.query}", HOST)
    assert done.status == 200 and "Connected alpaca:paper" in done.body
    assert connected == ["alpaca:paper"]
    token = memory_keychain.saved[("opentrader", "alpaca:paper:oauth_token")]
    again = web.handle("GET", f"{back.path}?{back.query}", HOST)
    assert again.status == 400 and "10 minutes old" in again.body
    page = web.handle("GET", "/settings/connectors", {**HOST, **COOKIE})
    assert "Signed in with Alpaca" in page.body and "Disconnect" in page.body
    assert token not in page.body and fake.client_secret not in page.body
    resp = web.handle(
        "POST", "/settings/connectors/disconnect", {**HOST, **COOKIE}, b"ref=alpaca%3Apaper"
    )
    assert "Disconnected" in urllib.parse.unquote(dict(resp.headers)["Location"])
    assert memory_keychain.saved == {}


def test_settings_refuses_other_accounts_and_a_forged_callback(tmp_path, fake, memory_keychain):
    web = web_app(tmp_path)
    resp = web.handle(
        "POST", "/settings/connectors/connect", {**HOST, **COOKIE}, b"ref=alpaca%3Aother"
    )
    assert "isn't one this UI trades" in urllib.parse.unquote(dict(resp.headers)["Location"])
    forged = web.handle("GET", f"{CALLBACK}?code=x&state=y", HOST)
    assert forged.status == 400 and memory_keychain.saved == {}
    # the callback is the only page that answers without the cookie
    assert web.handle("GET", "/settings/connectors", HOST).status == 401
    assert web.handle("GET", f"{CALLBACK}?code=x&state=y", {"host": "evil.example"}).status == 403


def test_on_a_server_alpaca_comes_back_to_the_public_url(tmp_path, fake, memory_keychain):
    from opentrader.surfaces.remote import RemoteAuth, server_plan

    plan, problems = server_plan(
        "127.0.0.1", 8700, behind_proxy=True, public_url="https://trade.example"
    )
    assert plan is not None, problems
    auth = RemoteAuth(plan, tmp_path / "home", store=lambda: memory_keychain)
    web = web_app(tmp_path, remote=auth)
    state, why = web.connectors.start("alpaca:paper", web._base_url() + CALLBACK)
    assert why == "" and web._base_url() == "https://trade.example"
    back = urllib.parse.urlsplit(fake.grant(web.connectors.url_for(state)))
    assert back.netloc == "trade.example" and back.path == CALLBACK
    host = {"host": "trade.example", "x-forwarded-proto": "https"}
    # signed out (no session cookie), as Alpaca's redirect is: still only the state gets in
    done = web.handle("GET", f"{back.path}?{back.query}", host, b"", "127.0.0.1")
    assert done.status == 200 and "Connected alpaca:paper" in done.body
    page = web.handle("GET", "/settings/connectors", host, b"", "127.0.0.1")
    assert page.status == 303  # to the sign-in page


def test_the_local_listener_waits_for_this_sign_ins_state():
    callback = oauth.LoopbackCallback(0)
    got: list = []
    waiting = threading.Thread(target=lambda: got.append(callback.wait("st8")))
    waiting.start()
    port = callback._server.socket.getsockname()[1]
    # an idle connection (a browser's preconnect) doesn't hold up the real redirect
    idle = socket.create_connection(("127.0.0.1", port))
    try:
        # any page can send a request here; one without this sign-in's state doesn't end it
        stray = httpx.get(f"{callback.redirect_uri}?code=evil&state=other", trust_env=False)
        assert stray.status_code == 400
        assert httpx.get(f"{callback.redirect_uri}?code=evil", trust_env=False).status_code == 400
        odd = httpx.get(f"{callback.redirect_uri}?code=evil&state=%C3%A9", trust_env=False)
        assert odd.status_code == 400
        done = httpx.get(f"{callback.redirect_uri}?code=good&state=st8", trust_env=False)
        assert done.status_code == 200
    finally:
        idle.close()
    waiting.join(10)
    assert got == [{"code": "good", "state": "st8"}]


def test_the_local_listener_takes_no_port_in_use():
    callback = oauth.LoopbackCallback(0)
    try:
        sock = callback._server.socket
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) == 0
        assert sock.getsockname()[0] == "127.0.0.1"
        with pytest.raises(OSError):
            oauth.LoopbackCallback(sock.getsockname()[1])
    finally:
        callback.close()


def test_a_pasted_address_must_bring_its_state_back(monkeypatch, capsys, fake, memory_keychain):
    def paste(prompt=""):
        out = capsys.readouterr().out
        url = next(w for w in out.split() if w.startswith("https://app.alpaca.markets/"))
        code = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(fake.grant(url)).query))["code"]
        return f"http://127.0.0.1:8701/callback?code={code}"  # the state left off

    monkeypatch.setattr("builtins.input", paste)
    assert cli.main(["connect", "alpaca:paper", "--oauth", "--paste", "--journal", ""]) == 1
    assert "isn't one this opentrader started" in capsys.readouterr().err
    assert memory_keychain.saved == {}
    assert oauth.is_bare_code("C0DE") and not oauth.is_bare_code("x?code=C0DE")


def test_a_port_out_of_range_is_an_error_not_a_crash(capsys, fake, memory_keychain):
    assert cli.connect_oauth("alpaca:paper", "", port=70000) == 2
    assert "--oauth-port must be 1 to 65535" in capsys.readouterr().err
    assert cli.connect_oauth("alpaca:paper", "", paste=True, port=0) == 2
    assert memory_keychain.saved == {}


def test_settings_drops_a_sign_in_link_once_it_is_over(tmp_path, fake, memory_keychain):
    web = web_app(tmp_path)
    clock = web.connectors.flows.clock
    old, _ = web.connectors.start("alpaca:paper", REDIRECT)
    assert web.connectors.url_for(old)
    clock.t += oauth.FLOW_SECONDS
    page = web.handle("GET", f"/settings/connectors?go={old}", {**HOST, **COOKIE})
    assert "Continue to Alpaca" not in page.body
    new, _ = web.connectors.start("alpaca:paper", REDIRECT)
    assert list(web.connectors._urls) == [new]  # a sign-in never finished isn't kept


def test_a_refused_sign_in_names_the_account_it_was_for(fake):
    check = AlpacaConnector().validate({"oauth_token": "revoked"}, "paper", account="swing")
    assert not check.ok and "alpaca:swing" in check.error and "default" not in check.error
