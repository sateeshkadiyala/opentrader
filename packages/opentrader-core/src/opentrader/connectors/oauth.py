"""Connecting a broker account with OAuth 2.0 instead of pasting API keys.

The operator registers one app with the broker and gives opentrader its client id and secret
once: `OPENTRADER_<CONNECTOR>_OAUTH_CLIENT_ID` and `..._OAUTH_CLIENT_SECRET`, or saved with
`opentrader connect <connector> --oauth-app` to the keychain or the secrets file (as
`<connector>:oauth-app:client_id` and `client_secret`). A user then signs in at the broker:
the authorization code flow, with a one-time `state` checked on the way back (a sign-in is
good for 10 minutes; Alpaca only calls its code "temporary"). The code is exchanged for an
access token, checked with one real call, and saved in the same store as keys, as
`<connector>:<account>:oauth_token`, replacing that account's saved keys; `resolve_credentials`
then hands it to the connector as `oauth_token`. `opentrader disconnect` deletes it.

A live account can be signed in only once `opentrader live enable` is on for it, so OAuth
never makes live trading easier to reach. The client secret, the code and the token never
reach the model, the journal or an error message: messages are masked for each of them.

A connector takes part with `descriptor.oauth = True` and two methods:
`oauth_authorize_url(client_id, redirect_uri, state, mode) -> str` and
`oauth_exchange(app, code, redirect_uri) -> str` (the access token).
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer, ThreadingMixIn
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .credentials import (
    KEYRING_SERVICE,
    TOKEN_FIELD,
    _env_part,
    _keyring_get,
    keyring_user,
    require_keychain,
    token_user,
)
from .descriptor import Connector, Mode
from .registry import ConnectorRef

APP_ACCOUNT = "oauth-app"
FLOW_SECONDS = 600  # from Connect to the code coming back; the code itself is short-lived
CALLBACK_PATH = "/callback"
DEFAULT_PORT = 8701  # the CLI's local callback, http://127.0.0.1:8701/callback


class OAuthError(Exception):
    """Why a sign-in didn't work, in words. Never carries a secret."""


@dataclass(frozen=True)
class OAuthApp:
    client_id: str
    client_secret: str = field(repr=False)


def app_env_names(connector: str) -> tuple[str, str]:
    c = _env_part(connector)
    return f"OPENTRADER_{c}_OAUTH_CLIENT_ID", f"OPENTRADER_{c}_OAUTH_CLIENT_SECRET"


def oauth_app(
    connector: str,
    *,
    environ: Mapping[str, str] | None = None,
    keyring_get: Callable[[str, str], str | None] | None = None,
) -> OAuthApp | None:
    """The operator's app, from the environment, else the secret store. None when unset."""
    env = os.environ if environ is None else environ
    id_env, secret_env = app_env_names(connector)
    if env.get(id_env) and env.get(secret_env):
        return OAuthApp(env[id_env], env[secret_env])
    get = keyring_get if keyring_get is not None else _keyring_get()
    if get is None:
        return None
    try:
        cid = get(KEYRING_SERVICE, f"{connector}:{APP_ACCOUNT}:client_id")
        secret = get(KEYRING_SERVICE, f"{connector}:{APP_ACCOUNT}:client_secret")
    except Exception:
        return None
    return OAuthApp(cid, secret) if cid and secret else None


def save_app(connector: str, app: OAuthApp, *, backend: Any | None = None) -> None:
    keychain = require_keychain(backend)
    keychain.set_password(KEYRING_SERVICE, f"{connector}:{APP_ACCOUNT}:client_id", app.client_id)
    keychain.set_password(
        KEYRING_SERVICE, f"{connector}:{APP_ACCOUNT}:client_secret", app.client_secret
    )


def no_app(title: str, connector: str) -> str:
    id_env, secret_env = app_env_names(connector)
    return (
        f"{title} sign-in isn't set up on this opentrader: its operator sets {id_env} and "
        f"{secret_env} (or runs `opentrader connect {connector} --oauth-app`)"
    )


