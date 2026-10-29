"""The web UI's Connectors page: the broker account, how it's connected, and Connect with
Alpaca (or any connector with `descriptor.oauth`) through the operator's OAuth app.

Connect makes a sign-in (`oauth.Flows`) and the page links to the broker's sign-in page; the
broker sends the browser back to `/settings/connectors/callback` on this UI's own address
(127.0.0.1, or the public URL on a server). That one address answers without a session,
because the login cookie is SameSite=Strict and a redirect from the broker doesn't carry it:
the one-time `state` from a signed-in Connect is what lets it through, once, within 10
minutes. Nothing here shows a key, a code or a token.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from ..connectors import ConnectorRef, ConnectorRegistry, KeychainUnavailableError, oauth
from ..connectors.credentials import credential_sources, forget_credentials, store_name
from ..connectors.descriptor import Mode
from ..governance.live import is_live_ref

CALLBACK = "/settings/connectors/callback"


@dataclass(frozen=True)
class AccountView:
    ref: str
    title: str
    how: str  # in words: signed in, keys from where, or not connected
    oauth: bool  # can sign in here
    signed_in: bool
    problem: str = ""  # why it can't sign in here (no app, a live account), or ""


class ConnectorsPanel:
    def __init__(
        self,
        refs: Callable[[], Sequence[str]],
        registry: Callable[[], ConnectorRegistry],
        live_enabled: Callable[[str], bool] = lambda ref: False,
        on_connected: Callable[[str], None] = lambda ref: None,
        flows: oauth.Flows | None = None,
    ) -> None:
        self.refs = refs
        self.registry = registry
        self.live_enabled = live_enabled
        self.on_connected = on_connected
        self.flows = flows or oauth.Flows()
        self._urls: dict[str, str] = {}  # state -> the broker's sign-in address
        self._lock = threading.Lock()

    def views(self) -> list[AccountView]:
        connectors = self.registry()
        out = []
        for ref in dict.fromkeys(r for r in self.refs() if r):
            try:
                parsed = ConnectorRef.parse(ref)
                desc = connectors.get(parsed.connector).descriptor
            except Exception:
                continue
            if not desc.oauth:
                continue
            sources = dict((f.key, s) for f, s in credential_sources(desc, parsed.account))
            signed_in = oauth.TOKEN_FIELD in sources
            if signed_in:
                how = f"Signed in with {desc.title} (kept in {store_name()})"
            elif all(sources.get(f.key) for f in desc.auth_fields if f.required):
                how = "API keys"
            else:
                how = "Not connected"
            problem = ""
            if oauth.oauth_app(desc.id) is None:
                problem = oauth.no_app(desc.title, desc.id)
            elif is_live_ref(str(parsed)) and not self.live_enabled(str(parsed)):
                problem = (
                    f"A live account signs in only after `opentrader live enable {parsed}` "
                    "in a terminal."
                )
            out.append(AccountView(str(parsed), desc.title, how, True, signed_in, problem))
        return out

    def start(self, ref: str, redirect_uri: str) -> tuple[str | None, str]:
        """(state, "") to send the browser on, or (None, why not)."""
        if ref not in {v.ref for v in self.views()}:
            return None, "That account isn't one this UI trades."
        parsed = ConnectorRef.parse(ref)
        connector = self.registry().get(parsed.connector)
        app = oauth.oauth_app(parsed.connector)
        if app is None:
            return None, oauth.no_app(connector.descriptor.title, parsed.connector) + "."
        mode: Mode = "live" if is_live_ref(ref) else "paper"
        try:
            url = oauth.begin(
                connector,
                parsed,
                mode,
                app,
                redirect_uri,
                self.flows,
                live_enabled=self.live_enabled(ref),
            )
        except oauth.OAuthError as exc:
            return None, f"Not connected: {exc}."
        state = url_state(url)
        with self._lock:
            # only sign-ins still under way: one never finished doesn't stay forever
            self._urls = {s: u for s, u in self._urls.items() if self.flows.peek(s)}
            self._urls[state] = url
        return state, ""

    def url_for(self, state: str) -> str | None:
        """The broker's sign-in address for a sign-in still under way; None once it's over."""
        if self.flows.peek(state) is None:
            with self._lock:
                self._urls.pop(state, None)
            return None
        with self._lock:
            return self._urls.get(state)

    def finish(self, query: dict[str, str]) -> tuple[bool, str]:
        """The broker's redirect: (connected, what to say)."""
        state = query.get("state", "")[:200]
        with self._lock:
            self._urls.pop(state, None)
        pending = self.flows.peek(state)
        if pending is None:
            return False, (
                "That sign-in isn't one this opentrader started, or it's over 10 minutes old. "
                "Start again from Settings, Connectors."
            )
        connector = self.registry().get(pending.ref.connector)
        app = oauth.oauth_app(pending.ref.connector)
        if app is None:
            return False, oauth.no_app(connector.descriptor.title, pending.ref.connector) + "."
        try:
            ref, identity = oauth.finish(
                connector,
                app,
                self.flows,
                state,
                query.get("code", "")[:2000],
                error=query.get("error_description") or query.get("error", ""),
            )
        except (oauth.OAuthError, KeychainUnavailableError) as exc:
            return False, f"Not connected: {exc}."
        self.on_connected(str(ref))
        return True, f"Connected {ref}: {identity}."

    def disconnect(self, ref: str) -> str:
        views = {v.ref: v for v in self.views()}
        if ref not in views:
            return "That account isn't one this UI trades."
        parsed = ConnectorRef.parse(ref)
        desc = self.registry().get(parsed.connector).descriptor
        try:
            removed = forget_credentials(desc, parsed.account)
        except KeychainUnavailableError as exc:
            return f"Nothing removed: {exc}."
        self.on_connected(ref)
        if not removed:
            return f"Nothing was saved for {ref}."
        return (
            f"Disconnected {ref}. To revoke opentrader's access at {desc.title} too, remove "
            "the app from your account's connected apps there."
        )


def url_state(url: str) -> str:
    return parse_qs(urlsplit(url).query).get("state", [""])[-1]
