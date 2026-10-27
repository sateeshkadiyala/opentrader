"""The gateway: invites, sign-in, and each customer's requests reaching their own desk only.

The desks here are real `WebApp`s behind `InstanceAuth`, served on real unix sockets, started
by a stand-in for subprocess.Popen that runs them in this process (one test starts the real
`opentrader ui --gateway-socket` process). The clock is a fixed one, moved by hand."""

from __future__ import annotations

import json
import re
import socket
import stat
import threading
import urllib.parse
from pathlib import Path

import pytest
from opentrader_hosted import cli
from opentrader_hosted.customers import Layout, Roster
from opentrader_hosted.gateway import (
    CONNECT_COOKIE,
    COOKIE,
    Gateway,
    HostedError,
    Instances,
    _passed_on,
    check_ui_args,
)

from opentrader import cli as core_cli
from opentrader.connectors.secretfile import KEY_FILE_ENV, FileSecrets, read_key
from opentrader.journal import Journal
from opentrader.surfaces import remote
from opentrader.surfaces.connectors_ui import CALLBACK
from opentrader.surfaces.web import Snapshot, WebApp, WebServer
from opentrader.testing import owner_only

# The gateway runs each customer's desk behind a unix socket; Python on Windows has none.
needs_unix_sockets = pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"), reason="the gateway needs unix sockets; Windows has none"
)

PUBLIC = "https://hosted.example"
HOST = "hosted.example"
PASSWORD = "correct horse battery"
BROWSER = "203.0.113.7"


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_015.0  # 15 seconds into a code's step

    def __call__(self) -> float:
        return self.t


class Desk:
    """A customer's UI as `opentrader ui --gateway-socket` runs it, in this process: what
    the stand-in spawn returns, with Popen's poll, terminate, wait and kill."""

    def __init__(self, cmd, env, clock, seen, panel=None):
        sock = cmd[cmd.index("--gateway-socket") + 1]
        public = cmd[cmd.index("--public-url") + 1]
        home = Path(env["OPENTRADER_HOME"])
        plan, problems = remote.server_plan("127.0.0.1", 0, behind_proxy=True, public_url=public)
        assert plan is not None, problems
        store = FileSecrets(home / "secrets.json", *read_key({KEY_FILE_ENV: env[KEY_FILE_ENV]}))
        auth = remote.InstanceAuth(
            plan, home, secret=env[remote.INSTANCE_SECRET_ENV], store=lambda: store, clock=clock
        )
        journal = Journal(env["OPENTRADER_JOURNAL"], check_same_thread=False)
        app = WebApp(
            journal,
            remote=auth,
            snapshot=lambda: Snapshot(error="no broker"),
            place=lambda item, by, **kw: "placed",
            halt_path=home / "HALT",
            limits=lambda: {},
            describe=core_cli.summarize,
            connectors=panel,
        )
        handle = app.handle

        def spying(method, target, headers, body=b"", peer=""):
            seen.append(dict(headers))
            return handle(method, target, headers, body, peer)

        app.handle = spying
        self.server = WebServer(app, unix=sock)
        self.server.start()
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        if self.returncode is None:
            self.server.stop()
            self.returncode = 0

    kill = terminate

    def wait(self, timeout=None):
        return self.returncode


class Panel:
    """A stand-in for the desk's Connectors panel: Connect makes a one-time state, and the
    broker's redirect back with it connects, once."""

    def __init__(self, name):
        self.name = name
        self.states: set[str] = set()
        self.finished: list[str] = []  # the codes its sign-ins finished with

    def views(self):
        return []

    def start(self, ref, redirect_uri):
        state = f"{self.name}-{len(self.states) + len(self.finished)}-state"
        self.states.add(state)
        return state, ""

    def url_for(self, state):
        return f"https://broker.example/oauth?state={state}" if state in self.states else None

    def finish(self, query):
        if query.get("state") not in self.states:
            return False, "That sign-in isn't one this opentrader started."
        self.states.discard(query["state"])
        self.finished.append(query.get("code", ""))
        return True, f"Connected {self.name}."


