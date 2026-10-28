"""The UI on your own server: binding, TLS, the proxy, sign-in, sessions, CSRF, and a fresh
two-factor code for real money and looser limits. The loopback key link stays as it was."""

from __future__ import annotations

import dataclasses
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from opentrader import cli
from opentrader.builtin import PaperBroker
from opentrader.core import Instrument, OrderIntent, Quote, Side
from opentrader.core.paths import MODES_APPLY
from opentrader.governance import LiveAccounts, OrderGate
from opentrader.journal import Journal
from opentrader.surfaces import remote
from opentrader.surfaces.remote import (
    LOGIN_FILE,
    SESSIONS_FILE,
    TOTP_KEY,
    RemoteAuth,
    hotp,
    match_step,
    secret_bytes,
    server_plan,
    totp,
)
from opentrader.surfaces.web import Snapshot, WebApp, WebServer, tls_context
from opentrader.testing import MemoryKeychain, owner_only
from opentrader.triggers import Inbox

D = Decimal
NOW = datetime.now(UTC)
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
PASSWORD = "correct horse battery"
HOST = "trade.example:8700"
COOKIE = "__Host-opentrader_ui_8700"
REF = "alpaca:live"


@pytest.fixture(autouse=True)
def quick_scrypt(monkeypatch):
    """The lowest work factor the checks take, so many sign-ins stay quick."""
    monkeypatch.setattr(remote, "SCRYPT", {"n": 2**14, "r": 8, "p": 1})
    monkeypatch.setattr(remote, "_DUMMY", {})


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_015.0  # 15 seconds into a step

    def __call__(self) -> float:
        return self.t


def code(clock: Clock, steps: int = 0) -> str:
    return totp(secret_bytes(SECRET), clock.t + steps * remote.STEP)


class Prices:
    def quote(self, instrument):
        return Quote(instrument, D(100), D(100), D(100), datetime.now(UTC))

    def bars(self, *args):
        return []


class LiveBroker(PaperBroker):
    mode = "live"

    def __init__(self):
        super().__init__(Prices(), account_ref=REF, clock=lambda: NOW)

    def account(self):
        return dataclasses.replace(super().account(), account_number="N1")


def plan(**kw):
    defaults = {"tls_cert": "c.pem", "tls_key": "k.pem", "allowed_hosts": [HOST]}
    made, problems = server_plan("0.0.0.0", 8700, **{**defaults, **kw})
    assert made is not None, problems
    return made


def remote_app(tmp_path, made=None, **web_kw):
    folder = tmp_path / "home"
    keychain = MemoryKeychain()
    keychain.set_password("opentrader", TOTP_KEY, SECRET)
    remote.save_login(folder / LOGIN_FILE, remote.new_login("sam", PASSWORD, 0, "the OS keychain"))
    clock = Clock()
    auth = RemoteAuth(made or plan(), folder, store=lambda: keychain, clock=clock)
    journal = Journal(check_same_thread=False)
    placed = []

    def place(item, by, **kw):
        placed.append((item.ticket_id, kw))
        Inbox(journal).claim(item.ticket_id, by)
        Inbox(journal).resolve(item.ticket_id, "approved", by, "placed")
        return "Placed: order paper-1 is filled."

    args = {
        "snapshot": lambda: Snapshot(error="no broker"),
        "place": place,
        "halt_path": tmp_path / "HALT",
        "limits": lambda: {},
        "describe": cli.summarize,
        "key": "k3y",
        "port": 8700,
        **web_kw,
    }
    web = WebApp(journal, remote=auth, **args)
    return web, journal, clock, placed


def req(web, method, path, sid="", body="", peer="203.0.113.7", **headers):
    h = {"host": HOST, **headers}
    if sid:
        h["cookie"] = f"{COOKIE}={sid}"
    return web.handle(method, path, h, body.encode(), peer)


def sign_in(web, clock, password=PASSWORD, steps=0, peer="203.0.113.7", user="sam", old=""):
    body = urllib.parse.urlencode(
        {"username": user, "password": password, "code": code(clock, steps)}
    )
    return req(web, "POST", "/login", old, body, peer=peer)


def sid_of(resp) -> str:
    cookie = dict(resp.headers)["Set-Cookie"]
    return cookie.split(";")[0].split("=", 1)[1]


def csrf_of(web, sid) -> str:
    page = req(web, "GET", "/settings", sid).body
    return re.search(r'<meta name="csrf" content="([^"]+)">', page).group(1)


def post(web, path, sid, fields, **headers):
    return req(web, "POST", path, sid, urllib.parse.urlencode(fields), **headers)


def where(resp) -> str:
    return urllib.parse.unquote(dict(resp.headers).get("Location", ""))


# -- codes ------------------------------------------------------------------------------------


def test_hotp_and_totp_match_the_rfc_test_vectors():
    # RFC 4226, appendix D
    key = b"12345678901234567890"
    want = ["755224", "287082", "359152", "969429", "338314", "254676", "287922", "162583"]
    assert [hotp(key, i) for i in range(8)] == want
    # RFC 6238, appendix B: 8 digits, each algorithm with its own seed
    seeds = {
        "sha1": key,
        "sha256": b"12345678901234567890123456789012",
        "sha512": b"1234567890123456789012345678901234567890123456789012345678901234",
    }
    vectors = {
        59: ("94287082", "46119246", "90693936"),
        1111111109: ("07081804", "68084774", "25091201"),
        1111111111: ("14050471", "67062674", "99943326"),
        1234567890: ("89005924", "91819424", "93441116"),
        2000000000: ("69279037", "90698825", "38618901"),
        20000000000: ("65353130", "77737706", "47863826"),
    }
    for at, codes in vectors.items():
        got = tuple(totp(seeds[d], at, 8, d) for d in ("sha1", "sha256", "sha512"))
        assert got == codes, at