def mask(text: str, *hidden: str | None) -> str:
    for value in hidden:
        if value:
            text = text.replace(value, "***")
    return text


@dataclass(frozen=True)
class Pending:
    ref: ConnectorRef
    mode: Mode
    redirect_uri: str
    started: float


class Flows:
    """Sign-ins under way, by their `state`: each is used once, within FLOW_SECONDS."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, Pending] = {}

    def start(self, ref: ConnectorRef, mode: Mode, redirect_uri: str) -> str:
        state = secrets.token_urlsafe(24)
        now = self.clock()
        with self._lock:
            self._pending = {
                s: p for s, p in self._pending.items() if now - p.started < FLOW_SECONDS
            }
            self._pending[state] = Pending(ref, mode, redirect_uri, now)
        return state

    def only(self) -> str:
        """The state of the one sign-in under way (the CLI's), or "" when not just one."""
        with self._lock:
            return next(iter(self._pending)) if len(self._pending) == 1 else ""

    def peek(self, state: str) -> Pending | None:
        """The sign-in under way for `state`, left in place; None when unknown or too old."""
        with self._lock:
            pending = self._pending.get(state or "")
        if pending is None or self.clock() - pending.started >= FLOW_SECONDS:
            return None
        return pending

    def take(self, state: str) -> Pending | None:
        with self._lock:
            pending = self._pending.pop(state or "", None)
        if pending is None or self.clock() - pending.started >= FLOW_SECONDS:
            return None
        return pending


def begin(
    connector: Connector,
    ref: ConnectorRef,
    mode: Mode,
    app: OAuthApp,
    redirect_uri: str,
    flows: Flows,
    *,
    live_enabled: bool = False,
) -> str:
    """The broker's sign-in address for one account. A live account needs `live enable`
    on first: the paper account is the only one signed in without it."""
    desc = connector.descriptor
    if not desc.oauth:
        raise OAuthError(f"{desc.title} has no sign-in; use `opentrader connect {ref}`")
    if mode not in desc.modes:
        raise OAuthError(f"{desc.title} has no {mode} mode")
    if mode == "live" and not live_enabled:
        raise OAuthError(
            f"{ref} is a live account: turn live trading on for it first with "
            f"`opentrader live enable {ref}` (keys from `opentrader connect {ref}`), then "
            "sign in"
        )
    state = flows.start(ref, mode, redirect_uri)
    return connector.oauth_authorize_url(app.client_id, redirect_uri, state, mode)  # type: ignore[attr-defined]


def finish(
    connector: Connector,
    app: OAuthApp,
    flows: Flows,
    state: str,
    code: str,
    *,
    error: str = "",
    backend: Any | None = None,
) -> tuple[ConnectorRef, str]:
    """Exchange the code, check the token with one call and save it. (ref, who it is)."""
    desc = connector.descriptor
    pending = flows.take(state)
    if pending is None:
        raise OAuthError(
            f"that {desc.title} sign-in isn't one this opentrader started, or it is over "
            f"{FLOW_SECONDS // 60} minutes old; start again"
        )
    if error or not code:
        why = "".join(c for c in (error or "no code")[:80] if c.isprintable())
        raise OAuthError(f"{desc.title} didn't connect ({why}); nothing was saved")
    token = None
    try:
        token = connector.oauth_exchange(app, code, pending.redirect_uri)  # type: ignore[attr-defined]
        result = connector.validate(
            {TOKEN_FIELD: token}, pending.mode, account=pending.ref.account or "default"
        )
    except Exception as exc:
        why = mask(str(exc), app.client_secret, code, token)
        raise OAuthError(f"{desc.title} refused the sign-in ({why}); nothing was saved") from None
    if not result.ok:
        why = mask(result.error or "", app.client_secret, code, token)
        raise OAuthError(f"{desc.title} refused the sign-in ({why}); nothing was saved")
    account = pending.ref.account
    keychain = require_keychain(backend)
    keychain.set_password(KEYRING_SERVICE, token_user(desc.id, account), token)
    for f in desc.auth_fields:  # the sign-in replaces the account's saved keys
        if f.required:
            try:
                keychain.delete_password(KEYRING_SERVICE, keyring_user(desc.id, account, f))
            except Exception:  # none saved
                pass
    return pending.ref, result.identity or str(pending.ref)


def forget_token(connector: str, account: str | None, *, backend: Any | None = None) -> bool:
    try:
        require_keychain(backend).delete_password(KEYRING_SERVICE, token_user(connector, account))
    except Exception:
        return False
    return True


def has_token(connector: str, account: str | None, *, backend: Any | None = None) -> bool:
    """Whether a sign-in is still saved for the account (it wins over saved keys)."""
    try:
        user = token_user(connector, account)
        return require_keychain(backend).get_password(KEYRING_SERVICE, user) is not None
    except Exception:
        return False


def is_bare_code(pasted: str) -> bool:
    """Whether the user pasted the code alone, not an address. An address must bring its
    own `state` back: one without it is never taken as this sign-in's."""
    text = pasted.strip()
    return "?" not in text and "=" not in text


def code_from(pasted: str) -> tuple[str, str]:
    """(code, state) from what the user pasted: the address the browser landed on, or the
    code alone (then the state is unknown, and "" is returned for it)."""
    text = pasted.strip()
    if is_bare_code(text):
        return text, ""
    query = {k: v[-1] for k, v in parse_qs(urlsplit(text).query).items()}
    return query.get("code", ""), query.get("state", "")


class _LoopbackServer(ThreadingMixIn, TCPServer):
    # no SO_REUSEADDR: on Windows it lets a second listener take a port that is in use, and
    # the code would go to whichever one the system picks
    allow_reuse_address = False
    daemon_threads = True


class LoopbackCallback:
    """The CLI's redirect: http://127.0.0.1:<port>/callback, done at the first request that
    brings back this sign-in's `state`. Any other request (a page that knows the port, a
    browser's idle preconnect) is answered or dropped without ending the wait."""

    def __init__(self, port: int = DEFAULT_PORT) -> None:
        got: dict[str, str] = {}
        done = threading.Event()
        lock = threading.Lock()
        self._expect = ""

        outer = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 30  # a connection that sends nothing is closed, not waited on

            def do_GET(self) -> None:  # noqa: N802
                url = urlsplit(self.path)
                if url.path != CALLBACK_PATH:
                    self.send_error(404)
                    return
                query = {k: v[-1] for k, v in parse_qs(url.query).items()}
                with lock:
                    ours = (
                        not done.is_set()
                        and bool(outer._expect)
                        and secrets.compare_digest(
                            query.get("state", "").encode(), outer._expect.encode()
                        )
                    )
                    if ours:
                        got.update(query)
                if not ours:
                    self._say(400, b"<p>That isn't the sign-in this terminal is waiting for.</p>")
                    return
                self._say(200, b"<p>Done. You can close this tab and go back to the terminal.</p>")
                done.set()

            def _say(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:  # the query holds the code
                pass

        self._server = _LoopbackServer(("127.0.0.1", port), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self._server.server_address[1]}{CALLBACK_PATH}"
        self._got, self._done = got, done

    def wait(self, state: str, timeout: float = FLOW_SECONDS) -> dict[str, str] | None:
        """What came back for `state` (the sign-in begun for this redirect), or None."""
        self._expect = state
        thread = threading.Thread(target=self._serve, args=(timeout,), daemon=True)
        thread.start()
        try:
            self._done.wait(timeout)
        finally:
            self._server.server_close()
        return dict(self._got) if self._done.is_set() else None

    def close(self) -> None:
        self._server.server_close()

    def _serve(self, timeout: float) -> None:
        self._server.timeout = 1.0
        deadline = time.monotonic() + timeout
        while not self._done.is_set() and time.monotonic() < deadline:
            try:
                self._server.handle_request()
            except OSError:
                return