class Hosting:
    """A gateway behind a proxy at 127.0.0.1, with its customers and their desks."""

    def __init__(self, tmp_path, run_dir):
        self.clock = Clock()
        self.layout = Layout(tmp_path / "root", run=run_dir)
        self.roster = Roster(self.layout, self.clock)
        self.spawned: list[tuple[str, dict]] = []  # (name, env)
        self.seen: dict[str, list[dict]] = {}  # headers each desk got
        self.desks: dict[str, Desk] = {}
        self.panels: dict[str, Panel] = {}
        plan, problems = remote.server_plan("127.0.0.1", 8700, behind_proxy=True, public_url=PUBLIC)
        assert plan is not None, problems
        self.instances = Instances(
            self.layout, public_url=PUBLIC, clock=self.clock, spawn=self.spawn
        )
        self.gateway = Gateway(self.layout, plan, self.instances, clock=self.clock)

    def spawn(self, cmd, env, **kw):
        name = Path(env["OPENTRADER_HOME"]).name
        self.spawned.append((name, env))
        panel = self.panels.setdefault(name, Panel(name))
        desk = Desk(cmd, env, self.clock, self.seen.setdefault(name, []), panel)
        self.desks[name] = desk
        return desk

    def close(self):
        self.instances.stop_all()

    # -- the browser -----------------------------------------------------------------------
    def req(self, method, path, cookie="", body="", peer="127.0.0.1", raw_cookie="", **headers):
        h = {"host": HOST, "x-forwarded-proto": "https", "x-forwarded-for": BROWSER}
        if cookie or raw_cookie:
            h["cookie"] = raw_cookie or f"{COOKIE}={cookie}"
        h.update(headers)
        return self.gateway.handle(method, path, h, body.encode(), peer)

    def post(self, path, cookie, fields, **headers):
        return self.req("POST", path, cookie, urllib.parse.urlencode(fields), **headers)

    def customer(self, name, **kw):
        """`user add`, then the customer's own setup from the link; returns their TOTP key."""
        invite = self.roster.add(name, **kw)
        page = self.req("GET", f"/setup?invite={invite}").body
        key = re.search(r"type the key <code>([A-Z2-7 ]+)</code>", page).group(1)
        fields = {
            "invite": invite,
            "password": PASSWORD,
            "again": PASSWORD,
            "code": self.code(key),
        }
        resp = self.post("/setup", "", fields)
        assert resp.status == 303 and where(resp) == "/login?ready=1", resp.body
        self.clock.t += remote.STEP  # that code is used up
        return key

    def code(self, key, steps=0):
        return remote.totp(remote.secret_bytes(key), self.clock.t + steps * remote.STEP)

    def sign_in(self, name, key, password=PASSWORD, **headers):
        fields = {"username": name, "password": password, "code": self.code(key)}
        return self.post("/login", "", fields, **headers)


def where(resp) -> str:
    return dict(resp.headers).get("Location", "")


def cookie_of(resp) -> str:
    return dict(resp.headers)["Set-Cookie"].split(";")[0].split("=", 1)[1]


def csrf_in(page) -> str:
    return re.search(r'<meta name="csrf" content="([^"]+)">', page).group(1)


@pytest.fixture
def hosting(tmp_path, run_dir):
    h = Hosting(tmp_path, run_dir)
    yield h
    h.close()


# -- invites ------------------------------------------------------------------------------------


def test_a_customer_sets_up_from_their_invite_once(hosting):
    invite = hosting.roster.add("alice")
    assert hosting.req("GET", "/setup").status == 200  # asks for the code
    assert hosting.req("GET", "/setup?invite=nope").status == 401
    page = hosting.req("GET", f"/setup?invite={invite}").body
    assert "Your desk is <strong>alice</strong>" in page and "otpauth://totp/" in page
    key = re.search(r"type the key <code>([A-Z2-7 ]+)</code>", page).group(1)
    fields = {"invite": invite, "password": PASSWORD, "again": PASSWORD}
    # the password's rules, then a code that matches the key shown, are checked first
    short = hosting.post("/setup", "", {**fields, "password": "short", "again": "short"})
    assert short.status == 400 and "12 characters" in short.body
    assert hosting.post("/setup", "", {**fields, "again": "other"}).status == 400
    assert hosting.post("/setup", "", {**fields, "code": "000000"}).status == 401
    home = hosting.layout.home("alice")
    assert not (home / remote.LOGIN_FILE).exists()
    ok = hosting.post("/setup", "", {**fields, "code": hosting.code(key)})
    assert where(ok) == "/login?ready=1"
    login = remote.load_login(home / remote.LOGIN_FILE)
    assert login.username == "alice"
    assert owner_only(home / "ui-login.json")
    secret = key.replace(" ", "")
    assert hosting.layout.store("alice").get_password("opentrader", remote.TOTP_KEY) == secret
    assert secret not in (home / "secrets.json").read_text()  # encrypted under her key
    # used: the link works no more, even with the same code typed again
    assert hosting.post("/setup", "", {**fields, "code": hosting.code(key)}).status == 401
    assert hosting.roster.get("alice").state == "active"
    # the gateway's log holds no password, code, invite or key
    log = hosting.layout.events.read_text()
    assert "hosted_setup" in log
    for secret_text in (PASSWORD, invite, secret, '"code"', '"password"'):
        assert secret_text not in log


