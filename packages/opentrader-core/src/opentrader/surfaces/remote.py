"""The UI on your own server: one user, signed in with a password and a two-factor code.

`opentrader ui` on 127.0.0.1 keeps its key link. Any other address (or `--behind-proxy`, or
`--tls-cert`) is remote mode, and `server_plan` refuses to start it unless a login is set up
and the browser's connection is encrypted: the UI serves TLS itself (`--tls-cert`/`--tls-key`),
or sits behind a TLS proxy (`--behind-proxy --public-url https://...`) and takes requests only
from that proxy. Plain HTTP on a public interface is never served.

The login (`opentrader ui login setup`) is one username, a password kept as a scrypt hash in
$OPENTRADER_HOME/ui-login.json (0600), and a TOTP secret (RFC 6238: 30-second steps, six
digits, one step either side) kept in the secret store: the OS keychain, or on a server the
encrypted secrets file (see `connectors.secretfile`). So a copy of ui-login.json alone, such as
a backup, holds neither the second factor nor anything but a slow hash. Each code is good once:
the last step used is saved, and a code from that step or before is refused, at sign-in and at
every live approval alike.

Sessions are random ids, kept here only as their SHA-256 (ui-sessions.json, 0600, so a
restart keeps you signed in and a copy of the file signs nobody in), in a `__Host-` cookie
(Secure, HttpOnly, SameSite=Strict, for this port). One ends after 12 hours unused or 7 days
in all, at Sign out, or at Sign out everywhere; a new id is made at every sign-in. Each has its
own CSRF token, which every form that posts carries.

Five failed sign-ins (or wrong codes) from one address (for IPv6, one /64) in 15 minutes
lock that address out until the oldest is 15 minutes old; past ten failures from everywhere,
attempts from anyone are spaced out (1, 2, 4, 8, then 10 seconds). A try being checked
counts until it's done, so tries sent at once can't get past either limit. Sign-ins and
lockouts go in the journal as `ui_login` and `ui_login_failed`, with the address, never the
password or the code.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import stat
import struct
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from ..core.paths import open_no_follow, replace_file

LOGIN_FILE = "ui-login.json"
SESSIONS_FILE = "ui-sessions.json"
TOTP_KEY = "ui:totp"  # its name in the secret store, under the service "opentrader"
STEP = 30  # seconds a code lasts
DIGITS = 6
WINDOW = 1  # steps either side accepted, for a phone's clock a little off
IDLE = 12 * 3600  # seconds a session lasts unused
ABSOLUTE = 7 * 86400  # and in all
FAIL_WINDOW = 15 * 60
FAILS_PER_IP = 5
GLOBAL_FAILS = 10  # failures from everywhere, in FAIL_WINDOW, before every attempt is spaced
MAX_SPACING = 10.0
MIN_PASSWORD = 12
WIDEST_PROXIES = {4: 16, 6: 48}  # the widest --trusted-proxy network, by IP version
USERNAME = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")
CODE = re.compile(r"^[0-9]{6}$")
# scrypt for the password: 2**15 rounds, 32 MiB, about a tenth of a second
SCRYPT = {"n": 2**15, "r": 8, "p": 1}
_HASHES = threading.BoundedSemaphore(2)  # at most two password checks at once: 32 MiB each


class LoginError(ValueError):
    """The login file can't be used (others can read it, or it isn't one)."""


# -- codes (RFC 4226 HOTP, RFC 6238 TOTP) -------------------------------------------------


def hotp(key: bytes, counter: int, digits: int = DIGITS, digest: str = "sha1") -> str:
    mac = hmac.new(key, struct.pack(">Q", counter), digest).digest()
    offset = mac[-1] & 0x0F
    number = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**digits).zfill(digits)


def totp(key: bytes, at: float, digits: int = DIGITS, digest: str = "sha1") -> str:
    return hotp(key, int(at // STEP), digits, digest)


def new_totp_secret() -> str:
    """160 random bits, in the base32 an authenticator app takes (no padding)."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def secret_bytes(secret: str) -> bytes:
    text = re.sub(r"[\s-]", "", secret).upper()
    return base64.b32decode(text + "=" * (-len(text) % 8))


