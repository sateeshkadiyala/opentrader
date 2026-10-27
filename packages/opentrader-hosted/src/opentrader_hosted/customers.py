"""The operator's customers: who they are, where their files are, and their invites.

Everything is under one root the operator picks (`--root`, env OPENTRADER_HOSTED_ROOT), 0700:

    customers.json    the roster (0600): each customer's state, whether live trading may be
                      turned on for them, and a pending invite's SHA-256 (never the invite)
    homes/NAME/       the customer's OPENTRADER_HOME (0700): journal, risk.toml, automation,
                      playbooks, chats, their UI login and their encrypted secrets.json
    keys/NAME.key     the key to that secrets.json (0600), random, one per customer and
                      kept out of their home (`--keys`, env OPENTRADER_HOSTED_KEYS, puts the
                      folder elsewhere, such as off the data's disk)
    run/              the instances' unix sockets (0700; `--run-dir`, since a socket's path
                      must be short)
    usage.toml        model usage caps for every instance; usage/NAME.toml for one customer
                      (the operator's: outside the customers' homes, read-only in their UI)
    logs/NAME.log     what each instance prints
    gateway.jsonl     sign-ins and refusals: names and addresses, never a password, a code
                      or an invite

A name is 1 to 32 lower-case letters, digits and -, starting with a letter, so it is a safe
path part wherever it is used. An instance is told only its own home and key file.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import shutil
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentrader.connectors.secretfile import KEY_FILE_ENV, SECRETS_ENV, FileSecrets, read_key
from opentrader.governance.live import PAPER_ONLY_ENV
from opentrader.surfaces.remote import LOGIN_FILE, SESSIONS_FILE, read_private, write_private

NAME = re.compile(r"\A[a-z][a-z0-9-]{0,31}\Z")  # \Z: no newline at the end either
ROOT_ENV = "OPENTRADER_HOSTED_ROOT"
KEYS_ENV = "OPENTRADER_HOSTED_KEYS"
INVITE_FOR = 3 * 86400  # seconds a setup link works
MAX_SOCKET_PATH = 100  # a unix socket's path is at most 107 bytes on Linux, 103 on macOS
# what an instance (and `opentrader-hosted exec`) is given of the operator's environment:
# nothing else, so the operator's own broker keys, journal or home never reach a customer
PASS_ENV = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OLLAMA_API_URL",
)
# and the operator's OAuth app for Connect with Alpaca (or another broker's), one for the whole
# service: OPENTRADER_ALPACA_OAUTH_CLIENT_ID and _SECRET (see `opentrader.connectors.oauth`)
OAUTH_APP_ENV = re.compile(r"\AOPENTRADER_[A-Z0-9_]+_OAUTH_CLIENT_(ID|SECRET)\Z")


class HostedError(ValueError):
    """A customer or the root can't be used as asked; the message says why."""


def check_name(name: str) -> str:
    if not NAME.match(name):
        raise HostedError(
            f"{name!r} can't be a customer name: 1 to 32 lower-case letters, digits and -, "
            "starting with a letter"
        )
    return name


@dataclass(frozen=True)
class Customer:
    name: str
    created: str
    disabled: bool = False
    live_allowed: bool = False  # live trading may be turned on (`user live NAME on`)
    epoch: int = 0  # raised at every disable: the gateway's sessions from before are void
    invite: str | None = None  # the SHA-256 of a setup code not yet used
    invite_expires: float = 0.0

    @property
    def state(self) -> str:
        if self.disabled:
            return "disabled"
        return "invited" if self.invite else "active"