def test_a_cross_site_setup_or_sign_in_is_refused(hosting):
    invite = hosting.roster.add("alice")
    resp = hosting.post("/setup", "", {"invite": invite}, origin="https://evil.example")
    assert resp.status == 403
    resp = hosting.post("/login", "", {"username": "alice"}, **{"sec-fetch-site": "cross-site"})
    assert resp.status == 403


# -- signing in and reaching your own desk --------------------------------------------------


@needs_unix_sockets
def test_each_customer_reaches_their_own_desk_only(hosting):
    alice, bob = hosting.customer("alice"), hosting.customer("bob")
    assert hosting.spawned == []  # nothing runs before a sign-in
    a = cookie_of(hosting.sign_in("alice", alice))
    assert a.startswith("alice.")
    page = hosting.req("GET", "/settings", a)
    assert page.status == 200 and "Signed in as alice" in page.body
    hosting.clock.t += remote.STEP
    b = cookie_of(hosting.sign_in("bob", bob))
    assert "Signed in as bob" in hosting.req("GET", "/settings", b).body
    names = [n for n, _ in hosting.spawned]
    assert names == ["alice", "bob"]
    envs = dict(hosting.spawned)
    assert envs["alice"]["OPENTRADER_HOME"] != envs["bob"]["OPENTRADER_HOME"]
    assert envs["alice"]["OPENTRADER_SECRETS_KEY_FILE"].endswith("alice.key")
    assert envs["alice"][remote.INSTANCE_SECRET_ENV] != envs["bob"][remote.INSTANCE_SECRET_ENV]
    # the second request reuses alice's desk
    hosting.req("GET", "/", a)
    assert [n for n, _ in hosting.spawned] == ["alice", "bob"]


@pytest.mark.parametrize(
    "bend",
    [
        lambda c: "bob." + c.split(".", 1)[1],  # alice's session id under bob's name
        lambda c: "../bob." + c.split(".", 1)[1],
        lambda c: "bob/../alice." + c.split(".", 1)[1],
        lambda c: c.split(".", 1)[1],  # no name
        lambda c: "alice.",
        lambda c: "alice." + "x" * 43,
        lambda c: "",
    ],
)
def test_a_bent_cookie_reaches_no_desk(hosting, bend):
    alice = hosting.customer("alice")
    hosting.customer("bob")
    a = cookie_of(hosting.sign_in("alice", alice))
    resp = hosting.req("GET", "/settings", bend(a))
    assert resp.status == 303 and where(resp) == "/login"
    assert hosting.req("GET", "/inbox/poll", bend(a), **{"x-opentrader": "fetch"}).status == 401
    assert "bob" not in [n for n, _ in hosting.spawned]