def test_a_code_is_good_for_one_step_either_side_and_only_once():
    key = secret_bytes(SECRET)
    at = 1_800_000_015.0
    now = int(at // 30)
    for steps in (-1, 0, 1):
        assert match_step(key, totp(key, at + steps * 30), at, 0) == (now + steps, False)
    for steps in (-2, 2):
        assert match_step(key, totp(key, at + steps * 30), at, 0) == (None, False)
    # used: that step and every one before are refused, and said to be used
    assert match_step(key, totp(key, at), at, now) == (None, True)
    assert match_step(key, totp(key, at - 30), at, now) == (None, True)
    assert match_step(key, totp(key, at + 30), at, now) == (now + 1, False)
    assert match_step(key, "12345", at, 0) == (None, False)
    assert match_step(key, "abcdef", at, 0) == (None, False)


def test_otpauth_link_and_secret():
    secret = remote.new_totp_secret()
    assert len(secret) == 32 and len(secret_bytes(secret)) == 20
    uri = remote.otpauth_uri(secret, "sam")
    assert uri.startswith("otpauth://totp/opentrader%3Asam?secret=" + secret)
    assert "issuer=opentrader" in uri and "digits=6" in uri and "period=30" in uri
    assert secret_bytes(" ".join(secret[i : i + 4] for i in range(0, 32, 4)).lower()) == (
        secret_bytes(secret)
    )


def test_passwords_are_salted_scrypt_hashes():
    a, b = remote.hash_password(PASSWORD), remote.hash_password(PASSWORD)
    assert a["kdf"] == "scrypt" and a["salt"] != b["salt"] and a["hash"] != b["hash"]
    assert PASSWORD not in json.dumps(a)
    assert remote.check_password(a, PASSWORD) and not remote.check_password(a, PASSWORD + "x")
    assert not remote.check_password({**a, "n": 2}, PASSWORD)  # too weak to accept
    assert not remote.check_password({}, PASSWORD)


# -- binding and transport --------------------------------------------------------------------


def test_loopback_is_the_key_link_as_before():
    made, problems = server_plan("127.0.0.1", 8700, login_ready=lambda: "no UI login")
    assert made is not None and not made.remote and problems == []
    assert not server_plan("localhost", 8700)[0].remote
    assert not server_plan("::1", 8700)[0].remote


@pytest.mark.parametrize(
    ("host", "kw", "why"),
    [
        ("0.0.0.0", {}, "plain HTTP there is never served"),
        ("192.168.1.5", {"allowed_hosts": ["x"]}, "plain HTTP there is never served"),
        ("0.0.0.0", {"tls_cert": "c.pem"}, "--tls-cert and --tls-key go together"),
        ("0.0.0.0", {"behind_proxy": True}, "--behind-proxy needs --public-url"),
        (
            "0.0.0.0",
            {"behind_proxy": True, "public_url": "http://trade.example"},
            "must be an https:// address",
        ),
        (
            "0.0.0.0",
            {"behind_proxy": True, "public_url": "https://trade.example/desk"},
            "the site's root",
        ),
        (
            "0.0.0.0",
            {"tls_cert": "c", "tls_key": "k", "behind_proxy": True, "public_url": "https://t.x"},
            "not both",
        ),
        ("0.0.0.0", {"tls_cert": "c", "tls_key": "k"}, "wouldn't know its own name"),
        (
            "0.0.0.0",
            {"tls_cert": "c", "tls_key": "k", "allowed_hosts": ["a/b"]},
            "--allowed-host takes",
        ),
        (
            "0.0.0.0",
            {"behind_proxy": True, "public_url": "https://t.x", "trusted_proxies": ["nope"]},
            "--trusted-proxy takes",
        ),
        (
            "0.0.0.0",
            {"behind_proxy": True, "public_url": "https://t.x", "trusted_proxies": ["0.0.0.0/0"]},
            "is too wide",
        ),
        (
            "0.0.0.0",
            {"behind_proxy": True, "public_url": "https://t.x", "trusted_proxies": ["::/0"]},
            "is too wide",
        ),
        (
            "0.0.0.0",
            {"behind_proxy": True, "public_url": "https://t.x", "trusted_proxies": ["10.0.0.0/8"]},
            "is too wide",
        ),
    ],
)
def test_a_public_address_refuses_to_start_without_tls_or_a_proxy(host, kw, why):
    made, problems = server_plan(host, 8700, login_ready=lambda: None, **kw)
    assert made is None and any(why in p for p in problems), problems


def test_no_login_refuses_even_with_tls():
    made, problems = server_plan(
        "0.0.0.0",
        8700,
        tls_cert="c",
        tls_key="k",
        allowed_hosts=[HOST],
        login_ready=lambda: "no UI login is set up",
    )
    assert made is None and "opentrader ui login setup" in problems[0]
    # a proxy on this machine is remote mode too: the browser is elsewhere
    made, problems = server_plan(
        "127.0.0.1",
        8700,
        behind_proxy=True,
        public_url="https://t.x",
        login_ready=lambda: "no UI login is set up",
    )
    assert made is None and "login" in problems[0]


def test_the_allowed_names_come_from_the_url_the_address_and_the_flag():
    made, _ = server_plan(
        "127.0.0.1",
        8700,
        behind_proxy=True,
        public_url="https://Trade.Example.com/",
        allowed_hosts=["Other:9000"],
        login_ready=lambda: None,
    )
    assert made.remote and made.https and made.public_url == "https://Trade.Example.com"
    assert made.allowed_hosts == (
        "trade.example.com",
        "trade.example.com:443",
        "127.0.0.1:8700",
        "other:9000",
    )
    assert made.trusted_proxies == ("127.0.0.1/32",)
    made, _ = server_plan("192.168.1.5", 8443, tls_cert="c", tls_key="k", login_ready=lambda: None)
    assert made.allowed_hosts == ("192.168.1.5:8443",) and made.url() == "https://192.168.1.5:8443"
    made, _ = server_plan(
        "::",
        8700,
        tls_cert="c",
        tls_key="k",
        allowed_hosts=["[fd00::5]:8700"],
        login_ready=lambda: None,
    )
    assert made.allowed_hosts == ("[fd00::5]:8700",)


def test_ui_on_a_public_address_refuses_to_start(capsys, tmp_path):
    journal = str(tmp_path / "j.db")
    base = ["ui", "--journal", journal, "--no-browser", "--no-signals"]
    assert cli.main([*base, "--host", "0.0.0.0"]) == 2
    err = capsys.readouterr().err
    assert "opentrader ui login setup" in err and "plain HTTP there is never served" in err
    assert "nothing listens" in err
    assert cli.main([*base, "--host", "0.0.0.0", "--behind-proxy"]) == 2
    assert "--behind-proxy needs --public-url" in capsys.readouterr().err


def test_ui_with_a_login_still_wants_tls(capsys, tmp_path, isolated_home, memory_keychain):
    memory_keychain.set_password("opentrader", TOTP_KEY, SECRET)
    remote.save_login(isolated_home / LOGIN_FILE, remote.new_login("sam", PASSWORD, 0, "x"))
    base = ["ui", "--journal", str(tmp_path / "j.db"), "--no-browser", "--no-signals"]
    assert cli.main([*base, "--host", "0.0.0.0", "--allowed-host", "t.x:8700"]) == 2
    err = capsys.readouterr().err
    assert "plain HTTP" in err and "login" not in err
    # a certificate that isn't there: refused before anything listens
    flags = ["--tls-cert", str(tmp_path / "no.pem"), "--tls-key", str(tmp_path / "no.key")]
    assert cli.main([*base, "--host", "0.0.0.0", "--allowed-host", "t.x:8700", *flags]) == 2
    assert "can't be used" in capsys.readouterr().err


# -- the proxy and the names ------------------------------------------------------------------


def test_only_allowed_names_are_answered(tmp_path):
    web, _, clock, _ = remote_app(tmp_path)
    for host in ("evil.example", "127.0.0.1:8700", "localhost:8700", "trade.example:9999", ""):
        assert web.handle("GET", "/login", {"host": host}).status == 403, host
    assert req(web, "GET", "/login").status == 200


def test_behind_a_proxy_only_the_proxy_may_connect_and_only_its_headers_count(tmp_path):
    made = plan(
        tls_cert=None,
        tls_key=None,
        behind_proxy=True,
        public_url="https://trade.example",
        allowed_hosts=[],
        trusted_proxies=["10.0.0.2"],
    )
    web, journal, clock, _ = remote_app(tmp_path, made)
    fwd = {"x-forwarded-for": "198.51.100.9", "x-forwarded-proto": "https"}

    def through(peer, **headers):
        h = {"host": "trade.example", **headers}
        return web.handle("GET", "/login", h, b"", peer)

    assert through("10.0.0.2", **fwd).status == 200
    resp = through("198.51.100.9", **fwd)  # straight to the UI, around the proxy
    assert resp.status == 403 and "only through its proxy" in resp.body
    resp = through("10.0.0.2", **{**fwd, "x-forwarded-proto": "http"})
    assert resp.status == 403 and "https://trade.example" in resp.body
    # the address the proxy saw, not what the browser claims in front of it
    auth = web.remote
    hops = {"x-forwarded-for": "6.6.6.6, 198.51.100.9", "x-forwarded-proto": "https"}
    assert auth.client("10.0.0.2", hops) == ("198.51.100.9", "")
    assert auth.client("::ffff:10.0.0.2", hops) == ("198.51.100.9", "")
    # a failed sign-in is journaled with that address
    body = "username=sam&password=nope&code=000000"
    h = {"host": "trade.example", **hops}
    assert web.handle("POST", "/login", h, body.encode(), "10.0.0.2").status == 401
    [failed] = journal.events(kind="ui_login_failed")
    assert failed.payload["ip"] == "198.51.100.9"
    hsts = dict(through("10.0.0.2", **fwd).headers)["Strict-Transport-Security"]
    assert hsts.startswith("max-age=")


# -- sign-in -------------------------------------------------------------------------------


def test_signing_in_takes_the_password_and_a_code(tmp_path):
    web, journal, clock, _ = remote_app(tmp_path)
    resp = req(web, "GET", "/")
    assert resp.status == 303 and where(resp) == "/login"
    assert req(web, "GET", "/chat/log", **{"x-opentrader": "fetch"}).status == 401
    page = req(web, "GET", "/login").body
    assert 'name="password" type="password"' in page and 'autocomplete="one-time-code"' in page
    # the key link does nothing here
    resp = req(web, "GET", "/login?key=k3y")
    assert resp.status == 200 and "Set-Cookie" not in dict(resp.headers)
    assert req(web, "GET", "/", "k3y").status == 303
    for password, user in ((PASSWORD + "x", "sam"), (PASSWORD, "pat")):
        resp = sign_in(web, clock, password, user=user)
        assert resp.status == 401 and "Wrong username, password or code" in resp.body
        assert 'value="' + user + '"' in resp.body  # the name stays typed
    resp = sign_in(web, clock)
    assert resp.status == 303 and where(resp) == "/"
    cookie = dict(resp.headers)["Set-Cookie"]
    assert cookie.startswith(f"{COOKIE}=")
    for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={7 * 86400}"):
        assert f"; {flag}" in cookie, flag
    sid = sid_of(resp)
    assert len(sid) >= 40 and req(web, "GET", "/", sid).status == 200
    # what the journal keeps: who and from where, never the password or the code
    [ok] = journal.events(kind="ui_login")
    assert ok.payload == {"user": "sam", "ip": "203.0.113.7"}
    failed = journal.events(kind="ui_login_failed")
    assert len(failed) == 2 and failed[0].payload == {
        "ip": "203.0.113.7",
        "at": "sign_in",
        "locked": False,
    }
    text = json.dumps([e.payload for e in journal.events()])
    assert PASSWORD not in text and code(clock) not in text
    assert "ui sign-in by sam" in cli.summarize(ok)


def test_a_code_signs_in_once(tmp_path):
    web, _, clock, _ = remote_app(tmp_path)
    assert sign_in(web, clock).status == 303
    resp = sign_in(web, clock)  # the same code again, from another device
    assert resp.status == 401 and "Each code works once" in resp.body
    assert sign_in(web, clock, steps=-1).status == 401  # an older one neither
    assert sign_in(web, clock, steps=1).status == 303  # the next one does
    # and it stays used after a restart: the step is saved with the login
    login = remote.load_login(web.remote.login_path)
    assert login.last_step == int(clock.t // 30) + 1


def test_five_failures_lock_the_address_out_for_15_minutes(tmp_path):
    web, journal, clock, _ = remote_app(tmp_path)
    for _ in range(5):
        assert sign_in(web, clock, "wrong password!").status == 401
    resp = sign_in(web, clock)  # the right password now: still refused, nothing checked
    assert resp.status == 401 and "Too many tries. Wait 15 minutes" in resp.body
    failed = journal.events(kind="ui_login_failed")
    assert len(failed) == 5 and [e.payload["locked"] for e in failed][-1] is True
    assert sign_in(web, clock, peer="198.51.100.20").status == 303  # another address
    clock.t += 15 * 60 + 1
    assert sign_in(web, clock, steps=0).status == 303
    assert len(journal.events(kind="ui_login_failed")) == 5  # the locked tries aren't logged


def test_many_failures_from_everywhere_slow_every_attempt(tmp_path):
    web, _, clock, _ = remote_app(tmp_path)
    for i in range(remote.GLOBAL_FAILS):
        sign_in(web, clock, "wrong password!", peer=f"198.51.100.{i}")
    resp = sign_in(web, clock, peer="192.0.2.1")
    assert resp.status == 401 and "Too many tries. Wait 1 second" in resp.body
    clock.t += 1.5
    assert sign_in(web, clock, peer="192.0.2.1").status == 303


def test_tries_sent_at_once_count_before_any_is_checked():
    limiter = remote.Limiter()
    for _ in range(remote.FAILS_PER_IP):
        assert limiter.begin("203.0.113.7", 1000.0) == 0
    assert limiter.begin("203.0.113.7", 1000.0) > 0  # five being checked: no sixth
    for _ in range(remote.FAILS_PER_IP):
        limiter.ended("203.0.113.7", succeeded=True)
    assert limiter.begin("203.0.113.7", 1000.0) == 0  # done, and none failed


@pytest.mark.parametrize("at", ["sign_in", "code"])
def test_concurrent_wrong_tries_stop_at_five(tmp_path, at):
    import threading

    web, journal, clock, _ = remote_app(tmp_path)
    auth = web.remote
    start = threading.Barrier(40)
    said = []

    def guess(i):
        start.wait()
        if at == "sign_in":
            said.append(auth.sign_in("sam", "wrong password!", code(clock), "203.0.113.7").message)
        else:
            said.append(auth.check_code(f"{i:06d}", "203.0.113.7", "live approval") or "")

    threads = [threading.Thread(target=guess, args=(i,)) for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    checked = len(journal.events(kind="ui_login_failed"))
    assert checked <= remote.FAILS_PER_IP, said
    assert sum("Too many" in s for s in said) >= 40 - remote.FAILS_PER_IP


def test_an_ipv6_address_is_counted_by_its_64(tmp_path):
    web, _, clock, _ = remote_app(tmp_path)
    for i in range(remote.FAILS_PER_IP):
        assert sign_in(web, clock, "wrong password!", peer=f"2001:db8:1:2::{i + 1}").status == 401
    resp = sign_in(web, clock, peer="2001:db8:1:2:ffff::9")  # the same /64
    assert "Too many tries" in resp.body
    assert sign_in(web, clock, peer="2001:db8:1:3::1").status == 303  # the next /64
    assert remote.address_key("::ffff:198.51.100.7") == "198.51.100.7"
    assert remote.address_key("198.51.100.7") == "198.51.100.7"


def test_sessions_end_after_12_idle_hours_or_7_days(tmp_path):
    web, _, clock, _ = remote_app(tmp_path)
    sid = sid_of(sign_in(web, clock))
    clock.t += 11 * 3600
    assert req(web, "GET", "/", sid).status == 200
    clock.t += 12 * 3600 + 1
    assert req(web, "GET", "/", sid).status == 303
    sid = sid_of(sign_in(web, clock))
    statuses = []
    for _ in range(16):  # used every 11 hours: still ends 7 days (168 hours) in
        clock.t += 11 * 3600
        statuses.append(req(web, "GET", "/", sid).status)
    assert statuses == [200] * 15 + [303]


def test_signing_in_makes_a_new_session_id_and_ends_the_old_one(tmp_path):
    web, _, clock, _ = remote_app(tmp_path)
    first = sid_of(sign_in(web, clock))
    second = sid_of(sign_in(web, clock, steps=1, old=first))
    assert first != second
    assert req(web, "GET", "/", first).status == 303 and req(web, "GET", "/", second).status == 200


def test_sessions_survive_a_restart_but_the_file_holds_no_session_id(tmp_path):
    web, _, clock, _ = remote_app(tmp_path)
    sid = sid_of(sign_in(web, clock))
    path = web.remote.login_path.parent / SESSIONS_FILE
    assert sid not in path.read_text() and owner_only(path)
    again = RemoteAuth(web.remote.plan, path.parent, store=web.remote.store, clock=clock)
    assert again.session(sid) is not None
    # a new login (setup after reset) voids every session made before it
    old = remote.load_login(web.remote.login_path)
    remote.save_login(web.remote.login_path, dataclasses.replace(old, generation="other"))
    assert again.session(sid) is None


def test_sign_out_and_sign_out_everywhere(tmp_path):
    web, journal, clock, _ = remote_app(tmp_path)
    phone = sid_of(sign_in(web, clock))
    laptop = sid_of(sign_in(web, clock, steps=1, peer="198.51.100.4"))
    page = req(web, "GET", "/settings", phone).body
    assert "Signed in as sam" in page and 'action="/logout/all"' in page
    resp = post(web, "/logout", phone, {"_csrf": csrf_of(web, phone)})
    assert where(resp) == "/login" and "Max-Age=0" in dict(resp.headers)["Set-Cookie"]
    assert req(web, "GET", "/", phone).status == 303 and req(web, "GET", "/", laptop).status == 200
    clock.t += 60  # the next code: the laptop used this step's
    phone = sid_of(sign_in(web, clock))
    resp = post(web, "/logout/all", laptop, {"_csrf": csrf_of(web, laptop)})
    assert where(resp) == "/login"
    assert req(web, "GET", "/", phone).status == 303 and req(web, "GET", "/", laptop).status == 303
    [out] = journal.events(kind="ui_logout")
    assert out.payload["everywhere"] is True and out.payload["sessions"] == 2


def test_a_reset_login_signs_everyone_out(tmp_path):
    web, _, clock, _ = remote_app(tmp_path)
    sid = sid_of(sign_in(web, clock))
    web.remote.login_path.unlink()
    assert req(web, "GET", "/", sid).status == 303
    assert "No login is set up" in req(web, "GET", "/login").body


# -- forms --------------------------------------------------------------------------------


def test_every_form_that_posts_carries_the_csrf_token(tmp_path):
    web, _, clock, _ = remote_app(tmp_path)
    sid = sid_of(sign_in(web, clock))
    token = csrf_of(web, sid)
    for path in ("/", "/settings", "/inbox", "/signals", "/settings/rules"):
        page = req(web, "GET", path, sid).body
        forms = re.findall(r'<form method="post"[^>]*>(<input[^>]*>)?', page)
        assert forms and all(f'name="_csrf" value="{token}"' in f for f in forms), path
    assert not (tmp_path / "HALT").exists()
    for bad in ({}, {"_csrf": "nope"}):
        resp = post(web, "/halt", sid, bad)
        assert resp.status == 403 and not (tmp_path / "HALT").exists()
    resp = post(web, "/halt", sid, {"_csrf": token}, origin="https://evil.example")
    assert resp.status == 403 and not (tmp_path / "HALT").exists()
    resp = post(web, "/halt", sid, {"_csrf": token}, **{"sec-fetch-site": "cross-site"})
    assert resp.status == 403 and not (tmp_path / "HALT").exists()
    resp = post(web, "/halt", sid, {"_csrf": token}, origin=f"https://{HOST}")
    assert resp.status == 303 and (tmp_path / "HALT").exists()
    # another session's token is no good
    other = sid_of(sign_in(web, clock, steps=1))
    assert post(web, "/resume", other, {"_csrf": token}).status == 403
    assert post(web, "/resume", sid, {"_csrf": token}).status == 303


def test_the_script_sends_the_token_and_the_chat_log_has_it(tmp_path):
    from opentrader.surfaces.chat import WebChat

    chat = WebChat(lambda c: None, lambda t: "ticket")
    web, _, clock, _ = remote_app(tmp_path, chat=chat)
    sid = sid_of(sign_in(web, clock))
    script = req(web, "GET", "/app.js", sid).body
    assert 'body.set("_csrf", csrf)' in script
    log = json.loads(req(web, "GET", "/chat/log", sid).body)
    assert "html" in log
    fetch = {"x-opentrader": "fetch"}
    resp = post(web, "/chat/new", sid, {"_csrf": csrf_of(web, sid)}, **fetch)
    assert resp.status == 200 and resp.content_type == "application/json"


# -- real money and looser limits ---------------------------------------------------------------


def live_ticket(journal):
    LiveAccounts(journal).enable(REF, "N1")
    inbox = Inbox(journal)
    gate = OrderGate(LiveBroker(), Prices(), journal, queue=inbox.add)
    intent = OrderIntent(REF, Instrument("AAPL"), Side.BUY, D(2), rationale="test")
    return gate.propose(intent).ticket_id


def paper_ticket(journal):
    inbox = Inbox(journal)
    gate = OrderGate(PaperBroker(Prices()), Prices(), journal, queue=inbox.add)
    intent = OrderIntent("paper:main", Instrument("AAPL"), Side.BUY, D(2), rationale="test")
    return gate.propose(intent).ticket_id


def test_a_live_approval_needs_a_fresh_code_from_a_remote_browser(tmp_path):
    web, journal, clock, placed = remote_app(tmp_path)
    sid = sid_of(sign_in(web, clock))
    ticket = live_ticket(journal)
    page = req(web, "GET", "/inbox", sid).body
    assert 'name="real_money"' in page and 'name="code"' in page
    assert page.index('name="real_money"') < page.index('name="code"')
    token = csrf_of(web, sid)
    approve = {"_csrf": token, "ticket": ticket, "real_money": "1"}
    resp = post(web, "/inbox/approve", sid, approve)
    assert "Nothing placed: type the code" in where(resp) and placed == []
    # the code that signed in is used up
    resp = post(web, "/inbox/approve", sid, {**approve, "code": code(clock)})
    assert "used already" in where(resp) and placed == []
    assert "wrong" in where(post(web, "/inbox/approve", sid, {**approve, "code": "000000"}))
    resp = post(web, "/inbox/approve", sid, {**approve, "code": code(clock, 1)})
    assert placed == [(ticket, {"live_ok": True})]
    assert "ui_login_failed" in {e.kind for e in journal.events()}


def test_wrong_codes_at_approval_lock_the_address_out_too(tmp_path):
    web, journal, clock, placed = remote_app(tmp_path)
    sid = sid_of(sign_in(web, clock))
    ticket = live_ticket(journal)
    approve = {"_csrf": csrf_of(web, sid), "ticket": ticket, "real_money": "1"}
    for _ in range(5):
        post(web, "/inbox/approve", sid, {**approve, "code": "000000"})
    resp = post(web, "/inbox/approve", sid, {**approve, "code": code(clock, 1)})
    assert "too many wrong codes" in where(resp) and placed == []


def test_a_paper_approval_needs_only_the_session(tmp_path):
    web, journal, clock, placed = remote_app(tmp_path)
    sid = sid_of(sign_in(web, clock))
    ticket = paper_ticket(journal)
    page = req(web, "GET", "/inbox", sid).body
    assert 'name="code"' not in page
    post(web, "/inbox/approve", sid, {"_csrf": csrf_of(web, sid), "ticket": ticket})
    assert placed == [(ticket, {})]


def test_the_live_order_ticket_needs_a_code_and_keeps_its_review(tmp_path):
    from opentrader.surfaces.trading import UiTrader

    broker = LiveBroker()
    journal_holder = []

    def gate():
        return OrderGate(broker, Prices(), journal_holder[0], approver=lambda t: True)

    web, journal, clock, _ = remote_app(
        tmp_path,
        snapshot=lambda: cli._read_snapshot(Prices(), broker),
        trading=UiTrader(gate),
    )
    journal_holder.append(journal)
    LiveAccounts(journal).enable(REF, "N1")
    sid = sid_of(sign_in(web, clock))
    token = csrf_of(web, sid)
    form = {"_csrf": token, "kind": "order", "page": "AAPL", "side": "buy"}
    form |= {"order_type": "market", "quantity": "2"}
    location = where(post(web, "/trade/preview", sid, form))
    review = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["review"][0]
    page = req(web, "GET", location, sid).body
    assert "Approve: real money" in page and 'name="code"' in page
    confirm = {"_csrf": token, "review": review, "real_money": "1"}
    resp = post(web, "/trade/confirm", sid, {**confirm, "code": "000000"})
    assert where(resp).startswith(f"/symbol?s=AAPL&review={review}&msg=Nothing placed")
    assert not journal.events(kind="approval")
    resp = post(web, "/trade/confirm", sid, {**confirm, "code": code(clock, 1)})
    assert "Bought 2 AAPL" in where(resp)
    assert len(journal.events(kind="approval")) == 1


def test_closing_a_live_position_needs_a_code(tmp_path):
    closes = []

    def close(symbol, **kw):
        closes.append(kw)
        return "Not closed."

    web, _, clock, _ = remote_app(tmp_path, close=close)
    sid = sid_of(sign_in(web, clock))
    token = csrf_of(web, sid)
    resp = post(web, "/positions/close", sid, {"_csrf": token, "symbol": "AAPL", "real_money": "1"})
    assert "Nothing placed" in where(resp) and closes == []
    body = {"_csrf": token, "symbol": "AAPL", "real_money": "1", "code": code(clock, 1)}
    post(web, "/positions/close", sid, body)
    assert closes == [{"live_ok": True}]


def test_the_chat_needs_a_code_for_a_live_ticket_and_a_tool_call(tmp_path):
    import threading

    from opentrader.surfaces.chat import WebChat

    chat = WebChat(lambda c: None, lambda t: "ticket", wait=5)
    web, _, clock, _ = remote_app(tmp_path, chat=chat)
    sid = sid_of(sign_in(web, clock))
    token = csrf_of(web, sid)
    spec = type("Spec", (), {"name": "rh_place_order"})()
    call = type("Call", (), {"arguments": {"symbol": "AAPL"}})()
    result = []
    worker = threading.Thread(target=lambda: result.append(chat.ask_tool(spec, call)))
    worker.start()
    for _ in range(100):
        asks = [e for e in chat.state().entries if e.role == "ask"]
        if asks:
            break
        threading.Event().wait(0.02)
    ask = asks[0].ask_id
    log = json.loads(req(web, "GET", "/chat/log", sid).body)["html"]
    assert 'name="code"' in log and f'name="_csrf" value="{token}"' in log
    fetch = {"x-opentrader": "fetch"}
    resp = post(web, "/chat/answer", sid, {"_csrf": token, "ask": ask, "yes": "1"}, **fetch)
    assert "type the code" in json.loads(resp.body)["msg"] and worker.is_alive()
    body = {"_csrf": token, "ask": ask, "yes": "1", "code": code(clock, 1)}
    assert json.loads(post(web, "/chat/answer", sid, body, **fetch).body)["msg"] == "Approved."
    worker.join(5)
    assert result == [True]


def test_cancelling_a_live_order_and_resuming_need_a_code(tmp_path):
    from opentrader.core import Account, Order, OrderStatus, OrderType

    def order(oid, ref):
        intent = OrderIntent(
            ref, Instrument("AAPL"), Side.SELL, D(2), OrderType.STOP, stop_price=D(90)
        )
        return Order(oid, intent, OrderStatus.OPEN)

    account = Account(REF, "USD", D(1000), D(1000), D(1000))
    snap = Snapshot(account, open_orders=[order("live-1", REF), order("paper-1", "paper:main")])
    cancelled = []

    def cancel(oid):
        cancelled.append(oid)
        return f"Order {oid} is canceled."

    web, journal, clock, _ = remote_app(tmp_path, snapshot=lambda: snap, cancel=cancel)
    sid = sid_of(sign_in(web, clock))
    token = csrf_of(web, sid)
    page = req(web, "GET", "/", sid).body
    live_form = page[page.index('value="live-1"') :].split("</form>")[0]
    paper_form = page[page.index('value="paper-1"') :].split("</form>")[0]
    assert 'name="code"' in live_form and 'name="code"' not in paper_form
    resp = post(web, "/orders/cancel", sid, {"_csrf": token, "order": "live-1"})
    assert "Not cancelled: type the code" in where(resp) and cancelled == []
    # an order the snapshot doesn't list can't be told paper: the code is asked for
    post(web, "/orders/cancel", sid, {"_csrf": token, "order": "other-1"})
    assert cancelled == []
    post(web, "/orders/cancel", sid, {"_csrf": token, "order": "paper-1"})
    assert cancelled == ["paper-1"]
    post(web, "/orders/cancel", sid, {"_csrf": token, "order": "live-1", "code": code(clock, 1)})
    assert cancelled == ["paper-1", "live-1"]

    web.halt_path.touch()
    page = req(web, "GET", "/", sid).body
    resume = page[page.index('action="/resume"') :].split("</form>")[0]
    assert 'name="code"' in resume
    resp = post(web, "/resume", sid, {"_csrf": token})
    assert "Still halted: type the code" in where(resp) and web.halt_path.exists()
    assert not journal.events(kind="resumed")
    clock.t += remote.STEP
    post(web, "/resume", sid, {"_csrf": token, "code": code(clock, 1)})
    assert not web.halt_path.exists() and journal.events(kind="resumed")
    # halting needs no code: stopping is always allowed
    post(web, "/halt", sid, {"_csrf": token})
    assert web.halt_path.exists()


RISK = "max_order_notional = 5000\n"


def test_loosening_risk_limits_needs_a_code_but_tightening_does_not(tmp_path):
    from opentrader.governance import RiskLimits

    web, _, clock, _ = remote_app(tmp_path)
    web.risk_path = tmp_path / "risk.toml"
    web.risk_path.write_text(RISK)
    sid = sid_of(sign_in(web, clock))
    token = csrf_of(web, sid)
    post(web, "/settings/risk/save", sid, {"_csrf": token, "max_order_notional": "4000"})
    assert RiskLimits.load(web.risk_path).max_order_notional == 4000
    resp = post(web, "/settings/risk/save", sid, {"_csrf": token, "max_order_notional": "9000"})
    review = where(resp).split("review=")[1]
    page = req(web, "GET", where(resp), sid).body
    assert "This loosens 1 limit." in page and 'name="code"' in page
    confirm = {"_csrf": token, "review": review, "confirm": "1"}
    resp = post(web, "/settings/risk/confirm", sid, confirm)
    assert where(resp).startswith(f"/settings/risk?review={review}&msg=Nothing saved")
    assert RiskLimits.load(web.risk_path).max_order_notional == 4000
    resp = post(web, "/settings/risk/confirm", sid, {**confirm, "code": code(clock, 1)})
    assert "Saved to" in where(resp)
    assert RiskLimits.load(web.risk_path).max_order_notional == 9000


def test_on_this_machine_nothing_changes(tmp_path):
    """Loopback: the key link, no code boxes, no CSRF fields; a ticked box is enough."""
    journal = Journal(check_same_thread=False)
    calls = []
    web = WebApp(
        journal,
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by, **kw: calls.append(kw) or "Not placed.",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
    )
    ticket = live_ticket(journal)
    headers = {"host": "127.0.0.1:8700", "cookie": "opentrader_ui_8700=k3y"}
    page = web.handle("GET", "/inbox", headers).body
    assert 'name="real_money"' in page and 'name="code"' not in page and "_csrf" not in page
    assert '<meta name="csrf"' not in page
    web.handle("POST", "/inbox/approve", headers, f"ticket={ticket}&real_money=1".encode())
    assert calls == [{"live_ok": True}]
    resp = web.handle("GET", "/", headers)
    assert "Strict-Transport-Security" not in dict(resp.headers)
    login = web.handle("GET", "/login?key=k3y", {"host": "127.0.0.1:8700"})
    cookie = dict(login.headers)["Set-Cookie"]
    assert cookie == "opentrader_ui_8700=k3y; HttpOnly; SameSite=Strict; Path=/"


# -- TLS ------------------------------------------------------------------------------------


def self_signed(tmp_path, days=30):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    start = datetime.now(UTC) - timedelta(days=1)
    import ipaddress

    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + timedelta(days=days + 1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    return str(cert_path), str(key_path)


def test_the_ui_serves_tls_itself(tmp_path):
    cert, key = self_signed(tmp_path)
    made, _ = server_plan("127.0.0.1", 0, tls_cert=cert, tls_key=key, login_ready=lambda: None)
    assert made.remote and made.allowed_hosts == ("127.0.0.1:0",)
    web, _, clock, _ = remote_app(tmp_path, made)
    server = WebServer(web, port=0, host="127.0.0.1", tls=tls_context(cert, key))
    port = server.port
    web.remote.plan = dataclasses.replace(made, port=port, allowed_hosts=(f"127.0.0.1:{port}",))
    server.start()
    try:
        assert server.login_url == f"https://127.0.0.1:{port}/login"
        trust = ssl.create_default_context(cafile=cert)
        with urllib.request.urlopen(server.login_url, context=trust, timeout=5) as resp:
            assert resp.status == 200 and "Sign in" in resp.read().decode()
            assert resp.headers["Strict-Transport-Security"].startswith("max-age=")
            assert "default-src 'none'" in resp.headers["Content-Security-Policy"]
            assert resp.headers["Server"] == "opentrader"
        # plain HTTP to the same port gets no page
        with pytest.raises((urllib.error.URLError, ConnectionError, OSError)):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/login", timeout=5).read()
        # and the server still answers after it
        with urllib.request.urlopen(server.login_url, context=trust, timeout=5) as resp:
            assert resp.status == 200
    finally:
        server.stop()


def test_slow_or_silent_connections_are_capped_and_timed_out(tmp_path, monkeypatch):
    import socket
    import time

    from opentrader.surfaces.web import server as webmod

    monkeypatch.setattr(webmod, "MAX_CONNECTIONS", 2)
    monkeypatch.setattr(webmod, "HANDSHAKE_SECONDS", 0.5)
    monkeypatch.setattr(webmod, "REQUEST_SECONDS", 0.5)
    cert, key = self_signed(tmp_path)
    made, _ = server_plan("127.0.0.1", 0, tls_cert=cert, tls_key=key, login_ready=lambda: None)
    web, _, clock, _ = remote_app(tmp_path, made)
    server = WebServer(web, port=0, host="127.0.0.1", tls=tls_context(cert, key))
    port = server.port
    web.remote.plan = dataclasses.replace(made, port=port, allowed_hosts=(f"127.0.0.1:{port}",))
    server.start()

    def hung_up(sock, within):
        sock.settimeout(within)
        try:
            return sock.recv(1) == b""
        except TimeoutError:
            return False
        except (ConnectionError, ssl.SSLError):  # reset or broken pipe: the server closed it
            return True

    try:
        silent = [socket.create_connection(("127.0.0.1", port)) for _ in range(2)]
        time.sleep(0.1)  # both taken
        extra = socket.create_connection(("127.0.0.1", port))
        assert hung_up(extra, 0.3)  # no third thread: hung up on at once
        start = time.monotonic()
        assert all(hung_up(s, 3) for s in silent)  # a silent handshake ends
        assert time.monotonic() - start < 2
        trust = ssl.create_default_context(cafile=cert)
        trust.check_hostname = False
        slow = trust.wrap_socket(socket.create_connection(("127.0.0.1", port)))
        start = time.monotonic()
        line = b"GET /login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        closed = False
        for i in range(len(line)):  # a byte every 0.1 seconds: each read is quick
            try:
                slow.send(line[i : i + 1])
            except OSError:
                closed = True
                break
            if hung_up(slow, 0.1):
                closed = True
                break
        assert closed and time.monotonic() - start < 2
        with urllib.request.urlopen(server.login_url, context=trust, timeout=5) as resp:
            assert resp.status == 200  # and the places are free again
    finally:
        server.stop()


def test_a_listening_address_other_than_loopback_binds_there(tmp_path):
    cert, key = self_signed(tmp_path)
    web, _, _, _ = remote_app(tmp_path)
    server = WebServer(web, port=0, host="0.0.0.0", tls=tls_context(cert, key))
    try:
        assert server.httpd.server_address[0] == "0.0.0.0"
    finally:
        server.httpd.server_close()


# -- the CLI: login setup, show, reset ------------------------------------------------------


def answers(monkeypatch, *values):
    it = iter(values)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(it))


def fixed_secret(monkeypatch):
    monkeypatch.setattr(remote, "new_totp_secret", lambda: SECRET)
    monkeypatch.setattr("shutil.which", lambda name: None)


def test_login_setup_checks_a_code_then_saves(monkeypatch, capsys, isolated_home, memory_keychain):
    fixed_secret(monkeypatch)
    now = totp(secret_bytes(SECRET), cli.clock.time())
    answers(monkeypatch, "sam", PASSWORD, PASSWORD, "000000", now)
    assert cli.main(["ui", "login", "setup"]) == 0
    out = capsys.readouterr().out
    assert "otpauth://totp/opentrader%3Asam?secret=" + SECRET in out
    assert "key: JBSW Y3DP" in out and "doesn't match" in out
    assert memory_keychain.get_password("opentrader", TOTP_KEY) == SECRET
    path = isolated_home / LOGIN_FILE
    assert owner_only(path)
    text = path.read_text()
    assert PASSWORD not in text and SECRET not in text and '"kdf": "scrypt"' in text
    login = remote.load_login(path)
    assert login.username == "sam" and login.last_step >= int(cli.clock.time() // 30) - 1
    assert remote.check_password(login.password, PASSWORD)
    # a second setup wants a reset first
    assert cli.main(["ui", "login", "setup"]) == 1
    assert "login reset" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("typed", "why"),
    [
        (("bad name!",), "a username is"),
        (("sam", "short"), "12 characters"),
        (("sam", PASSWORD, PASSWORD + "x"), "differ"),
        (("sam", PASSWORD, PASSWORD, "1", "2", "3"), "no code matched"),
    ],
)
def test_login_setup_saves_nothing_on_a_mistake(
    monkeypatch, capsys, isolated_home, memory_keychain, typed, why
):
    fixed_secret(monkeypatch)
    answers(monkeypatch, *typed)
    assert cli.main(["ui", "login", "setup"]) != 0
    assert why in capsys.readouterr().err
    assert not (isolated_home / LOGIN_FILE).exists() and not memory_keychain.saved


def test_login_setup_needs_a_secret_store(monkeypatch, capsys, isolated_home):
    monkeypatch.delenv("OPENTRADER_SECRETS_KEY", raising=False)
    monkeypatch.setenv("OPENTRADER_SECRETS", "file")
    assert cli.main(["ui", "login", "setup"]) == 1
    err = capsys.readouterr().err
    assert "OPENTRADER_SECRETS_KEY" in err and "two-factor secret" in err


def test_login_show_never_prints_a_secret(monkeypatch, capsys, isolated_home, memory_keychain):
    assert cli.main(["ui", "login", "show"]) == 0
    assert "No UI login" in capsys.readouterr().out
    memory_keychain.set_password("opentrader", TOTP_KEY, SECRET)
    login = remote.new_login("sam", PASSWORD, 0, "the OS keychain")
    remote.save_login(isolated_home / LOGIN_FILE, login)
    assert cli.main(["ui", "login", "show"]) == 0
    out = capsys.readouterr().out
    assert (
        "UI login: sam" in out
        and ("(0600)" in out or not MODES_APPLY)
        and "the OS keychain (found)" in out
    )
    assert "signed in now: 0 sessions" in out
    for secret in (SECRET, PASSWORD, login.password["hash"], login.password["salt"]):
        assert secret not in out


def test_login_reset_deletes_it_and_every_session(
    monkeypatch, capsys, isolated_home, memory_keychain
):
    memory_keychain.set_password("opentrader", TOTP_KEY, SECRET)
    remote.save_login(isolated_home / LOGIN_FILE, remote.new_login("sam", PASSWORD, 0, "x"))
    remote.write_private(isolated_home / SESSIONS_FILE, {"sessions": {}})
    answers(monkeypatch, "n")
    assert cli.main(["ui", "login", "reset"]) == 1
    assert (isolated_home / LOGIN_FILE).exists()
    answers(monkeypatch, "y")
    assert cli.main(["ui", "login", "reset"]) == 0
    assert not (isolated_home / LOGIN_FILE).exists()
    assert not (isolated_home / SESSIONS_FILE).exists()
    assert memory_keychain.get_password("opentrader", TOTP_KEY) is None


@pytest.mark.skipif(not MODES_APPLY, reason="checks POSIX file modes; Windows has none")
def test_a_login_file_others_can_read_is_refused(isolated_home):
    path = isolated_home / LOGIN_FILE
    remote.save_login(path, remote.new_login("sam", PASSWORD, 0, "x"))
    path.chmod(0o644)
    with pytest.raises(remote.LoginError, match="chmod 600"):
        remote.load_login(path)
    assert "could be read by others" in remote.login_problem(isolated_home)


# -- the doctor --------------------------------------------------------------------------------


def doctor_lines(tmp_path, server):
    check = cli.Checkup(echo=None)
    cli.doctor(
        None,
        "csv",
        str(tmp_path),
        "paper",
        None,
        None,
        skip_model=True,
        check=check,
        server=server,
    )
    return check.lines


def test_doctor_checks_the_server_setup(monkeypatch, tmp_path, isolated_home, memory_keychain):
    server = cli.UiServer("0.0.0.0", 8700, behind_proxy=True, public_url="http://t.x")
    lines = doctor_lines(tmp_path, server)
    fails = [text for level, text in lines if level == "fail"]
    assert any("ui login: no login is set up" in t for t in fails)
    assert any("public URL http://t.x isn't https://" in t for t in fails)
    memory_keychain.set_password("opentrader", TOTP_KEY, SECRET)
    remote.save_login(isolated_home / LOGIN_FILE, remote.new_login("sam", PASSWORD, 0, "x"))
    server = cli.UiServer("0.0.0.0", 8700, behind_proxy=True, public_url="https://t.x")
    lines = doctor_lines(tmp_path, server)
    oks = [text for level, text in lines if level == "ok"]
    assert any(t.startswith("ui login for sam") for t in oks)
    assert any(t.startswith("ui-login.json is ") for t in oks) and "public URL https://t.x" in oks
    assert not [t for level, t in lines if level == "fail" and "ui" in t]
    if not MODES_APPLY:
        return  # the rest checks a POSIX file mode; Windows has none
    (isolated_home / LOGIN_FILE).chmod(0o640)
    fails = [t for level, t in doctor_lines(tmp_path, server) if level == "fail"]
    assert any("ui-login.json is 0640; run `chmod 600" in t for t in fails)


def test_doctor_checks_the_tls_certificate(tmp_path, isolated_home, memory_keychain):
    memory_keychain.set_password("opentrader", TOTP_KEY, SECRET)
    remote.save_login(isolated_home / LOGIN_FILE, remote.new_login("sam", PASSWORD, 0, "x"))
    cert, key = self_signed(tmp_path, days=90)
    server = cli.UiServer("0.0.0.0", 8700, cert, key, allowed_hosts=("t.x:8700",))
    lines = doctor_lines(tmp_path, server)
    assert any(level == "ok" and t.startswith("tls certificate") for level, t in lines)
    soon = tmp_path / "soon"
    soon.mkdir()
    cert, key = self_signed(soon, days=5)
    server = dataclasses.replace(server, tls_cert=cert, tls_key=key)
    fails = [t for level, t in doctor_lines(tmp_path, server) if level == "fail"]
    assert any("expires in" in t and "renew it" in t for t in fails)
    server = dataclasses.replace(server, tls_cert=str(tmp_path / "missing.pem"))
    fails = [t for level, t in doctor_lines(tmp_path, server) if level == "fail"]
    assert any("can't be read" in t for t in fails)


def test_doctor_on_this_machine_skips_the_server_checks(tmp_path, memory_keychain):
    lines = doctor_lines(tmp_path, cli.UiServer())
    assert not any("ui login" in t or "tls" in t for _, t in lines)
    assert ("ok", "OS keychain available for saved keys") in lines


# -- behind the hosted gateway (InstanceAuth) ---------------------------------------------------

INSTANCE_SECRET = "s" * 40
CSRF = "c" * 24


def instance_app(tmp_path, **web_kw):
    folder = tmp_path / "home"
    keychain = MemoryKeychain()
    keychain.set_password("opentrader", TOTP_KEY, SECRET)
    remote.save_login(folder / LOGIN_FILE, remote.new_login("sam", PASSWORD, 0, "the file"))
    clock = Clock()
    made, problems = server_plan(
        "127.0.0.1", 0, behind_proxy=True, public_url="https://trade.example"
    )
    assert made is not None, problems
    auth = remote.InstanceAuth(
        made, folder, secret=INSTANCE_SECRET, store=lambda: keychain, clock=clock
    )
    web, journal, _, placed = remote_app(tmp_path / "unused", made, **web_kw)
    web.remote = auth
    auth.record = journal.record
    return web, journal, clock, placed


def through_gateway(web, method, path, body="", secret=INSTANCE_SECRET, **headers):
    h = {
        "host": "trade.example",
        remote.INSTANCE_HEADER: secret,
        remote.CLIENT_HEADER: "203.0.113.7",
        remote.CSRF_HEADER: CSRF,
        **headers,
    }
    return web.handle(method, path, {k: v for k, v in h.items() if v is not None}, body.encode())


def test_an_instance_answers_only_requests_with_its_gateway_secret(tmp_path):
    web, _, _, _ = instance_app(tmp_path)
    ok = through_gateway(web, "GET", "/settings")
    assert ok.status == 200 and f'<meta name="csrf" content="{CSRF}">' in ok.body
    assert "Signed in as sam" in ok.body
    for secret in (None, "", "s" * 39, "t" * 40, INSTANCE_SECRET + "x"):
        resp = through_gateway(web, "GET", "/settings", secret=secret)
        assert resp.status == 403 and "only through its gateway" in resp.body
    # its address and CSRF token come from the gateway's headers only
    assert through_gateway(web, "GET", "/", **{remote.CLIENT_HEADER: None}).status == 403
    assert through_gateway(web, "GET", "/", **{remote.CLIENT_HEADER: "evil"}).status == 403
    assert through_gateway(web, "GET", "/", **{remote.CSRF_HEADER: None}).status == 303
    # only its names: the Host header is checked as in remote mode
    assert through_gateway(web, "GET", "/", host="other.example").status == 403
    # no sign-in of its own, and no session from a cookie
    body = urllib.parse.urlencode({"username": "sam", "password": PASSWORD, "code": "1"})
    assert "Set-Cookie" not in dict(through_gateway(web, "POST", "/login", body).headers)
    assert web.remote.session("anything") is None


def test_an_instance_checks_csrf_and_wants_a_fresh_code_for_real_money(tmp_path):
    web, journal, clock, placed = instance_app(tmp_path)
    ticket = live_ticket(journal)
    approve = {"ticket": ticket, "real_money": "1"}

    def post_form(fields):
        return through_gateway(web, "POST", "/inbox/approve", urllib.parse.urlencode(fields))

    assert post_form({**approve, "_csrf": "wrong" * 5}).status == 403
    assert "type the code" in where(post_form({**approve, "_csrf": CSRF})) and placed == []
    post_form({**approve, "_csrf": CSRF, "code": code(clock)})
    assert placed == [(ticket, {"live_ok": True})]
    # a code is good once, here too
    again = live_ticket(journal)
    resp = post_form({"ticket": again, "real_money": "1", "_csrf": CSRF, "code": code(clock)})
    assert "used already" in where(resp)


def test_the_ui_serves_on_a_unix_socket_only_its_owner_can_open(tmp_path):
    import http.client
    import os
    import socket
    import stat
    import tempfile

    web, _, _, _ = instance_app(tmp_path)
    path = os.path.join(tempfile.mkdtemp(prefix="ot"), "ui.sock")  # a socket's path is short
    if not hasattr(socket, "AF_UNIX"):  # Windows: refused, saying where it works
        with pytest.raises(OSError, match="Linux or macOS"):
            WebServer(web, unix=path)
        return
    server = WebServer(web, unix=path)
    server.start()
    try:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and server.port == 0
        conn = http.client.HTTPConnection("localhost")
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.connect(path)
        conn.request("GET", "/", headers={"Host": "trade.example"})
        assert conn.getresponse().status == 403  # no secret
        conn.close()
    finally:
        server.stop()
    assert not os.path.exists(path)


def test_a_remote_browser_never_sees_an_errors_internals(tmp_path, monkeypatch, capsys):
    import http.client
    import os
    import socket
    import tempfile

    web, _, _, _ = instance_app(tmp_path)

    def broken(*args, **kwargs):
        raise RuntimeError("token=abc123 at /srv/customers/alice")

    monkeypatch.setattr(web, "handle", broken)
    unix = hasattr(socket, "AF_UNIX")  # Windows has no unix sockets: there, over TCP
    path = os.path.join(tempfile.mkdtemp(prefix="ot"), "ui.sock")
    server = WebServer(web, unix=path) if unix else WebServer(web, port=0)
    server.start()
    try:
        conn = http.client.HTTPConnection("localhost", server.port or None)
        if unix:
            conn.sock = socket.socket(socket.AF_UNIX)
            conn.sock.connect(path)
        conn.request("GET", "/", headers={"Host": "trade.example"})
        resp = conn.getresponse()
        body = resp.read().decode()
        conn.close()
    finally:
        server.stop()
    assert resp.status == 500 and "Something went wrong" in body
    assert "abc123" not in body and "RuntimeError" not in body
    assert "abc123" in capsys.readouterr().err  # the operator's log has it


def test_ui_with_a_gateway_socket_needs_the_gateway(tmp_path, capsys, monkeypatch):
    import os

    monkeypatch.delenv(remote.INSTANCE_SECRET_ENV, raising=False)
    sock = str(tmp_path / "ui.sock")
    argv = ["ui", "--gateway-socket", sock, "--public-url", "https://t.example", "--no-signals"]
    assert cli.main(argv) == 2
    assert remote.INSTANCE_SECRET_ENV in capsys.readouterr().err
    monkeypatch.setenv(remote.INSTANCE_SECRET_ENV, "x" * 40)
    assert cli.main(argv) == 2  # it wants a login in its home too
    assert "ui login setup" in capsys.readouterr().err
    assert remote.INSTANCE_SECRET_ENV not in os.environ  # read once, then gone


def test_a_name_without_a_login_is_turned_away_like_a_wrong_password():
    limiter = remote.Limiter()
    seen = []

    def record(kind, data):
        seen.append((kind, data))

    for _ in range(remote.FAILS_PER_IP):
        result = remote.refuse_sign_in(limiter, "pw", "203.0.113.9", 1000.0, record)
        assert result.sid is None and result.message == remote.WRONG_SIGN_IN
    assert seen[-1] == ("ui_login_failed", {"ip": "203.0.113.9", "at": "sign_in", "locked": True})
    assert "Too many tries" in remote.refuse_sign_in(limiter, "pw", "203.0.113.9", 1001.0).message