def otpauth_uri(secret: str, username: str, issuer: str = "opentrader") -> str:
    label = quote(f"{issuer}:{username}")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}"
        f"&algorithm=SHA1&digits={DIGITS}&period={STEP}"
    )


def match_step(key: bytes, code: str, at: float, last_step: int) -> tuple[int | None, bool]:
    """The step `code` is for, within WINDOW of `at` and after `last_step`; else None, and
    whether it was a code already used (from `last_step` or before)."""
    if not CODE.match(code):
        return None, False
    now = int(at // STEP)
    reused = False
    for step in range(now - WINDOW, now + WINDOW + 1):
        if hmac.compare_digest(hotp(key, step), code):
            if step > last_step:
                return step, False
            reused = True
    return None, reused


# -- the password ---------------------------------------------------------------------------


def hash_password(password: str) -> dict[str, Any]:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT)
    return {
        "kdf": "scrypt",
        **SCRYPT,
        "salt": base64.b64encode(salt).decode(),
        "hash": base64.b64encode(digest).decode(),
    }


def check_password(record: Mapping[str, Any], password: str) -> bool:
    try:
        salt = base64.b64decode(record["salt"])
        want = base64.b64decode(record["hash"])
        params = {k: int(record[k]) for k in ("n", "r", "p")}
    except (KeyError, TypeError, ValueError):
        return False
    if record.get("kdf") != "scrypt" or not 2**14 <= params["n"] <= 2**20:
        return False
    return hmac.compare_digest(_scrypt(password, salt, params), want)


def _scrypt(password: str, salt: bytes, params: Mapping[str, int]) -> bytes:
    with _HASHES:
        return hashlib.scrypt(password.encode(), salt=salt, maxmem=256 * 2**20, dklen=32, **params)


# A hash to check a wrong username's password against, so a wrong name takes as long as a
# wrong password and the answer doesn't tell them apart.
_DUMMY: dict[str, Any] = {}


def _dummy() -> dict[str, Any]:
    if not _DUMMY:
        _DUMMY.update(hash_password(secrets.token_urlsafe(16)))
    return _DUMMY


def dummy_check(password: str) -> bool:
    """Check `password` against a throwaway hash (always False): for a name with no login,
    so it takes as long to turn away as a wrong password."""
    return check_password(_dummy(), password)


def password_problem(username: str, password: str) -> str | None:
    """Why a new password can't be used (None: it can)."""
    if len(password) < MIN_PASSWORD:
        return f"the password needs {MIN_PASSWORD} characters or more"
    if password.strip().lower() == username.lower():
        return "the password can't be the username"
    return None


# -- the login file ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Login:
    username: str
    password: dict[str, Any]
    generation: str  # new at every setup: sessions from an older login are void
    created: str
    last_step: int = 0  # the newest code step used; it and older steps are refused
    kept_in: str = "the OS keychain"  # where the TOTP secret is, in words

    def to_json(self) -> dict[str, Any]:
        return {
            "opentrader_ui_login": 1,
            "username": self.username,
            "password": self.password,
            "totp": {
                "algorithm": "SHA1",
                "digits": DIGITS,
                "period": STEP,
                "kept_in": self.kept_in,
            },
            "last_step": self.last_step,
            "generation": self.generation,
            "created": self.created,
        }


def new_login(username: str, password: str, step: int, kept_in: str) -> Login:
    return Login(
        username,
        hash_password(password),
        secrets.token_hex(8),
        datetime.now(UTC).isoformat(timespec="seconds"),
        step,
        kept_in,
    )