@needs_unix_sockets
def test_the_browsers_own_x_opentrader_and_forwarded_headers_never_reach_a_desk(hosting):
    alice = hosting.customer("alice")
    bob = hosting.customer("bob")
    a = cookie_of(hosting.sign_in("alice", alice))
    hosting.clock.t += remote.STEP
    hosting.req("GET", "/", cookie_of(hosting.sign_in("bob", bob)))  # bob's desk runs
    bob_secret = dict(hosting.spawned)["bob"][remote.INSTANCE_SECRET_ENV]
    spoof = {
        remote.INSTANCE_HEADER: bob_secret,
        remote.CLIENT_HEADER: "10.0.0.1",
        remote.CSRF_HEADER: "forged-token-forged-token",
        "x-forwarded-host": "bob.example",
        "forwarded": "for=10.0.0.1",
        "x-real-ip": "10.0.0.1",
        "cookie": f"{COOKIE}={a}; __Host-opentrader_ui=stolen; opentrader_theme=dark",
    }
    resp = hosting.gateway.handle(
        "GET",
        "/settings",
        {"host": HOST, "x-forwarded-proto": "https", "x-forwarded-for": BROWSER, **spoof},
        b"",
        "127.0.0.1",
    )
    assert "Signed in as alice" in resp.body
    got = hosting.seen["alice"][-1]
    assert (
        got[remote.CLIENT_HEADER] == BROWSER
        and got[remote.CSRF_HEADER] != spoof[remote.CSRF_HEADER]
    )
    assert got[remote.INSTANCE_HEADER] != bob_secret
    assert "x-forwarded-host" not in got and "forwarded" not in got and "x-real-ip" not in got
    assert got["cookie"] == "opentrader_theme=dark"  # neither the session id nor __Host- ones
    assert a.split(".", 1)[1] not in json.dumps(hosting.seen)


@needs_unix_sockets
def test_only_the_proxy_may_connect_and_its_forwarded_address_counts(hosting):
    alice = hosting.customer("alice")
    a = cookie_of(hosting.sign_in("alice", alice))
    assert hosting.req("GET", "/", a, peer="203.0.113.50").status == 403
    assert hosting.req("GET", "/", a, **{"x-forwarded-proto": "http"}).status == 403
    assert hosting.req("GET", "/", a, host="other.example").status == 403
    # a hop the browser wrote is skipped: the address the proxy saw is the one used
    hosting.req("GET", "/settings", a, **{"x-forwarded-for": f"10.9.9.9, {BROWSER}"})
    assert hosting.seen["alice"][-1][remote.CLIENT_HEADER] == BROWSER


@pytest.mark.parametrize("target", ["//evil.example/", "http://evil.example/", "evil"])
def test_a_target_that_isnt_a_path_is_refused(hosting, target):
    assert hosting.req("GET", target).status == 400


def test_failed_tries_count_by_address_across_every_customer(hosting):
    alice, bob = hosting.customer("alice"), hosting.customer("bob")
    wrong = hosting.sign_in("alice", alice, password="wrong password!!")
    nobody = hosting.sign_in("nobody", alice)
    bad_name = hosting.sign_in("../alice", alice)
    # an unknown name is turned away exactly like a wrong password
    assert remote.WRONG_SIGN_IN.split(".")[0] in wrong.body
    assert nobody.body == wrong.body.replace('value="alice"', 'value="nobody"')
    assert bad_name.status == 401
    hosting.sign_in("bob", bob, password="wrong password!!")
    hosting.sign_in("alice", alice, password="wrong password!!")
    locked = hosting.sign_in("bob", bob)  # bob's right password and code, from that address
    assert locked.status == 401 and "Too many tries" in locked.body
    other = hosting.sign_in("bob", bob, **{"x-forwarded-for": "198.51.100.4"})
    assert other.status == 303


def test_signing_in_to_your_own_desk_doesnt_clear_your_failed_tries(hosting):
    alice, bob = hosting.customer("alice"), hosting.customer("bob")
    for _ in range(4):
        hosting.sign_in("bob", bob, password="guess guess guess")
    assert hosting.sign_in("alice", alice).status == 303
    hosting.sign_in("bob", bob, password="guess guess guess")  # the fifth
    assert "Too many tries" in hosting.sign_in("bob", bob).body


@needs_unix_sockets
def test_sign_out_and_sign_out_everywhere(hosting):
    alice = hosting.customer("alice")
    a = cookie_of(hosting.sign_in("alice", alice))
    hosting.clock.t += remote.STEP
    a2 = cookie_of(hosting.sign_in("alice", alice))
    token = csrf_in(hosting.req("GET", "/settings", a).body)
    assert hosting.post("/logout", a, {"_csrf": "nope"}).status == 403
    out = hosting.post("/logout", a, {"_csrf": token})
    assert where(out) == "/login" and "Max-Age=0" in dict(out.headers)["Set-Cookie"]
    assert where(hosting.req("GET", "/", a)) == "/login"
    assert hosting.req("GET", "/settings", a2).status == 200
    token2 = csrf_in(hosting.req("GET", "/settings", a2).body)
    hosting.post("/logout/all", a2, {"_csrf": token2})
    assert where(hosting.req("GET", "/", a2)) == "/login"