class Layout:
    """Where each thing is (see the module's notes)."""

    def __init__(self, root: Path, keys: Path | None = None, run: Path | None = None) -> None:
        self.root = root.expanduser()
        self.keys = (keys or self.root / "keys").expanduser()
        self.run = (run or self.root / "run").expanduser()
        self.roster = self.root / "customers.json"
        self.events = self.root / "gateway.jsonl"

    def home(self, name: str) -> Path:
        return self.root / "homes" / check_name(name)

    def key_file(self, name: str) -> Path:
        return self.keys / f"{check_name(name)}.key"

    def socket(self, name: str) -> Path:
        path = self.run / f"{check_name(name)}.sock"
        if len(str(path)) > MAX_SOCKET_PATH:
            raise HostedError(f"{path} is too long for a unix socket; give a shorter --run-dir")
        return path

    def usage(self, name: str) -> Path:
        """The model usage caps an instance reads: usage/NAME.toml if the operator wrote one,
        else the shared usage.toml. Both are the operator's, outside every customer's home."""
        own = self.root / "usage" / f"{check_name(name)}.toml"
        return own if own.exists() else self.root / "usage.toml"

    def log(self, name: str) -> Path:
        return self.root / "logs" / f"{check_name(name)}.log"

    def make(self) -> None:
        """The folders, each 0700 (tightened if they were made looser)."""
        for folder in (self.root, self.root / "homes", self.root / "logs", self.keys, self.run):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(folder, 0o700)

    def store(self, name: str) -> FileSecrets:
        """The customer's encrypted secrets file, under their key only."""
        key, source = read_key({KEY_FILE_ENV: str(self.key_file(name))})
        return FileSecrets(self.home(name) / "secrets.json", key, source)

    def env(
        self,
        customer: Customer,
        pass_env: tuple[str, ...] = (),
        environ: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """The environment an instance runs in: PASS_ENV (and `pass_env`) and the OAuth
        app from ours, then the customer's home, their journal (always a file), their key
        file, the encrypted secrets file, the operator's usage caps (which the UI may not
        edit), and paper-only unless the operator allowed them live trading."""
        env = os.environ if environ is None else environ
        out = {k: env[k] for k in (*PASS_ENV, *pass_env) if k in env}
        out.update({k: v for k, v in env.items() if OAUTH_APP_ENV.match(k)})
        home = str(self.home(customer.name))
        out.update(
            {
                "HOME": home,
                "OPENTRADER_HOME": home,
                "OPENTRADER_JOURNAL": str(self.home(customer.name) / "journal.db"),
                "OPENTRADER_HOSTED": "1",
                "OPENTRADER_USAGE": str(self.usage(customer.name)),
                SECRETS_ENV: "file",
                KEY_FILE_ENV: str(self.key_file(customer.name)),
                "PYTHONUNBUFFERED": "1",
            }
        )
        if not customer.live_allowed:
            out[PAPER_ONLY_ENV] = "1"
        return out


def check_pass_env(names: tuple[str, ...]) -> tuple[str, ...]:
    """`--pass-env` names: never one of opentrader's own, which say where a customer's
    files and keys are (and would be the same for every customer)."""
    for name in names:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name.upper().startswith(
            "OPENTRADER_"
        ):
            raise HostedError(f"--pass-env {name}: not an OPENTRADER_ variable or a bad name")
    return names


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class Roster:
    """customers.json, read again when it changes, and changed under a lock so the CLI and
    the gateway never lose each other's change."""

    def __init__(self, layout: Layout, clock: Callable[[], float] = time.time) -> None:
        self.layout = layout
        self.clock = clock
        self._seen: tuple[float, int] | None = None
        self._cache: dict[str, Customer] = {}

    # -- reading -------------------------------------------------------------------------
    def all(self) -> dict[str, Customer]:
        try:
            info = self.layout.roster.stat()
        except FileNotFoundError:
            self._seen, self._cache = None, {}
            return {}
        mark = (info.st_mtime, info.st_size)
        if mark != self._seen:
            self._cache, self._seen = self._read(), mark
        return dict(self._cache)

    def get(self, name: str) -> Customer | None:
        return self.all().get(name) if NAME.match(name) else None

    def _read(self) -> dict[str, Customer]:
        data = read_private(self.layout.roster) or {}  # LoginError for one others can read
        if data and data.get("opentrader_hosted") != 1:
            raise HostedError(f"{self.layout.roster} isn't an opentrader-hosted roster")
        out = {}
        for name, c in dict(data.get("customers", {})).items():
            if NAME.match(name):
                out[name] = Customer(name=name, **{k: v for k, v in c.items() if k != "name"})
        return out

    # -- changing ------------------------------------------------------------------------
    @contextmanager
    def _changing(self) -> Iterator[dict[str, Customer]]:
        self.layout.make()
        with _flock(self.layout.root / "customers.json.lock"):
            found = self._read() if self.layout.roster.exists() else {}
            yield found
            data = {"opentrader_hosted": 1, "customers": {n: asdict(c) for n, c in found.items()}}
            write_private(self.layout.roster, data)

    def add(self, name: str, live_allowed: bool = False) -> str:
        """A new customer, their folder and key; returns their one-time setup code."""
        check_name(name)
        with self._changing() as found:
            if name in found:
                raise HostedError(f"{name} is a customer already")
            home = self.layout.home(name)
            if home.exists():
                raise HostedError(
                    f"{home} is there already (from a customer removed with "
                    "--keep-data?); move it away first"
                )
            home.mkdir(parents=True, mode=0o700)
            _new_key(self.layout.key_file(name))
            code = secrets.token_urlsafe(24)
            found[name] = Customer(
                name,
                datetime.now(UTC).isoformat(timespec="seconds"),
                live_allowed=live_allowed,
                invite=_digest(code),
                invite_expires=self.clock() + INVITE_FOR,
            )
        return code

    def invite(self, name: str) -> str:
        """A new setup code for `name` (a lost phone or password): their login keeps working
        until they use it."""
        code = secrets.token_urlsafe(24)
        self._update(name, invite=_digest(code), invite_expires=self.clock() + INVITE_FOR)
        return code

    def set(self, name: str, **changes: Any) -> Customer:
        """Change `disabled` or `live_allowed`. Disabling signs every session out."""
        found = self._update(name, **changes)
        if changes.get("disabled"):
            (self.layout.home(name) / SESSIONS_FILE).unlink(missing_ok=True)
        return found

    def _update(self, name: str, **changes: Any) -> Customer:
        with self._changing() as found:
            if name not in found:
                raise HostedError(f"no customer is called {name}")
            if changes.get("disabled"):
                changes["epoch"] = found[name].epoch + 1
            found[name] = replace(found[name], **changes)
            return found[name]

    def redeem(self, code: str) -> Customer | None:
        """The customer a setup code is for, while it's good (and they aren't disabled)."""
        if not code or len(code) > 100:
            return None
        want = _digest(code)
        now = self.clock()
        for c in self.all().values():
            if c.invite and hmac.compare_digest(c.invite, want) and now < c.invite_expires:
                return None if c.disabled else c
        return None

    def used(self, name: str, code: str) -> None:
        """A setup code is spent."""
        with self._changing() as found:
            c = found.get(name)
            if c is not None and c.invite == _digest(code):
                found[name] = replace(c, invite=None, invite_expires=0.0)

    def remove(self, name: str, keep_data: bool) -> Path | None:
        """Take `name` off the roster. With `keep_data` their home and key move to
        removed/NAME-<when>/ (returned); without, both are deleted."""
        with self._changing() as found:
            if name not in found:
                raise HostedError(f"no customer is called {name}")
            del found[name]
            home, key = self.layout.home(name), self.layout.key_file(name)
            kept = None
            if keep_data:
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
                kept = self.layout.root / "removed" / f"{name}-{stamp}"
                kept.mkdir(parents=True, mode=0o700)
                if home.exists():
                    home.rename(kept / "home")
                if key.exists():
                    key.rename(kept / "secrets.key")
            else:
                shutil.rmtree(home, ignore_errors=True)
                key.unlink(missing_ok=True)
            self.layout.log(name).unlink(missing_ok=True)
            return kept


def has_login(layout: Layout, name: str) -> bool:
    return (layout.home(name) / LOGIN_FILE).exists()


def _new_key(path: Path) -> None:
    """A random secrets-file key, 0600, never over one that is there."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists():
        return  # kept from before: their secrets.json is under it
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(secrets.token_urlsafe(32) + "\n")


@contextmanager
def _flock(path: Path) -> Iterator[None]:
    try:
        import fcntl
    except ImportError:  # Windows: one writer at a time is up to the operator
        yield
        return
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)
