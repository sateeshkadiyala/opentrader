"""The web UI's Connectors page: each account this desk uses, how it's connected, its keys
entered in a form drawn from the connector's settings schema (`AuthField`, the same one
`opentrader connect` asks from), a Test that marks an account whose keys stopped working as
needing sign-in again, and Connect with Alpaca (or any connector with `descriptor.oauth`)
through the operator's OAuth app.

Keys typed into the form are checked with the connector (one real read call) before
anything is saved, go to the OS keychain or the secrets file as `connect` puts them, and are
never shown again, written to the journal or put in an error. A live account's keys go in
here only once `opentrader live enable` is on for it, as its sign-in does.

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
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..connectors import (
    ConnectorRef,
    ConnectorRegistry,
    KeychainUnavailableError,
    MissingCredentialsError,
    oauth,
)
from ..connectors.credentials import (
    credential_sources,
    forget_credentials,
    resolve_credentials,
    store_credentials,
    store_name,
)
from ..connectors.descriptor import AuthField, Mode
from ..governance.live import is_live_ref

CALLBACK = "/settings/connectors/callback"


FIELD = "f_"  # a form field's name: f_<key>, so no key can clash with ref or _csrf


@dataclass(frozen=True)
class AccountView:
    ref: str
    title: str
    how: str  # in words: signed in, keys from where, not connected, needs sign-in again
    oauth: bool  # can sign in here
    signed_in: bool
    problem: str = ""  # why it can't sign in here (no app, a live account), or ""
    fields: tuple[AuthField, ...] = ()  # the keys form; empty when it needs none
    saved: bool = False  # something is saved for it here, so Disconnect has work to do
    needs_sign_in: bool = False  # its keys or sign-in were refused the last time they were tried
    keys_problem: str = ""  # why its keys can't go in here, or ""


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
        self._refused: dict[str, str] = {}  # ref -> why its keys were refused, in words
        self._lock = threading.Lock()

    def views(self) -> list[AccountView]:
        connectors = self.registry()
        with self._lock:
            refused = dict(self._refused)
        out = []
        for ref in dict.fromkeys(r for r in self.refs() if r):
            try:
                parsed = ConnectorRef.parse(ref)
                desc = connectors.get(parsed.connector).descriptor
            except Exception:
                continue
            sources = dict((f.key, s) for f, s in credential_sources(desc, parsed.account))
            signed_in = oauth.TOKEN_FIELD in sources
            needs_keys = any(f.required or f.secret for f in desc.auth_fields)
            live_off = is_live_ref(str(parsed)) and not self.live_enabled(str(parsed))
            if signed_in:
                how = f"Signed in with {desc.title} (kept in {store_name()})"
            elif not needs_keys:
                how = "Needs no keys"
            elif all(sources.get(f.key) for f in desc.auth_fields if f.required):
                where = sorted({s for s in sources.values() if s})
                how = "API keys, from " + ", ".join(
                    store_name() if w == "keychain" else w for w in where
                )
            else:
                how = "Not connected"
            why = refused.get(str(parsed), "")
            if why:
                how = f"Needs sign-in again: {why}"
            problem = ""
            if desc.oauth:
                if oauth.oauth_app(desc.id) is None:
                    problem = oauth.no_app(desc.title, desc.id)
                elif live_off:
                    problem = (
                        f"A live account signs in only after `opentrader live enable {parsed}` "
                        "in a terminal."
                    )
            keys_problem = ""
            if needs_keys and live_off:
                keys_problem = (
                    f"A live account's keys go in here only after `opentrader live enable "
                    f"{parsed}` in a terminal, or use `opentrader connect {parsed}` there."
                )
            out.append(
                AccountView(
                    str(parsed),
                    desc.title,
                    how,
                    desc.oauth,
                    signed_in,
                    problem,
                    fields=desc.auth_fields if needs_keys else (),
                    saved="keychain" in sources.values(),
                    needs_sign_in=bool(why),
                    keys_problem=keys_problem,
                )
            )
        return out

    def save_keys(self, ref: str, form: dict[str, str]) -> tuple[bool, str]:
        """Keys typed into the form: checked with the connector, then saved. (saved, what
        to say); nothing is saved unless the connector accepted them."""
        view = {v.ref: v for v in self.views()}.get(ref)
        if view is None:
            return False, "That account isn't one this UI trades."
        if not view.fields:
            return False, f"{ref} needs no keys."
        if view.keys_problem:
            return False, view.keys_problem
        parsed = ConnectorRef.parse(ref)
        connector = self.registry().get(parsed.connector)
        desc = connector.descriptor
        values: dict[str, str] = {}
        for field in view.fields:
            try:
                value = field.parse(form.get(FIELD + field.key, ""))
            except ValueError as exc:
                return False, f"Not saved: {exc}."
            if field.required and not value:
                return False, f"Not saved: {field.label} is needed."
            if value:
                values[field.key] = value
        mode: Mode = "live" if is_live_ref(ref) else "paper"
        ok, said = self._check(connector, values, mode, parsed)
        if not ok:
            return False, f"Not saved: {ref} refused these keys ({said})."
        try:
            store_credentials(desc, parsed.account, values)
            if desc.oauth:
                oauth.forget_token(desc.id, parsed.account)  # keys replace a sign-in
        except KeychainUnavailableError as exc:
            return False, f"Not saved: {exc}."
        with self._lock:
            self._refused.pop(ref, None)
        self.on_connected(ref)
        words = (
            f"Connected {ref}: {said}. The keys are in {store_name()}; the agent never sees them."
        )
        env = [
            s for _, s in credential_sources(desc, parsed.account) if s not in (None, "keychain")
        ]
        if env:
            words += f" {', '.join(env)} in the environment wins over them."
        return True, words

    def test(self, ref: str) -> tuple[bool, str]:
        """Try the account's saved keys or sign-in with one read call. Refused ones mark it
        as needing sign-in again, until new keys or a sign-in work."""
        view = {v.ref: v for v in self.views()}.get(ref)
        if view is None:
            return False, "That account isn't one this UI trades."
        parsed = ConnectorRef.parse(ref)
        connector = self.registry().get(parsed.connector)
        try:
            creds = resolve_credentials(connector.descriptor, parsed.account)
        except MissingCredentialsError:
            return False, f"{ref} isn't connected yet."
        mode: Mode = "live" if is_live_ref(ref) else "paper"
        ok, said = self._check(connector, creds, mode, parsed)
        with self._lock:
            if ok:
                self._refused.pop(ref, None)
            else:
                self._refused[ref] = said
        if ok:
            return True, f"{ref} works: {said}."
        return False, f"{ref} needs sign-in again: {said}."

    @staticmethod
    def _check(
        connector: Any, values: dict[str, str], mode: Mode, ref: ConnectorRef
    ) -> tuple[bool, str]:
        """One real read call with these values: (worked, who it is or why not), redacted."""
        from ..triggers.alerts import safe_error  # imported here: triggers import surfaces

        try:
            result = connector.validate(values, mode, account=ref.account or "default")
        except Exception as exc:
            return False, _hide(safe_error(f"{type(exc).__name__}: {exc}"), values)
        if not result.ok:
            return False, _hide(safe_error(result.error or "refused"), values)
        return True, _hide(safe_error(result.identity or "ok"), values)

    def start(self, ref: str, redirect_uri: str) -> tuple[str | None, str]:
        """(state, "") to send the browser on, or (None, why not)."""
        if ref not in {v.ref for v in self.views()}:
            return None, "That account isn't one this UI trades."
        parsed = ConnectorRef.parse(ref)
        connector = self.registry().get(parsed.connector)
        if not connector.descriptor.oauth:
            return None, f"{connector.descriptor.title} has no sign-in; enter its keys instead."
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
        with self._lock:
            self._refused.pop(ref, None)
        self.on_connected(ref)
        if not removed:
            return f"Nothing was saved for {ref}."
        if views[ref].signed_in:
            return (
                f"Disconnected {ref}. To revoke opentrader's access at {desc.title} too, "
                "remove the app from your account's connected apps there."
            )
        return f"Disconnected {ref}: its keys are gone from {store_name()}."


def _hide(text: str, values: dict[str, str]) -> str:
    """`text` with every value typed in taken out, in case an error quotes one back."""
    for value in sorted(values.values(), key=len, reverse=True):
        if len(value) >= 4:
            text = text.replace(value, "…")
    return text


def url_state(url: str) -> str:
    return parse_qs(urlsplit(url).query).get("state", [""])[-1]