@needs_unix_sockets
def test_a_disabled_customer_is_signed_out_and_their_desk_stopped(hosting):
    alice = hosting.customer("alice")
    a = cookie_of(hosting.sign_in("alice", alice))
    assert hosting.req("GET", "/settings", a).status == 200
    hosting.roster.set("alice", disabled=True)
    assert where(hosting.req("GET", "/settings", a)) == "/login"
    assert hosting.instances.running() == [] and hosting.desks["alice"].poll() == 0
    hosting.clock.t += remote.STEP
    assert hosting.sign_in("alice", alice).status == 401
    hosting.roster.set("alice", disabled=False)
    assert where(hosting.req("GET", "/settings", a)) == "/login"  # the old session stays void
    hosting.clock.t += remote.STEP
    assert hosting.sign_in("alice", alice).status == 303


@needs_unix_sockets
def test_hosted_desks_are_paper_only_unless_the_operator_allows_live(hosting):
    alice = hosting.customer("alice")
    a = cookie_of(hosting.sign_in("alice", alice))
    hosting.req("GET", "/", a)
    assert hosting.spawned[-1][1]["OPENTRADER_PAPER_ONLY"] == "1"
    assert hosting.spawned[-1][1]["OPENTRADER_HOSTED"] == "1"
    hosting.roster.set("alice", live_allowed=True)
    hosting.req("GET", "/", a)  # restarted without it
    assert len(hosting.spawned) == 2 and "OPENTRADER_PAPER_ONLY" not in hosting.spawned[-1][1]
    assert hosting.desks["alice"].poll() is None


@needs_unix_sockets
def test_idle_desks_and_removed_customers_desks_are_stopped(hosting):
    alice, bob = hosting.customer("alice"), hosting.customer("bob")
    a = cookie_of(hosting.sign_in("alice", alice))
    hosting.clock.t += remote.STEP
    b = cookie_of(hosting.sign_in("bob", bob))
    hosting.req("GET", "/", a)
    hosting.clock.t += 600
    hosting.req("GET", "/", b)
    assert hosting.gateway.sweep(idle_seconds=900) == []
    hosting.clock.t += 400
    assert hosting.gateway.sweep(idle_seconds=900) == ["alice"]
    hosting.roster.set("bob", disabled=True)
    assert hosting.gateway.sweep() == ["bob"]
    assert hosting.instances.running() == []


@needs_unix_sockets
def test_a_desk_made_paper_only_stops_trading_live_at_the_next_sweep(hosting):
    """Not at the customer's next request: their signal loop and standing rules run without
    one."""
    alice = hosting.customer("alice", live_allowed=True)
    hosting.req("GET", "/", cookie_of(hosting.sign_in("alice", alice)))
    assert "OPENTRADER_PAPER_ONLY" not in hosting.spawned[-1][1]
    live_desk = hosting.desks["alice"]
    assert hosting.gateway.sweep() == []
    hosting.roster.set("alice", live_allowed=False)
    assert hosting.gateway.sweep() == ["alice"]
    assert live_desk.poll() == 0
    assert hosting.spawned[-1][1]["OPENTRADER_PAPER_ONLY"] == "1"
    assert hosting.instances.running() == ["alice"]  # restarted: its jobs go on, on paper
    assert hosting.gateway.sweep() == []


@needs_unix_sockets
def test_a_desk_follows_its_usage_caps_file_and_is_never_left_uncapped(hosting):
    """A desk reads only the caps file it was started with, and a missing one is no caps:
    deleting usage/NAME.toml must put it on the shared usage.toml, not on none."""
    own = hosting.layout.root / "usage" / "alice.toml"
    own.parent.mkdir(parents=True)
    own.write_text("monthly_tokens = 1000\n")
    (hosting.layout.root / "usage.toml").write_text("monthly_tokens = 5000\n")
    alice = hosting.customer("alice")
    hosting.req("GET", "/", cookie_of(hosting.sign_in("alice", alice)))
    assert hosting.spawned[-1][1]["OPENTRADER_USAGE"] == str(own)
    assert hosting.gateway.sweep() == []
    own.unlink()
    assert hosting.gateway.sweep() == ["alice"]
    assert hosting.spawned[-1][1]["OPENTRADER_USAGE"] == str(hosting.layout.root / "usage.toml")
    own.write_text("monthly_tokens = 2000\n")
    assert hosting.gateway.sweep() == ["alice"]
    assert hosting.spawned[-1][1]["OPENTRADER_USAGE"] == str(own)
    assert len(hosting.spawned) == 3 and hosting.instances.running() == ["alice"]


