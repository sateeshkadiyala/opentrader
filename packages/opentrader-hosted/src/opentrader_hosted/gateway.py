"""The hosted gateway: one sign-in page in front of every customer's own opentrader.

Each customer runs their own `opentrader ui` process (an instance) with their own
OPENTRADER_HOME, started by the gateway on their first signed-in request and stopped when
they are disabled, removed, or (with `--idle-minutes`) unused. An instance listens only on a
unix socket in a 0700 folder and answers only requests carrying the secret it was started
with (see `opentrader.surfaces.remote.InstanceAuth`), so nothing but the gateway reaches it.

The gateway's sign-in is remote mode's own (`RemoteAuth`): each customer's scrypt password
and TOTP secret are their `ui-login.json` and the secret in their own encrypted secrets file,
their sessions are kept in their home, and failed tries count by address across every
customer (one shared `Limiter`). The cookie names the customer and their session id; a
session is looked up only in that customer's own sessions, so a cookie can't be bent to
reach anyone else. Once signed in, every request goes to that customer's instance and
nowhere else, with the browser's address and the session's CSRF token in the gateway's own
headers (any the browser sent under those names, or X-Forwarded-*, are dropped first).

Customers start from an invite (`opentrader-hosted user add`): a one-time setup link where
they choose a password and add a two-factor code, checked once before anything is saved.
There is no public sign-up. The UI polls (the chat log, the inbox, quotes), so every
response is a whole one: nothing streams for longer than a request.

Connect with Alpaca comes back from the broker to the one callback address every customer
shares, on a cross-site redirect that doesn't carry the SameSite=Strict cookie. So when a
customer's own instance answers their Connect with its one-time `state`, the gateway gives
that browser a second, random cookie (SameSite=Lax, so the redirect carries it), good once
for ten minutes, for the callback of that state only, to that customer's instance only. It
is never a session: no other page reads it, and the instance never sees it.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from opentrader.connectors.credentials import KEYRING_SERVICE
from opentrader.connectors.oauth import FLOW_SECONDS
from opentrader.surfaces import remote as r
from opentrader.surfaces.connectors_ui import CALLBACK
from opentrader.surfaces.web import MAX_FORM, Response, plain_page, sign_in_page

from .customers import Customer, HostedError, Layout, Roster, check_pass_env, has_login

COOKIE = "__Host-opentrader_hosted"
CONNECT_COOKIE = "__Host-opentrader_hosted_connect"  # a broker sign-in's way back, once
MAX_RESPONSE = 32 * 2**20  # bytes read back from an instance
START_SECONDS = 60.0  # for an instance's socket to answer
ANSWER_SECONDS = 300.0  # for an instance's answer (the doctor's model check can be slow)
MAX_SETUPS = 200  # setup pages open at once, each holding a new TOTP secret
MAX_CONNECTS = 200  # broker sign-ins under way at once
# `opentrader ui` flags the gateway sets itself, or that would point every customer at the same
# files; `serve -- ...` may not pass them (or an abbreviation of one)
OWN_FLAGS = (
    "--host",
    "--port",
    "--tls-cert",
    "--tls-key",
    "--behind-proxy",
    "--public-url",
    "--trusted-proxy",
    "--allowed-host",
    "--gateway-socket",
    "--journal",
    "--risk",
    "--paper-state",
    "--config",
    "--new-key",
)
# request headers never passed on: hop-by-hop ones, and any the browser could use to pass for
# the gateway or a proxy
_HOP = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "forwarded",
    "x-real-ip",
}
# response headers the gateway's server sets itself
_OWN_RESPONSE = _HOP | {
    "content-type",
    "cache-control",
    "x-frame-options",
    "referrer-policy",
    "content-security-policy",
    "strict-transport-security",
    "server",
    "date",
}


def check_ui_args(args: Sequence[str]) -> tuple[str, ...]:
    for arg in args:
        flag = arg.split("=", 1)[0]
        if flag.startswith("--") and len(flag) > 3 and any(o.startswith(flag) for o in OWN_FLAGS):
            raise HostedError(f"{flag} is set by the gateway for each customer; leave it out")
    return tuple(args)


# -- instances ----------------------------------------------------------------------------


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: Path, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = str(path)

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


@dataclass
class Instance:
    name: str
    process: Any  # a Popen, or what the `spawn` given returns
    socket: Path
    secret: str
    live_allowed: bool
    used: float
    busy: int = 0  # requests being answered: an idle sweep never stops it mid-request
    usage: str = ""  # the usage caps file it was started with (OPENTRADER_USAGE)


class Instances:
    """The customers' running UIs, started on first use and stopped on request. `spawn`
    is subprocess.Popen's signature (swapped in tests)."""

    def __init__(
        self,
        layout: Layout,
        *,
        public_url: str,
        allowed_hosts: Sequence[str] = (),
        ui_args: Sequence[str] = (),
        pass_env: Sequence[str] = (),
        clock: Callable[[], float] = time.time,
        spawn: Callable[..., Any] = subprocess.Popen,
        start_seconds: float = START_SECONDS,
    ) -> None:
        self.layout = layout
        self.public_url = public_url
        self.allowed_hosts = tuple(allowed_hosts)
        self.ui_args = check_ui_args(ui_args)
        self.pass_env = check_pass_env(tuple(pass_env))
        self.clock = clock
        self.spawn = spawn
        self.start_seconds = start_seconds
        self._running: dict[str, Instance] = {}
        self._lock = threading.Lock()
        self._starting: dict[str, threading.Lock] = {}

    def command(self, name: str) -> list[str]:
        hosts = [a for h in self.allowed_hosts for a in ("--allowed-host", h)]
        return [
            sys.executable,
            "-m",
            "opentrader",
            "ui",
            "--gateway-socket",
            str(self.layout.socket(name)),
            "--public-url",
            self.public_url,
            *hosts,
            "--no-browser",
            *self.ui_args,
        ]

    def ensure(self, customer: Customer, hold: bool = False) -> Instance:
        """The customer's instance, started (or restarted: it stopped, or the operator
        changed whether it may trade live or which usage caps file is theirs) when need be.
        `hold`: it is busy until `release`."""
        with self._starting_lock(customer.name):  # one start or stop at a time per customer
            with self._lock:
                found = self._running.get(customer.name)
                if (
                    found is not None
                    and found.process.poll() is None
                    and self._current(found, customer)
                ):
                    found.used = self.clock()
                    found.busy += hold
                    return found
            if found is not None:
                self._stop(customer.name)
            found = self._start(customer)
            with self._lock:
                found.busy += hold
            return found

    def release(self, found: Instance) -> None:
        """A request `ensure(hold=True)` was for is answered."""
        with self._lock:
            found.busy -= 1
            found.used = self.clock()

    def _starting_lock(self, name: str) -> threading.Lock:
        with self._lock:
            return self._starting.setdefault(name, threading.Lock())

    def _start(self, customer: Customer) -> Instance:
        self.layout.make()
        sock = self.layout.socket(customer.name)
        sock.unlink(missing_ok=True)
        secret = secrets.token_urlsafe(32)
        env = self.layout.env(customer, self.pass_env)
        env[r.INSTANCE_SECRET_ENV] = secret
        log_path = self.layout.log(customer.name)
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as log:
            process = self.spawn(
                self.command(customer.name),
                env=env,
                cwd=str(self.layout.home(customer.name)),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        found = Instance(
            customer.name,
            process,
            sock,
            secret,
            customer.live_allowed,
            self.clock(),
            usage=env["OPENTRADER_USAGE"],
        )
        end = time.monotonic() + self.start_seconds
        while not socket_answers(sock):
            if process.poll() is not None or time.monotonic() > end:
                _end(process)
                raise HostedError(f"{customer.name}'s desk didn't start; see {log_path}")
            time.sleep(0.1)
        with self._lock:
            self._running[customer.name] = found
        return found

    def forward(
        self,
        customer: Customer,
        method: str,
        target: str,
        headers: dict[str, str],
        body: bytes,
    ) -> Response:
        """The request, sent to the customer's instance with its secret; its answer."""
        found = self.ensure(customer, hold=True)
        sent = {**headers, r.INSTANCE_HEADER: found.secret}
        conn = _UnixConnection(found.socket, ANSWER_SECONDS)
        try:
            conn.request(method, target, body=body if method == "POST" else None, headers=sent)
            resp = conn.getresponse()
            data = resp.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                return Response(502, plain_page("Too large", "<p>That page is too large.</p>"))
            kept = tuple(
                (k, v)
                for k, v in resp.getheaders()
                if k.lower() not in _OWN_RESPONSE and not _own_cookie(k, v)
            )
            kind = resp.getheader("Content-Type") or "text/html; charset=utf-8"
            return Response(resp.status, data.decode("utf-8", "replace"), kept, kind)
        except (OSError, http.client.HTTPException):
            return Response(503, plain_page("Starting", _NOT_ANSWERING))
        finally:
            conn.close()
            self.release(found)

    def running(self) -> list[str]:
        with self._lock:
            return sorted(self._running)

    def stop(self, name: str, idle_seconds: float | None = None) -> bool:
        """Stop `name`'s instance; with `idle_seconds`, only when it is answering nothing and
        has been unused that long. Never while it is being started."""
        with self._starting_lock(name):
            if idle_seconds is not None:
                with self._lock:
                    found = self._running.get(name)
                    if found is None or found.busy or self.clock() - found.used <= idle_seconds:
                        return False
            return self._stop(name)

    def _stop(self, name: str) -> bool:
        with self._lock:
            found = self._running.pop(name, None)
        if found is None:
            return False
        _end(found.process)
        found.socket.unlink(missing_ok=True)
        return True

    def stop_idle(self, idle_seconds: float) -> list[str]:
        return [n for n in self.running() if self.stop(n, idle_seconds)]

    def stale(self, customer: Customer) -> bool:
        """Whether the customer's running instance was started otherwise than they are now:
        allowed to trade live or not, or with another usage caps file (usage/NAME.toml added
        or deleted since: it reads only the one it was given, and a missing one is no caps)."""
        with self._lock:
            found = self._running.get(customer.name)
        return found is not None and not self._current(found, customer)

    def _current(self, found: Instance, customer: Customer) -> bool:
        usage = str(self.layout.usage(customer.name))
        return found.live_allowed == customer.live_allowed and found.usage == usage

    def stop_all(self) -> None:
        """Every instance, stopped side by side: each may take seconds to end its signal loop,
        and a service manager waits only so long (systemd's TimeoutStopSec, Docker's grace
        period) before it kills what is left."""
        stopping = [threading.Thread(target=self.stop, args=(n,)) for n in self.running()]
        for t in stopping:
            t.start()
        for t in stopping:
            t.join()


def socket_answers(sock: Path) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(1.0)
        s.connect(str(sock))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _end(process: Any) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def _own_cookie(name: str, value: str) -> bool:
    """A Set-Cookie for the gateway's cookie, or any __Host- one: an instance never sets
    those."""
    if name.lower() != "set-cookie":
        return False
    cookie = value.split("=", 1)[0].strip()
    return cookie == COOKIE or cookie.startswith("__Host-")


# -- the gateway ----------------------------------------------------------------------------


@dataclass
class _Setup:
    name: str
    secret: str  # the TOTP secret shown on the page, saved only once a code matches it
    made: float


@dataclass
class _Connect:
    name: str  # the customer whose instance started the sign-in
    state: str  # the one-time state it gave the broker
    made: float


class Gateway:
    """The gateway's requests, as a plain function from request to response (like
    `WebApp.handle`), so tests need no sockets for it; `opentrader.surfaces.web.WebServer`
    serves it, with its TLS, connection limits, deadlines and security headers."""

    def __init__(
        self,
        layout: Layout,
        plan: r.ServerPlan,
        instances: Instances,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.layout = layout
        self.roster = Roster(layout, clock)
        self.instances = instances
        self.remote = r.Front(plan)  # what WebServer reads: remote mode's limits apply
        self.plan = plan
        self.port = plan.port
        self.clock = clock
        self.limiter = _SharedLimiter()  # failed tries, by address, across every customer
        self._auths: dict[str, tuple[int, r.RemoteAuth]] = {}
        self._setups: dict[str, _Setup] = {}  # by the invite's digest
        self._connects: dict[str, _Connect] = {}  # by the digest of their CONNECT_COOKIE
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()

    # -- requests ------------------------------------------------------------------------
    def handle(
        self, method: str, target: str, headers: dict[str, str], body: bytes = b"", peer: str = ""
    ) -> Response:
        resp = self._handle(method, target, headers, body, peer)
        hsts = ("Strict-Transport-Security", "max-age=31536000")
        return replace(resp, headers=(*resp.headers, hsts))

    def _handle(
        self, method: str, target: str, headers: dict[str, str], body: bytes, peer: str
    ) -> Response:
        ip, why = self.remote.client(peer, headers)
        if ip is None:
            return Response(403, why)
        if not self.remote.host_allowed(headers.get("host", "")):
            return Response(403, f"this gateway only answers at {self.plan.url(self.port)}")
        if not target.startswith("/") or target.startswith("//"):
            return Response(400, "bad request")
        if method not in ("GET", "POST"):
            return Response(405, "method not allowed")
        if len(body) > MAX_FORM:
            return Response(413, "form too large")
        url = urlsplit(target)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        if url.path == "/login":
            return self._sign_in(method, headers, body, ip, query)
        if url.path == "/setup":
            return self._setup(method, headers, body, ip, query)
        if url.path == CALLBACK and method == "GET":
            return self._connected(target, headers, ip, query)
        customer, auth, sid, session = self._signed_in(headers)
        if session is None or customer is None or auth is None:
            if method == "GET" and headers.get("x-opentrader") != "fetch":
                return Response(303, "", (("Location", "/login"),))
            return Response(401, plain_page("Signed out", _SIGNED_OUT))
        if method == "POST" and url.path in ("/logout", "/logout/all"):
            refused = self._cross_site(headers)
            if refused is not None:
                return refused
            form = _form(body)
            if not hmac.compare_digest(form.get("_csrf", "").encode(), session.csrf.encode()):
                return Response(403, plain_page("Refused", _STALE_FORM))
            if url.path == "/logout":
                auth.sign_out(sid)
            else:
                auth.sign_out_everywhere(ip)
            return Response(303, "", (("Location", "/login"), ("Set-Cookie", _gone())))
        sent = _passed_on(headers)
        sent[r.CLIENT_HEADER] = ip
        sent[r.CSRF_HEADER] = session.csrf
        try:
            resp = self.instances.forward(customer, method, target, sent, body)
        except HostedError:
            return Response(503, plain_page("Not started", _NOT_STARTED))
        return self._connecting(customer, resp) if method == "POST" else resp

    def _signed_in(
        self, headers: dict[str, str]
    ) -> tuple[Customer | None, r.RemoteAuth | None, str, r.Session | None]:
        name, _, sid = _cookie(headers.get("cookie", ""), COOKIE).partition(".")
        customer = self._customer(name)
        if customer is None and name in self.instances.running():
            self.instances.stop(name)  # disabled or removed since: their desk stops now
        if customer is None or not sid:
            return None, None, "", None
        auth = self._auth(customer)
        return customer, auth, sid, auth.session(sid)

    def _customer(self, name: str) -> Customer | None:
        """A customer who may sign in: on the roster, not disabled, with a login."""
        try:
            customer = self.roster.get(name)
        except (HostedError, r.LoginError):
            return None
        if customer is None or customer.disabled or not has_login(self.layout, name):
            return None
        return customer

    def _auth(self, customer: Customer) -> r.RemoteAuth:
        """The customer's sign-in and sessions, kept while their epoch is the same (a
        disable raises it, so sessions held in memory from before are dropped)."""
        with self._lock:
            held = self._auths.get(customer.name)
            if held is None or held[0] != customer.epoch:
                name = customer.name
                auth = r.RemoteAuth(
                    self.plan,
                    self.layout.home(name),
                    store=lambda: self.layout.store(name),
                    record=lambda kind, data: self.log(kind, {**data, "customer": name}),
                    clock=self.clock,
                    limiter=self.limiter,
                )
                held = (customer.epoch, auth)
                self._auths[name] = held
            return held[1]

    def _cross_site(self, headers: dict[str, str]) -> Response | None:
        origin = headers.get("origin")
        if origin and not self.remote.origin_allowed(origin):
            return Response(403, "cross-site form refused")
        if headers.get("sec-fetch-site", "") == "cross-site":
            return Response(403, "cross-site form refused")
        return None

    # -- signing in ----------------------------------------------------------------------
    def _sign_in(
        self, method: str, headers: dict[str, str], body: bytes, ip: str, query: dict[str, str]
    ) -> Response:
        if method == "GET":
            session = self._signed_in(headers)[3]
            if session is not None:
                return Response(303, "", (("Location", "/"),))
            note = "Set up. Sign in with the next code from your app." if "ready" in query else ""
            return Response(200, sign_in_page(note, footer=_FOOTER))
        refused = self._cross_site(headers)
        if refused is not None:
            return refused
        form = _form(body)
        name = form.get("username", "").strip()[:64]
        password = form.get("password", "")[:1024]
        customer = self._customer(name)
        if customer is None:
            result = r.refuse_sign_in(
                self.limiter, password, ip, self.clock(), lambda k, d: self.log(k, d)
            )
        else:
            result = self._auth(customer).sign_in(name, password, form.get("code", "")[:20], ip)
        if result.sid is None or result.session is None or customer is None:
            return Response(401, sign_in_page(result.message, name, _FOOTER))
        old, old_auth, old_sid, _ = self._signed_in(headers)
        if old_auth is not None:
            old_auth.sign_out(old_sid)  # a new id at every sign-in; the old one is void
        age = self._auth(customer).cookie_age(result.session)
        cookie = (
            f"{COOKIE}={customer.name}.{result.sid}; Secure; HttpOnly; SameSite=Strict; "
            f"Path=/; Max-Age={age}"
        )
        return Response(303, "", (("Location", "/"), ("Set-Cookie", cookie)))

    # -- Connect with a broker ------------------------------------------------------------
    def _connecting(self, customer: Customer, resp: Response) -> Response:
        """The instance's answer to a POST: when it is a Connect's (on to the Connectors page
        with the sign-in's state), the browser also gets the cookie that lets the broker's
        redirect back to this customer's instance, for that state only."""
        location = next((v for k, v in resp.headers if k.lower() == "location"), "")
        url = urlsplit(location)
        state = parse_qs(url.query).get("go", [""])[-1]
        if resp.status != 303 or url.netloc or url.path != "/settings/connectors" or not state:
            return resp
        nonce = secrets.token_urlsafe(32)
        now = self.clock()
        with self._lock:
            for k in [k for k, c in self._connects.items() if now - c.made > FLOW_SECONDS]:
                del self._connects[k]
            if len(self._connects) >= MAX_CONNECTS:
                self._connects.pop(next(iter(self._connects)))
            self._connects[_key(nonce)] = _Connect(customer.name, state[:200], now)
        cookie = (
            f"{CONNECT_COOKIE}={nonce}; Secure; HttpOnly; SameSite=Lax; Path=/; "
            f"Max-Age={FLOW_SECONDS}"
        )
        return replace(resp, headers=(*resp.headers, ("Set-Cookie", cookie)))

    def _connected(
        self, target: str, headers: dict[str, str], ip: str, query: dict[str, str]
    ) -> Response:
        """The broker's redirect back: to the instance of the customer whose Connect this
        browser made, when its state is that Connect's, once and within ten minutes."""
        nonce = _cookie(headers.get("cookie", ""), CONNECT_COOKIE)
        state = query.get("state", "")[:200]
        with self._lock:
            found = self._connects.pop(_key(nonce), None) if nonce else None
        customer = None
        if (
            found is not None
            and self.clock() - found.made <= FLOW_SECONDS
            and hmac.compare_digest(found.state.encode(), state.encode())
        ):
            customer = self._customer(found.name)
        gone = (
            "Set-Cookie",
            f"{CONNECT_COOKIE}=; Secure; HttpOnly; SameSite=Lax; Path=/; Max-Age=0",
        )
        if customer is None:
            return Response(400, plain_page("Connectors", _NO_CONNECT), (gone,))
        sent = _passed_on(headers)
        sent[r.CLIENT_HEADER] = ip
        try:
            resp = self.instances.forward(customer, "GET", target, sent, b"")
        except HostedError:
            return Response(503, plain_page("Not started", _NOT_STARTED), (gone,))
        return replace(resp, headers=(*resp.headers, gone))

    # -- setting up from an invite -----------------------------------------------------------
    def _setup(
        self, method: str, headers: dict[str, str], body: bytes, ip: str, query: dict[str, str]
    ) -> Response:
        if method == "POST":
            refused = self._cross_site(headers)
            if refused is not None:
                return refused
            form = _form(body)
        else:
            form = query
        code = form.get("invite", "").strip()[:100]
        if not code:
            return Response(200, plain_page("Set up your desk", _ASK_INVITE))
        now = self.clock()
        wait = self.limiter.begin(ip, now)
        if wait:
            page = f'<p class="bad">{escape(r.too_many(wait))}</p>'
            return Response(429, plain_page("Set up your desk", page))
        try:
            customer = self.roster.redeem(code)
            if customer is None:
                self._failed(ip, now, "setup")
                return Response(401, plain_page("Set up your desk", _BAD_INVITE))
            setup = self._setup_for(code, customer, now)
            if method == "GET":
                return Response(200, plain_page("Set up your desk", _setup_form(code, setup)))
            password = form.get("password", "")[:1024]
            why = r.password_problem(customer.name, password)
            if why is None and form.get("again", "")[:1024] != password:
                why = "the two passwords differ"
            if why is not None:
                page = _setup_form(code, setup, why[:1].upper() + why[1:] + ".")
                return Response(400, plain_page("Set up your desk", page))
            typed = form.get("code", "").strip().replace(" ", "")[:20]
            step, _ = r.match_step(r.secret_bytes(setup.secret), typed, now, 0)
            if step is None:
                self._failed(ip, now, "setup")
                page = _setup_form(
                    code, setup, "That code doesn't match. Is the phone's clock right?"
                )
                return Response(401, plain_page("Set up your desk", page))
            self._save_login(customer, password, setup, step)
            self.roster.used(customer.name, code)
            with self._lock:
                self._setups.pop(_key(code), None)
                self._auths.pop(customer.name, None)
            self.log("hosted_setup", {"customer": customer.name, "ip": ip})
            return Response(303, "", (("Location", "/login?ready=1"),))
        finally:
            self.limiter.ended(ip)

    def _setup_for(self, code: str, customer: Customer, now: float) -> _Setup:
        with self._lock:
            for k in [k for k, s in self._setups.items() if now - s.made > 3600]:
                del self._setups[k]
            found = self._setups.get(_key(code))
            if found is None or found.name != customer.name:
                if len(self._setups) >= MAX_SETUPS:
                    self._setups.pop(next(iter(self._setups)))
                found = _Setup(customer.name, r.new_totp_secret(), now)
                self._setups[_key(code)] = found
            return found

    def _save_login(self, customer: Customer, password: str, setup: _Setup, step: int) -> None:
        store = self.layout.store(customer.name)
        store.set_password(KEYRING_SERVICE, r.TOTP_KEY, setup.secret)
        home = self.layout.home(customer.name)
        login = r.new_login(customer.name, password, step, store.describe())
        r.save_login(home / r.LOGIN_FILE, login)
        (home / r.SESSIONS_FILE).unlink(missing_ok=True)  # no session outlives a new login

    def _failed(self, ip: str, now: float, what: str) -> None:
        locked = self.limiter.failed(ip, now)
        self.log("ui_login_failed", {"ip": ip, "at": what, "locked": locked})

    # -- upkeep --------------------------------------------------------------------------
    def sweep(self, idle_seconds: float = 0) -> list[str]:
        """Stop the instances of customers disabled or removed; restart those whose live
        trading or usage caps file the operator has changed since they started (a desk made
        paper-only must not go on trading live, by its signal loop or standing rules, until
        its customer's next request, nor one go uncapped when usage/NAME.toml is deleted);
        and (with `idle_seconds`) stop those unused that long. Returns the names stopped or
        restarted."""
        try:
            allowed = {n: c for n, c in self.roster.all().items() if not c.disabled}
        except (HostedError, r.LoginError):
            allowed = {}
        stopped = []
        for name in self.instances.running():
            customer = allowed.get(name)
            if customer is None:
                stopped += [name] if self.instances.stop(name) else []
            elif self.instances.stale(customer):
                try:
                    self.instances.ensure(customer)
                except HostedError:
                    pass  # stopped; it starts again at their next request
                stopped.append(name)
        if idle_seconds:
            stopped += self.instances.stop_idle(idle_seconds)
        return stopped

    def log(self, kind: str, data: dict[str, Any]) -> None:
        """A line in gateway.jsonl (0600): what happened, to whom, from where. The callers
        never pass a password, a code or an invite."""
        line = json.dumps({"ts": self.clock(), "kind": kind, **data}, sort_keys=True)
        with self._log_lock:
            fd = os.open(self.layout.events, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")


class _SharedLimiter(r.Limiter):
    """Remote mode's limits, except that signing in doesn't clear the address's failures:
    with many customers, one could otherwise sign in to their own desk between guesses at
    another's."""

    def ended(self, ip: str, succeeded: bool = False) -> None:
        super().ended(ip)


def _key(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _form(body: bytes) -> dict[str, str]:
    return {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}


def _cookie(header: str, wanted: str) -> str:
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == wanted:
            return value
    return ""


def _passed_on(headers: dict[str, str]) -> dict[str, str]:
    """The browser's headers as an instance gets them: without hop-by-hop ones, anything
    under the gateway's own x-opentrader- names or X-Forwarded-*, and without the gateway's
    session cookie (or any __Host- one)."""
    out = {
        k: v
        for k, v in headers.items()
        if k not in _HOP and not k.startswith(("x-opentrader-", "x-forwarded-"))
    }
    if "cookie" in out:
        kept = [
            part.strip()
            for part in out["cookie"].split(";")
            if part.strip() and not part.strip().startswith(("__Host-", f"{COOKIE}="))
        ]
        if kept:
            out["cookie"] = "; ".join(kept)
        else:
            del out["cookie"]
    return out


def _gone() -> str:
    return f"{COOKIE}=; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"


def _setup_form(code: str, setup: _Setup, message: str = "") -> str:
    uri = r.otpauth_uri(setup.secret, setup.name)
    key = " ".join(setup.secret[i : i + 4] for i in range(0, len(setup.secret), 4))
    note = f'<p class="bad" role="alert">{escape(message)}</p>' if message else ""
    return (
        f"{note}<p>Your desk is <strong>{escape(setup.name)}</strong>. Choose a password, "
        "then add this account to your authenticator app (1Password, Aegis, Google "
        f'Authenticator...): open <a href="{escape(uri)}">this link</a> on your phone, or type '
        f"the key <code>{escape(key)}</code>. Keep the key to yourself: anyone with it can "
        "make your codes.</p>"
        '<form method="post" action="/setup" class="card signin">'
        f'<input type="hidden" name="invite" value="{escape(code)}">'
        f'<input type="hidden" name="username" value="{escape(setup.name)}" '
        'autocomplete="username">'
        f'<label>Password (at least {r.MIN_PASSWORD} characters) <input name="password" '
        'type="password" autocomplete="new-password" required></label>'
        '<label>Password again <input name="again" type="password" '
        'autocomplete="new-password" required></label>'
        '<label>Code from your authenticator app <input name="code" inputmode="numeric" '
        'autocomplete="one-time-code" maxlength="6" required placeholder="123456"></label>'
        '<button class="primary">Save</button></form>'
    )


_FOOTER = "Sign in to your own desk. Five wrong tries lock this address out for 15 minutes."
_ASK_INVITE = (
    '<form method="get" action="/setup" class="card signin"><label>Setup code from your '
    'invite <input name="invite" required autocomplete="off" spellcheck="false"></label>'
    '<button class="primary">Continue</button></form>'
)
_BAD_INVITE = (
    "<p>That setup link is wrong, used or out of date (they last 3 days).</p>"
    "<p>Ask whoever runs this service for a new one.</p>"
)
_SIGNED_OUT = (
    "<p>You are signed out, or your session ended (after 12 hours unused, or 7 days).</p>"
    '<p><a href="/login">Sign in again</a>.</p>'
)
_STALE_FORM = (
    "<p>That form is from a session that ended, or from another site. Nothing was done.</p>"
    '<p><a href="/">Reload the desk</a> and try again.</p>'
)
_NO_CONNECT = (
    "<p>That sign-in wasn't started in this browser, is over 10 minutes old, or was used "
    "already. Nothing was connected.</p>"
    '<p><a href="/settings/connectors">Start again from Settings, Connectors</a>.</p>'
)
_NOT_ANSWERING = "<p>Your desk isn't answering just now. Wait a moment and reload.</p>"
_NOT_STARTED = (
    "<p>Your desk couldn't be started. Try again in a minute; if it keeps happening, tell "
    "whoever runs this service.</p>"
)


def serve_forever(gateway: Gateway, server: Any, idle_seconds: float, every: float = 30.0) -> None:
    """Run until interrupted, sweeping every `every` seconds; stops every instance after."""
    stop = threading.Event()

    def sweeper() -> None:
        while not stop.wait(every):
            gateway.sweep(idle_seconds)

    threading.Thread(target=sweeper, daemon=True).start()
    server.start()
    try:
        while True:
            time.sleep(3600)
    finally:
        stop.set()
        server.stop()
        gateway.instances.stop_all()