def read_private(path: Path) -> Any | None:
    """A JSON file only its owner can read and write; None when there's none. Raises
    LoginError for one others could read, a link, or one that isn't JSON."""
    try:
        fd = open_no_follow(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise LoginError(f"{path} can't be opened (a link?): {exc.strerror}") from None
    with os.fdopen(fd, encoding="utf-8") as fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise LoginError(f"{path} isn't a file")
        if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise LoginError(f"{path} could be read by others; run `chmod 600 {path}`")
        try:
            return json.load(fh)
        except ValueError:
            raise LoginError(f"{path} isn't JSON") from None


def write_private(path: Path, data: Any) -> None:
    """Write JSON to `path` in one step, readable by its owner only (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)  # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        replace_file(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def load_login(path: Path) -> Login | None:
    data = read_private(path)
    if data is None:
        return None
    try:
        if data.get("opentrader_ui_login") != 1:
            raise KeyError("opentrader_ui_login")
        return Login(
            str(data["username"]),
            dict(data["password"]),
            str(data["generation"]),
            str(data["created"]),
            int(data.get("last_step", 0)),
            str(data.get("totp", {}).get("kept_in", "the OS keychain")),
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        raise LoginError(f"{path} isn't an opentrader UI login") from None


def save_login(path: Path, login: Login) -> None:
    write_private(path, login.to_json())


def file_mode(path: Path) -> str | None:
    """A file's permissions, such as 0600; None when it doesn't exist."""
    try:
        return f"{stat.S_IMODE(path.stat().st_mode):04o}"
    except FileNotFoundError:
        return None


# -- sessions ---------------------------------------------------------------------------------


@dataclass
class Session:
    csrf: str
    created: float
    seen: float
    ip: str
    generation: str
    saved_seen: float = 0.0  # when `seen` was last written to the file


def _digest(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


class Sessions:
    """Signed-in browsers, by the SHA-256 of their session id. `path` keeps them across a
    restart (None: in memory only)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._by_digest: dict[str, Session] = {}
        if path is not None:
            try:
                data = read_private(path) or {}
                for d, s in dict(data.get("sessions", {})).items():
                    seen = float(s["seen"])
                    self._by_digest[str(d)] = Session(
                        str(s["csrf"]),
                        float(s["created"]),
                        seen,
                        str(s["ip"]),
                        str(s["generation"]),
                        seen,
                    )
            except (LoginError, AttributeError, KeyError, TypeError, ValueError):
                self._by_digest = {}  # unreadable: everyone signs in again

    def new(self, ip: str, generation: str, now: float) -> tuple[str, Session]:
        sid = secrets.token_urlsafe(32)
        session = Session(secrets.token_urlsafe(24), now, now, ip, generation, now)
        with self._lock:
            self._prune(now)
            self._by_digest[_digest(sid)] = session
            self._save()
        return sid, session

    def get(self, sid: str, generation: str, now: float) -> Session | None:
        if not sid:
            return None
        with self._lock:
            d = _digest(sid)
            s = self._by_digest.get(d)
            if s is None:
                return None
            if s.generation != generation or now - s.seen > IDLE or now - s.created > ABSOLUTE:
                del self._by_digest[d]
                self._save()
                return None
            s.seen = now
            if now - s.saved_seen > 60:  # idle time survives a restart, give or take a minute
                s.saved_seen = now
                self._save()
            return s

    def drop(self, sid: str) -> None:
        with self._lock:
            if self._by_digest.pop(_digest(sid), None) is not None:
                self._save()

    def drop_all(self) -> int:
        with self._lock:
            n = len(self._by_digest)
            self._by_digest.clear()
            self._save()
            return n

    def count(self, generation: str, now: float) -> int:
        with self._lock:
            self._prune(now)
            return sum(1 for s in self._by_digest.values() if s.generation == generation)

    def _prune(self, now: float) -> None:
        old = [
            d
            for d, s in self._by_digest.items()
            if now - s.seen > IDLE or now - s.created > ABSOLUTE
        ]
        for d in old:
            del self._by_digest[d]

    def _save(self) -> None:
        if self.path is None:
            return
        data = {
            "sessions": {
                d: {
                    "csrf": s.csrf,
                    "created": s.created,
                    "seen": s.seen,
                    "ip": s.ip,
                    "generation": s.generation,
                }
                for d, s in self._by_digest.items()
            }
        }
        try:
            write_private(self.path, data)
        except OSError:
            pass  # kept in memory; a restart signs these out


def count_sessions(path: Path, generation: str, now: float) -> int:
    """Live sessions in a sessions file, for `opentrader ui login show`."""
    return Sessions(path).count(generation, now)


# -- failed sign-ins ------------------------------------------------------------------------


class Limiter:
    """Failed sign-ins (and wrong codes), by address and in all (see the module's notes).
    An attempt holds its place from `begin` until `ended`, so attempts made at once count
    before any is checked and can't get past the limits together."""

    MAX_ADDRESSES = 10_000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_ip: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()
        self._pending: dict[str, int] = {}  # attempts begun and not yet ended, by address
        self._last_try = 0.0

    def begin(self, ip: str, now: float) -> float:
        """Seconds until `ip` may try again: 0 when it may now, and then this attempt holds
        its place until `ended`."""
        ip = address_key(ip)
        with self._lock:
            self._prune(now)
            held = self._pending.get(ip, 0)
            mine = self._by_ip.get(ip, ())
            if len(mine) + held >= FAILS_PER_IP:  # a try being checked counts as failing
                return max(mine[0] + FAIL_WINDOW - now, 1.0) if mine else 1.0
            over = len(self._all) + sum(self._pending.values()) - GLOBAL_FAILS
            if over >= 0:
                wait = self._last_try + min(2.0**over, MAX_SPACING) - now
                if wait > 0:
                    return wait
            self._pending[ip] = held + 1
            self._last_try = now
            return 0.0

    def failed(self, ip: str, now: float) -> bool:
        """Count a failure; True when it locks `ip` out."""
        ip = address_key(ip)
        with self._lock:
            self._prune(now)
            if ip not in self._by_ip and len(self._by_ip) >= self.MAX_ADDRESSES:
                self._by_ip.pop(next(iter(self._by_ip)))
            mine = self._by_ip.setdefault(ip, deque())
            mine.append(now)
            self._all.append(now)
            return len(mine) == FAILS_PER_IP

    def ended(self, ip: str, succeeded: bool = False) -> None:
        """A begun attempt is over (a failure counted first); a success clears the
        address's failures."""
        ip = address_key(ip)
        with self._lock:
            held = self._pending.pop(ip, 0) - 1
            if held > 0:
                self._pending[ip] = held
            if succeeded:
                self._by_ip.pop(ip, None)

    def _prune(self, now: float) -> None:
        while self._all and now - self._all[0] > FAIL_WINDOW:
            self._all.popleft()
        for ip in [ip for ip, q in self._by_ip.items() if not q or now - q[-1] > FAIL_WINDOW]:
            del self._by_ip[ip]
        for q in self._by_ip.values():
            while q and now - q[0] > FAIL_WINDOW:
                q.popleft()


def address_key(ip: str) -> str:
    """What the limits count by: an IPv4 address (an IPv4-mapped IPv6 one as IPv4), or an
    IPv6 address's /64, since one home or server is given a whole /64 to pick from."""
    try:
        address = ipaddress.ip_address(ip.strip("[]"))
    except ValueError:
        return ip
    if address.version == 6 and address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


# -- the server's settings ------------------------------------------------------------------


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _host_port(netloc: str, default: int | None) -> tuple[str, int | None]:
    """("example.com", 8700) from "example.com:8700"; the port is `default` when there's
    none, and -1 when it isn't a port."""
    netloc = netloc.lower()
    if netloc.startswith("["):  # [::1]:8700
        end = netloc.find("]")
        host, rest = netloc[: end + 1], netloc[end + 1 :]
        if end < 0 or (rest and not rest.startswith(":")):
            return netloc, -1
        port = rest[1:]
    elif netloc.count(":") == 1:
        host, port = netloc.split(":")
    elif ":" in netloc:  # an IPv6 address needs its brackets
        return netloc, -1
    else:
        host, port = netloc, ""
    if port and not port.isdigit():
        return host, -1
    return host, int(port) if port else default


@dataclass(frozen=True)
class ServerPlan:
    """How `opentrader ui` listens and who it answers to. `remote` False: today's loopback
    key link, and nothing else here applies."""

    host: str = "127.0.0.1"
    port: int = 8700
    remote: bool = False
    tls_cert: str | None = None
    tls_key: str | None = None
    behind_proxy: bool = False
    public_url: str | None = None
    allowed_hosts: tuple[str, ...] = ()  # host or host:port, lower case
    trusted_proxies: tuple[str, ...] = ("127.0.0.1",)

    @property
    def https(self) -> bool:
        return self.tls_cert is not None or self.behind_proxy

    def url(self, port: int | None = None) -> str:
        """Where the browser opens it."""
        if self.public_url:
            return self.public_url.rstrip("/")
        host = self.host
        if host in ("0.0.0.0", "::", ""):
            host = self.allowed_hosts[0].split(":")[0] if self.allowed_hosts else host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        scheme = "https" if self.tls_cert else "http"
        return f"{scheme}://{host}:{port or self.port}"


def server_plan(
    host: str,
    port: int,
    *,
    tls_cert: str | None = None,
    tls_key: str | None = None,
    behind_proxy: bool = False,
    public_url: str | None = None,
    allowed_hosts: Sequence[str] = (),
    trusted_proxies: Sequence[str] = (),
    login_ready: Callable[[], str | None] = lambda: None,
) -> tuple[ServerPlan | None, list[str]]:
    """The plan, or None and every reason it may not start. `login_ready` says why there
    is no usable login (None: there is one); it is asked only in remote mode."""
    host = (host or "127.0.0.1").strip()
    remote = not is_loopback(host) or bool(tls_cert or tls_key or behind_proxy or public_url)
    if not remote:
        return ServerPlan(host, port), []
    problems: list[str] = []
    why = login_ready()
    if why:
        problems.append(f"{why}. Set one up first: `opentrader ui login setup`")
    if bool(tls_cert) != bool(tls_key):
        problems.append("--tls-cert and --tls-key go together")
    if tls_cert and behind_proxy:
        problems.append("use --tls-cert/--tls-key or --behind-proxy, not both")
    hosts: list[str] = []
    if public_url:
        url = urlsplit(public_url)
        if url.scheme != "https" or not url.hostname:
            problems.append(f"--public-url must be an https:// address, not {public_url!r}")
        elif url.path not in ("", "/") or url.query or url.username:
            problems.append("--public-url is the site's root, such as https://trade.example.com")
        else:
            name, url_port = _host_port(url.netloc, 443)
            hosts += [name] if url_port == 443 else []
            hosts.append(f"{name}:{url_port}")
    if behind_proxy and not public_url:
        problems.append("--behind-proxy needs --public-url https://... (the proxy's address)")
    if not tls_cert and not behind_proxy:
        problems.append(
            f"{host} is not this machine only, and plain HTTP there is never served: give "
            "--tls-cert and --tls-key, or put a TLS proxy in front with --behind-proxy "
            "--public-url https://..."
        )
    if host not in ("0.0.0.0", "::"):
        name = f"[{host}]" if ":" in host else host
        hosts.append(f"{name.lower()}:{port}")
    for h in allowed_hosts:
        h = h.strip().lower()
        if not h or "/" in h or _host_port(h, None)[1] == -1:
            problems.append(f"--allowed-host takes a name or name:port, not {h!r}")
        else:
            hosts.append(h)
    if not hosts and not problems:
        problems.append(
            f"listening on {host}, the UI wouldn't know its own name: give --public-url or "
            "--allowed-host (such as trade.example.com:8700)"
        )
    proxies: list[str] = []
    for p in trusted_proxies or ("127.0.0.1",):
        try:
            net = ipaddress.ip_network(p.strip(), strict=False)
        except ValueError:
            problems.append(f"--trusted-proxy takes an address or a network, not {p!r}")
            continue
        if net.prefixlen < WIDEST_PROXIES[net.version]:
            # anyone in it could claim any address and https: as good as no proxy at all
            problems.append(
                f"--trusted-proxy {net} is too wide: give the proxy's own address, or a "
                f"network of /{WIDEST_PROXIES[net.version]} or narrower"
            )
        proxies.append(str(net))
    if problems:
        return None, problems
    plan = ServerPlan(
        host,
        port,
        True,
        tls_cert,
        tls_key,
        behind_proxy,
        public_url.rstrip("/") if public_url else None,
        tuple(dict.fromkeys(hosts)),
        tuple(proxies),
    )
    return plan, []


# -- what the web app asks ----------------------------------------------------------------


@dataclass(frozen=True)
class Signin:
    """What a sign-in attempt came to: a session id, or None and what to say."""

    sid: str | None
    message: str
    session: Session | None = None


TOO_MANY = "Too many tries. Wait {} and try again."


def too_many(wait: float) -> str:
    """What to say to an address that must wait `wait` seconds to try again."""
    return TOO_MANY.format(_minutes(wait))


WRONG_SIGN_IN = (
    "Wrong username, password or code. Each code works once: if you just used it, wait for "
    "the next one."
)


def refuse_sign_in(
    limiter: Limiter,
    password: str,
    ip: str,
    now: float,
    record: Callable[[str, dict[str, Any]], Any] | None = None,
) -> Signin:
    """A sign-in for a name that has no login (the hosted gateway's unknown or disabled
    customers): turned away as a wrong password is, in about the same time, and counted
    against the address."""
    wait = limiter.begin(ip, now)
    if wait:
        return Signin(None, too_many(wait))
    try:
        dummy_check(password)
        locked = limiter.failed(ip, now)
        if record is not None:
            try:
                record("ui_login_failed", {"ip": ip, "at": "sign_in", "locked": locked})
            except Exception:
                pass  # the journal is a record; a sign-in doesn't fail over it
        return Signin(None, WRONG_SIGN_IN)
    finally:
        limiter.ended(ip)


class Front:
    """Who a remote-mode request may come from and be for: the names in the plan, its
    origin, and (behind a proxy) the browser's address as the proxy reports it."""

    def __init__(self, plan: ServerPlan) -> None:
        self.plan = plan
        self._networks = [ipaddress.ip_network(p) for p in plan.trusted_proxies]

    def host_allowed(self, host: str) -> bool:
        host = host.strip().lower()
        return bool(host) and host in self.plan.allowed_hosts

    def origin_allowed(self, origin: str) -> bool:
        url = urlsplit(origin)
        if url.scheme != "https" and not (url.scheme == "http" and not self.plan.https):
            return False
        return self.host_allowed(url.netloc)

    def client(self, peer: str, headers: Mapping[str, str]) -> tuple[str | None, str]:
        """The browser's address, or None and why the request is refused. Behind a proxy
        only the proxy may connect, and only its X-Forwarded-For and -Proto are read."""
        if not self.plan.behind_proxy:
            return peer, ""
        if not self._trusted(peer):
            return None, "this UI answers only through its proxy"
        if headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() != "https":
            return None, f"open it at {self.plan.public_url}"
        hops = [h.strip() for h in headers.get("x-forwarded-for", "").split(",") if h.strip()]
        for hop in reversed(hops):  # the right-most address the proxies didn't add
            if not self._trusted(hop):
                return hop, ""
        return hops[0] if hops else peer, ""

    def _trusted(self, address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address.strip("[]"))
        except ValueError:
            return False
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return any(ip in net for net in self._networks)


class RemoteAuth(Front):
    """The login, sessions and limits for remote mode. `store` returns the secret store
    (keyring's three calls) that holds the TOTP secret; `record` puts an event in the
    journal; `clock` is time.time, swapped in tests. `limiter` may be shared by several
    logins (the hosted gateway's), so failures count by address across all of them."""

    def __init__(
        self,
        plan: ServerPlan,
        folder: Path,
        *,
        store: Callable[[], Any],
        record: Callable[[str, dict[str, Any]], Any] | None = None,
        clock: Callable[[], float] = time.time,
        keep_sessions: bool = True,
        limiter: Limiter | None = None,
    ) -> None:
        super().__init__(plan)
        self.login_path = folder / LOGIN_FILE
        self.sessions = Sessions(folder / SESSIONS_FILE if keep_sessions else None)
        self.limiter = limiter or Limiter()
        self.store = store
        self.record = record
        self.clock = clock
        self._lock = threading.Lock()  # one code check at a time: a code is good once
        self._login: Login | None = None
        self._seen: tuple[float, int] | None = None  # the login file's mtime and size
        self._secret: tuple[str, bytes] | None = None  # (generation, key)

    # -- the login -----------------------------------------------------------------------
    def login(self) -> Login | None:
        """The login, read again when its file changes (`opentrader ui login reset`)."""
        try:
            info = self.login_path.stat()
        except FileNotFoundError:
            self._login, self._seen, self._secret = None, None, None
            return None
        mark = (info.st_mtime, info.st_size)
        if mark != self._seen:
            try:
                self._login = load_login(self.login_path)
            except LoginError:
                self._login = None
            self._seen = mark
        return self._login

    def _key(self, login: Login) -> bytes:
        if self._secret is None or self._secret[0] != login.generation:
            from ..connectors.credentials import KEYRING_SERVICE

            secret = self.store().get_password(KEYRING_SERVICE, TOTP_KEY)
            if not secret:
                raise LoginError(f"the two-factor secret isn't in {login.kept_in}")
            self._secret = (login.generation, secret_bytes(secret))
        return self._secret[1]

    def sign_in(self, username: str, password: str, code: str, ip: str) -> Signin:
        now = self.clock()
        wait = self.limiter.begin(ip, now)
        if wait:
            return Signin(None, too_many(wait))
        ok = False
        try:
            result = self._sign_in(username, password, code, ip, now)
            ok = result.sid is not None
            return result
        finally:
            self.limiter.ended(ip, succeeded=ok)

    def _sign_in(self, username: str, password: str, code: str, ip: str, now: float) -> Signin:
        login = self.login()
        if login is None:
            return Signin(None, "No login is set up. Run `opentrader ui login setup` there.")
        # the password is checked even for a wrong name, so the two take as long
        record = login.password if username == login.username else _dummy()
        good_password = check_password(record, password)
        good_name = hmac.compare_digest(username.encode(), login.username.encode())
        code = code.strip().replace(" ", "")
        ok = good_password and good_name and self._use_code(login, code, now) is None
        if not ok:
            self._failed(ip, now, "sign_in")
            return Signin(None, WRONG_SIGN_IN)
        sid, session = self.sessions.new(ip, login.generation, now)
        self._record("ui_login", {"user": login.username, "ip": ip})
        return Signin(sid, "", session)

    def check_code(self, code: str, ip: str, what: str) -> str | None:
        """A fresh code for a live approval or a looser setting: None when it's good, else
        what to tell the user. Wrong codes count against the address like sign-ins."""
        now = self.clock()
        wait = self.limiter.begin(ip, now)
        if wait:
            return f"Too many wrong codes. Wait {_minutes(wait)} and try again."
        try:
            login = self.login()
            if login is None:
                return "No login is set up any more."
            code = code.strip().replace(" ", "")
            if not code:
                return "Type the code from your authenticator app."
            why = self._use_code(login, code, now)
            if why is not None:
                self._failed(ip, now, what)
            return why
        finally:
            self.limiter.ended(ip)

    def _use_code(self, login: Login, code: str, now: float) -> str | None:
        with self._lock:
            login = self.login() or login  # the newest last step
            try:
                key = self._key(login)
            except Exception as exc:  # a locked keychain, a missing key
                return f"The code can't be checked: {exc}."
            step, reused = match_step(key, code, now, login.last_step)
            if step is None:
                if reused:
                    return "That code was used already. Wait for the next one."
                return "That code is wrong or has expired."
            fresh = replace(login, last_step=step)
            save_login(self.login_path, fresh)
            self._login = fresh
            info = self.login_path.stat()
            self._seen = (info.st_mtime, info.st_size)
            return None

    def _failed(self, ip: str, now: float, what: str) -> None:
        # at most FAILS_PER_IP lines per address in FAIL_WINDOW: a locked-out address is
        # turned away before its guesses are checked, and they aren't journaled
        locked = self.limiter.failed(ip, now)
        self._record("ui_login_failed", {"ip": ip, "at": what, "locked": locked})

    def _record(self, kind: str, payload: dict[str, Any]) -> None:
        if self.record is not None:
            try:
                self.record(kind, payload)
            except Exception:
                pass  # the journal is a record; a sign-in doesn't fail over it

    # -- sessions ------------------------------------------------------------------------
    def session(self, sid: str) -> Session | None:
        login = self.login()
        if login is None:
            return None
        return self.sessions.get(sid, login.generation, self.clock())

    def request_session(self, sid: str, headers: Mapping[str, str]) -> Session | None:
        """The session a request is signed in with: its cookie's (see InstanceAuth)."""
        return self.session(sid)

    def sign_out(self, sid: str) -> None:
        self.sessions.drop(sid)

    def sign_out_everywhere(self, ip: str) -> int:
        n = self.sessions.drop_all()
        self._record("ui_logout", {"ip": ip, "everywhere": True, "sessions": n})
        return n

    def cookie_age(self, session: Session) -> int:
        """Seconds the cookie is kept: to the session's 7-day end."""
        return max(int(session.created + ABSOLUTE - self.clock()), 0)


# -- one customer's UI behind the hosted gateway ---------------------------------------------

INSTANCE_SECRET_ENV = "OPENTRADER_INSTANCE_SECRET"  # read once at start, then unset
INSTANCE_HEADER = "x-opentrader-instance"  # the instance's secret
CLIENT_HEADER = "x-opentrader-client"  # the browser's address, as the gateway saw it
CSRF_HEADER = "x-opentrader-csrf"  # the gateway session's CSRF token
MIN_INSTANCE_SECRET = 32


class InstanceAuth(RemoteAuth):
    """`opentrader ui --gateway-socket`: one customer's UI behind the hosted gateway
    (opentrader-hosted). It listens on a unix socket in a folder only the gateway's user can
    open, and answers only requests carrying the secret the gateway started it with. The
    gateway signs the customer in, with this same login in this OPENTRADER_HOME, and passes
    on the browser's address and the session's CSRF token in its own headers (any the
    browser sent are dropped there). The rest is remote mode as ever: allowed names, CSRF on
    every form, and a fresh code from this login for real money and looser settings."""

    def __init__(self, plan: ServerPlan, folder: Path, *, secret: str, **kw: Any) -> None:
        super().__init__(plan, folder, keep_sessions=False, **kw)
        if len(secret) < MIN_INSTANCE_SECRET:
            raise ValueError("the instance secret is too short")
        self._instance_secret = secret.encode()

    def _from_gateway(self, headers: Mapping[str, str]) -> bool:
        return hmac.compare_digest(headers.get(INSTANCE_HEADER, "").encode(), self._instance_secret)

    def client(self, peer: str, headers: Mapping[str, str]) -> tuple[str | None, str]:
        if not self._from_gateway(headers):
            return None, "this UI answers only through its gateway"
        address = headers.get(CLIENT_HEADER, "").strip()
        try:
            ipaddress.ip_address(address)
        except ValueError:
            return None, "this UI answers only through its gateway"
        return address, ""

    def request_session(self, sid: str, headers: Mapping[str, str]) -> Session | None:
        login = self.login()
        csrf = headers.get(CSRF_HEADER, "")
        if login is None or not self._from_gateway(headers) or len(csrf) < 16:
            return None
        now = self.clock()
        return Session(csrf, now, now, headers.get(CLIENT_HEADER, ""), login.generation, now)

    def session(self, sid: str) -> Session | None:
        return None  # no cookie of its own: the gateway holds the sessions

    def sign_in(self, username: str, password: str, code: str, ip: str) -> Signin:
        return Signin(None, "Sign in at the gateway.")

    def sign_out(self, sid: str) -> None:
        pass

    def sign_out_everywhere(self, ip: str) -> int:
        return 0


def _minutes(seconds: float) -> str:
    if seconds < 60:
        n = max(int(seconds + 0.999), 1)
        return f"{n} second{'s' * (n != 1)}"
    n = int(-(-seconds // 60))
    return f"{n} minute{'s' * (n != 1)}"


@dataclass
class LoginStatus:
    """`opentrader ui login show` and the doctor: never a secret, a hash or a code."""

    path: Path
    login: Login | None = None
    problem: str | None = None
    mode: str | None = None
    sessions: int = 0
    secret_found: bool | None = None
    extra: list[str] = field(default_factory=list)


def login_status(folder: Path, store: Callable[[], Any] | None = None) -> LoginStatus:
    path = folder / LOGIN_FILE
    status = LoginStatus(path, mode=file_mode(path))
    try:
        status.login = load_login(path)
    except LoginError as exc:
        status.problem = str(exc)
        return status
    if status.login is None:
        status.problem = f"no login is set up ({path} doesn't exist)"
        return status
    status.sessions = count_sessions(folder / SESSIONS_FILE, status.login.generation, time.time())
    if store is not None:
        from ..connectors.credentials import KEYRING_SERVICE

        try:
            status.secret_found = bool(store().get_password(KEYRING_SERVICE, TOTP_KEY))
        except Exception as exc:
            status.secret_found = False
            status.extra.append(f"the two-factor secret can't be read: {exc}")
    return status


def login_problem(folder: Path) -> str | None:
    """Why remote mode can't start for want of a login (None: there is one)."""
    try:
        login = load_login(folder / LOGIN_FILE)
    except LoginError as exc:
        return str(exc)
    return None if login is not None else "no UI login is set up"