@needs_unix_sockets
def test_an_idle_sweep_never_stops_a_desk_mid_request(hosting):
    alice = hosting.customer("alice")
    a = cookie_of(hosting.sign_in("alice", alice))
    hosting.req("GET", "/", a)
    app = hosting.desks["alice"].server.app
    answer = app.handle
    swept = []

    def slow(method, target, headers, body=b"", peer=""):
        hosting.clock.t += 600  # a long answer, such as the doctor's model check
        swept.extend(hosting.gateway.sweep(idle_seconds=60))
        return answer(method, target, headers, body, peer)

    app.handle = slow
    resp = hosting.req("GET", "/settings", a)
    assert resp.status == 200 and swept == []
    app.handle = answer
    assert hosting.gateway.sweep(idle_seconds=60) == []  # idle from when it answered
    hosting.clock.t += 61
    assert hosting.gateway.sweep(idle_seconds=60) == ["alice"]


def _connect(hosting, cookie):
    token = csrf_in(hosting.req("GET", "/settings", cookie).body)
    went = hosting.post("/settings/connectors/connect", cookie, {"_csrf": token, "ref": "x"})
    assert went.status == 303 and where(went).startswith("/settings/connectors?go="), went
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(where(went)).query)["go"][0]
    cookies = [v for k, v in went.headers if k == "Set-Cookie"]
    assert len(cookies) == 1 and cookies[0].startswith(f"{CONNECT_COOKIE}=")
    return state, cookies[0].split(";")[0].split("=", 1)[1], cookies[0]


def _back_from_the_broker(hosting, state, nonce=None, code="the-code"):
    """The broker's cross-site redirect: it carries no SameSite=Strict session cookie."""
    cookie = f"{CONNECT_COOKIE}={nonce}" if nonce else ""
    return hosting.req("GET", f"{CALLBACK}?code={code}&state={state}", raw_cookie=cookie)


@needs_unix_sockets
def test_connect_with_alpaca_comes_back_to_the_desk_that_started_it_only(hosting):
    alice, bob = hosting.customer("alice"), hosting.customer("bob")
    a = cookie_of(hosting.sign_in("alice", alice))
    hosting.clock.t += remote.STEP
    b = cookie_of(hosting.sign_in("bob", bob))
    state, nonce, set_cookie = _connect(hosting, a)
    assert "SameSite=Lax" in set_cookie and "HttpOnly" in set_cookie and "Secure" in set_cookie
    assert a.split(".", 1)[1] not in set_cookie  # never the session
    # it is no session: no page but the callback reads it
    page = hosting.req("GET", "/settings", raw_cookie=f"{CONNECT_COOKIE}={nonce}")
    assert where(page) == "/login"
    # without it, or with bob's own from his Connect, alice's state reaches no desk
    assert _back_from_the_broker(hosting, state).status == 400
    _, bobs, _ = _connect(hosting, b)
    refused = _back_from_the_broker(hosting, state, bobs)
    assert refused.status == 400 and "Nothing was connected" in refused.body
    assert hosting.panels["alice"].finished == [] and hosting.panels["bob"].finished == []
    # with alice's own: her desk, once
    ok = _back_from_the_broker(hosting, state, nonce)
    assert ok.status == 200 and "Connected alice." in ok.body, ok.body
    assert "Max-Age=0" in dict(ok.headers)["Set-Cookie"]
    assert hosting.panels["alice"].finished == ["the-code"] and hosting.panels["bob"].finished == []
    assert nonce not in json.dumps(hosting.seen)  # the desk never sees the cookie
    assert _back_from_the_broker(hosting, state, nonce).status == 400
    # and for ten minutes only
    state, nonce, _ = _connect(hosting, a)
    hosting.clock.t += 601
    assert _back_from_the_broker(hosting, state, nonce).status == 400
    assert hosting.panels["alice"].finished == ["the-code"]


@needs_unix_sockets
def test_the_gateway_stops_every_desk_side_by_side(hosting):
    """A service manager kills what is left after its stop timeout: no desk waits its turn."""
    for name in ("alice", "bob", "carol"):
        key = hosting.customer(name)
        hosting.req("GET", "/", cookie_of(hosting.sign_in(name, key)))
    together = threading.Barrier(3, timeout=10)  # broken (an error) if they stop one by one
    stopped = []
    for desk in hosting.desks.values():

        def wait(timeout=None, desk=desk):
            together.wait()
            stopped.append(desk)
            return desk.returncode

        desk.wait = wait
    hosting.instances.stop_all()
    assert len(stopped) == 3 and hosting.instances.running() == []


@needs_unix_sockets
def test_a_desk_that_cant_start_says_so_without_details(tmp_path, run_dir):
    h = Hosting(tmp_path, run_dir)

    class Dead:
        returncode = 1

        def poll(self):
            return 1

    h.spawn = lambda cmd, env, **kw: Dead()
    h.instances.spawn = h.spawn
    alice = h.customer("alice")
    a = cookie_of(h.sign_in("alice", alice))
    resp = h.req("GET", "/", a)
    assert resp.status == 503 and "couldn't be started" in resp.body
    assert str(tmp_path) not in resp.body


@needs_unix_sockets
def test_the_sockets_folder_is_the_operators_alone(hosting):
    alice = hosting.customer("alice")
    hosting.req("GET", "/", cookie_of(hosting.sign_in("alice", alice)))
    sock = hosting.layout.socket("alice")
    assert stat.S_IMODE(hosting.layout.run.stat().st_mode) == 0o700
    assert stat.S_IMODE(sock.stat().st_mode) == 0o600


# -- the pieces -----------------------------------------------------------------------------


def test_passed_on_headers():
    got = _passed_on(
        {
            "host": HOST,
            "cookie": f"{COOKIE}=alice.x; __Host-opentrader_ui_8700=k",
            "x-opentrader": "fetch",
            "x-opentrader-instance": "s",
            "x-forwarded-for": "1.2.3.4",
            "connection": "keep-alive",
            "content-length": "9",
        }
    )
    assert got == {"host": HOST, "x-opentrader": "fetch"}


@pytest.mark.parametrize(
    "args", [["--journal", "x"], ["--jour=x"], ["--host", "0.0.0.0"], ["--public-url=x"]]
)
def test_serve_refuses_ui_flags_it_sets_for_each_customer(args):
    with pytest.raises(HostedError):
        check_ui_args(args)
    assert check_ui_args(["--model", "ollama:qwen3", "--no-signals"])


@pytest.mark.parametrize(
    "flags",
    [
        ["--host", "0.0.0.0"],
        ["--host", "127.0.0.1"],
        ["--host", "0.0.0.0", "--public-url", "http://hosted.example"],
        ["--behind-proxy"],
    ],
)
def test_the_gateway_never_serves_plain_http(tmp_path, capsys, flags):
    assert cli.main(["serve", "--root", str(tmp_path), *flags]) == 2
    assert "nothing listens" in capsys.readouterr().err


def test_a_negative_idle_time_is_refused(tmp_path, capsys):
    argv = ["serve", "--root", str(tmp_path), "--idle-minutes", "-5", "--behind-proxy"]
    assert cli.main([*argv, "--public-url", "https://hosted.example"]) == 2
    assert "--idle-minutes" in capsys.readouterr().err


@needs_unix_sockets
def test_the_real_ui_process_behind_the_gateway(tmp_path, run_dir):
    """`opentrader ui --gateway-socket`, started by the gateway as a real process."""
    import subprocess

    h = Hosting(tmp_path, run_dir)
    h.instances.spawn = subprocess.Popen
    h.instances.ui_args = ("--no-signals",)
    h.instances.clock = h.clock
    alice = h.customer("alice")
    a = cookie_of(h.sign_in("alice", alice))
    try:
        page = h.req("GET", "/settings", a)
        assert page.status == 200 and "Signed in as alice" in page.body, page.body
        assert dict(page.headers).get("Strict-Transport-Security")
        # straight to its socket, without the secret: refused
        import http.client
        import socket

        conn = http.client.HTTPConnection("localhost")
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.connect(str(h.layout.socket("alice")))
        conn.request("GET", "/settings", headers={"Host": HOST})
        assert conn.getresponse().status == 403
        conn.close()
    finally:
        h.close()
    log = h.layout.log("alice").read_text()
    assert PASSWORD not in log and "behind the hosted gateway" in log
